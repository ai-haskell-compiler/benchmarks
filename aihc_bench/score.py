"""One number that says whether a compiler change belongs in an optimization level.

``score`` compares two AIHC builds, A and B, as ``compare`` does, and reduces
the result to one change for each optimization level. For one benchmark the
score of a level is::

    compile ** c  *  run ** r  *  size ** s

``compile`` is the cost of the timed compile, ``run`` is the cost of one run
of the program, and ``size`` is the size of the stripped artifact. The
exponents ``(c, r, s)`` are the weights of the level (``LEVEL_WEIGHTS``). The
score of a level is the geometric mean over the benchmarks. A lower score is
better.

The tool reports the change of that score from A to B. As a logarithm, the
change is ``c * ln(compile_B / compile_A) + r * ln(run_B / run_A) + s *
ln(size_B / size_A)``, averaged over the benchmarks. Thus no baseline
without an optimizer is necessary, and the changes of two steps add up to
the change of both.

The cost of a compile and of a run is the instruction count when the machine
has counters for all samples, and the CPU time otherwise. CPU time has much
more noise, so the report names the metric that it used.

The compiles of the two sides alternate, cell by cell, and so do the runs
(``compare.measure_interleaved``). A bootstrap over the samples gives an
interval on the change. The verdict of a level is ``better`` or ``worse``
only when the interval excludes zero and the change is at least the minimum
effect. In all other cases the verdict is ``no difference``.
"""

from __future__ import annotations

import math
import random
import statistics
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from pathlib import Path

from .compare import CompareError, Side, build_side_cells, measure_interleaved, side_environment
from .git_history import create_worktree, remove_worktree
from .process import ProcessMeasurement, run_command_counted, run_measured
from .runner import Cell, compile_cells
from .schema import new_run_id, utc_now

BOOTSTRAP_ITERATIONS = 1000
CONFIDENCE = 0.95
#: The smallest change of a score, as a fraction, that gives a verdict.
#: Without it, a pass whose effect is near zero changes level each time that
#: someone measures it.
MINIMUM_EFFECT = 0.005


@dataclass(frozen=True)
class Weights:
    """The exponents of compile cost, run cost and artifact size in a score."""

    compile: float
    run: float
    size: float


#: What each level is for, as numbers. ``-O2`` counts only the speed of the
#: program and ``-Os`` only its size. ``-O1`` counts the compile and the run
#: equally: one percent less run cost pays for one percent more compile cost.
#: ``-O0`` counts the compile four times as much as the run.
LEVEL_WEIGHTS: Dict[str, Weights] = {
    "O0": Weights(compile=1.0, run=0.25, size=0.0),
    "O1": Weights(compile=1.0, run=1.0, size=0.25),
    "O2": Weights(compile=0.0, run=1.0, size=0.0),
    "Os": Weights(compile=0.0, run=0.0, size=1.0),
}

#: The cost metrics, best first: (name, sample field).
COST_METRICS = (("instructions", "instructions"), ("cpu_time", "cpu_time_ns"))

SCORE_BACKENDS = ("native", "llvm", "wasm")


def select_score_configuration(
    config: Dict[str, Any],
    *,
    benchmarks: Iterable[str] = (),
    levels: Iterable[str] = (),
    backend: str = "native",
) -> Dict[str, Any]:
    """The AIHC configurations of one backend, for the wanted levels and benchmarks."""
    wanted_benchmarks = set(benchmarks)
    wanted_levels = set(levels) or set(LEVEL_WEIGHTS)
    selected = dict(config)
    selected["benchmarks"] = [item for item in config["benchmarks"] if not wanted_benchmarks or item["id"] in wanted_benchmarks]
    selected["configurations"] = [
        item
        for item in config["configurations"]
        if item["compiler_family"] == "aihc" and item["backend"] == backend and item["optimization"] in wanted_levels
    ]
    missing = wanted_benchmarks - {item["id"] for item in selected["benchmarks"]}
    if missing:
        raise CompareError(f"unknown benchmarks: {', '.join(sorted(missing))}")
    by_level: Dict[str, List[str]] = {}
    for item in selected["configurations"]:
        by_level.setdefault(item["optimization"], []).append(item["id"])
    missing = wanted_levels - set(by_level)
    if missing:
        raise CompareError(f"no AIHC {backend} configuration for: {', '.join(sorted(missing))}")
    ambiguous = {level: ids for level, ids in by_level.items() if len(ids) > 1}
    if ambiguous:
        # One cell for each benchmark and level, or a benchmark would count twice.
        raise CompareError(f"more than one AIHC {backend} configuration for a level: {ambiguous}")
    if not selected["benchmarks"]:
        raise CompareError("nothing to score after filtering")
    return selected


def compile_interleaved(
    sides: Sequence[Sequence[Cell]],
    config: Dict[str, Any],
    root: Path,
    rounds: int,
    weights: Dict[str, Weights],
    enter_side: Callable[[int], Any],
    compile_all: Callable[..., List[Tuple[Cell, Dict[str, Any]]]] = compile_cells,
    log: Callable[[str], None] = print,
) -> Tuple[List[List[Tuple[Cell, Dict[str, Any]]]], Dict[Tuple[str, str], List[List[Dict[str, Any]]]]]:
    """Compile every cell of both sides ``rounds`` times, one side after the other for each cell.

    The side that goes first changes with each round. A cell of a level that
    gives the compile no weight is compiled one time only, because only its
    artifact is of use. Returns, for each side, the cells with the outcome of
    their last compile (the form ``measure_interleaved`` takes), and for each
    cell the compile samples of each side.
    """
    timeout = float(config["measurement"]["compile_timeout_seconds"])
    keyed = [{(cell.benchmark["id"], cell.configuration["id"]): cell for cell in cells} for cells in sides]
    keys = sorted(set(keyed[0]) & set(keyed[1]))
    last: List[Dict[Tuple[str, str], Dict[str, Any]]] = [{}, {}]
    samples: Dict[Tuple[str, str], List[List[Dict[str, Any]]]] = {key: [[], []] for key in keys}
    for round_number in range(rounds):
        for key in keys:
            level = keyed[0][key].configuration["optimization"]
            if round_number > 0 and weights[level].compile == 0:
                continue
            if any(last[index].get(key, {}).get("status", "compiled") != "compiled" for index in range(2)):
                # A compile that failed fails again. The cell has no verdict.
                continue
            for index in ((0, 1) if round_number % 2 == 0 else (1, 0)):
                with enter_side(index):
                    ((_, outcome),) = compile_all([keyed[index][key]], root, timeout, run=run_command_counted)
                last[index][key] = outcome
                if outcome["status"] == "compiled":
                    samples[key][index].append(
                        {
                            "wall_time_ns": outcome.get("wall_time_ns"),
                            "cpu_time_ns": outcome.get("cpu_time_ns"),
                            "instructions": outcome.get("instructions"),
                            "artifact_bytes": outcome.get("artifact_bytes"),
                        }
                    )
        log(f"compile round {round_number + 1}/{rounds} complete")
    compiled = [[(keyed[index][key], last[index][key]) for key in keys] for index in range(2)]
    return compiled, samples


def run_score(
    *,
    config: Dict[str, Any],
    platform_id: str,
    root: Path,
    aihc_repository: Path,
    sides: Tuple[Side, Side],
    rounds: int,
    compile_rounds: int,
    weights: Dict[str, Weights] = LEVEL_WEIGHTS,
    minimum_effect: float = MINIMUM_EFFECT,
    invoke: Callable[..., ProcessMeasurement] = run_measured,
    log: Callable[[str], None] = print,
) -> Dict[str, Any]:
    """Build both compilers, measure the compiles and the runs, and score each level."""
    try:
        for side in sides:
            if side.owned and side.sha:
                create_worktree(aihc_repository, side.worktree, side.sha)

        def enter_side(index: int) -> Any:
            return side_environment(sides[index], config, root, aihc_repository)

        cells = []
        for index, side in enumerate(sides):
            with enter_side(index):
                cells.append(build_side_cells(side, config, platform_id, root, log))
        compiled, compile_samples = compile_interleaved(cells, config, root, compile_rounds, weights, enter_side, log=log)
        results = measure_interleaved((compiled[0], compiled[1]), config, root, rounds, invoke=invoke, log=log)
    finally:
        for side in sides:
            if side.owned:
                remove_worktree(aihc_repository, side.worktree)
    for entry in results:
        key = (entry["benchmark"], entry["configuration"])
        for index in range(2):
            entry["sides"][index]["compile_samples"] = compile_samples[key][index]
    report = {
        "id": new_run_id(),
        "created_at": utc_now(),
        "kind": "score",
        "platform": platform_id,
        "rounds": rounds,
        "compile_rounds": compile_rounds,
        "sides": [{"label": side.label, "sha": side.sha, "worktree": str(side.worktree)} for side in sides],
        "results": results,
    }
    report["score"] = score_report(results, weights=weights, minimum_effect=minimum_effect)
    return report


# ---------------------------------------------------------------------------
# The score

def choose_metric(sample_lists: Iterable[List[Dict[str, Any]]]) -> Optional[str]:
    """The best cost metric that every sample of every list has, as a sample field."""
    lists = [samples for samples in sample_lists]
    for _name, field in COST_METRICS:
        if lists and all(samples and all(sample.get(field) for sample in samples) for samples in lists):
            return field
    return None


def _metric_name(field: Optional[str]) -> Optional[str]:
    return next((name for name, candidate in COST_METRICS if candidate == field), None)


def score_report(
    results: List[Dict[str, Any]],
    *,
    weights: Dict[str, Weights] = LEVEL_WEIGHTS,
    minimum_effect: float = MINIMUM_EFFECT,
    seed: int = 0,
) -> Dict[str, Any]:
    """The change of each level's score from side A to side B.

    One cost metric serves the compiles of every cell and one serves the runs
    of every cell, so that the benchmarks of a level are comparable.
    """
    usable = [entry for entry in results if all(side["status"] == "ok" for side in entry["sides"])]
    compile_field = choose_metric(side["compile_samples"] for entry in usable for side in entry["sides"] if weights[entry["optimization"]].compile)
    run_field = choose_metric(side["samples"] for entry in usable for side in entry["sides"] if weights[entry["optimization"]].run)
    levels = []
    for level in [name for name in weights if any(entry["optimization"] == name for entry in results)]:
        levels.append(
            _score_level(
                level,
                weights[level],
                [entry for entry in results if entry["optimization"] == level],
                compile_field,
                run_field,
                minimum_effect,
                seed,
            )
        )
    return {
        "compile_metric": _metric_name(compile_field),
        "run_metric": _metric_name(run_field),
        "minimum_effect": minimum_effect,
        "levels": levels,
    }


def _score_level(
    level: str,
    weight: Weights,
    entries: List[Dict[str, Any]],
    compile_field: Optional[str],
    run_field: Optional[str],
    minimum_effect: float,
    seed: int,
) -> Dict[str, Any]:
    # For each benchmark and each part of the score: the weight and the
    # samples of the two sides.
    benchmarks: List[Dict[str, Any]] = []
    parts: List[List[Tuple[float, List[float], List[float]]]] = []
    broken: List[str] = []
    excluded: List[str] = []
    for entry in entries:
        statuses = [side["status"] for side in entry["sides"]]
        if statuses[0] == "ok" and statuses[1] != "ok":
            broken.append(f"{entry['benchmark']}: {statuses[1]}")
            continue
        if statuses[0] != "ok":
            excluded.append(f"{entry['benchmark']}: {statuses[0]}")
            continue
        columns = (
            ("compile", weight.compile, compile_field, "compile_samples"),
            ("run", weight.run, run_field, "samples"),
            ("size", weight.size, "artifact_bytes", "compile_samples"),
        )
        row: Dict[str, Any] = {"benchmark": entry["benchmark"]}
        terms: List[Tuple[float, List[float], List[float]]] = []
        missing = None
        for name, exponent, field, source in columns:
            values = [[sample[field] for sample in side[source] if field and sample.get(field)] for side in entry["sides"]]
            if not values[0] or not values[1]:
                row[name] = None
                if exponent:
                    missing = name
                continue
            row[name] = statistics.median(values[1]) / statistics.median(values[0])
            if exponent:
                terms.append((exponent, values[0], values[1]))
        if missing:
            excluded.append(f"{entry['benchmark']}: no {missing} measurement")
            continue
        row["change"] = math.exp(_log_change(terms)) - 1
        benchmarks.append(row)
        parts.append(terms)

    result: Dict[str, Any] = {
        "level": level,
        "weights": {"compile": weight.compile, "run": weight.run, "size": weight.size},
        "benchmarks": benchmarks,
        "broken": broken,
        "excluded": excluded,
        "change": None,
        "interval": None,
    }
    for name in ("compile", "run", "size"):
        ratios = [row[name] for row in benchmarks if row[name] is not None]
        result[name] = _geometric_mean(ratios) - 1 if ratios else None
    if broken:
        result["verdict"] = "worse"
        result["reason"] = "side B fails a benchmark that side A passes"
        return result
    if not parts:
        result["verdict"] = "no result"
        result["reason"] = "no benchmark has a measurement on both sides"
        return result
    change = statistics.fmean(_log_change(terms) for terms in parts)
    generator = random.Random(seed)
    resampled = sorted(
        statistics.fmean(_log_change([(exponent, generator.choices(a, k=len(a)), generator.choices(b, k=len(b))) for exponent, a, b in terms]) for terms in parts)
        for _ in range(BOOTSTRAP_ITERATIONS)
    )
    lower = resampled[int((1 - CONFIDENCE) / 2 * (len(resampled) - 1))]
    upper = resampled[int((1 + CONFIDENCE) / 2 * (len(resampled) - 1))]
    result["change"] = math.exp(change) - 1
    result["interval"] = (math.exp(lower) - 1, math.exp(upper) - 1)
    threshold = math.log1p(minimum_effect)
    if upper < 0 and change <= -threshold:
        result["verdict"] = "better"
    elif lower > 0 and change >= threshold:
        result["verdict"] = "worse"
    else:
        result["verdict"] = "no difference"
    return result


def _log_change(terms: List[Tuple[float, List[float], List[float]]]) -> float:
    return sum(exponent * math.log(statistics.median(b) / statistics.median(a)) for exponent, a, b in terms)


def _geometric_mean(ratios: List[float]) -> float:
    return math.exp(statistics.fmean(math.log(ratio) for ratio in ratios))


# ---------------------------------------------------------------------------
# Formatting

def _percent(value: Optional[float]) -> str:
    return "—" if value is None else f"{value * 100:+.2f}%"


def _interval(interval: Optional[Tuple[float, float]]) -> str:
    return "—" if not interval else f"[{interval[0] * 100:+.2f}%, {interval[1] * 100:+.2f}%]"


def _weights(weight: Dict[str, float]) -> str:
    return f"compile {weight['compile']:g}, run {weight['run']:g}, size {weight['size']:g}"


def format_score(report: Dict[str, Any], markdown: bool = False) -> str:
    score = report["score"]
    a, b = report["sides"]
    names = [side["label"] + (f" ({side['sha'][:12]})" if side.get("sha") and not side["label"].startswith(side["sha"][:12]) else "") for side in (a, b)]
    lines = [
        f"A = {names[0]}, B = {names[1]}. Each change is B relative to A. A lower score is better.",
        f"Compile cost: {score['compile_metric'] or 'not measured'}, {report['compile_rounds']} rounds. "
        f"Run cost: {score['run_metric'] or 'not measured'}, {report['rounds']} rounds. Size: stripped artifact.",
    ]
    if "cpu_time" in (score["compile_metric"], score["run_metric"]):
        lines.append("This machine gave no instruction counts. CPU time has more noise, so small changes get no verdict.")
    lines.append(f"A verdict needs a change of at least {score['minimum_effect'] * 100:g}% and a 95% interval that excludes zero.")
    lines.append("")
    if markdown:
        lines.append("| Level | Weights | Benchmarks | Compile | Run | Size | Score | 95% interval | Verdict for B |")
        lines.append("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |")
    for level in score["levels"]:
        verdict = level["verdict"] + (f" ({level['reason']})" if level.get("reason") else "")
        if markdown:
            lines.append(
                f"| `-{level['level']}` | {_weights(level['weights'])} | {len(level['benchmarks'])} | {_percent(level['compile'])} | {_percent(level['run'])} | "
                f"{_percent(level['size'])} | {_percent(level['change'])} | {_interval(level['interval'])} | {verdict} |"
            )
        else:
            lines.append(f"-{level['level']}  ({_weights(level['weights'])}; {len(level['benchmarks'])} benchmarks)")
            lines.append(f"  compile {_percent(level['compile'])}   run {_percent(level['run'])}   size {_percent(level['size'])}")
            lines.append(f"  score   {_percent(level['change'])}   95% interval {_interval(level['interval'])}")
            lines.append(f"  verdict for B: {verdict}")
    problems = [(level["level"], kind, item) for level in score["levels"] for kind in ("broken", "excluded") for item in level[kind]]
    if problems:
        lines.append("")
        lines.append("Benchmarks without a score:")
        lines.extend(f"- `-{level}` {item} ({'B only' if kind == 'broken' else 'not counted'})" for level, kind, item in problems)
    lines.append("")
    if markdown:
        lines.append("| Level | Benchmark | Compile | Run | Size | Score |")
        lines.append("| --- | --- | ---: | ---: | ---: | ---: |")
    for level in score["levels"]:
        for row in level["benchmarks"]:
            cells = (_percent(None if row[name] is None else row[name] - 1) for name in ("compile", "run", "size"))
            if markdown:
                lines.append(f"| `-{level['level']}` | {row['benchmark']} | {' | '.join(cells)} | {_percent(row['change'])} |")
            else:
                compile_change, run_change, size_change = cells
                lines.append(f"  -{level['level']} {row['benchmark']:28} compile {compile_change:>9}  run {run_change:>9}  size {size_change:>9}  score {_percent(row['change']):>9}")
    return "\n".join(lines)
