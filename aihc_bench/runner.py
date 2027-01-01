from __future__ import annotations

import ctypes
import hashlib
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from . import progress
from .config import CORE_PACKAGE, ConfigError, expand_command
from .database import Database
from .git_history import GitError, create_worktree, fetch, path_exists, remove_worktree, rev_parse
from .git_dependencies import GitDependencyError, package_names, stage_git_dependencies
from .measurement import INVOCATION_METRIC_NAMES, MEASURED_STATUSES, OutputFile, artifact_metrics, measure
from .process import kill_running_commands, run_command, run_measured, utf8_locale
from .schema import environment_record, new_run_id, result_envelope
from .wasm_sysroot import wasm_environment_for_commit
from .toolchain import (
    CompilerDoesNotBuild,
    MachineFault,
    build_compiler,
    codesign_failures,
    describe_problems,
    killed_by_hint,
    pin_runner_environment,
    signed_mach_o,
)


@dataclass(frozen=True)
class Cell:
    benchmark: Dict[str, Any]
    configuration: Dict[str, Any]
    commit_sha: str
    artifact: Path
    build_dir: Path
    compile_cwd: Path
    compile_environment: Dict[str, str]
    compile_command: Optional[List[str]]
    run_command: Optional[List[str]]
    unavailable_reason: Optional[str]
    setup_error: Optional[str]
    stats_file: Optional[str] = None
    stats_format: Optional[str] = None
    run_environment: Dict[str, str] = field(default_factory=dict)
    #: The command that turns the stripped artifact into ``precompiled``,
    #: the file ``run_command`` actually executes, and that file; see
    #: ``precompile_artifact``. Both are ``None`` for a configuration whose
    #: artifact runs as it is.
    precompile_command: Optional[List[str]] = None
    precompiled: Optional[Path] = None
    #: A prepared store and the path of the copy of it that only this cell
    #: uses (source, copy); see ``with_own_store``. Without it, the cell
    #: shares the store its compile command names with every other cell.
    store_copy: Optional[Tuple[Path, Path]] = None
    #: The benchmark directory an AIHC cell compiles is a scratch copy made
    #: just before the compile (source, copy); see ``compile_cells``.
    source_copy: Optional[Tuple[Path, Path]] = None
    #: Files copied over the scratch copy after it is made: the benchmark
    #: directory of a ``package_env`` benchmark, whose package comes from the
    #: flake and whose pins (``cabal.project.freeze``) come from this suite.
    source_overlay: Optional[Path] = None
    #: The working directory of the measured program; the suite root if unset.
    run_cwd: Optional[Path] = None
    #: The file the program writes and every run must reproduce.
    output_file: Optional[OutputFile] = None


def run_commit(
    *,
    database: Database,
    config: Dict[str, Any],
    experiments: Dict[str, str],
    suite: str,
    platform_id: str,
    machine: Dict[str, Any],
    commit: Dict[str, Any],
    aihc_repository: Path,
    root: Path,
    jobs: int = 0,
) -> List[Dict[str, Any]]:
    """Measure ``commit`` for the benchmarks in ``experiments``.

    ``experiments`` maps benchmark id to experiment id and lists only the
    benchmarks that still lack a result for this commit. The compiler is
    built and its store prepared once; every benchmark then gets its own
    attempt and envelope under its own experiment, so a benchmark added
    later can be filled in without touching the others. ``suite`` keys the
    shared AIHC store cache. ``jobs`` is how many programs compile at the same
    time; zero means ``default_jobs``. Returns one envelope per experiment.
    """
    machine_id = machine["machine_id"]
    # Before anything is measured, so the whole commit resolves against the
    # index this call holds still.
    hold_hackage_index()
    environment = environment_record(
        platform_id,
        machine.get("derivation", {}).get("cpu_brand", ""),
        hackage_index=hackage_index_identity(),
    )
    run_ids = {benchmark: new_run_id() for benchmark in experiments}
    for benchmark, experiment_id in experiments.items():
        database.start_attempt(experiment_id, platform_id, commit["sha"], run_ids[benchmark], environment, machine_id)
    worktree = root / ".cache" / "aihc-worktree"
    measurement_config = config["measurement"]
    # Preparing the commit (the compiler, its store, the Wasm linker) may take
    # longer than any one benchmark compile is allowed to.
    setup_timeout = float(config["setup_timeout_seconds"])
    compile_timeout = float(measurement_config["compile_timeout_seconds"])

    def envelope_for(benchmark: str, **fields: Any) -> Dict[str, Any]:
        return result_envelope(
            experiment_id=experiments[benchmark],
            platform_id=platform_id,
            machine_id=machine_id,
            environment=environment,
            commit=commit,
            run_id=run_ids[benchmark],
            benchmark=benchmark,
            **fields,
        )

    def unavailable(reason: str, detail: Optional[str] = None) -> List[Dict[str, Any]]:
        envelopes = []
        for benchmark, experiment_id in experiments.items():
            envelope = envelope_for(benchmark, compiler_status="unavailable", unavailable_reason=reason, results=[])
            database.finish_attempt(
                experiment_id,
                platform_id,
                commit["sha"],
                "unavailable",
                envelope,
                unavailable_reason=reason,
                detail=detail,
            )
            envelopes.append(envelope)
        return envelopes

    if not path_exists(aihc_repository, commit["sha"], config["aihc_compiler_marker"]):
        return unavailable("no_compiler")

    # A crashed earlier run leaves its store and artifacts behind.
    remove_commit_data(root)
    phases = Phases()
    previous_environment = {name: os.environ.get(name) for name in ("AIHC_WASM_SYSROOT", "PATH")}
    try:
        with phases.timing("toolchain_check"):
            pin_runner_environment(root, setup_timeout)
        with phases.timing("worktree"):
            create_worktree(aihc_repository, worktree, commit["sha"])
        # The Wasm backend's sysroot and linker depend on the commit; see
        # wasm_sysroot. Every aihc invocation of this commit -- preparing the
        # store as much as the compiles -- reads them from the process
        # environment, so they are set here for the commit and restored after.
        wasm_environment = wasm_environment_for_commit(aihc_repository, commit["sha"], root, setup_timeout)
        os.environ.update(wasm_environment)
        with phases.timing("compiler_build"):
            try:
                compiler = build_compiler(worktree, platform_id, compiler_root(root), setup_timeout)
            except CompilerDoesNotBuild as error:
                return unavailable("build_failed", error.detail)

        aihc_store = root / ".cache" / "aihc-stores" / suite / platform_id / commit["sha"]
        with phases.timing("aihc_store"):
            aihc_setup_errors = _prepare_aihc_store(
                config, platform_id, worktree, root, aihc_store, setup_timeout, compiler=compiler.program,
                dependency_level=compiler.dependency_level,
            )

        jobs, threads = compile_parallelism(jobs, len(experiments) * len(config["configurations"]))
        cells = build_cells(
            config,
            platform_id,
            commit,
            worktree,
            root,
            experiments,
            aihc_store=aihc_store,
            aihc_setup_errors=aihc_setup_errors,
            threads=threads,
            compiler=compiler.program,
            dependency_level=compiler.dependency_level,
            wasi_http=bool(wasm_environment),
        )
        reused = reusable_baselines(database, config, experiments, platform_id, environment)
        cells = [cell for cell in cells if (cell.benchmark["id"], cell.configuration["id"]) not in reused]
        with phases.timing("ghc_core"):
            ghc_core = prepare_ghc_core_stores(
                config,
                platform_id,
                root,
                [cell.configuration for cell in cells if cell.compile_command and not cell.setup_error],
                setup_timeout,
            )
        cells = with_ghc_core_stores(cells, ghc_core, config.get("_core_dir"))
        with phases.timing("compile"):
            compiled = compile_cells(
                cells, root, compile_timeout, jobs=jobs, release_caches=release_cache_directory(root, worktree)
            )
        # A reused baseline is a baseline: it compiled and ran here, inside
        # the window, on this environment.
        require_baseline(compiled, experiments, satisfied={benchmark for benchmark, _ in reused})
        load_samples: List[float] = []
        with phases.timing("measure"):
            results = measure_cells(compiled, root, measurement_config, load_samples)
        contended = contention_note(load_samples)
        if contended:
            print(f"warning: {contended}", file=sys.stderr)
        results.extend(reused_result(entry) for entry in reused.values())
        for benchmark, reasons in unmeasured_benchmarks(results, experiments).items():
            detail = ", ".join(f"{count} {status}" for status, count in sorted(reasons.items()))
            print(
                f"warning: {benchmark} produced no measurement on any configuration ({detail}); "
                f"it compiles but publishes nothing, so it is absent from the site rather than failing",
                file=sys.stderr,
            )
        envelopes = []
        for benchmark, experiment_id in experiments.items():
            envelope = envelope_for(
                benchmark,
                compiler_status="available",
                unavailable_reason=None,
                results=[result for result in results if result["benchmark"] == benchmark],
                timing={**phases.record(), **({"contended": contended} if contended else {})},
            )
            database.finish_attempt(experiment_id, platform_id, commit["sha"], "complete", envelope)
            envelopes.append(envelope)
        return envelopes
    finally:
        for name, value in previous_environment.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        remove_worktree(aihc_repository, worktree)
        remove_commit_data(root)


#: Directories under ``.cache`` that only matter while one commit is measured.
#: Everything a result needs has been copied into the envelope by then, so
#: they are deleted when the commit finishes, keeping disk use constant.
COMMIT_DATA_DIRECTORIES = ("aihc-stores", "artifacts", "stats")


def remove_commit_data(root: Path) -> None:
    """Delete the AIHC stores, build artifacts and statistics of a finished commit."""
    for name in COMMIT_DATA_DIRECTORIES:
        shutil.rmtree(root / ".cache" / name, ignore_errors=True)


def compiler_root(root: Path, name: str = "aihc") -> Path:
    """Where the garbage collector root of a built compiler lives.

    One link per purpose, replaced by the next build: the compiler of the
    commit being measured stays alive for exactly as long as it is needed.
    """
    return root / ".cache" / "gcroots" / name


#: The derived table and the tarball it is derived from. ``IndexCache.isStale``
#: reads the table's modification time, and treats a cache without the tarball
#: as incomplete.
INDEX_TABLE_NAME = "index.txt"
INDEX_TARBALL_NAME = "01-index.tar"


#: Where AIHC keeps the table it derives from the Hackage index.
#: ``Aihc.Hackage.Cache`` puts it under the XDG cache directory, and
#: ``IndexCache`` appends ``-index`` to that. The table is ``index.txt``, whose
#: modification time ``IndexCache.isStale`` reads; the ``preferred-versions.txt``
#: it replaced (ai-haskell-compiler/aihc#2155) is deleted by AIHC on sight, so
#: pointing here at it made every run warm the index and ``doctor`` call it
#: missing.
def hackage_index_cache() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")
    return Path(base) / "aihc" / "hackage-index" / INDEX_TABLE_NAME


#: Refresh the derived file once it is older than this. Comfortably inside
#: AIHC's own 24h staleness window, so a measured commit always finds a fresh
#: file and never refreshes it itself.
INDEX_WARM_AGE_SECONDS = 12 * 60 * 60


def hackage_index_files() -> List[Path]:
    """The cached index files, newest-derived first."""
    directory = hackage_index_cache().parent
    return [directory / INDEX_TABLE_NAME, directory / "preferred-versions.txt"]


def hackage_index_identity() -> Optional[Dict[str, str]]:
    """What the AIHC side resolved against, as a digest of the derived files.

    A result records the machine, the compiler and the benchmark, but nothing
    about the Hackage index that chose its dependency versions -- so two
    machines resolving differently published two numbers that looked
    comparable and were not. The derived table is a few megabytes, so hashing
    it once per commit costs nothing next to a compile.
    """
    digest = hashlib.sha256()
    present = False
    for path in hackage_index_files():
        if not path.is_file():
            continue
        present = True
        digest.update(path.name.encode("utf-8"))
        digest.update(path.read_bytes())
    if not present:
        return None
    # Only the digest. The cache's modification time would be the obvious
    # thing to record beside it, but ``hold_hackage_index`` sets that time
    # deliberately, so it would describe the last run rather than the index.
    return {"sha256": digest.hexdigest()[:16]}


def hold_hackage_index() -> None:
    """Keep the cached index from going stale for the length of a run.

    AIHC refetches once the derived table is older than a day. A sweep runs
    for days, so the index would be refreshed partway through -- every commit
    measured after that point resolving against a different Hackage than the
    commits before it, inside one continuous series. Warming before the run
    only moves the moment it happens.

    Touching the table holds the answers still. The pin is deliberate: a run
    measures one index, and picking up a newer one is a decision to make
    between runs, not one to discover in the middle of a series.
    """
    table = hackage_index_cache().parent / INDEX_TABLE_NAME
    tarball = hackage_index_cache().parent / INDEX_TARBALL_NAME
    if not table.is_file() or not tarball.is_file():
        return
    now = time.time()
    os.utime(table, (now, now))


def warm_hackage_index(
    config: Dict[str, Any], platform_id: str, aihc_repository: Path, root: Path, timeout_seconds: float
) -> Optional[str]:
    """Refresh AIHC's Hackage index with a current compiler, before measuring.

    A measured commit that finds the derived file stale refreshes it itself,
    and that refresh is the compiler's own code -- so whether a historical
    commit builds depends on whether it inherited a bug that has since been
    fixed. Commits before ai-haskell-compiler/aihc#2057 retain the whole
    tarball and die with a heap overflow, which would record them as failed
    for no reason but the age of the cache when they happened to be scheduled,
    and a failure is terminal until someone runs ``forget``.

    Refreshing here with ``aihc_ref`` -- the branch under measurement, so the
    newest compiler there is -- means no measured commit ever performs the
    refresh, and every commit in a run resolves against the same index.

    Returns a description when warming fails. That is not fatal: a stale index
    still resolves, and the run should say so rather than stop.
    """
    derived = hackage_index_cache()
    tarball = derived.with_name(INDEX_TARBALL_NAME)
    # The tarball's age, not the table's. ``hold_hackage_index`` touches the
    # table on every commit so AIHC does not refresh mid-run, which also kept
    # it looking fresh to this check: one worker measured against an index
    # three weeks old while ``doctor`` reported it an hour old, and the
    # committed ``aihc.lock`` -- solved against a newer index -- was judged
    # stale and silently re-solved.
    if derived.is_file() and tarball.is_file() and time.time() - tarball.stat().st_mtime < INDEX_WARM_AGE_SECONDS:
        return None
    if derived.is_file() and tarball.is_file():
        # The compiler refreshes only what it sees as stale, and it sees the
        # held table's time; give it back the tarball's age, well past AIHC's
        # own window, so the install below really fetches.
        os.utime(derived, (0, 0))
    worktree = root / ".cache" / "aihc-index-worktree"
    store = root / ".cache" / "aihc-index-store"
    package = config.get("aihc_index_probe_package", "bytestring")
    target = str(config["platforms"][platform_id]["aihc_native_target"])
    # Fetch first: aihc_ref resolves against the local clone, and a clone that
    # has not been fetched since the fix landed resolves to a compiler that
    # still has the bug -- warming would then build the very compiler it
    # exists to keep away from the refresh. A fetch that fails is not fatal;
    # the ref it already has is still the best available.
    try:
        fetch(aihc_repository)
    except GitError:
        pass
    try:
        head = rev_parse(aihc_repository, config["aihc_ref"])
    except (GitError, KeyError) as error:
        return f"could not resolve {config.get('aihc_ref')}: {error}"
    try:
        create_worktree(aihc_repository, worktree, head)
        try:
            compiler = build_compiler(worktree, platform_id, compiler_root(root, "aihc-index"), timeout_seconds)
        except CompilerDoesNotBuild as error:
            return f"the compiler at {head[:12]} does not build:\n{error.detail[-2000:]}"
        except MachineFault as error:
            return f"the compiler at {head[:12]} is not usable on this machine:\n{str(error)[-2000:]}"
        store.mkdir(parents=True, exist_ok=True)
        command = [
            str(compiler.program),
            "install",
            package,
            "--store",
            str(store),
            "--target",
            target,
            "-O2",
            *AIHC_RTS_OPTIONS,
        ]
        process = run_command(command, worktree, timeout_seconds)
        if process.returncode != 0:
            return (process.stdout + process.stderr)[-2000:]
    except subprocess.TimeoutExpired as error:
        return f"warming the Hackage index timed out: {error}"
    finally:
        remove_worktree(aihc_repository, worktree)
    return None


#: What a failure looks like in a compiler's output. Searched for before
#: anything else, because the interesting line is rarely the first: taking
#: the first line of stderr reported "Warning: Specifying an absolute path to
#: the project file is deprecated" as the reason a sweep stopped, while the
#: error four lines below said the machine's Hackage index was too old.
_FAILURE = re.compile(r"(^error\b|\berror:|\[Cabal-\d+\]|\bfailed\b|^fatal\b|cannot |could not )", re.IGNORECASE)

#: Preamble a compiler emits before saying anything useful, skipped only when
#: no line looks like a failure at all.
_PREAMBLE = re.compile(r"^(warning\b|note:|resolving dependencies|configuration is affected|--)", re.IGNORECASE)


def first_meaningful_line(text: str) -> str:
    """The line that says what went wrong, not the preamble before it.

    A line that looks like a failure wins wherever it appears. Failing that,
    the first line that is not recognisable preamble; failing that, the first
    line at all, so a message this does not recognise is reported rather than
    swallowed.
    """
    present = [line.strip() for line in text.strip().splitlines() if line.strip()]
    for line in present:
        if _FAILURE.search(line):
            return line
    for line in present:
        if not _PREAMBLE.match(line):
            return line
    return present[0] if present else ""


class MissingBaseline(MachineFault):
    """A benchmark produced no baseline binary, so it cannot be compared."""


def require_baseline(
    compiled: Iterable[Tuple[Cell, Dict[str, Any]]],
    experiments: Iterable[str],
    satisfied: Optional[Set[str]] = None,
) -> None:
    """Stop the run when a benchmark has no working baseline compiler.

    Every AIHC number is published as a ratio against GHC, so a commit
    measured without a baseline is not a partial result but a useless one --
    and recording it as ``available`` hides a broken machine behind a
    benchmark that merely looks empty. One machine published seventeen
    commits of AIHC-only results this way, and another served a benchmark
    with no GHC series for two days, because a toolchain fault upstream of
    the compile was reported per configuration and never at the run level.

    Treated as non-recoverable: the attempt stays unfinished rather than
    terminal, so the commit is measured again once the machine is fixed
    instead of needing ``forget``.
    """
    baselines: Dict[str, List[Tuple[Cell, Dict[str, Any]]]] = {}
    for cell, outcome in compiled:
        if cell.configuration.get("baseline"):
            baselines.setdefault(cell.benchmark["id"], []).append((cell, outcome))
    satisfied = satisfied or set()
    for benchmark in experiments:
        # A reused baseline already compiled and ran on this machine, so the
        # guard has nothing to catch.
        if benchmark in satisfied:
            continue
        outcomes = baselines.get(benchmark, [])
        if any(outcome.get("status") == "compiled" for _, outcome in outcomes):
            continue
        # The cell that failed to compile explains the stop; a cell that was
        # never going to compile does not. Unavailable cells are recorded
        # before any compile runs, so taking the first outcome with a reason
        # blamed MicroHs's excluded Wasm backend (``unsupported_backend``)
        # on two workers whose GHC builds had actually failed on a stale
        # cabal index, and the message sent people to fix the wrong thing.
        detail = ""
        for cell, outcome in sorted(outcomes, key=lambda item: item[1].get("status") == "unavailable"):
            reported = outcome.get("stderr") or outcome.get("reason") or outcome.get("status", "")
            if reported:
                detail = f"{cell.configuration['id']}: {first_meaningful_line(str(reported))}"
                break
        configured = "no baseline configuration ran" if not outcomes else detail
        raise MissingBaseline(f"{benchmark} has no baseline result on this machine ({configured})")



def build_cells(
    config: Dict[str, Any],
    platform_id: str,
    commit: Dict[str, Any],
    worktree: Path,
    root: Path,
    experiments: Dict[str, str],
    *,
    aihc_store: Optional[Path] = None,
    aihc_setup_errors: Optional[Dict[str, str]] = None,
    threads: Optional[int] = None,
    compiler: Optional[Path] = None,
    dependency_level: bool = False,
    wasi_http: bool = False,
) -> List[Cell]:
    """One cell per benchmark and configuration.

    ``compiler`` is the built ``aihc`` that ``{aihc}`` in a compile command
    names; see ``toolchain.build_compiler``. ``threads`` is what ``{threads}``
    names: how many threads one compile uses, by default every core.
    ``dependency_level`` says that the compiler takes the options of
    ``dependency_level_options``.
    ``wasi_http`` says the commit's Wasm components import ``wasi:http`` (see
    ``wasm_sysroot``), which the host must then provide; the AIHC Wasm run
    commands get ``-S http`` beside the ``-S cli`` they carry, here rather
    than in ``benchmark.json``, whose configurations the experiment ids hash.
    """
    aihc_setup_errors = aihc_setup_errors or {}
    platform_values = config["platforms"][platform_id]
    toolchains = os.environ.get("AIHC_BENCH_TOOLCHAINS", "")
    runtime_packaged = runtime_is_package(worktree)
    cells: List[Cell] = []
    for benchmark in config["benchmarks"]:
        if benchmark["id"] not in experiments:
            continue
        experiment_id = experiments[benchmark["id"]]
        source = (root / benchmark["source"]).resolve()
        # A package_env benchmark builds a package the flake provides, with
        # the files of its own directory laid over a copy of that package.
        package = Path(_environment_directory(benchmark, "package_env", "package")) if benchmark.get("package_env") else None
        for configuration in config["configurations"]:
            family = configuration["compiler_family"]
            version_root = f"ghc-{configuration['compiler_version']}" if family == "ghc" else commit["sha"]
            artifact_root = root / ".cache" / "artifacts" / experiment_id / platform_id / version_root
            identity = f"{benchmark['id']}--{configuration['id']}"
            suffix = configuration.get("artifact_suffix", "")
            # ``aihc build`` writes the executables of a Cabal package into a
            # directory, naming each after its own executable stanza, so an
            # AIHC artifact carries the benchmark's package name. The GHC
            # script copies the binary to a path this suite chooses.
            stem = benchmark["package"] if family == "aihc" else "program"
            artifact = artifact_root / identity / f"{stem}{suffix}"
            build_dir = artifact.parent / "build"
            # ``aihc build`` rewrites the package's ``aihc.lock`` in place
            # whenever it judges the lock stale and solves afresh. The lock
            # is part of the benchmark directory, which the experiment id
            # hashes, so a worker whose compiler re-solved once went on
            # publishing every later commit under a different experiment --
            # and ``nix run`` warned about a dirty tree on every run. AIHC
            # therefore compiles a scratch copy; GHC already builds out of
            # tree.
            if package is not None:
                # Both families: the package is read-only in the Nix store, and
                # the overlay must not change the flake's copy.
                source_copy: Optional[Tuple[Path, Path]] = (package, artifact.parent / "source")
            else:
                source_copy = (source, artifact.parent / "source") if family == "aihc" else None
            precompiled = artifact.with_suffix(".cwasm") if configuration.get("precompile") else None
            stats_dir = root / ".cache" / "stats" / experiment_id / platform_id / commit["sha"]
            stats_file = stats_dir / f"{identity}.stats"
            corpus = _corpus_directory(benchmark)
            # The program may read meaning into the name: mhs writes C only
            # to a file whose name ends in .c.
            output_path = artifact.parent / benchmark.get("output_name", "output")
            values = {
                "root": str(root),
                "worktree": str(worktree),
                "aihc": str(compiler) if compiler else "aihc",
                "source": str(source_copy[1] if source_copy else source),
                "corpus": corpus,
                "main_file": str((source_copy[1] if source_copy else source) / "Main.hs"),
                "package": benchmark.get("package", ""),
                "artifact": str(artifact),
                "artifact_dir": str(artifact.parent),
                "precompiled": str(precompiled) if precompiled else "",
                "build_dir": str(build_dir),
                "commit": commit["sha"],
                "toolchains": toolchains,
                "threads": str(threads or os.cpu_count() or 1),
                "stats_file": str(stats_file),
                "stats_dir": str(stats_dir),
                "output": str(output_path),
                **{key: str(value) for key, value in platform_values.items()},
            }
            available = configuration.get("available", True)
            reason: Optional[str] = None if available else configuration.get("unavailable_reason", "unsupported_configuration")
            # A benchmark may rule out a backend its program cannot run on;
            # those cells are recorded unavailable rather than compiled.
            if available and configuration["backend"] in benchmark.get("unsupported_backends", []):
                available = False
                reason = "unsupported_backend"
            compile_command = expand_command(configuration["compile"], values) if available else None
            if compile_command and benchmark.get("git_dependencies"):
                workspace = artifact.parent / "dependencies" / "workspace"
                if family == "aihc":
                    compile_command.extend(["--workspace", str(workspace)])
                else:
                    for name in package_names(benchmark["git_dependencies"]):
                        compile_command.extend(["--local-package", str(workspace / name)])
            if compile_command and family == "aihc":
                if runtime_packaged:
                    compile_command = _without_gc_option(compile_command)
                if aihc_store is not None:
                    compile_command.extend(["--store", str(aihc_store)])
                compile_command.extend(dependency_level_options(configuration["optimization"], dependency_level))
                # Each cell compiles in its own build root; the default
                # .aihc-target inside the worktree races between parallel cells.
                compile_command.extend(["--build-root", str(build_dir)])
            stats_format = configuration.get("runtime_stats")
            setup_error = None
            if family == "aihc" and available:
                target = str(configuration.get("aihc_target", "")).format(**platform_values)
                setup_error = aihc_setup_errors.get(target) or aihc_setup_errors.get("")
            run_environment: Dict[str, str] = {}
            if available and family == "aihc" and stats_format == "aihc":
                run_environment["AIHC_RTS_STATS"] = str(stats_file)
            precompile_command = expand_command(configuration["precompile"], values) if available and precompiled else None
            run_command = expand_command(configuration["run"], values) if available else None
            if run_command is not None and "run_arguments" in benchmark:
                run_command = _with_arguments(run_command, configuration, values, expand_command(benchmark["run_arguments"], values))
            elif run_command is not None and corpus:
                run_command = _with_corpus(run_command, configuration, values)
            run_cwd = Path(benchmark["run_directory"].format_map(values)) if available and benchmark.get("run_directory") else None
            output_file = OutputFile(output_path, benchmark["expected_output_sha256"]) if available and benchmark.get("expected_output_sha256") else None
            if run_command is not None and benchmark.get("profile_argument"):
                run_command = _with_profile(run_command, configuration)
            if run_command is not None and wasi_http and family == "aihc" and configuration["backend"] == "wasm":
                run_command = _with_wasi_http(run_command)
            cells.append(
                Cell(
                    benchmark=benchmark,
                    configuration=configuration,
                    commit_sha=commit["sha"],
                    artifact=artifact,
                    build_dir=build_dir,
                    compile_cwd=worktree if family == "aihc" else root,
                    compile_environment=_compile_environment(configuration),
                    compile_command=compile_command,
                    run_command=run_command,
                    unavailable_reason=reason,
                    setup_error=setup_error,
                    stats_file=str(stats_file) if available and stats_format else None,
                    stats_format=stats_format if available else None,
                    run_environment=run_environment,
                    precompile_command=precompile_command,
                    precompiled=precompiled if available else None,
                    source_copy=source_copy if available else None,
                    source_overlay=source if available and package is not None else None,
                    run_cwd=run_cwd,
                    output_file=output_file,
                )
            )
    return cells


class Phases:
    """Wall clock per phase of a commit, so a slow commit can be explained.

    A commit's cost was only ever visible per cell: compile and run times are
    recorded, but building the compiler and preparing its stores -- which
    happen once per commit and need no benchmark -- were not, so the largest
    parts of an hour-long commit left no trace. A budget cannot be held
    against what is not measured.
    """

    def __init__(self) -> None:
        self.elapsed_ns: Dict[str, int] = {}

    @contextmanager
    def timing(self, name: str):
        progress.report(name)
        start = time.perf_counter_ns()
        try:
            yield
        finally:
            self.elapsed_ns[name] = self.elapsed_ns.get(name, 0) + (time.perf_counter_ns() - start)

    def record(self) -> Dict[str, Any]:
        total = sum(self.elapsed_ns.values())
        return {"phases_ns": dict(self.elapsed_ns), "total_ns": total}


#: How long a GHC baseline may be reused before it is measured again.
#: Overridden by ``baseline_reuse_hours`` in ``benchmark.json``; zero measures
#: every configuration on every commit.
DEFAULT_BASELINE_REUSE_HOURS = 720.0


def unmeasured_benchmarks(results: List[Dict[str, Any]], benchmarks: Iterable[str]) -> Dict[str, Dict[str, int]]:
    """Benchmarks whose every cell compiled but none produced a measurement.

    Such a benchmark is not visible as a failure anywhere. Its run is
    recorded ``available`` -- the compiler worked -- and it simply carries no
    measurements, so the site has nothing to plot and the benchmark quietly
    disappears from a suite it is still nominally part of.

    ``aihc-cpp-stackage`` sat like that from the day it was added: every cell
    built and ran, every one failed ``validation_failed`` against an expected
    tally that was wrong, and nothing said so.
    """
    silent: Dict[str, Dict[str, int]] = {}
    for benchmark in benchmarks:
        entries = [result for result in results if result["benchmark"] == benchmark]
        if not entries:
            continue
        if any((entry.get("measurement") or {}).get("status") in MEASURED_STATUSES for entry in entries):
            continue
        reasons: Dict[str, int] = {}
        for entry in entries:
            status = (entry.get("measurement") or {}).get("status") or "unknown"
            reasons[status] = reasons.get(status, 0) + 1
        silent[benchmark] = reasons
    return silent


def reusable_baselines(
    database: Database,
    config: Dict[str, Any],
    experiments: Dict[str, str],
    platform_id: str,
    environment: Dict[str, Any],
) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """GHC results recent enough to stand in for this commit's, by cell.

    A GHC configuration's inputs are the benchmark, the toolchain and the
    machine. None of them is the AIHC commit under test, so measuring GHC
    again for every AIHC commit re-derives a number that cannot have moved:
    on one machine that was 190 seconds a commit across three benchmarks,
    against an AIHC side that is the only thing being asked a question.

    What does move is the machine. A reused baseline is a number from a
    different moment, so the ratio published against it no longer has drift
    cancelling on both sides; the window is what bounds that, and a changed
    ``environment_id`` -- a new OS, CPU or runner -- discards the lot.

    Only a measured, successful GHC result is reused. A failure is a question
    about this machine now, and the AIHC side is never reused at all: its
    compiler is the commit. Nor is a result that lacks a metric this runner
    measures: a baseline from before instruction counts were recorded would
    otherwise leave every new ratio empty for the whole window.
    """
    hours = float(config.get("baseline_reuse_hours", DEFAULT_BASELINE_REUSE_HOURS))
    if hours <= 0:
        return {}
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - hours * 3600))
    reusable: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for benchmark, experiment_id in experiments.items():
        for entry in database.results_measured_since(experiment_id, platform_id, environment.get("id", ""), since):
            if entry.get("compiler_family") != "ghc":
                continue
            measurement = entry.get("measurement") or {}
            if measurement.get("status") not in MEASURED_STATUSES:
                continue
            if not INVOCATION_METRIC_NAMES <= {metric.get("metric") for metric in measurement.get("metrics", [])}:
                continue
            reusable[(benchmark, entry["configuration"])] = entry
    return reusable


def reused_result(entry: Dict[str, Any]) -> Dict[str, Any]:
    """A reused entry, saying so and saying where it came from."""
    result = {key: value for key, value in entry.items() if not key.startswith("_")}
    result["reused_from"] = {
        "commit_sha": entry.get("_measured_for"),
        "measured_at": entry.get("_measured_at"),
    }
    return result


def runtime_is_package(worktree: Path) -> bool:
    """Whether this commit ships its runtime as the ``aihc-rts`` core library.

    Since ai-haskell-compiler/aihc#2142 the runtime is a package that
    ``aihc-prim`` depends on, installed with everything else: there is no
    ``prepare-runtime`` command and ``build`` takes no ``--gc``. Older commits
    have both, and the history is measured across the change, so the runner
    reads the tree rather than assuming either shape.
    """
    return (worktree / "core-libs" / "aihc-rts").is_dir()


def _without_gc_option(command: List[str]) -> List[str]:
    """Drop ``--gc <collector>`` from a compile command."""
    trimmed: List[str] = []
    skip = False
    for part in command:
        if skip:
            skip = False
            continue
        if part == "--gc":
            skip = True
            continue
        trimmed.append(part)
    return trimmed


#: Gives the level of the profile to the dependencies at ``-O0``.
DEPENDENCIES_AT_O0 = "--dependency-optimization=0"


def dependency_level_options(optimization: str, dependency_level: bool) -> List[str]:
    """The options that compile the dependencies of a package at the level of the profile.

    Most of the code of many benchmarks is in their dependencies, and the GHC
    side compiles the dependencies at the level of the profile. ``aihc`` does
    the same at each level but ``-O0``: there, its default for the
    dependencies is ``-O1``. ``dependency_level`` says whether the compiler
    has the option (``toolchain.takes_dependency_level``).

    Each command that fills a store or reads it needs these options, because
    the level is a part of the key of a store entry. They are not in
    ``benchmark.json``, because the experiment ids hash its configurations,
    and the level of the dependencies did not change.
    """
    return [DEPENDENCIES_AT_O0] if optimization == "O0" and dependency_level else []


class MissingCorpus(MachineFault):
    """A benchmark reads a corpus that this environment does not provide."""


def _corpus_directory(benchmark: Dict[str, Any]) -> str:
    """The directory a corpus benchmark reads, named by an environment variable.

    The flake builds each corpus and exports its store path (for example
    ``AIHC_BENCH_CPP_CORPUS``), the same way it exports the toolchains. A
    benchmark without ``corpus_env`` has no corpus and gets an empty string.
    """
    return _environment_directory(benchmark, "corpus_env", "corpus")


def _environment_directory(benchmark: Dict[str, Any], key: str, kind: str) -> str:
    """The directory that the environment variable ``benchmark[key]`` names; empty without the key."""
    variable = benchmark.get(key)
    if not variable:
        return ""
    directory = os.environ.get(variable, "")
    if not directory or not Path(directory).is_dir():
        raise MissingCorpus(
            f"benchmark {benchmark['id']} reads the {kind} named by {variable}, which is "
            f"{'unset' if not directory else 'not a directory: ' + directory}; run through the flake so it is built and exported"
        )
    return directory


def _with_corpus(run_command: List[str], configuration: Dict[str, Any], values: Dict[str, str]) -> List[str]:
    """Hand the corpus to the benchmark process.

    The directory becomes the program's first argument, followed only by
    the profile and backend of a benchmark that takes them. A configuration whose
    program runs under a sandbox names the options that expose a directory in
    ``corpus_options`` (``--dir {corpus}`` for Wasmtime); they go in front of
    the program, among the host's own options. The program is the
    precompiled file when the configuration has one, else the artifact.
    """
    options = expand_command(configuration.get("corpus_options", []), values)
    try:
        position = run_command.index(values["precompiled"] or values["artifact"])
    except ValueError:
        position = len(run_command)
    return run_command[:position] + options + run_command[position:] + [values["corpus"]]


def _with_arguments(run_command: List[str], configuration: Dict[str, Any], values: Dict[str, str], arguments: List[str]) -> List[str]:
    """Give the program the benchmark's own ``run_arguments``.

    A program measured as it is released, such as ``mhs``, takes its own
    command line, not a corpus directory as its only argument. The arguments
    may name ``{corpus}`` and ``{output}``. As with ``_with_corpus``, the
    configuration's ``corpus_options`` go in front of the program when the
    benchmark reads a corpus.
    """
    options = expand_command(configuration.get("corpus_options", []), values) if values["corpus"] else []
    try:
        position = run_command.index(values["precompiled"] or values["artifact"])
    except ValueError:
        position = len(run_command)
    return run_command[:position] + options + run_command[position:] + arguments


def _with_wasi_http(run_command: List[str]) -> List[str]:
    """Let wasmtime provide ``wasi:http`` to a component that imports it.

    The WASI 0.3 libc's world imports ``wasi:http/types@0.3.0``, and without
    ``-S http`` wasmtime refuses the component before it runs: "a matching
    implementation was not found in the linker". Added after the ``-S cli``
    the configuration carries, so a run command without one is left alone.
    """
    for index in range(len(run_command) - 1):
        if run_command[index] == "-S" and run_command[index + 1] == "cli":
            return [*run_command[: index + 2], "-S", "http", *run_command[index + 2 :]]
    return run_command


def _with_profile(run_command: List[str], configuration: Dict[str, Any]) -> List[str]:
    """Pass the optimization profile and the backend as the program's last arguments.

    A benchmark flagged ``profile_argument`` does a different amount of work
    in each cell, and the profile name (``O0``, ``Os``, ``O1``, ``O2``)
    followed by the backend (``native``, ``wasm``) selects that
    size: an AIHC ``-O2`` build is many times faster than an ``-O0`` one,
    and a Wasm build under Wasmtime many times slower than a native one, so
    one size for every cell gave some of them milliseconds and others tens
    of seconds. Both compilers get the same size in a configuration, so the
    ratio still compares the same work. They are appended after every host
    option, including a GHC ``+RTS`` block, so the program's own ``getArgs``
    sees them and the RTS does not, and after a corpus directory.
    """
    return [*run_command, configuration["optimization"], configuration["backend"]]


#: Preparing the runtime and installing the core libraries are compilations
#: too. They go one at a time, so each gets the whole machine.
AIHC_RTS_OPTIONS = ["+RTS", "-N", "-RTS"]


#: Memory to allow for each compile that goes at the same time as others.
MEMORY_PER_COMPILE = 6 << 30


def default_jobs() -> int:
    """How many compiles can go at the same time on this machine.

    Half of the cores, because each compile also starts C compilers and
    linkers, and no more than the memory allows.
    """
    memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    return max(1, min((os.cpu_count() or 2) // 2, memory // MEMORY_PER_COMPILE))


def compile_parallelism(jobs: int, cells: int) -> Tuple[int, int]:
    """How many of ``cells`` compile at the same time, and the threads of each.

    ``jobs`` is the wanted number, or zero for ``default_jobs``. The threads
    share the cores, so all compiles together do not claim more than there are.
    """
    jobs = max(1, min(jobs or default_jobs(), cells))
    return jobs, max(1, (os.cpu_count() or 1) // jobs)


#: The lock that AIHC takes on a Hackage release while it unpacks it.
RELEASE_LOCK_MODULE = Path("bin") / "aihc" / "libs" / "hackage" / "src" / "Aihc" / "Hackage" / "FileLock.hs"


def release_cache_directory(root: Path, worktree: Path) -> Optional[Path]:
    """Where concurrent compiles keep a cache of Hackage releases each, if they must.

    Two compilers that needed the same release both unpacked it into
    ``~/.cache/aihc/hackage``, and each deleted what the other had written,
    until ai-haskell-compiler/aihc#4706. One of them then failed with "No
    .cabal file found", and the damaged release could stay in the cache. A
    commit from before that change gets one cache for each concurrent compile;
    ``None`` means that the compiler can share one.
    """
    if (worktree / RELEASE_LOCK_MODULE).is_file():
        return None
    return root / ".cache" / "aihc-release-caches"


def _release_cache_environment(cache: Path) -> Dict[str, str]:
    """Point AIHC at the releases in ``cache``, with the machine's Hackage index."""
    index = hackage_index_cache().parent
    link = cache / "aihc" / index.name
    link.parent.mkdir(parents=True, exist_ok=True)
    if not link.is_symlink():
        link.symlink_to(index, target_is_directory=True)
    return {"XDG_CACHE_HOME": str(cache)}


def compile_cells(
    cells: Iterable[Cell],
    root: Path,
    default_timeout_seconds: float,
    run: Optional[Callable[..., subprocess.CompletedProcess]] = None,
    *,
    jobs: int = 1,
    release_caches: Optional[Path] = None,
) -> List[Tuple[Cell, Dict[str, Any]]]:
    """Compile every cell, ``jobs`` at the same time.

    What a compile costs is not published, so compiles can share the machine
    and the dependencies: a package that one cell installs into its store is
    there for every later cell that needs the same build of it. Both
    compilers publish a store entry with a rename, so two compiles that build
    the same package at the same time do not harm each other.

    The outcomes are in the order of the cells, whichever finishes first. A
    ``MachineFault`` or an interrupt stops the compiles that still run.
    ``release_caches`` is that of ``release_cache_directory``.

    ``run`` runs the compiler; the default is ``run_command``. With
    ``process.run_command_counted`` the outcome of a compiled cell also has
    ``wall_time_ns``, ``cpu_time_ns`` and ``instructions``, which ``score``
    reads. That function works on the main thread only, so ``jobs`` must be 1.
    """
    cell_list = list(cells)
    outcomes: List[Tuple[Cell, Dict[str, Any]]] = []
    available = [cell for cell in cell_list if cell.compile_command and not cell.setup_error]
    for cell in cell_list:
        if cell.setup_error:
            outcomes.append((cell, {"status": "compile_failed", "stderr": cell.setup_error}))
        elif not cell.compile_command:
            outcomes.append((cell, {"status": "unavailable", "reason": cell.unavailable_reason}))

    free_caches: "queue.SimpleQueue[Path]" = queue.SimpleQueue()
    if release_caches and jobs > 1:
        for number in range(jobs):
            free_caches.put(release_caches / str(number))

    def compile_one(cell: Cell) -> Tuple[Cell, Dict[str, Any]]:
        if not release_caches or jobs == 1 or cell.configuration["compiler_family"] != "aihc":
            return compile_in(cell, cell.compile_environment)
        cache = free_caches.get()
        try:
            return compile_in(cell, {**cell.compile_environment, **_release_cache_environment(cache)})
        finally:
            free_caches.put(cache)

    def compile_in(cell: Cell, environment: Dict[str, str]) -> Tuple[Cell, Dict[str, Any]]:
        # A benchmark can carry its own compile limit, as it can carry its
        # own process limit; see docs/architecture.md.
        timeout_seconds = float(cell.benchmark.get("compile_timeout_seconds", default_timeout_seconds))
        # Only the installed dependencies are shared. The program itself is
        # compiled from scratch, so an artifact or a build directory that an
        # earlier run left cannot reach a result.
        shutil.rmtree(cell.build_dir, ignore_errors=True)
        if cell.store_copy:
            clone_store(*cell.store_copy)
        cell.artifact.unlink(missing_ok=True)
        if cell.precompiled:
            cell.precompiled.unlink(missing_ok=True)
        cell.build_dir.mkdir(parents=True, exist_ok=True)
        cell.artifact.parent.mkdir(parents=True, exist_ok=True)
        if cell.stats_file:
            Path(cell.stats_file).parent.mkdir(parents=True, exist_ok=True)
        if cell.source_copy:
            original, copy = cell.source_copy
            shutil.rmtree(copy, ignore_errors=True)
            copy.unlink(missing_ok=True)
            if original.is_dir():
                shutil.copytree(original, copy, symlinks=True)
            else:
                shutil.copy2(original, copy)
            if cell.source_overlay:
                # Files from the Nix store are read-only; the compilers write
                # beside them (aihc.lock), so the copy is made writable.
                for path in [copy, *copy.rglob("*")]:
                    if not path.is_symlink():
                        path.chmod(path.stat().st_mode | 0o200)
                shutil.copytree(cell.source_overlay, copy, symlinks=True, dirs_exist_ok=True)
        if cell.benchmark.get("git_dependencies"):
            try:
                stage_git_dependencies(
                    cell.benchmark["git_dependencies"], root / ".cache" / "git-dependencies",
                    cell.artifact.parent / "dependencies", timeout_seconds,
                )
            except (GitDependencyError, OSError) as error:
                return cell, {"status": "compile_failed", "stderr": str(error)}
        try:
            process = (run or run_command)(cell.compile_command or [], cell.compile_cwd, timeout_seconds, environment)
        except subprocess.TimeoutExpired:
            # A compile that runs this long is a failure of the compiler, not
            # a measurement: it would hold up every other cell of the commit.
            return cell, {
                "status": "compile_timed_out",
                "stderr": f"the compile did not finish within {timeout_seconds:g} seconds",
            }
        if process.returncode == -signal.SIGKILL:
            # Nothing a compiler does ends in SIGKILL: the runner's own
            # timeout is reported above, so this is the kernel -- memory, or
            # on macOS a code signature -- and a property of the machine.
            raise MachineFault(
                f"{cell.benchmark['id']} / {cell.configuration['id']}: the compiler was killed "
                f"({killed_by_hint(process.returncode)}):\n{process.stderr[-2000:]}"
            )
        if process.returncode != 0:
            return cell, {
                "status": "compile_failed",
                "exit_code": process.returncode,
                "stderr": process.stderr[-8192:],
            }
        if not cell.artifact.exists():
            return cell, {"status": "compile_failed", "stderr": "compiler did not create the requested artifact"}
        unsigned = signature_failures(cell.artifact, timeout_seconds)
        if unsigned:
            # The compiler's own linker wrote it: a program macOS refuses to
            # run is the compiler's result, like any other broken artifact.
            return cell, {
                "status": "compile_failed",
                "stderr": f"the compiler wrote a program with an invalid code signature:\n{describe_problems(unsigned)}",
            }
        strip_error = strip_artifact(cell.artifact, root, timeout_seconds)
        if strip_error:
            return cell, {"status": "compile_failed", "stderr": strip_error[-8192:]}
        unsigned = signature_failures(cell.artifact, timeout_seconds)
        if unsigned:
            raise MachineFault(f"stripping broke the code signature of {cell.artifact}:\n{describe_problems(unsigned)}")
        precompile_error = precompile_artifact(cell, root, timeout_seconds)
        if precompile_error:
            return cell, {"status": "compile_failed", "stderr": precompile_error[-8192:]}
        outcome = {
            "status": "compiled",
            "artifact_bytes": cell.artifact.stat().st_size,
            "stripped": True,
            "precompiled": cell.precompiled is not None,
        }
        for name in ("wall_time_ns", "cpu_time_ns", "instructions"):
            if getattr(process, name, None) is not None:
                outcome[name] = getattr(process, name)
        return cell, outcome

    def report(done: int, cell: Cell) -> None:
        progress.report("compile", done, len(available), f"{cell.benchmark['id']} {cell.configuration['id']}")

    if jobs == 1:
        for index, cell in enumerate(available):
            report(index, cell)
            outcomes.append(compile_one(cell))
        return outcomes

    # The first use calls ``setlocale``, which changes the whole process for a
    # moment; not while other threads run.
    utf8_locale()
    with ThreadPoolExecutor(jobs, thread_name_prefix="compile") as pool:
        futures = [pool.submit(compile_one, cell) for cell in available]
        try:
            pending: Set[Future] = set(futures)
            while pending:
                # The one that started first of those that still run.
                oldest = next(cell for cell, future in zip(available, futures) if future in pending)
                report(len(futures) - len(pending), oldest)
                finished, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in finished:
                    future.result()
        except BaseException:
            for future in futures:
                future.cancel()
            # Again until all have stopped: a thread can start its next
            # command after the first round.
            while wait(futures, timeout=0.2).not_done:
                kill_running_commands()
            raise
    outcomes.extend(future.result() for future in futures)
    return outcomes


def signature_failures(artifact: Path, timeout_seconds: float) -> Dict[str, str]:
    """Why macOS would refuse to run ``artifact``; empty when it would run, or off macOS.

    The kernel checks a signature page by page as the program touches its
    pages, so a bad one need not show until well into a measurement --
    which is how one bad page in the M1's compiler passed for a working
    compiler on the small benchmarks and killed it on the large ones.
    """
    if sys.platform != "darwin" or not signed_mach_o(artifact):
        return {}
    return codesign_failures([str(artifact)], timeout_seconds)


def with_own_store(cell: Cell, prepared: Path, copy: Path) -> Cell:
    """The cell, with a compile that starts from its own copy of ``prepared``.

    ``score`` weighs what a compile costs, so what one cell installs must not
    be there for the next. The only absolute paths in a store are its roots,
    which the compiler writes again.
    """
    command = [part.replace(str(prepared), str(copy)) for part in cell.compile_command] if cell.compile_command else None
    environment = {name: value.replace(str(prepared), str(copy)) for name, value in cell.compile_environment.items()}
    return replace(cell, compile_command=command, compile_environment=environment, store_copy=(prepared, copy))


def clone_store(prepared: Path, copy: Path) -> None:
    """Copy a store, without a second copy of its disk blocks where the file system can do that."""
    shutil.rmtree(copy, ignore_errors=True)
    copy.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        # One call clones the whole tree in 0.1 s. `cp -c` clones each of its
        # 9,000 files on its own and takes 4 s.
        if ctypes.CDLL(None, use_errno=True).clonefile(os.fsencode(prepared), os.fsencode(copy), 0) == 0:
            return
        shutil.copytree(prepared, copy, symlinks=True)
    else:
        subprocess.run(["cp", "-R", "--reflink=auto", str(prepared), str(copy)], check=True)


def strip_command(artifact: Path) -> Tuple[List[str], Optional[Path]]:
    """The command that strips ``artifact`` in place, and its temporary output if any.

    Neither compiler strips what it links, so the runner does it before
    recording ``artifact_size``; otherwise the metric mostly compares how much
    debug and symbol information each toolchain happens to emit. ``llvm-strip``
    handles Mach-O and ELF. Wasm needs ``wasm-tools`` because AIHC emits a
    component (``wasm-tools component new``), which neither ``llvm-strip`` nor
    ``wasm-opt`` can parse; ``--all`` also drops ``name`` and ``producers``,
    the sections that make up nearly all of the strippable bytes in both the
    AIHC component and the GHC module. Both tools come from the flake.
    """
    if artifact.suffix == ".wasm":
        stripped = artifact.with_name(artifact.name + ".stripped")
        return ["wasm-tools", "strip", "--all", str(artifact), "-o", str(stripped)], stripped
    return ["llvm-strip", str(artifact)], None


def strip_artifact(artifact: Path, cwd: Path, timeout_seconds: float) -> Optional[str]:
    """Strip ``artifact`` in place; return an error message when that fails."""
    command, stripped = strip_command(artifact)
    try:
        process = run_command(command, cwd, timeout_seconds)
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"{command[0]} failed: {error}"
    if process.returncode != 0:
        return f"{command[0]} exited with {process.returncode}: {process.stderr or process.stdout}"
    if stripped is not None:
        if not stripped.exists():
            return f"{command[0]} did not write {stripped}"
        os.replace(stripped, artifact)
    return None


def precompile_artifact(cell: Cell, cwd: Path, timeout_seconds: float) -> Optional[str]:
    """Run the cell's ``precompile`` command; return an error message when that fails.

    Wasmtime compiles a module to machine code before it runs it, and that
    codegen took most of a Wasm invocation: a GHC module that ran in 170 ms
    spent about 150 ms of it in Cranelift. Timing it would measure Wasmtime,
    not the compiler under test, so a Wasm configuration names in
    ``precompile`` the command (``wasmtime compile``) that writes the
    machine code next to the artifact, and its ``run`` executes that file
    with ``--allow-precompiled``. The step runs after the strip;
    ``artifact_size`` stays
    the size of the stripped Wasm, not of the host-specific machine code.
    """
    if not cell.precompile_command or not cell.precompiled:
        return None
    command = cell.precompile_command
    try:
        process = run_command(command, cwd, timeout_seconds)
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"{command[0]} failed: {error}"
    if process.returncode != 0:
        return f"{command[0]} exited with {process.returncode}: {process.stderr or process.stdout}"
    if not cell.precompiled.exists():
        return f"{command[0]} did not write {cell.precompiled}"
    return None


def measure_cells(
    compiled: Iterable[Tuple[Cell, Dict[str, Any]]],
    root: Path,
    measurement_config: Dict[str, Any],
    load_samples: Optional[List[Tuple[float, float]]] = None,
) -> List[Dict[str, Any]]:
    """Measure every compiled cell, appending the load seen before each one.

    Measurement is sequential, so the load while it runs says whether
    anything else had the machine at the same time. Each sample carries the
    seconds since measuring began, because the earliest ones are not about
    this phase at all; see ``contention_note``.
    """
    results: List[Dict[str, Any]] = []
    ordered = sorted(
        compiled,
        key=lambda item: hashlib.sha256(
            f"{item[0].commit_sha}:{item[0].benchmark['id']}:{item[0].configuration['id']}".encode("utf-8")
        ).digest(),
    )
    started = time.monotonic()
    for index, (cell, compile_result) in enumerate(ordered):
        progress.report("measure", index, len(ordered), f"{cell.benchmark['id']} {cell.configuration['id']}")
        if load_samples is not None:
            load = machine_load()
            if load is not None:
                load_samples.append((time.monotonic() - started, load))
        base = {
            "benchmark": cell.benchmark["id"],
            "configuration": cell.configuration["id"],
            "compiler_family": cell.configuration["compiler_family"],
            "compiler_version": cell.commit_sha if cell.configuration["compiler_version"] == "commit" else cell.configuration["compiler_version"],
            "compiler_variant": cell.configuration.get("compiler_variant", "default"),
            "backend": cell.configuration["backend"],
            "gc": cell.configuration["gc"],
            "optimization": cell.configuration["optimization"],
            "baseline": bool(cell.configuration.get("baseline", False)),
            "compile": compile_result,
        }
        if compile_result["status"] != "compiled":
            base["measurement"] = {"status": "unavailable", "reason": compile_result.get("reason", compile_result["status"])}
            results.append(base)
            continue
        invoke = partial(
            run_measured,
            environment_overrides=cell.run_environment,
            stats_file=cell.stats_file,
            stats_format=cell.stats_format,
        )
        measurement = measure(
            cell.run_command or [],
            cell.run_cwd or root,
            cell.benchmark["expected_stdout"].encode("utf-8"),
            float(cell.benchmark.get("process_timeout_seconds", measurement_config["process_timeout_seconds"])),
            int(measurement_config["runs"]),
            invoke=invoke,
            output_file=cell.output_file,
        )
        if "metrics" in measurement:
            measurement["metrics"].extend(artifact_metrics(compile_result))
        base["measurement"] = measurement
        results.append(base)
    return results


#: Load average above which the machine is taken to be shared. Measurement is
#: sequential by design -- one process at a time, nothing else the suite does
#: runs beside it -- so the load while measuring should sit near one. Two
#: leaves room for the runner itself and a idle desktop.
CONTENDED_LOAD = 2.0

#: Seconds of measuring to disregard before judging the load. The one-minute
#: load average is a decaying mean, and the phase before this one compiles on
#: every core: a machine that ran at load 8 for an hour still reads about 2.2
#: a minute into an idle measurement, which is why the warning fired on 11 of
#: the first 12 commits on an otherwise unoccupied worker. Two time constants
#: leave under 2% of that behind, so what remains is somebody else's work.
SETTLE_SECONDS = 120.0


def machine_load() -> Optional[float]:
    """One-minute load average, or ``None`` where the platform has none."""
    try:
        return os.getloadavg()[0]
    except (OSError, AttributeError):
        return None


def contention_note(samples: Optional[List[Tuple[float, float]]]) -> Optional[str]:
    """Say when a measurement shared the machine, or nothing when it did not.

    Run time is published, and it moves under contention in a way that is indistinguishable afterwards from a change in
    the compiler. The suite runs its measurements sequentially precisely so
    that nothing of its own competes -- but nothing stopped a second runner,
    an editor's language server or another build from doing so, and both
    happened on these machines: a second sweep started beside the continuous
    service, and a laptop measured while other work compiled on it.

    Detecting it does not make the numbers good. It makes them answerable.
    """
    settled = [load for elapsed, load in samples or [] if elapsed >= SETTLE_SECONDS]
    if len(settled) < 3:
        return None
    ordered = sorted(settled)
    middle = len(ordered) // 2
    median = ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2
    if median <= CONTENDED_LOAD:
        return None
    return (
        f"the machine was not idle while measuring (median one-minute load {median:.1f}, "
        f"above {CONTENDED_LOAD:.1f}); timings on this commit share the machine with something else"
    )


def _compile_environment(configuration: Dict[str, Any]) -> Dict[str, str]:
    environment: Dict[str, str] = {}
    if configuration["compiler_family"] == "aihc":
        hsc2hs = _toolchain_hsc2hs()
        if hsc2hs and "AIHC_HSC2HS" not in os.environ:
            environment["AIHC_HSC2HS"] = hsc2hs
    path_variable = configuration.get("compile_path_env")
    prefix = os.environ.get(path_variable) if path_variable else None
    if not prefix:
        return environment
    environment["PATH"] = f"{prefix}{os.pathsep}{os.environ.get('PATH', '')}"
    if configuration["compiler_family"] == "aihc" and configuration["backend"] == "wasm":
        environment["AIHC_WASM_CLANG"] = str(Path(prefix) / "clang")
    return environment


def _toolchain_hsc2hs() -> Optional[str]:
    """The ``hsc2hs`` AIHC runs on a dependency's ``.hsc`` files.

    ``aihc build`` looks for a bare ``hsc2hs`` on ``PATH``, and the runner's
    environment has none: the flake ships each GHC's tools only under the
    release's suffix. ``unix``, ``directory`` and ``time`` are all ``.hsc``
    packages, so ``microhs-self-compile`` failed on the worker before a line
    of it was compiled. AIHC is pointed at a native GHC's tool from the pinned
    toolchains (``hsc2hs-9.14.1``, not the Wasm cross-compiler's
    ``hsc2hs-9.14.1-wasm``); hsc2hs only drives the C compiler AIHC names, so
    the GHC it came with does not matter. It is found by name rather than
    through the GHC configurations, which ``compare --config`` leaves out.
    """
    toolchains = os.environ.get("AIHC_BENCH_TOOLCHAINS")
    if not toolchains:
        return None
    candidates = sorted(
        path for path in (Path(toolchains) / "bin").glob("hsc2hs-*") if re.fullmatch(r"hsc2hs-[0-9.]+", path.name)
    )
    return str(candidates[-1]) if candidates else None


def _configured_aihc_builds(config: Dict[str, Any], platform_id: str) -> List[Tuple[str, str, str, Dict[str, str]]]:
    """``(target, gc, optimization, environment)`` for every AIHC configuration.

    An installed package is keyed on its optimization level, so a store entry
    is only reused by the configurations built at the same level.
    """
    platform_values = config["platforms"][platform_id]
    builds: List[Tuple[str, str, str, Dict[str, str]]] = []
    seen = set()
    for configuration in config["configurations"]:
        if configuration["compiler_family"] != "aihc" or not configuration.get("available", True):
            continue
        target_template = configuration.get("aihc_target")
        if not target_template:
            continue
        target = target_template.format(**platform_values)
        key = (target, configuration["gc"], configuration["optimization"])
        if key in seen:
            continue
        seen.add(key)
        builds.append((*key, _compile_environment(configuration)))
    return builds


def _prepare_aihc_store(
    config: Dict[str, Any],
    platform_id: str,
    worktree: Path,
    root: Path,
    store: Path,
    timeout_seconds: float,
    *,
    compiler: Path,
    dependency_level: bool = False,
    missing: Optional[List[str]] = None,
) -> Dict[str, str]:
    """Prepare runtimes, the core libraries and the core package, per build.

    ``aihc build`` resolves and installs the dependencies of a benchmark's
    Cabal package itself. What it finds already in the store it does not
    build again, and compiles that start at the same time cannot find what
    the others are still building. So the two sets that nearly every
    benchmark needs are installed here first: AIHC's own ``core-libs``
    (``aihc-base`` and friends, the counterpart of the packages GHC wires
    into the compiler) and the suite's core libraries (``text``,
    ``containers``, ...; see ``_install_aihc_core``).

    Returns setup errors keyed by target. A target whose runtime or library
    preparation fails does not affect the others, so a missing Wasm sysroot
    leaves the native configurations measurable. The errors of core libraries
    that the store does not have go to ``missing``: the compiles then build
    these libraries, and ``score`` cannot compare what they cost.
    """
    builds = _configured_aihc_builds(config, platform_id)
    errors: Dict[str, str] = {}
    if not builds:
        return errors

    store.mkdir(parents=True, exist_ok=True)
    base_command = [str(compiler)]
    runtimes: List[Tuple[str, str, Dict[str, str]]] = []
    for target, garbage_collector, _, environment in builds:
        if (target, garbage_collector) not in [(name, gc) for name, gc, _ in runtimes]:
            runtimes.append((target, garbage_collector, environment))
    for target, garbage_collector, environment in runtimes:
        if target in errors or runtime_is_package(worktree):
            continue
        command = base_command + [
            "prepare-runtime",
            "--target",
            target,
            "--gc",
            garbage_collector,
            "--store",
            str(store),
            *AIHC_RTS_OPTIONS,
        ]
        error = _run_setup_command(command, worktree, timeout_seconds, environment, f"runtime preparation for {target}")
        if error:
            errors[target] = error

    # ``aihc-base`` is named by its path in the worktree, which makes it a
    # local package that ``install`` would build in place under the source
    # tree. ``aihc build`` resolves it as a core standin instead and looks for
    # it in the store, so ``--immutable`` is what puts it where the build
    # reads it -- with the identical store key, since that hashes the package
    # and the build, not how it was named.
    for target, _, optimization, environment in builds:
        if target in errors:
            continue
        for package in core_library_paths(worktree):
            command = base_command + [
                "install",
                str(package),
                "--immutable",
                "--store",
                str(store),
                "--target",
                target,
                f"-{optimization}",
                *dependency_level_options(optimization, dependency_level),
                *AIHC_RTS_OPTIONS,
            ]
            error = _run_setup_command(
                command,
                worktree,
                timeout_seconds,
                environment,
                f"installation of {package} for {target} at -{optimization}",
            )
            if error and package.name == CORE_BASE_PACKAGE:
                # Without aihc-base nothing on this target builds at all.
                errors[target] = error
                break
            if error:
                # The compiles of the benchmarks build it instead: slower,
                # but the programs can still be measured.
                if missing is not None:
                    missing.append(error)
    core_package = config.get("_core_dir")
    for target, garbage_collector, optimization, environment in builds:
        if target in errors or not core_package:
            continue
        error = _install_aihc_core(
            Path(core_package), compiler, worktree, store, target, garbage_collector, optimization, environment, timeout_seconds,
            dependency_level,
        )
        if error:
            # As above: the benchmarks then build the core libraries they use.
            print(f"warning: {error.splitlines()[0]}", file=sys.stderr)
            if missing is not None:
                missing.append(error)
    return errors


def _install_aihc_core(
    core_package: Path,
    compiler: Path,
    worktree: Path,
    store: Path,
    target: str,
    garbage_collector: str,
    optimization: str,
    environment: Dict[str, str],
    timeout_seconds: float,
    dependency_level: bool,
) -> Optional[str]:
    """Build the core package into ``store``, which installs the core libraries.

    The package's ``aihc.lock`` pins every core library to the version,
    revision and flags the benchmarks' locks use, so a benchmark's plan asks
    for exactly the store entries this leaves behind. The build happens in a
    scratch copy: ``aihc build`` may rewrite the lock, and it insists that a
    package's directory carries the package's name.
    """
    scratch = store.parent / f"{store.name}-core" / f"{target}-{garbage_collector}-{optimization}"
    shutil.rmtree(scratch, ignore_errors=True)
    copy = scratch / CORE_PACKAGE
    shutil.copytree(core_package, copy)
    command = [
        str(compiler),
        "build",
        str(copy),
        "--target",
        target,
        "--gc",
        garbage_collector,
        f"-{optimization}",
        *dependency_level_options(optimization, dependency_level),
        "-o",
        str(scratch / "out"),
        "--store",
        str(store),
        "--build-root",
        str(scratch / "build"),
        *AIHC_RTS_OPTIONS,
    ]
    if runtime_is_package(worktree):
        command = _without_gc_option(command)
    try:
        return _run_setup_command(
            command, worktree, timeout_seconds, environment, f"build of the core libraries for {target} at -{optimization}"
        )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


#: Where the GHC core stores live. Unlike AIHC's store they do not depend on
#: the commit under test, so they outlive it; see ``prepare_ghc_core_stores``.
GHC_CORE_STORES = "ghc-core-stores"


def prepare_ghc_core_stores(
    config: Dict[str, Any],
    platform_id: str,
    root: Path,
    configurations: Iterable[Dict[str, Any]],
    timeout_seconds: float,
) -> Dict[str, Path]:
    """A cabal store with the core libraries, per GHC configuration.

    Returns the stores by configuration id. Every benchmark of a configuration
    builds into the same one, so its other dependencies are shared as well. A
    store is built by compiling the core package with the configuration's own
    compile command, so the libraries get exactly the flags a benchmark's
    plan asks for, and kept for as long as nothing it depends on changes: the
    command, the toolchains, the core package and the script that turns them
    into a cabal project. GHC cells are compiled only when no baseline can be
    reused, so most commits need none of these.

    An archive beside the store keeps it as it was built, and every commit
    starts from that. It also says that the store is complete. Cabal registers
    a package after it moves it into the store, so a compile that is killed in
    between leaves a store in which that package never works again. A store
    records absolute paths, so it is restored to the path it was built at.

    A configuration whose store fails to build is left out, with a warning:
    each of its cells then compiles all its dependencies into a store of its own.
    """
    core_package = config.get("_core_dir")
    if not core_package:
        return {}
    core = Path(core_package)
    script = Path(__file__).resolve().parent / "scripts" / "compile_with_cabal.py"
    toolchains = os.environ.get("AIHC_BENCH_TOOLCHAINS", "")
    platform_values = config["platforms"][platform_id]
    stores: Dict[str, Path] = {}
    for configuration in configurations:
        if configuration["compiler_family"] != "ghc" or configuration["id"] in stores:
            continue
        identity = hashlib.sha256(
            "\0".join(
                [
                    platform_id,
                    repr(configuration["compile"]),
                    toolchains,
                    config.get("_core_sha256", ""),
                    hashlib.sha256(script.read_bytes()).hexdigest(),
                ]
            ).encode("utf-8")
        ).hexdigest()[:12]
        directory = root / ".cache" / GHC_CORE_STORES / platform_id / f"{configuration['id']}-{identity}"
        store = directory / "store"
        archive = directory / "store-prepared.tar"
        if archive.is_file():
            _restore_store(archive, store)
            stores[configuration["id"]] = store
            continue
        error = _build_ghc_core_store(configuration, core, directory, store, root, toolchains, platform_values, timeout_seconds)
        if error:
            print(f"warning: core libraries for {configuration['id']}: {error.splitlines()[0]}", file=sys.stderr)
            shutil.rmtree(directory, ignore_errors=True)
            continue
        _archive_store(store, archive)
        stores[configuration["id"]] = store
        shutil.rmtree(directory / "build", ignore_errors=True)
    return stores


def _archive_store(store: Path, archive: Path) -> None:
    """Write ``archive`` from a store, complete or not at all."""
    incoming = archive.with_name(archive.name + ".incoming")
    with tarfile.open(incoming, "w") as tar:
        tar.add(store, arcname=".")
    incoming.replace(archive)


def _restore_store(archive: Path, store: Path) -> None:
    shutil.rmtree(store, ignore_errors=True)
    store.mkdir(parents=True)
    with tarfile.open(archive, "r") as tar:
        # This suite wrote the archive from a store it had just built; the
        # extraction filters exist for archives from elsewhere, and the
        # default becomes a restrictive one in Python 3.14.
        if sys.version_info >= (3, 12):
            tar.extractall(store, filter="fully_trusted")
        else:
            tar.extractall(store)


def _build_ghc_core_store(
    configuration: Dict[str, Any],
    core: Path,
    directory: Path,
    store: Path,
    root: Path,
    toolchains: str,
    platform_values: Dict[str, Any],
    timeout_seconds: float,
) -> Optional[str]:
    shutil.rmtree(directory, ignore_errors=True)
    directory.mkdir(parents=True)
    values = {
        "root": str(root),
        "source": str(core),
        "package": CORE_PACKAGE,
        "build_dir": str(directory / "build"),
        "artifact": str(directory / "program"),
        "artifact_dir": str(directory),
        "toolchains": toolchains,
        # The stores are built one after the other.
        "threads": str(os.cpu_count() or 1),
        **{key: str(value) for key, value in platform_values.items()},
    }
    try:
        command = expand_command(configuration["compile"], values)
    except ConfigError as error:
        return str(error)
    command += ["--store-dir", str(store), "--core-freeze", str(core / "cabal.project.freeze")]
    try:
        process = run_command(command, root, timeout_seconds, _compile_environment(configuration))
    except subprocess.TimeoutExpired:
        return f"timed out after {timeout_seconds:g} seconds"
    if process.returncode == -signal.SIGKILL:
        raise MachineFault(f"building the core libraries for {configuration['id']} was killed ({killed_by_hint(process.returncode)})")
    if process.returncode != 0:
        return f"failed with exit code {process.returncode}:\n{(process.stderr or process.stdout)[-8192:]}"
    return None


def with_ghc_core_stores(cells: Iterable[Cell], stores: Dict[str, Path], core_package: Optional[str]) -> List[Cell]:
    """Point each GHC cell at its configuration's prepared store.

    The cell compiles against that store, with the core libraries pinned to
    what it holds (``--core-freeze``); a cell whose configuration has no store
    keeps its private one.
    """
    attached = []
    for cell in cells:
        store = stores.get(cell.configuration["id"])
        if cell.configuration["compiler_family"] != "ghc" or not cell.compile_command or store is None or not core_package:
            attached.append(cell)
            continue
        command = [*cell.compile_command, "--store-dir", str(store), "--core-freeze", str(Path(core_package) / "cabal.project.freeze")]
        attached.append(replace(cell, compile_command=command))
    return attached


#: AIHC's counterpart of the packages GHC wires into the compiler. GHC never
#: rebuilds ``base``, ``ghc-internal``, ``ghc-prim``, ``rts`` or
#: ``template-haskell`` for a benchmark -- ``WIRED_IN_PACKAGES`` in
#: ``compile_with_cabal`` keeps them installed -- and AIHC's own lock marks
#: the same set ``"source": "core"``.
#:
#: All of them are prepared, not only ``aihc-base``: a benchmark that reaches
#: ``bytestring`` pulls in ``aihc-internal`` and ``aihc-template-haskell``,
#: and compiles that start together would each build them.
CORE_BASE_PACKAGE = "aihc-base"


def core_library_paths(worktree: Path) -> List[Path]:
    """The core libraries to prepare, ``aihc-base`` first.

    Read from the tree rather than listed here, since the set moves with the
    compiler: ``aihc-rts`` became one of them in ai-haskell-compiler/aihc#2142.
    """
    directory = worktree / "core-libs"
    if not directory.is_dir():
        return []
    packages = sorted(path for path in directory.iterdir() if (path / f"{path.name}.cabal").is_file())
    packages.sort(key=lambda path: path.name != CORE_BASE_PACKAGE)
    return packages


def _run_setup_command(
    command: List[str],
    cwd: Path,
    timeout_seconds: float,
    environment: Dict[str, str],
    stage: str,
) -> Optional[str]:
    try:
        process = run_command(command, cwd, timeout_seconds, environment)
    except subprocess.TimeoutExpired as error:
        return f"AIHC {stage} timed out: {error}"
    if process.returncode == 0:
        return None
    if process.returncode == -signal.SIGKILL:
        raise MachineFault(f"AIHC {stage} was killed ({killed_by_hint(process.returncode)})")
    detail = (process.stderr or process.stdout)[-8192:]
    return f"AIHC {stage} failed with exit code {process.returncode}:\n{detail}"
