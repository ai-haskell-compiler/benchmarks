"""Ad-hoc comparison of two AIHC builds.

``compare`` builds two compilers, compiles the selected benchmarks with both,
and then measures them in interleaved rounds (A, B, A, B, ...) so slow drift of
the machine, such as thermal throttling, affects both sides equally. The
report gives the median of each side, the ratio B/A, and a bootstrap
confidence interval on that ratio. Results are stored locally in
``adhoc_runs`` and are never uploaded.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import shutil
import statistics
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from .git_history import GitError, create_worktree, remove_worktree
from .measurement import INVOCATION_METRICS, _sample_record, run_status
from .process import ProcessMeasurement, run_measured
from .runner import Cell, build_cells, compile_cells, compile_parallelism, compiler_root, release_cache_directory, _prepare_aihc_store, with_own_store
from .toolchain import CompilerDoesNotBuild, build_compiler, takes_dependency_level
from .schema import new_run_id, utc_now
from .wasm_sysroot import wasm_environment_for_commit

BOOTSTRAP_ITERATIONS = 1000
CONFIDENCE = 0.95


class CompareError(RuntimeError):
    pass


@dataclass
class Side:
    label: str
    sha: Optional[str]
    worktree: Path
    owned: bool
    #: An ``aihc`` executable that someone already built from ``worktree``.
    #: Without it, Nix builds the compiler of the worktree.
    compiler: Optional[Path] = None


def resolve_side(repository: Path, ref: str, cache: Path) -> Side:
    """Resolve a Git ref to a detached worktree under ``cache``."""
    try:
        sha = subprocess.check_output(
            ["git", "-C", str(repository), "rev-parse", "--verify", f"{ref}^{{commit}}"],
            stderr=subprocess.STDOUT,
            text=True,
        ).strip()
    except subprocess.CalledProcessError as error:
        raise CompareError(f"cannot resolve {ref!r}: {error.output.strip()}") from error
    return Side(label=ref if ref != sha else sha[:12], sha=sha, worktree=cache / sha, owned=True)


def worktree_side(path: Path, compiler: Optional[Path] = None) -> Side:
    path = path.expanduser().resolve()
    if not (path / "flake.nix").is_file():
        raise CompareError(f"{path} does not look like an AIHC checkout")
    if compiler is not None:
        compiler = compiler.expanduser().resolve()
        if not (compiler.is_file() and os.access(compiler, os.X_OK)):
            raise CompareError(f"{compiler} is not an executable")
    return Side(label="worktree", sha=None, worktree=path, owned=False, compiler=compiler)


def select_configuration(
    config: Dict[str, Any],
    *,
    benchmarks: Iterable[str] = (),
    configurations: Iterable[str] = (),
    profile: Optional[str] = None,
) -> Dict[str, Any]:
    """Narrow the suite to what a comparison should compile and run.

    Without an explicit configuration list only AIHC configurations are kept,
    since GHC does not change between two AIHC commits.
    """
    wanted_benchmarks = set(benchmarks)
    wanted_configurations = set(configurations)
    selected = dict(config)
    selected["benchmarks"] = [item for item in config["benchmarks"] if not wanted_benchmarks or item["id"] in wanted_benchmarks]
    selected["configurations"] = [
        item
        for item in config["configurations"]
        if (item["id"] in wanted_configurations if wanted_configurations else item["compiler_family"] == "aihc")
        and (profile is None or item["optimization"] == profile)
    ]
    missing = wanted_benchmarks - {item["id"] for item in selected["benchmarks"]}
    if missing:
        raise CompareError(f"unknown benchmarks: {', '.join(sorted(missing))}")
    missing = wanted_configurations - {item["id"] for item in selected["configurations"]}
    if missing:
        raise CompareError(f"unknown configurations: {', '.join(sorted(missing))}")
    if not selected["benchmarks"] or not selected["configurations"]:
        raise CompareError("nothing to compare after filtering")
    return selected


def prepare_side(
    side: Side,
    config: Dict[str, Any],
    platform_id: str,
    root: Path,
    aihc_repository: Path,
    log: Callable[[str], None],
    jobs: int = 0,
) -> List[Tuple[Cell, Dict[str, Any]]]:
    """Build the compiler for one side and compile every selected cell, ``jobs`` at the same time."""
    jobs, threads = compile_parallelism(jobs, len(config["benchmarks"]) * len(config["configurations"]))
    if side.owned and side.sha:
        create_worktree(aihc_repository, side.worktree, side.sha)
    with applied_environment(side_environment(side, config, root, aihc_repository)):
        cells = build_side_cells(side, config, platform_id, root, log, threads=threads)
        log(f"[{side.label}] compiling {len(cells)} cells, {jobs} at the same time")
        compiled = compile_cells(
            cells,
            root,
            float(config["measurement"]["compile_timeout_seconds"]),
            jobs=jobs,
            release_caches=release_cache_directory(root, side.worktree),
        )
    for cell, outcome in compiled:
        if outcome["status"] != "compiled":
            log(f"[{side.label}] {cell.benchmark['id']} / {cell.configuration['id']}: {outcome['status']} {outcome.get('reason', '')}".rstrip())
    return compiled


def side_environment(side: Side, config: Dict[str, Any], root: Path, aihc_repository: Path) -> Dict[str, str]:
    """The environment variables with which one side builds and compiles.

    The Wasm backend's sysroot and linker depend on the commit, as in
    runner.run_commit. Without them, the store preparation and the compiles
    of this side use the flake's preview-1 sysroot, and every Wasm cell fails.
    The worktree holds the history of a side without a sha.
    """
    timeout = float(config["setup_timeout_seconds"])
    return wasm_environment_for_commit(aihc_repository if side.sha else side.worktree, side.sha or "HEAD", root, timeout)


@contextmanager
def applied_environment(values: Dict[str, str]) -> Iterator[None]:
    """Set ``values`` in the process environment, and put the earlier values back after."""
    previous_environment = {name: os.environ.get(name) for name in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for name, value in previous_environment.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def build_side_cells(
    side: Side,
    config: Dict[str, Any],
    platform_id: str,
    root: Path,
    log: Callable[[str], None],
    isolated: bool = False,
    threads: Optional[int] = None,
) -> List[Cell]:
    """Build the compiler of one side, prepare its store, and give its cells.

    With ``isolated``, the cells use copies of the compiler and of a checkout
    that this command did not make. The paths of the two sides then have the
    same length, and an edit during the measurement has no effect. Each cell
    also has its own copy of the store, so what one compile installs does not
    make the next one cheaper. ``threads`` is that of ``build_cells``.
    """
    timeout = float(config["setup_timeout_seconds"])
    if side.compiler is not None:
        program = side.compiler
        dependency_level = takes_dependency_level(program, side.worktree, timeout)
        log(f"[{side.label}] using the compiler {program}")
    else:
        log(f"[{side.label}] building the compiler")
        try:
            compiler = build_compiler(side.worktree, platform_id, compiler_root(root, f"compare-{_side_key(side)}"), timeout)
        except CompilerDoesNotBuild as error:
            raise CompareError(f"[{side.label}] the compiler does not build:\n{error.detail[-2000:]}") from error
        program, dependency_level = compiler.program, compiler.dependency_level
    checkout = side.worktree
    if isolated:
        program = copy_of_compiler(program, root / ".cache" / "compare-compilers" / _side_key(side))
        if not side.owned:
            checkout = copy_of_checkout(side.worktree, root / ".cache" / "compare" / _side_key(side))
    store = root / ".cache" / "compare-stores" / _side_key(side)
    # A store that an earlier comparison left has the dependencies of its
    # benchmarks. The compiles of ``score`` must build them, and the compiler
    # of a side without a commit changes, so the store starts empty.
    shutil.rmtree(store, ignore_errors=True)
    # The score compares the cost of the compiles. If the store does not have a
    # core library, each compile of this side builds it, and the score is wrong.
    missing: List[str] = []
    options: Dict[str, Any] = {"missing": missing} if isolated else {}
    setup_errors = _prepare_aihc_store(
        config, platform_id, checkout, root, store, timeout, compiler=program, dependency_level=dependency_level, **options
    )
    if missing:
        raise CompareError(f"[{side.label}] the store does not have all core libraries, thus the score would be wrong:\n" + "\n".join(missing))
    for target, detail in setup_errors.items():
        log(f"[{side.label}] runtime for {target} unavailable: {detail.splitlines()[0]}")
    log(f"[{side.label}] the store is ready")
    cells = build_cells(
        config,
        platform_id,
        {"sha": _side_key(side)},
        checkout,
        root,
        {benchmark["id"]: "compare" for benchmark in config["benchmarks"]},
        aihc_store=store,
        aihc_setup_errors=setup_errors,
        threads=threads,
        compiler=program,
        dependency_level=dependency_level,
    )
    if isolated:
        copies = store.with_name(f"{store.name}-cells")
        cells = [with_own_store(cell, store, copies / f"{cell.benchmark['id']}-{cell.configuration['id']}") for cell in cells]
    return cells


def copy_of_compiler(program: Path, directory: Path) -> Path:
    """Copy the executable of a compiler into ``directory``.

    The two sides then start the compiler in the same way, from paths of the
    same length. The ``aihc`` of the flake is a shell script that gives a heap
    limit to the executable, but the ``aihc`` that a developer built is the
    executable. The copy also stays the same when the developer builds again
    during the measurement. It keeps the modification time, because ``aihc``
    remembers its own hash by the path, the size and that time.
    """
    with program.open("rb") as stream:
        script = stream.read(4096)
    if script.startswith(b"#!"):
        match = re.search(rb"^exec (/\S+/aihc) ", script, re.MULTILINE)
        if not match:
            raise CompareError(f"{program} is a script that does not name the executable of the compiler")
        program = Path(match.group(1).decode("utf-8"))
    shutil.rmtree(directory, ignore_errors=True)
    directory.mkdir(parents=True)
    copy = directory / "aihc"
    shutil.copy2(program, copy)
    return copy


def copy_of_checkout(worktree: Path, directory: Path) -> Path:
    """Copy the files of a checkout that Git tracks or would add.

    A development build of ``aihc`` reads the core libraries and the project
    file from the checkout that is its working directory, so each side needs
    its own.
    """
    names = subprocess.run(
        ["git", "-C", str(worktree), "ls-files", "-z", "--cached", "--others", "--exclude-standard"], check=True, stdout=subprocess.PIPE
    ).stdout.split(b"\0")
    shutil.rmtree(directory, ignore_errors=True)
    directory.mkdir(parents=True)
    for name in sorted({os.fsdecode(name) for name in names if name}):
        source = worktree / name
        # A submodule is a directory, and a deleted file stays in the index.
        if source.is_symlink() or source.is_file():
            target = directory / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target, follow_symlinks=False)
    return directory


def _side_key(side: Side) -> str:
    if side.sha:
        return side.sha
    # Not ``hash``: it differs in each process, and each command then left
    # another store and another set of artifacts on the disk. The key has the
    # length of a commit, because the paths of the store and the artifacts
    # contain it, and the compiler does more work for a longer path.
    return hashlib.sha256(str(side.worktree).encode("utf-8")).hexdigest()[:40]


def measure_interleaved(
    sides: Tuple[List[Tuple[Cell, Dict[str, Any]]], List[Tuple[Cell, Dict[str, Any]]]],
    config: Dict[str, Any],
    root: Path,
    rounds: int,
    invoke: Callable[..., ProcessMeasurement] = run_measured,
    log: Callable[[str], None] = print,
) -> List[Dict[str, Any]]:
    """Run every cell of both sides ``rounds`` times, alternating sides per cell."""
    default_timeout = float(config["measurement"]["process_timeout_seconds"])
    keyed: List[Dict[Tuple[str, str], Tuple[Cell, Dict[str, Any]]]] = [
        {(cell.benchmark["id"], cell.configuration["id"]): (cell, outcome) for cell, outcome in compiled} for compiled in sides
    ]
    keys = sorted(set(keyed[0]) | set(keyed[1]))
    results: List[Dict[str, Any]] = []
    for key in keys:
        pair = [keyed[index].get(key) for index in range(2)]
        entry: Dict[str, Any] = {
            "benchmark": key[0],
            "configuration": key[1],
            "sides": [{"status": "missing", "samples": [], "compile": None} for _ in range(2)],
        }
        for index, item in enumerate(pair):
            if item is None:
                continue
            cell, outcome = item
            entry.setdefault("compiler_family", cell.configuration["compiler_family"])
            entry.setdefault("backend", cell.configuration["backend"])
            entry.setdefault("optimization", cell.configuration["optimization"])
            entry["sides"][index]["compile"] = outcome
            entry["sides"][index]["status"] = "ok" if outcome["status"] == "compiled" else outcome.get("reason", outcome["status"])
        results.append(entry)

    runnable = [entry for entry in results if all(side["status"] == "ok" for side in entry["sides"])]
    # Round 0 is a warm-up whose samples are discarded: the first invocation of
    # a fresh binary pays for page-cache and code-signing work that later ones
    # do not, and it would otherwise dominate a short comparison.
    for round_number in range(-1, rounds):
        for entry in runnable:
            for index in range(2):
                cell, _ = keyed[index][(entry["benchmark"], entry["configuration"])]
                if cell.output_file is not None:
                    cell.output_file.clear()
                sample = invoke(
                    cell.run_command or [],
                    cell.run_cwd or root,
                    float(cell.benchmark.get("process_timeout_seconds", default_timeout)),
                    environment_overrides=cell.run_environment,
                    stats_file=cell.stats_file,
                    stats_format=cell.stats_format,
                )
                side = entry["sides"][index]
                status = run_status(sample, cell.benchmark["expected_stdout"].encode("utf-8"), cell.output_file)
                if status:
                    side["status"] = status
                    side["stderr"] = sample.stderr[-2000:].decode("utf-8", errors="replace")
                    continue
                if round_number >= 0:
                    side["samples"].append(_sample_record(sample))
        log("warm-up complete" if round_number < 0 else f"round {round_number + 1}/{rounds} complete")
    for entry in results:
        entry["metrics"] = summarize(entry["sides"][0]["samples"], entry["sides"][1]["samples"])
    return results


def summarize(a_samples: List[Dict[str, Any]], b_samples: List[Dict[str, Any]], seed: int = 0) -> List[Dict[str, Any]]:
    """Median per side, the ratio B/A of medians, and a bootstrap interval on that ratio."""
    metrics = []
    for name, unit, field, _deterministic in INVOCATION_METRICS:
        a_values = [sample[field] for sample in a_samples if sample.get(field) is not None]
        b_values = [sample[field] for sample in b_samples if sample.get(field) is not None]
        if not a_values or not b_values:
            metrics.append({"metric": name, "unit": unit, "a": None, "b": None, "ratio": None, "ci": None, "significant": False})
            continue
        a_median = statistics.median(a_values)
        b_median = statistics.median(b_values)
        ratio = b_median / a_median if a_median else None
        interval = bootstrap_ratio(a_values, b_values, seed=seed) if ratio is not None else None
        metrics.append(
            {
                "metric": name,
                "unit": unit,
                "a": a_median,
                "b": b_median,
                "ratio": ratio,
                "ci": interval,
                "significant": bool(interval and (interval[0] > 1.0 or interval[1] < 1.0)),
                "samples": [len(a_values), len(b_values)],
            }
        )
    return metrics


def bootstrap_ratio(a_values: List[float], b_values: List[float], iterations: int = BOOTSTRAP_ITERATIONS, seed: int = 0) -> Optional[Tuple[float, float]]:
    generator = random.Random(seed)
    ratios = []
    for _ in range(iterations):
        a_sample = statistics.median(generator.choices(a_values, k=len(a_values)))
        b_sample = statistics.median(generator.choices(b_values, k=len(b_values)))
        if a_sample:
            ratios.append(b_sample / a_sample)
    if not ratios:
        return None
    ratios.sort()
    lower = ratios[int((1 - CONFIDENCE) / 2 * (len(ratios) - 1))]
    upper = ratios[int((1 + CONFIDENCE) / 2 * (len(ratios) - 1))]
    return (lower, upper)


def run_compare(
    *,
    config: Dict[str, Any],
    platform_id: str,
    root: Path,
    aihc_repository: Path,
    sides: Tuple[Side, Side],
    rounds: int,
    invoke: Callable[..., ProcessMeasurement] = run_measured,
    log: Callable[[str], None] = print,
    jobs: int = 0,
) -> Dict[str, Any]:
    compiled: List[List[Tuple[Cell, Dict[str, Any]]]] = []
    try:
        for side in sides:
            compiled.append(prepare_side(side, config, platform_id, root, aihc_repository, log, jobs))
        results = measure_interleaved((compiled[0], compiled[1]), config, root, rounds, invoke=invoke, log=log)
    finally:
        for side in sides:
            if side.owned:
                remove_worktree(aihc_repository, side.worktree)
    return {
        "id": new_run_id(),
        "created_at": utc_now(),
        "platform": platform_id,
        "rounds": rounds,
        "sides": [{"label": side.label, "sha": side.sha, "worktree": str(side.worktree)} for side in sides],
        "results": results,
    }


# ---------------------------------------------------------------------------
# Formatting

def _format_metric_value(value: Optional[float], unit: str) -> str:
    if value is None:
        return "—"
    if unit == "ns":
        if value >= 1e9:
            return f"{value / 1e9:.3f} s"
        if value >= 1e6:
            return f"{value / 1e6:.2f} ms"
        return f"{value / 1e3:.1f} µs"
    if unit == "byte":
        if value >= 1024 ** 2:
            return f"{value / 1024 ** 2:.1f} MiB"
        return f"{value / 1024:.1f} KiB"
    return f"{value:,.0f}"


def _format_change(ratio: Optional[float]) -> str:
    if ratio is None:
        return "—"
    return f"{(ratio - 1) * 100:+.1f}%"


def _format_interval(interval: Optional[Tuple[float, float]]) -> str:
    if not interval:
        return "—"
    return f"[{(interval[0] - 1) * 100:+.1f}%, {(interval[1] - 1) * 100:+.1f}%]"


def format_report(report: Dict[str, Any], markdown: bool = False, metrics: Iterable[str] = ("wall_time", "cpu_time", "instructions", "peak_rss", "peak_heap", "allocated_bytes")) -> str:
    a_label, b_label = (side["label"] for side in report["sides"])
    wanted = list(metrics)
    lines: List[str] = []
    header = f"A = {a_label}{_sha_suffix(report['sides'][0])}, B = {b_label}{_sha_suffix(report['sides'][1])}; {report['rounds']} interleaved rounds; change is B relative to A, lower is better; * marks a 95% interval that excludes zero."
    if markdown:
        lines.append(header)
        lines.append("")
        lines.append("| Benchmark | Configuration | Metric | A | B | Change | 95% CI |")
        lines.append("| --- | --- | --- | ---: | ---: | ---: | ---: |")
    else:
        lines.append(header)
    for entry in report["results"]:
        problems = [f"{label}: {side['status']}" for label, side in zip((a_label, b_label), entry["sides"]) if side["status"] != "ok"]
        if not markdown:
            lines.append("")
            lines.append(f"{entry['benchmark']} / {entry['configuration']}" + (f"  ({'; '.join(problems)})" if problems else ""))
            if not problems:
                lines.append(f"  {'metric':16} {'A':>12} {'B':>12} {'change':>9}  95% CI")
        for metric in entry["metrics"]:
            if metric["metric"] not in wanted or metric["a"] is None:
                continue
            change = _format_change(metric["ratio"]) + ("*" if metric["significant"] else "")
            if markdown:
                lines.append(
                    f"| {entry['benchmark']} | `{entry['configuration']}` | {metric['metric']} | {_format_metric_value(metric['a'], metric['unit'])} | "
                    f"{_format_metric_value(metric['b'], metric['unit'])} | {change} | {_format_interval(metric['ci'])} |"
                )
            else:
                lines.append(
                    f"  {metric['metric']:16} {_format_metric_value(metric['a'], metric['unit']):>12} {_format_metric_value(metric['b'], metric['unit']):>12} "
                    f"{change:>9}  {_format_interval(metric['ci'])}"
                )
        if markdown and problems:
            lines.append(f"| {entry['benchmark']} | `{entry['configuration']}` | — | — | — | — | {'; '.join(problems)} |")
    return "\n".join(lines)


def _sha_suffix(side: Dict[str, Any]) -> str:
    return f" ({side['sha'][:12]})" if side.get("sha") and not side["label"].startswith(side["sha"][:12]) else ""
