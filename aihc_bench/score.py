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
more noise, so the report names the metric that it used. The estimate of an
instruction count is the median of its samples. The estimate of a CPU time is
the minimum, because other work on the machine only adds to it.

The report also gives the change of the bytes that the runs allocate. This
number is not a part of the score.

The compiles of the two sides alternate, cell by cell, and so do the runs.
A bootstrap over the samples gives an interval on the change.

Instruction counts are the same on a later day, so a side A that was
measured with them is stored (``score_baselines``). The next score against
the same commit measures side B only, and does not build the compiler of
side A. The verdict of a level is ``better`` or ``worse``
only when the interval excludes zero and the change is at least the minimum
effect. In all other cases the verdict is ``no difference``.
"""

from __future__ import annotations

import math
import mmap
import multiprocessing
import os
import random
import re
import shutil
import statistics
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from .compare import CompareError, Side, applied_environment, build_side_cells, side_environment
from .git_history import create_worktree, remove_worktree
from .measurement import _sample_record, run_status
from .process import ProcessMeasurement, run_command_counted, run_measured_fixed
from .runner import AIHC_RTS_OPTIONS, Cell, compile_cells
from .schema import new_run_id, utc_now

BOOTSTRAP_ITERATIONS = 1000
CONFIDENCE = 0.95
#: The smallest change of a score, as a fraction, that gives a verdict.
#: Without it, a pass whose effect is near zero changes level each time that
#: someone measures it.
MINIMUM_EFFECT = 0.005
#: The same for a stored side A on macOS. The counts there include the kernel,
#: which does more work on a busy machine. The two sides of one command change
#: together, but a stored side A does not. For compilers that optimize
#: equally, a side A from a different hour gave changes from -1.1% to 1.2%.
MINIMUM_EFFECT_STORED_MACOS = 0.02
#: How much longer than its limit a compile can take when several go at the
#: same time. The limit is for a compile that has all processors. With one
#: thread, 5 others, and a busy machine, two compiles of 250 s took 600 s.
PARALLEL_TIMEOUT_FACTOR = 3
#: How this version compiles and runs a cell. A stored side A of a different
#: method has different costs for the same compiler, so it is not used. Add
#: one when a change moves the costs. Version 1 had no number: it compiled
#: with ``-N``, it ran the programs at random addresses, and only the first
#: compile of a cell built the dependencies. Version 2 gave all cells of a
#: side one store, and other programs ran between the runs of a cell, and a compile on
#: macOS had random addresses. Version 3 did not read the files of a compile
#: before it.
MEASUREMENT_METHOD = 4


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

#: How the samples of a cost metric become one number, by sample field.
ESTIMATES: Dict[str, Callable[[Sequence[float]], float]] = {"instructions": statistics.median, "cpu_time_ns": min, "artifact_bytes": statistics.median}

#: Packages that the score leaves out on macOS. They read thousands of files,
#: and there the counts include the kernel. A program that only reads the files
#: of ``aihc-cpp-stackage`` retires 5.85 G instructions, and the benchmark at
#: ``-O1`` retires 8.2 G. The reads cost 8% to 18% more when the files are not
#: in the cache.
FILE_READING_PACKAGES = ("aihc-cpp-stackage", "aihc-parser-stackage")

#: The benchmarks of ``score --quick``: cheap ones with little noise.
QUICK_BENCHMARKS = ("fgl-queries-v1", "happy-codegen-v1", "sha-digest-v2", "string-metrics-v1")

SCORE_BACKENDS = ("native", "llvm", "wasm")


def default_jobs() -> int:
    """How many measured compiles can go at the same time on this machine.

    Each has one runtime thread, but it also starts a C compiler and a linker.
    Its heap limit is 4 GiB.
    """
    memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    return max(1, min((os.cpu_count() or 2) // 2, memory // (6 << 30)))


def select_score_configuration(
    config: Dict[str, Any],
    *,
    benchmarks: Iterable[str] = (),
    levels: Iterable[str] = (),
    backend: str = "native",
    platform_id: str = "",
) -> Dict[str, Any]:
    """The AIHC configurations of one backend, for the wanted levels and benchmarks.

    On macOS, ``left_out`` has the benchmarks of ``FILE_READING_PACKAGES``.
    """
    wanted_benchmarks = set(benchmarks)
    wanted_levels = set(levels) or set(LEVEL_WEIGHTS)
    selected = dict(config)
    selected["benchmarks"] = [item for item in config["benchmarks"] if not wanted_benchmarks or item["id"] in wanted_benchmarks]
    selected["left_out"] = []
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
    if platform_id.endswith("-darwin"):
        selected["left_out"] = [item["id"] for item in selected["benchmarks"] if item.get("package") in FILE_READING_PACKAGES]
        selected["benchmarks"] = [item for item in selected["benchmarks"] if item["id"] not in selected["left_out"]]
    if not selected["benchmarks"]:
        reason = f": {', '.join(selected['left_out'])} have no score on macOS, because the counts include the kernel" if selected["left_out"] else ""
        raise CompareError(f"nothing to score after filtering{reason}")
    return selected


Key = Tuple[str, str]
#: One part of the score of a benchmark: the exponent, the estimate of the
#: metric, and the samples of side A and side B.
Term = Tuple[float, Callable[[Sequence[float]], float], List[float], List[float]]


#: The task of the worker processes of ``each``. A worker is a fork, so it
#: has the closure without a pickle of it.
_task: Optional[Callable[[Any], Any]] = None


def _call_task(item: Any) -> Any:
    assert _task is not None
    return _task(item)


def each(task: Callable[[Any], Any], items: Sequence[Any], jobs: int) -> Iterator[Any]:
    """``map``, in ``jobs`` worker processes.

    They are processes and not threads because ``run_measured`` ends a
    command that is too slow with an alarm signal, which needs a main thread.
    """
    global _task
    if jobs <= 1:
        yield from map(task, items)
        return
    _task = task
    try:
        with ProcessPoolExecutor(jobs, mp_context=multiprocessing.get_context("fork")) as pool:
            yield from pool.map(_call_task, items)
    finally:
        _task = None


def compile_interleaved(
    sides: Sequence[Optional[Sequence[Cell]]],
    config: Dict[str, Any],
    root: Path,
    rounds: int,
    weights: Dict[str, Weights],
    enter_side: Callable[[int], Any],
    stored: Optional[Dict[Key, Dict[str, Any]]] = None,
    jobs: int = 1,
    compile_all: Callable[..., List[Tuple[Cell, Dict[str, Any]]]] = compile_cells,
    log: Callable[[str], None] = print,
) -> Tuple[List[Dict[Key, Tuple[Cell, Dict[str, Any]]]], Dict[Key, List[List[Dict[str, Any]]]]]:
    """Compile every cell ``rounds`` times, one side after the other for each cell.

    The side that goes first changes with each round. A cell of a level that
    gives the compile no weight is compiled one time only, because only its
    artifact is of use. Up to ``jobs`` compiles of one round go at the same
    time, and then each cell needs its own store (``with_own_store``). Side A
    does not compile a cell in ``stored``: a baseline has its numbers. Returns, for each side, the cells it compiled
    with the outcome of their last compile, and for each cell the compile
    samples of each side.
    """
    timeout = float(config["measurement"]["compile_timeout_seconds"])
    keyed = [{(cell.benchmark["id"], cell.configuration["id"]): cell for cell in cells or ()} for cells in sides]
    stored = stored or {}
    keys = sorted(key for key in keyed[1] if key in keyed[0] or key in stored)
    last: List[Dict[Key, Dict[str, Any]]] = [{}, {}]
    samples: Dict[Key, List[List[Dict[str, Any]]]] = {key: [[], []] for key in keys}

    def expected_time(key: Key) -> int:
        return max((sample.get("wall_time_ns") or 0 for sample in stored.get(key, {}).get("compile_samples") or ()), default=0)

    def compile_one(item: Tuple[Key, int]) -> Dict[str, Any]:
        key, index = item
        cell = keyed[index][key]
        if jobs > 1:
            limit = float(cell.benchmark.get("compile_timeout_seconds", timeout))
            cell = replace(cell, benchmark={**cell.benchmark, "compile_timeout_seconds": limit * PARALLEL_TIMEOUT_FACTOR})
        try:
            with enter_side(index):
                return compile_offline(compile_all, cell, root, timeout)
        finally:
            if cell.store_copy:
                shutil.rmtree(cell.store_copy[1], ignore_errors=True)

    # The longest compiles go first when a baseline says which ones they are,
    # so no long one starts when the others are complete.
    ordered = sorted(keys, key=lambda key: (-expected_time(key), key))
    for round_number in range(rounds):
        items = [
            (key, index)
            for key in ordered
            if (round_number == 0 or weights[keyed[1][key].configuration["optimization"]].compile > 0)
            # A compile that failed fails again. The cell has no verdict.
            and all(outcomes.get(key, {}).get("status", "compiled") == "compiled" for outcomes in last)
            for index in ((0, 1) if round_number % 2 == 0 else (1, 0))
            if not (index == 0 and key in stored)
        ]
        for count, ((key, index), outcome) in enumerate(zip(items, each(compile_one, items, jobs)), 1):
            last[index][key] = outcome
            if outcome["status"] == "compiled":
                samples[key][index].append({name: outcome.get(name) for name in ("wall_time_ns", "cpu_time_ns", "instructions", "artifact_bytes")})
            log(f"compile round {round_number + 1}/{rounds}, {count}/{len(items)}: {key[0]} {key[1]} side {'AB'[index]} {outcome['status']}")
    compiled = [{key: (keyed[index][key], last[index][key]) for key in keys if key in last[index]} for index in range(2)]
    return compiled, samples


def run_interleaved(
    compiled: Sequence[Dict[Key, Tuple[Cell, Dict[str, Any]]]],
    config: Dict[str, Any],
    root: Path,
    rounds: int,
    invoke: Callable[..., ProcessMeasurement] = run_measured_fixed,
    log: Callable[[str], None] = print,
) -> Dict[Key, List[Optional[Dict[str, Any]]]]:
    """Run every compiled cell ``rounds`` times, the sides in turn for each cell.

    Returns for each cell and side a status and the samples, or ``None`` for
    a side that did not compile the cell here. As in
    ``compare.measure_interleaved``, one more round goes first and its samples
    do not count. The rounds of one cell follow each other, with no other cell
    between them, so the files that a program reads stay in the cache of the
    kernel. The counts of macOS include the kernel. A cell runs only when each
    side that compiled it has an artifact.
    """
    default_timeout = float(config["measurement"]["process_timeout_seconds"])
    keys = sorted(set(compiled[0]) | set(compiled[1]))
    results: Dict[Key, List[Optional[Dict[str, Any]]]] = {}
    for key in keys:
        results[key] = [
            None
            if key not in side
            else {"status": "ok" if side[key][1]["status"] == "compiled" else side[key][1].get("reason", side[key][1]["status"]), "samples": []}
            for side in compiled
        ]
    runnable = [key for key in keys if all(side is None or side["status"] == "ok" for side in results[key])]
    for key in runnable:
        for round_number in range(-1, rounds):
            for index in range(2):
                side = results[key][index]
                if side is None or side["status"] != "ok":
                    continue
                cell, _ = compiled[index][key]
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
                status = run_status(sample, cell.benchmark["expected_stdout"].encode("utf-8"), cell.output_file)
                if status:
                    side["status"] = status
                    side["stderr"] = sample.stderr[-2000:].decode("utf-8", errors="replace")
                elif round_number >= 0:
                    side["samples"].append(_sample_record(sample))
        log(f"runs of {key[0]} {key[1]} complete")
    return results


def without_build_cache(cell: Cell) -> Cell:
    """The cell, with a compile that does not read or write AIHC's build cache.

    The cache outlives the store that each compile starts from. With it, the
    second compile of a cell took 0.7 s where the first took 3.7 s, and one
    side could read what the other side wrote.
    """
    return replace(cell, compile_environment={**cell.compile_environment, "AIHC_CACHE": "off"})


def path_lengths(cell: Cell) -> Dict[str, List[int]]:
    """The lengths of all paths that a compile and a run of the cell get."""

    def lengths(values: Iterable[Any]) -> List[int]:
        return [len(str(value)) for value in values]

    def environment(values: Dict[str, str]) -> List[int]:
        return lengths(values[name] for name in sorted(values))

    return {
        "compile command": lengths(cell.compile_command or []),
        "compile directory": lengths([cell.compile_cwd]),
        "compile environment": environment(cell.compile_environment),
        "run command": lengths(cell.run_command or []),
        "run directory": lengths([cell.run_cwd or ""]),
        "run environment": environment(cell.run_environment),
    }


def require_equal_path_lengths(key: Key, a: Dict[str, List[int]], b: Dict[str, List[int]]) -> None:
    """Stop if a path of side A has a different length than that of side B.

    A program does more work for a longer path. Two sides with paths of
    different lengths then have different costs for the same compiler.
    """
    for name in b:
        if a.get(name) != b[name]:
            raise CompareError(
                f"{key[0]} / {key[1]}: the paths of the two sides have different lengths in the {name}: "
                f"A has {a.get(name)} and B has {b[name]} characters. The counts are not comparable. "
                "If side A comes from the stored baseline, give --fresh-baseline."
            )


def with_one_thread(cell: Cell) -> Cell:
    """The cell, with a compile on one capability of the runtime.

    With ``-N`` the threads of the compiler share their work in a different
    order each time, and idle capabilities retire instructions while they
    look for work. The published compile times keep ``-N``: they are wall
    times. The heap limit is that of the ``aihc`` of the flake.
    """
    command = list(cell.compile_command or [])
    size = len(AIHC_RTS_OPTIONS)
    for index in range(len(command)):
        if command[index : index + size] == AIHC_RTS_OPTIONS:
            command[index : index + size] = ["+RTS", "-N1", "-M4G", "-RTS"]
    return replace(cell, compile_command=command or None)


def read_compile_inputs(cell: Cell) -> None:
    """Read the files that a compile of the cell reads, so that they are in the file cache.

    The counts of macOS include the kernel, which does more work for a file
    that is not in its cache. macOS keeps the data of a limited number of
    files. When other programs open many files, the files of a compile leave
    the cache. Only the first side then paid for them: 3% to 7% of a compile
    of ``rsa-verify`` at ``-O0``. The files are the compiler, the core
    libraries of the checkout, and the sources of the dependencies.

    macOS also checks the signature of each page of a program when a process
    first uses the page as code. This check was 2.5% of the same compile. The
    access through an executable mapping does the check here. macOS permits
    that mapping only after the program ran.
    """
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "aihc"
    paths = [Path((cell.compile_command or [""])[0]), cell.compile_cwd / "core-libs"]
    source = cell.source_overlay or (cell.source_copy[0] if cell.source_copy else None)
    if source and (source / "cabal.project.freeze").is_file():
        for name, version in re.findall(r"any\.(\S+) ==([0-9.]+)", (source / "cabal.project.freeze").read_text(encoding="utf-8")):
            paths += [cache / "hackage" / f"{name}-{version}", *(cache / "hackage-patched").glob(f"{name}-{version}-*")]
    for path in paths:
        for file in [path] if path.is_file() else path.rglob("*"):
            try:
                with open(file, "rb") as handle:
                    while handle.read(1 << 20):
                        pass
            except OSError:
                pass  # A directory or a dead link. The compile gives an error if it matters.
    if sys.platform == "darwin" and paths[0].is_file():
        subprocess.run([str(paths[0]), "--version"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        try:
            with open(paths[0], "rb") as handle, mmap.mmap(handle.fileno(), 0, flags=mmap.MAP_PRIVATE, prot=mmap.PROT_READ | mmap.PROT_EXEC) as pages:
                for offset in range(0, len(pages), mmap.PAGESIZE):
                    pages[offset]
        except PermissionError:
            pass  # macOS does not permit this mapping for its own programs, such as /bin/sh.


def compile_offline(compile_all: Callable[..., List[Tuple[Cell, Dict[str, Any]]]], cell: Cell, root: Path, timeout: float) -> Dict[str, Any]:
    """Compile a cell without the network, and count only that compile.

    The first compile of a benchmark on a machine downloads its dependencies.
    For ``snappy-roundtrip`` at ``-O1``, that compile cost 34% more than the
    next one. A compile that does not find a package in the cache fails, and
    then a compile with the network, which does not count, fills the cache.
    """
    command = list(cell.compile_command or [])
    offline = replace(cell, compile_command=[*command[:2], "--offline", *command[2:]])
    read_compile_inputs(cell)
    ((_, outcome),) = compile_all([offline], root, timeout, run=run_command_counted)
    if outcome["status"] != "compile_failed":
        return outcome
    ((_, online),) = compile_all([cell], root, timeout, run=run_command_counted)
    if online["status"] != "compiled":
        return online
    read_compile_inputs(cell)
    ((_, outcome),) = compile_all([offline], root, timeout, run=run_command_counted)
    return outcome


def baseline_is_complete(record: Optional[Dict[str, Any]], compiles: int = 1, runs: int = 1) -> bool:
    """Whether a stored side A can stand in for a new measurement.

    Only instruction counts are the same on a later day. A record with a
    sample that has none is not used, and neither is one with fewer compiles
    or runs than this score asks of side B, nor one of another method.
    """
    if not record or record.get("status") != "ok" or record.get("method") != MEASUREMENT_METHOD or not record.get("path_lengths"):
        return False
    lists = ((record.get("compile_samples") or [], compiles), (record.get("samples") or [], runs))
    return all(len(samples) >= max(wanted, 1) and all(sample.get("instructions") for sample in samples) for samples, wanted in lists)


def run_score(
    *,
    config: Dict[str, Any],
    platform_id: str,
    root: Path,
    aihc_repository: Path,
    sides: Tuple[Side, Side],
    rounds: int,
    compile_rounds: int,
    jobs: int = 1,
    weights: Dict[str, Weights] = LEVEL_WEIGHTS,
    minimum_effect: float = MINIMUM_EFFECT,
    baselines: Optional[Any] = None,
    experiments: Optional[Dict[str, str]] = None,
    invoke: Callable[..., ProcessMeasurement] = run_measured_fixed,
    log: Callable[[str], None] = print,
) -> Dict[str, Any]:
    """Build the compilers, measure the compiles and the runs, and score each level.

    ``baselines`` is a ``Database``, or ``None`` to measure side A again and
    keep nothing. With it, a cell of side A that an earlier score of the same
    commit measured with instruction counts is not measured again, and side A
    is not built at all when no cell is left. ``experiments`` gives the
    experiment id of each benchmark, which says what a stored cell measured.
    """
    experiments = experiments or {}
    keys = [(benchmark["id"], configuration["id"]) for benchmark in config["benchmarks"] for configuration in config["configurations"]]
    levels = {configuration["id"]: configuration["optimization"] for configuration in config["configurations"]}
    stored: Dict[Key, Dict[str, Any]] = {}
    if baselines is not None and sides[0].sha:
        for key in keys:
            if key[0] in experiments:
                record = baselines.score_baseline(sides[0].sha, platform_id, experiments[key[0]], key[1])
                if baseline_is_complete(record, compile_rounds if weights[levels[key[1]]].compile else 1, rounds):
                    stored[key] = record
    build_a = any(key not in stored for key in keys)
    if stored:
        log(f"[{sides[0].label}] {len(stored)} of {len(keys)} cells come from the stored baseline")
    active = [index for index in range(2) if index == 1 or build_a]
    try:
        for index in active:
            if sides[index].owned and sides[index].sha:
                create_worktree(aihc_repository, sides[index].worktree, sides[index].sha)

        # One time for each side: this can fetch a sysroot and build a linker.
        environments = {index: side_environment(sides[index], config, root, aihc_repository) for index in active}

        def enter_side(index: int) -> Any:
            return applied_environment(environments[index])

        cells: List[Optional[List[Cell]]] = [None, None]
        for index in active:
            with enter_side(index):
                cells[index] = [
                    with_one_thread(without_build_cache(cell))
                    for cell in build_side_cells(sides[index], config, platform_id, root, log, isolated=True)
                ]
        lengths = [{(cell.benchmark["id"], cell.configuration["id"]): path_lengths(cell) for cell in side or ()} for side in cells]
        for key, b in lengths[1].items():
            a = stored[key]["path_lengths"] if key in stored else lengths[0].get(key)
            if a is not None:
                require_equal_path_lengths(key, a, b)
        compiled, compile_samples = compile_interleaved(cells, config, root, compile_rounds, weights, enter_side, stored=stored, jobs=jobs, log=log)
        runs = run_interleaved(compiled, config, root, rounds, invoke=invoke, log=log)
    finally:
        for index in active:
            if sides[index].owned:
                remove_worktree(aihc_repository, sides[index].worktree)

    created_at = utc_now()
    results = []
    for key in sorted(runs):
        entry: Dict[str, Any] = {"benchmark": key[0], "configuration": key[1], "optimization": levels[key[1]], "sides": []}
        for index in range(2):
            side = runs[key][index]
            if side is None:
                entry["sides"].append(dict(stored[key], stored=True))
                continue
            side["method"] = MEASUREMENT_METHOD
            side["path_lengths"] = lengths[index][key]
            side["compile_samples"] = compile_samples[key][index]
            entry["sides"].append(side)
            if index == 0 and baselines is not None and sides[0].sha and key[0] in experiments and baseline_is_complete(side):
                baselines.record_score_baseline(sides[0].sha, platform_id, experiments[key[0]], key[1], created_at, side)
        results.append(entry)
    report = {
        "id": new_run_id(),
        "created_at": created_at,
        "kind": "score",
        "platform": platform_id,
        "rounds": rounds,
        "compile_rounds": compile_rounds,
        "jobs": jobs,
        "stored_baseline_cells": len(stored),
        "left_out": config.get("left_out", []),
        "sides": [{"label": side.label, "sha": side.sha, "worktree": str(side.worktree)} for side in sides],
        "results": results,
    }
    if stored and platform_id.endswith("-darwin"):
        minimum_effect = max(minimum_effect, MINIMUM_EFFECT_STORED_MACOS)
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
    parts: List[List[Term]] = []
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
        terms: List[Term] = []
        missing = None
        for name, exponent, field, source in columns:
            values = [[sample[field] for sample in side[source] if field and sample.get(field)] for side in entry["sides"]]
            if not values[0] or not values[1]:
                row[name] = None
                if exponent:
                    missing = name
                continue
            estimate = ESTIMATES[field]
            row[name] = estimate(values[1]) / estimate(values[0])
            if exponent:
                terms.append((exponent, estimate, values[0], values[1]))
        if missing:
            excluded.append(f"{entry['benchmark']}: no {missing} measurement")
            continue
        row["allocated"] = _allocation_ratio(entry["sides"])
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
    for name in ("compile", "run", "size", "allocated"):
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
        statistics.fmean(_log_change([(exponent, estimate, generator.choices(a, k=len(a)), generator.choices(b, k=len(b))) for exponent, estimate, a, b in terms]) for terms in parts)
        for _ in range(BOOTSTRAP_ITERATIONS)
    )
    lower = resampled[int((1 - CONFIDENCE) / 2 * (len(resampled) - 1))]
    upper = resampled[int((1 + CONFIDENCE) / 2 * (len(resampled) - 1))]
    result["change"] = math.exp(change) - 1
    # One sample has no spread, so an interval over it would say that the
    # change is exact. Only the minimum effect decides the verdict then.
    if any(len(a) > 1 or len(b) > 1 for terms in parts for _, _, a, b in terms):
        result["interval"] = (math.exp(lower) - 1, math.exp(upper) - 1)
    if upper < 0 and result["change"] <= -minimum_effect:
        result["verdict"] = "better"
    elif lower > 0 and result["change"] >= minimum_effect:
        result["verdict"] = "worse"
    else:
        result["verdict"] = "no difference"
    return result


def _log_change(terms: List[Term]) -> float:
    return sum(exponent * math.log(estimate(b) / estimate(a)) for exponent, estimate, a, b in terms)


def _allocation_ratio(sides: Sequence[Dict[str, Any]]) -> Optional[float]:
    """The change of the bytes that one run allocates, or ``None`` without them."""
    values = [[sample["allocated_bytes"] for sample in side["samples"] if sample.get("allocated_bytes")] for side in sides]
    if not values[0] or not values[1]:
        return None
    return statistics.median(values[1]) / statistics.median(values[0])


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
        f"Run cost: {score['run_metric'] or 'not measured'}, {report['rounds']} rounds. Size: stripped artifact. Allocated: bytes of one run, not in the score.",
    ]
    if report.get("stored_baseline_cells"):
        lines.append(f"Side A: {report['stored_baseline_cells']} of {len(report['results'])} cells come from the stored baseline of an earlier run.")
        if report["platform"].endswith("-darwin"):
            lines.append("The load of a Mac changes its counts, so a verdict against a stored baseline needs a larger change. For a smaller one, give --fresh-baseline.")
    if report.get("left_out"):
        lines.append(f"Left out on macOS, because the counts include the kernel: {', '.join(report['left_out'])}.")
    if "cpu_time" in (score["compile_metric"], score["run_metric"]):
        lines.append("This machine gave no instruction counts. CPU time has more noise, so small changes get no verdict.")
    lines.append(f"A verdict needs a change of at least {score['minimum_effect'] * 100:g}% and a 95% interval that excludes zero. One sample has no interval.")
    lines.append("")
    if markdown:
        lines.append("| Level | Weights | Benchmarks | Compile | Run | Size | Allocated | Score | 95% interval | Verdict for B |")
        lines.append("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |")
    for level in score["levels"]:
        verdict = level["verdict"] + (f" ({level['reason']})" if level.get("reason") else "")
        if markdown:
            lines.append(
                f"| `-{level['level']}` | {_weights(level['weights'])} | {len(level['benchmarks'])} | {_percent(level['compile'])} | {_percent(level['run'])} | "
                f"{_percent(level['size'])} | {_percent(level['allocated'])} | {_percent(level['change'])} | {_interval(level['interval'])} | {verdict} |"
            )
        else:
            lines.append(f"-{level['level']}  ({_weights(level['weights'])}; {len(level['benchmarks'])} benchmarks)")
            lines.append(f"  compile {_percent(level['compile'])}   run {_percent(level['run'])}   size {_percent(level['size'])}   allocated {_percent(level['allocated'])}")
            lines.append(f"  score   {_percent(level['change'])}   95% interval {_interval(level['interval'])}")
            lines.append(f"  verdict for B: {verdict}")
    problems = [(level["level"], kind, item) for level in score["levels"] for kind in ("broken", "excluded") for item in level[kind]]
    if problems:
        lines.append("")
        lines.append("Benchmarks without a score:")
        lines.extend(f"- `-{level}` {item} ({'B only' if kind == 'broken' else 'not counted'})" for level, kind, item in problems)
    lines.append("")
    if markdown:
        lines.append("| Level | Benchmark | Compile | Run | Size | Allocated | Score |")
        lines.append("| --- | --- | ---: | ---: | ---: | ---: | ---: |")
    for level in score["levels"]:
        for row in level["benchmarks"]:
            cells = (_percent(None if row[name] is None else row[name] - 1) for name in ("compile", "run", "size", "allocated"))
            if markdown:
                lines.append(f"| `-{level['level']}` | {row['benchmark']} | {' | '.join(cells)} | {_percent(row['change'])} |")
            else:
                compile_change, run_change, size_change, allocated_change = cells
                lines.append(f"  -{level['level']} {row['benchmark']:28} compile {compile_change:>9}  run {run_change:>9}  size {size_change:>9}  allocated {allocated_change:>9}  score {_percent(row['change']):>9}")
    return "\n".join(lines)
