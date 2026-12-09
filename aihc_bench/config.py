from __future__ import annotations

import hashlib
import json
import platform as host_platform
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from . import __version__
from .git_history import DEFAULT_TREE_PATHS, GitError, parse_cutoff
from .git_dependencies import GitDependencyError, validate_git_dependencies
from .stats import STATS_FORMATS

CONFIG_SCHEMA_VERSION = 2
OPTIMIZATION_PROFILES = ("O0", "O1", "O2", "Os")


class ConfigError(ValueError):
    pass


def load_config(path: Path) -> Dict[str, Any]:
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ConfigError(f"could not load {path}: {error}") from error

    required = {"schema_version", "suite_id", "measurement", "platforms", "benchmarks", "configurations"}
    missing = sorted(required - set(config))
    if missing:
        raise ConfigError(f"missing configuration keys: {', '.join(missing)}")
    if config["schema_version"] != CONFIG_SCHEMA_VERSION:
        raise ConfigError(f"unsupported schema version: {config['schema_version']}")
    _validate_unique(config["benchmarks"], "benchmark")
    _validate_unique(config["configurations"], "configuration")
    for configuration in config["configurations"]:
        _validate_configuration(configuration)
    ghc_boot_libraries = config.setdefault("ghc_boot_libraries", [])
    if not isinstance(ghc_boot_libraries, list) or not all(isinstance(name, str) and name for name in ghc_boot_libraries):
        raise ConfigError("ghc_boot_libraries must be a list of package names")
    corpus_hashes: Dict[str, Optional[str]] = {}
    package_hashes: Dict[str, Optional[str]] = {}
    for benchmark in config["benchmarks"]:
        try:
            validate_git_dependencies(benchmark.get("git_dependencies", []))
        except GitDependencyError as error:
            raise ConfigError(f"benchmark {benchmark.get('id')}: {error}") from error
        if not benchmark.get("package"):
            raise ConfigError(f"benchmark {benchmark.get('id')} lacks a package (its cabal executable name)")
        source = (path.parent / benchmark["source"]).resolve()
        if not source.is_dir():
            raise ConfigError(f"benchmark source is not a directory: {source}")
        package_env = benchmark.get("package_env")
        if package_env is not None:
            # The package comes from the flake; the benchmark directory only
            # holds files laid over it, such as cabal.project.freeze.
            if not isinstance(package_env, str) or not package_env:
                raise ConfigError(f"benchmark {benchmark['id']}: package_env must name an environment variable")
            package_sources = benchmark.get("package_sources")
            if not isinstance(package_sources, list) or not package_sources or not all(isinstance(item, str) and item for item in package_sources):
                raise ConfigError(f"benchmark {benchmark['id']}: package_env needs package_sources, the directories the package is built from")
            for item in package_sources:
                if not (path.parent / item).is_dir():
                    raise ConfigError(f"benchmark {benchmark['id']}: package source is not a directory: {path.parent / item}")
            package_hashes[benchmark["id"]] = _hash_directories(path.parent, package_sources)
        elif not list(source.glob("*.cabal")):
            raise ConfigError(f"benchmark source has no .cabal file: {source}")
        benchmark["source_sha256"] = _hash_directory(source)
        _validate_run(benchmark)
        timeout = benchmark.get("process_timeout_seconds")
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0):
            raise ConfigError(f"benchmark {benchmark['id']}: process_timeout_seconds must be a positive number")
        compile_timeout = benchmark.get("compile_timeout_seconds")
        if compile_timeout is not None and (isinstance(compile_timeout, bool) or not isinstance(compile_timeout, (int, float)) or compile_timeout <= 0):
            raise ConfigError(f"benchmark {benchmark['id']}: compile_timeout_seconds must be a positive number")
        profile_argument = benchmark.get("profile_argument", False)
        if not isinstance(profile_argument, bool):
            raise ConfigError(f"benchmark {benchmark['id']}: profile_argument must be a boolean")
        corpus_env = benchmark.get("corpus_env")
        if corpus_env is not None and (not isinstance(corpus_env, str) or not corpus_env):
            raise ConfigError(f"benchmark {benchmark['id']}: corpus_env must name an environment variable")
        corpus_sources = benchmark.get("corpus_sources")
        if corpus_sources is not None:
            if not corpus_env:
                raise ConfigError(f"benchmark {benchmark['id']}: corpus_sources needs corpus_env")
            if not isinstance(corpus_sources, list) or not corpus_sources or not all(isinstance(item, str) and item for item in corpus_sources):
                raise ConfigError(f"benchmark {benchmark['id']}: corpus_sources must list the directories the corpus is built from")
            for item in corpus_sources:
                if not (path.parent / item).is_dir():
                    raise ConfigError(f"benchmark {benchmark['id']}: corpus source is not a directory: {path.parent / item}")
        if corpus_env:
            corpus_hashes[benchmark["id"]] = _hash_directories(path.parent, corpus_sources or ["corpus"])
        unsupported_backends = benchmark.get("unsupported_backends")
        if unsupported_backends is not None:
            backends = {configuration["backend"] for configuration in config["configurations"]}
            if not isinstance(unsupported_backends, list) or not unsupported_backends or not all(isinstance(item, str) for item in unsupported_backends):
                raise ConfigError(f"benchmark {benchmark['id']}: unsupported_backends must list backend names")
            unknown = sorted(set(unsupported_backends) - backends)
            if unknown:
                raise ConfigError(f"benchmark {benchmark['id']}: unsupported_backends names backends no configuration has: {', '.join(unknown)}")
    config["_corpus_sha256"] = corpus_hashes
    config["_package_sha256"] = package_hashes
    core = config.get("core_libraries")
    if core is not None:
        if not isinstance(core, str) or not core:
            raise ConfigError("core_libraries must name the core package's directory")
        core_dir = (path.parent / core).resolve()
        for required in (f"{CORE_PACKAGE}.cabal", "aihc.lock", "cabal.project.freeze"):
            if not (core_dir / required).is_file():
                raise ConfigError(f"core_libraries: {core_dir} has no {required}")
        config["_core_dir"] = str(core_dir)
        config["_core_sha256"] = _hash_directory(core_dir)
    toolchain_hasher = hashlib.sha256()
    for toolchain_file in (path.parent / "flake.nix", path.parent / "flake.lock"):
        if toolchain_file.is_file():
            toolchain_hasher.update(toolchain_file.name.encode("utf-8"))
            toolchain_hasher.update(toolchain_file.read_bytes())
    config.setdefault("aihc_tree_paths", list(DEFAULT_TREE_PATHS))
    publishing = config.setdefault("publishing", {})
    publishing.setdefault("server_url", "https://perf.aihc.app")
    publishing.setdefault("wrangler_config", "web/wrangler.jsonc")
    publishing.setdefault("bucket", "aihc-benchmarks")
    publishing.setdefault("database", "aihc-benchmarks")
    if not isinstance(config["aihc_tree_paths"], list) or not all(isinstance(item, str) and item for item in config["aihc_tree_paths"]):
        raise ConfigError("aihc_tree_paths must be a list of repository paths")
    since = config.get("aihc_since")
    if since is not None:
        if not isinstance(since, str):
            raise ConfigError("aihc_since must be an ISO 8601 timestamp string")
        try:
            parse_cutoff(since)
        except GitError as error:
            raise ConfigError(f"aihc_since: {error}") from error
    config["_toolchain_sha256"] = toolchain_hasher.hexdigest()
    config["_runner_version"] = __version__

    measurement = config["measurement"]
    runs = measurement.get("runs")
    if not isinstance(runs, int) or isinstance(runs, bool) or runs < 1:
        raise ConfigError("measurement.runs must be a positive integer")
    for name, value in (
        ("measurement.compile_timeout_seconds", measurement.get("compile_timeout_seconds")),
        ("setup_timeout_seconds", config.get("setup_timeout_seconds")),
    ):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ConfigError(f"{name} must be a positive number")
    return config


#: The package in ``core_libraries`` whose build installs the core libraries;
#: see ``runner.prepare_ghc_core_stores`` and ``runner._install_aihc_core``.
CORE_PACKAGE = "core-libraries"


def _hash_directory(source: Path) -> str:
    """Hash every file in a directory, deterministically.

    Benchmarks are self-contained Cabal packages rather than a single
    ``Main.hs``, so the experiment identity (see ``benchmark_experiment_id``)
    needs to change whenever any file in the package changes, including its
    ``cabal.project.freeze`` pins. The corpus sources under ``corpus/`` are
    hashed the same way for the benchmarks that read a corpus.
    """
    hasher = hashlib.sha256()
    for file_path in sorted(p for p in source.rglob("*") if p.is_file()):
        hasher.update(file_path.relative_to(source).as_posix().encode("utf-8"))
        hasher.update(file_path.read_bytes())
    return hasher.hexdigest()


def _hash_directories(root: Path, sources: Iterable[str]) -> Optional[str]:
    """Hash the files under several directories of the repository, by path.

    A corpus is assembled from its own directory and the shared snapshot pin,
    so a corpus benchmark names the directories it is built from and hashes
    only those: a change to one corpus restarts its benchmark's history and
    no other's. Paths are taken relative to the repository root, so moving a
    directory changes the digest as it changes the corpus. ``None`` when
    none of the directories exists.
    """
    hasher = hashlib.sha256()
    present = False
    for source in sources:
        directory = root / source
        if not directory.is_dir():
            continue
        present = True
        for file_path in sorted(p for p in directory.rglob("*") if p.is_file()):
            hasher.update(file_path.relative_to(root).as_posix().encode("utf-8"))
            hasher.update(file_path.read_bytes())
    return hasher.hexdigest() if present else None


def _validate_run(benchmark: Dict[str, Any]) -> None:
    """Check how a benchmark's program is run and how its result is checked."""
    identifier = benchmark["id"]
    if not isinstance(benchmark.get("expected_stdout"), str):
        raise ConfigError(f"benchmark {identifier}: expected_stdout must be a string")
    arguments = benchmark.get("run_arguments")
    if arguments is not None and (not isinstance(arguments, list) or not all(isinstance(part, str) for part in arguments)):
        raise ConfigError(f"benchmark {identifier}: run_arguments must be a list of command template parts")
    if arguments is not None and benchmark.get("profile_argument"):
        raise ConfigError(f"benchmark {identifier}: run_arguments and profile_argument cannot be used together")
    directory = benchmark.get("run_directory")
    if directory is not None and (not isinstance(directory, str) or not directory):
        raise ConfigError(f"benchmark {identifier}: run_directory must be a non-empty command template part")
    name = benchmark.get("output_name")
    if name is not None and (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", name) or name in (".", "..")):
        raise ConfigError(f"benchmark {identifier}: output_name must be a plain file name")
    digest = benchmark.get("expected_output_sha256")
    if digest is not None:
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ConfigError(f"benchmark {identifier}: expected_output_sha256 must be a lowercase SHA-256")
        if not any("{output}" in part for part in arguments or []):
            raise ConfigError(f"benchmark {identifier}: expected_output_sha256 needs {{output}} in run_arguments")


def _validate_configuration(configuration: Dict[str, Any]) -> None:
    identifier = configuration["id"]
    for key in ("compiler_family", "compiler_version", "backend", "gc", "optimization", "compile", "run"):
        if key not in configuration:
            raise ConfigError(f"configuration {identifier} lacks {key}")
    if configuration["optimization"] not in OPTIMIZATION_PROFILES:
        raise ConfigError(f"configuration {identifier} has an unknown optimization profile")
    if configuration["compile"][:1] == ["nix"]:
        # Nix inside a timed compile evaluates a flake, and may build or
        # garbage-collect, on the clock; the runner builds and roots the
        # compiler beforehand and names it ``{aihc}``. See ``toolchain``.
        raise ConfigError(f"configuration {identifier} compiles through nix; name the prepared compiler with {{aihc}}")
    stats_format = configuration.get("runtime_stats")
    if stats_format is not None and stats_format not in STATS_FORMATS:
        raise ConfigError(f"configuration {identifier} has an unknown runtime_stats format")
    corpus_options = configuration.get("corpus_options", [])
    if not isinstance(corpus_options, list) or not all(isinstance(part, str) for part in corpus_options):
        raise ConfigError(f"configuration {identifier}: corpus_options must be a list of command template parts")
    precompile = configuration.get("precompile")
    if precompile is not None and (not isinstance(precompile, list) or not precompile or not all(isinstance(part, str) for part in precompile)):
        raise ConfigError(f"configuration {identifier}: precompile must be a non-empty list of command template parts")


def _validate_unique(items: Iterable[Dict[str, Any]], kind: str) -> None:
    identifiers: List[str] = [str(item.get("id", "")) for item in items]
    if any(not identifier for identifier in identifiers):
        raise ConfigError(f"every {kind} needs a non-empty id")
    duplicates = sorted({identifier for identifier in identifiers if identifiers.count(identifier) > 1})
    if duplicates:
        raise ConfigError(f"duplicate {kind} ids: {', '.join(duplicates)}")


def benchmark_experiment_id(config: Dict[str, Any], benchmark: Dict[str, Any]) -> str:
    """The experiment a benchmark's results belong to.

    Identity is per benchmark, so adding a benchmark leaves every other
    benchmark's history valid. The hash covers everything that changes what
    a measurement means: the benchmark itself (including its package
    contents), the configurations, the measurement settings, the tree paths
    that decide result inheritance, the pinned toolchain and the runner
    version. Local paths and publishing locations do not take part.
    """
    semantic = {
        "schema_version": config["schema_version"],
        "measurement": config["measurement"],
        "tree_paths": config.get("aihc_tree_paths"),
        "benchmark": benchmark,
        # A benchmark that reads a corpus measures that corpus, so the files
        # it is built from are part of its identity; other benchmarks, and
        # the benchmarks of other corpora, are not restarted by a change.
        "corpus_sha256": config.get("_corpus_sha256", {}).get(benchmark["id"]),
        # A package from the flake is the program under measurement.
        "package_sha256": config.get("_package_sha256", {}).get(benchmark["id"]),
        # The core libraries are built before the clock starts, so which ones
        # they are decides what a compile time covers.
        "core_sha256": config.get("_core_sha256"),
        "configurations": config["configurations"],
        "toolchain_sha256": config.get("_toolchain_sha256"),
        "runner_version": config.get("_runner_version"),
    }
    encoded = json.dumps(semantic, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"{benchmark['id']}-{hashlib.sha256(encoded).hexdigest()[:12]}"


def experiment_ids(config: Dict[str, Any]) -> Dict[str, str]:
    """Benchmark id to experiment id, in configuration order."""
    return {benchmark["id"]: benchmark_experiment_id(config, benchmark) for benchmark in config["benchmarks"]}


def suite_key(config: Dict[str, Any]) -> str:
    """Identity of the whole suite: the sorted set of its benchmark experiments.

    The site shows one suite at a time and the uploader publishes this key
    with the benchmark to experiment mapping, so the Worker knows which
    experiments make up the current suite without re-deriving the hashes.
    """
    encoded = json.dumps(sorted(experiment_ids(config).values()), separators=(",", ":")).encode("utf-8")
    return f"{config['suite_id']}-{hashlib.sha256(encoded).hexdigest()[:12]}"


def detect_platform() -> str:
    machine = host_platform.machine().lower()
    system = host_platform.system().lower()
    if system == "darwin" and machine in {"arm64", "aarch64"}:
        return "aarch64-darwin"
    if system == "linux" and machine in {"x86_64", "amd64"}:
        return "x86_64-linux"
    return f"{machine}-{system}"


def expand_command(template: Iterable[str], values: Dict[str, str]) -> List[str]:
    try:
        return [part.format_map(values) for part in template]
    except KeyError as error:
        raise ConfigError(f"unknown command placeholder: {error.args[0]}") from error
