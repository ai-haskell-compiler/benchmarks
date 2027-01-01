import math
import os
import subprocess
import time
import tempfile
import threading
import unittest
from dataclasses import replace
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

from aihc_bench import runner
from aihc_bench.config import load_config
from aihc_bench.git_history import GitError
from aihc_bench.measurement import INVOCATION_METRIC_NAMES
from aihc_bench.database import Database
from aihc_bench.toolchain import Compiler, CompilerDoesNotBuild
from aihc_bench.runner import (
    INDEX_WARM_AGE_SECONDS,
    remove_commit_data,
    _configured_aihc_builds,
    _prepare_aihc_store,
    build_cells,
    MissingCorpus,
    runtime_is_package,
    RELEASE_LOCK_MODULE,
    compile_cells,
    compile_parallelism,
    release_cache_directory,
    hackage_index_cache,
    hackage_index_identity,
    hold_hackage_index,
    MissingBaseline,
    MachineFault,
    measure_cells,
    Phases,
    core_library_paths,
    CONTENDED_LOAD,
    SETTLE_SECONDS,
    contention_note,
    first_meaningful_line,
    require_baseline,
    unmeasured_benchmarks,
    reusable_baselines,
    reused_result,
    run_commit,
    strip_command,
    warm_hackage_index,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

#: A built compiler, as ``toolchain.build_compiler`` returns it.
COMPILER = Compiler(program=Path("/store/aihc/bin/aihc"), store_path=Path("/store/aihc"))



def aihc_configuration(backend, profile="O2", **extra):
    entry = {
        "id": f"aihc-{backend}-{profile}",
        "compiler_family": "aihc",
        "compiler_version": "commit",
        "backend": backend,
        "gc": "semispace",
        "optimization": profile,
        "aihc_target": {"native": "{aihc_native_target}", "wasm": "wasm32-wasip3"}[backend],
        "artifact_suffix": ".wasm" if backend == "wasm" else "",
        "runtime_stats": "aihc",
        "compile": ["aihc", "build", "{source}", f"-{profile}", "-o", "{artifact_dir}"],
        "run": ["wasmtime", "--env", "AIHC_RTS_STATS={stats_file}", "{precompiled}"] if backend == "wasm" else ["{artifact}"],
    }
    if backend == "wasm":
        entry["precompile"] = ["wasmtime", "compile", "-o", "{precompiled}", "{artifact}"]
    entry.update(extra)
    return entry


def _core_libs(worktree: Path, names) -> Path:
    """A worktree whose core-libs holds these packages, cabal file and all."""
    for name in names:
        package = worktree / "core-libs" / name
        package.mkdir(parents=True, exist_ok=True)
        (package / f"{name}.cabal").write_text(f"name: {name}\n", encoding="utf-8")
    return worktree


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "platforms": {"test-platform": {"aihc_native_target": "test-native"}},
            "benchmarks": [{"id": "example", "package": "example", "source": "example.hs", "expected_stdout": "ok\n"}],
            "configurations": [
                aihc_configuration("native"),
                aihc_configuration("wasm", compile_path_env="AIHC_BENCH_WASM_CLANG"),
                aihc_configuration("native", "O0"),
                aihc_configuration("native", "O1"),
                aihc_configuration("native", "Os"),
                {
                    "id": "ghc-native-O2",
                    "compiler_family": "ghc",
                    "compiler_version": "9.14.1",
                    "baseline": True,
                    "backend": "native",
                    "gc": "ghc-rts",
                    "optimization": "O2",
                    "runtime_stats": "ghc",
                    "compile": ["{toolchains}/bin/ghc-9.14.1", "{source}", "-o", "{artifact}"],
                    "run": ["{artifact}", "+RTS", "-t{stats_file}", "--machine-readable", "-RTS"],
                },
            ],
        }

    def build(self, root, store=None, **options):
        (root / "example.hs").write_text("main = putStrLn \"ok\"\n")
        with patch.dict(os.environ, {"AIHC_BENCH_TOOLCHAINS": "/toolchains"}):
            return build_cells(
                self.config,
                "test-platform",
                {"sha": "abc123"},
                root / "worktree",
                root,
                {"example": "example-experiment"},
                aihc_store=store,
                **options,
            )

    def test_cells_cover_only_the_requested_benchmarks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "example.hs").write_text("main = putStrLn \"ok\"\n")
            config = {**self.config, "benchmarks": self.config["benchmarks"] + [{"id": "other", "package": "other", "source": "example.hs", "expected_stdout": "ok\n"}]}
            cells = build_cells(config, "test-platform", {"sha": "abc123"}, root / "worktree", root, {"other": "other-exp"})
            self.assertEqual({cell.benchmark["id"] for cell in cells}, {"other"})
            # Artifacts and stats are cached under the benchmark's own experiment.
            self.assertIn("other-exp", str(cells[0].artifact))
            self.assertEqual(build_cells(config, "test-platform", {"sha": "abc123"}, root / "worktree", root, {}), [])

    def test_aihc_cells_build_the_package_into_the_artifact_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cells = {cell.configuration["id"]: cell for cell in self.build(root)}
            native = cells["aihc-native-O2"]
            # aihc names the executable after the package's executable stanza.
            self.assertEqual(native.artifact.name, "example")
            self.assertEqual(cells["aihc-wasm-O2"].artifact.name, "example.wasm")
            self.assertIn(str(native.artifact.parent), native.compile_command)
            for profile in ("O0", "O1", "Os"):
                self.assertIn(f"-{profile}", cells[f"aihc-native-{profile}"].compile_command)
            self.assertEqual(cells["ghc-native-O2"].artifact.name, "program")

    def test_every_aihc_cell_gets_its_own_build_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cells = {cell.configuration["id"]: cell for cell in self.build(root)}
            native = cells["aihc-native-O2"]
            self.assertEqual(native.compile_command[-2:], ["--build-root", str(native.build_dir)])
            self.assertNotIn("--build-root", cells["ghc-native-O2"].compile_command)

    def test_corpus_benchmarks_get_the_directory_as_their_last_argument(self):
        self.config["benchmarks"].append(
            {"id": "sweep", "package": "sweep", "source": "example.hs", "corpus_env": "SWEEP_CORPUS", "expected_stdout": "ok\n"}
        )
        self.config["configurations"][1]["corpus_options"] = ["--dir", "{corpus}"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            corpus = root / "corpus"
            corpus.mkdir()
            (root / "example.hs").write_text("main = putStrLn \"ok\"\n")
            with patch.dict(os.environ, {"AIHC_BENCH_TOOLCHAINS": "/toolchains", "SWEEP_CORPUS": str(corpus)}):
                cells = build_cells(
                    self.config, "test-platform", {"sha": "abc123"}, root / "worktree", root,
                    {"example": "example-experiment", "sweep": "sweep-experiment"},
                )
        by_cell = {(cell.benchmark["id"], cell.configuration["id"]): cell for cell in cells}
        native = by_cell[("sweep", "aihc-native-O2")]
        self.assertEqual(native.run_command, [str(native.artifact), str(corpus)])
        wasm = by_cell[("sweep", "aihc-wasm-O2")]
        # The sandbox's own option to expose the directory goes before the
        # program (here the precompiled file); the program's argument goes last.
        self.assertEqual(
            wasm.run_command,
            ["wasmtime", "--env", f"AIHC_RTS_STATS={wasm.stats_file}", "--dir", str(corpus), str(wasm.precompiled), str(corpus)],
        )
        ghc = by_cell[("sweep", "ghc-native-O2")]
        self.assertEqual(ghc.run_command[-1], str(corpus))
        # A benchmark without a corpus is untouched, corpus_options included.
        plain = by_cell[("example", "aihc-wasm-O2")]
        self.assertNotIn("--dir", plain.run_command)
        self.assertEqual(plain.run_command[-1], str(plain.precompiled))

    def _released_executable(self, root):
        """A benchmark that builds a package from the flake and runs it with its own command line."""
        package = root / "package"
        package.mkdir()
        (package / "tool.cabal").write_text("name: tool\n", encoding="utf-8")
        (package / "Main.hs").write_text("main = pure ()\n", encoding="utf-8")
        package.chmod(0o555)
        (root / "pins").mkdir()
        (root / "pins" / "cabal.project.freeze").write_text("constraints: any.text ==2.1.3\n", encoding="utf-8")
        corpus = root / "corpus"
        corpus.mkdir()
        self.config["benchmarks"].append({
            "id": "tool", "package": "tool", "source": "pins",
            "package_env": "TOOL_PACKAGE", "corpus_env": "TOOL_CORPUS",
            "run_directory": "{corpus}", "run_arguments": ["-q", "{corpus}/lib", "-o", "{output}"],
            "expected_stdout": "", "expected_output_sha256": "a" * 64, "output_name": "tool.c",
        })
        self.config["configurations"][1]["corpus_options"] = ["--dir", "{corpus}"]
        (root / "example.hs").write_text("main = putStrLn \"ok\"\n")
        environment = {"AIHC_BENCH_TOOLCHAINS": "/toolchains", "TOOL_PACKAGE": str(package), "TOOL_CORPUS": str(corpus)}
        with patch.dict(os.environ, environment):
            cells = build_cells(
                self.config, "test-platform", {"sha": "abc123"}, root / "worktree", root,
                {"example": "example-experiment", "tool": "tool-experiment"},
            )
        return package, corpus, {(cell.benchmark["id"], cell.configuration["id"]): cell for cell in cells}

    def test_a_released_executable_runs_with_its_own_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package, corpus, by_cell = self._released_executable(root)
            package.chmod(0o755)
        native = by_cell[("tool", "aihc-native-O2")]
        output = native.artifact.parent / "tool.c"
        self.assertEqual(native.run_command, [str(native.artifact), "-q", f"{corpus}/lib", "-o", str(output)])
        self.assertEqual(native.run_cwd, corpus)
        self.assertEqual((native.output_file.path, native.output_file.sha256), (output, "a" * 64))
        # The sandbox still gets the corpus, but the corpus is not an argument.
        wasm = by_cell[("tool", "aihc-wasm-O2")]
        self.assertEqual(
            wasm.run_command[wasm.run_command.index("--dir"):],
            ["--dir", str(corpus), str(wasm.precompiled), "-q", f"{corpus}/lib", "-o", str(wasm.artifact.parent / "tool.c")],
        )
        # Both families build a copy of the package with the pins laid over it.
        ghc = by_cell[("tool", "ghc-native-O2")]
        copy = ghc.artifact.parent / "source"
        self.assertEqual((ghc.source_copy, ghc.source_overlay), ((package, copy), (root / "pins").resolve()))
        self.assertIn(str(copy), ghc.compile_command)
        self.assertEqual(native.source_copy[0], package)
        # A benchmark without these keys is unchanged.
        plain = by_cell[("example", "aihc-native-O2")]
        self.assertIsNone(plain.run_cwd)
        self.assertIsNone(plain.output_file)
        self.assertIsNone(plain.source_overlay)

    def test_the_package_copy_is_writable_and_carries_the_pins(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package, _, by_cell = self._released_executable(root)
            try:
                cell = by_cell[("tool", "ghc-native-O2")]
                copy = cell.artifact.parent / "source"

                def fake_compile(command, cwd, timeout, environment=None):
                    if command[0] != "llvm-strip":
                        self.assertEqual(sorted(path.name for path in copy.iterdir()), ["Main.hs", "cabal.project.freeze", "tool.cabal"])
                        (copy / "aihc.lock").write_text("written by the compiler\n", encoding="utf-8")
                        Path(command[-1]).write_bytes(b"binary")
                    return subprocess.CompletedProcess(command, 0, "", "")

                with patch("aihc_bench.runner.run_command", side_effect=fake_compile):
                    (_, outcome), = compile_cells([cell], root, 30)
                self.assertEqual(outcome["status"], "compiled")
                self.assertEqual(sorted(path.name for path in package.iterdir()), ["Main.hs", "tool.cabal"])
            finally:
                package.chmod(0o755)

    def test_profile_and_backend_are_the_programs_last_arguments(self):
        self.config["benchmarks"][0]["profile_argument"] = True
        with tempfile.TemporaryDirectory() as directory:
            cells = {cell.configuration["id"]: cell for cell in self.build(Path(directory))}
        native = cells["aihc-native-O0"]
        self.assertEqual(native.run_command[-2:], ["O0", "native"])
        optimized = cells["aihc-native-Os"]
        self.assertEqual(optimized.run_command[-2:], ["Os", "native"])
        ghc = cells["ghc-native-O2"]
        # The profile follows the RTS block, so GHC returns it from getArgs
        # and does not try to parse it as an RTS option.
        self.assertEqual(ghc.run_command[-3:], ["-RTS", "O2", "native"])
        wasm = cells["aihc-wasm-O2"]
        self.assertEqual(wasm.run_command[-3:], [str(wasm.precompiled), "O2", "wasm"])

    def test_a_corpus_benchmark_takes_the_profile_after_its_directory(self):
        self.config["benchmarks"][0]["corpus_env"] = "SWEEP_CORPUS"
        self.config["benchmarks"][0]["profile_argument"] = True
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            corpus = root / "corpus"
            corpus.mkdir()
            with patch.dict(os.environ, {"SWEEP_CORPUS": str(corpus)}):
                cells = {cell.configuration["id"]: cell for cell in self.build(root)}
        native = cells["aihc-native-O1"]
        self.assertEqual(native.run_command, [str(native.artifact), str(corpus), "O1", "native"])

    def test_unsupported_backends_leave_only_those_cells_unavailable(self):
        self.config["benchmarks"].append(
            {"id": "native-only", "package": "native-only", "source": "example.hs", "expected_stdout": "ok\n", "unsupported_backends": ["wasm"]}
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "example.hs").write_text("main = putStrLn \"ok\"\n")
            with patch.dict(os.environ, {"AIHC_BENCH_TOOLCHAINS": "/toolchains"}):
                cells = build_cells(
                    self.config, "test-platform", {"sha": "abc123"}, root / "worktree", root,
                    {"example": "example-experiment", "native-only": "native-only-experiment"},
                )
        by_cell = {(cell.benchmark["id"], cell.configuration["id"]): cell for cell in cells}
        excluded = by_cell[("native-only", "aihc-wasm-O2")]
        self.assertIsNone(excluded.compile_command)
        self.assertIsNone(excluded.run_command)
        self.assertEqual(excluded.unavailable_reason, "unsupported_backend")
        self.assertIsNotNone(by_cell[("native-only", "aihc-native-O2")].compile_command)
        self.assertIsNotNone(by_cell[("native-only", "ghc-native-O2")].compile_command)
        # Another benchmark still measures the backend.
        self.assertIsNotNone(by_cell[("example", "aihc-wasm-O2")].compile_command)

    def test_a_missing_corpus_stops_the_run_before_measuring(self):
        self.config["benchmarks"][0]["corpus_env"] = "SWEEP_CORPUS"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.dict(os.environ, {"AIHC_BENCH_TOOLCHAINS": "/toolchains"}, clear=False):
                os.environ.pop("SWEEP_CORPUS", None)
                with self.assertRaises(MissingCorpus):
                    self.build(root)
            with patch.dict(os.environ, {"SWEEP_CORPUS": str(root / "absent")}):
                with self.assertRaises(MissingCorpus):
                    self.build(root)

    def test_a_packaged_runtime_drops_the_gc_option(self):
        self.config["configurations"][0]["compile"] = ["aihc", "build", "{source}", "--gc", "semispace", "-O2", "-o", "{artifact_dir}"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cells = {cell.configuration["id"]: cell for cell in self.build(root)}
            self.assertIn("--gc", cells["aihc-native-O2"].compile_command)
            (root / "worktree" / "core-libs" / "aihc-rts").mkdir(parents=True)
            self.assertTrue(runtime_is_package(root / "worktree"))
            cells = {cell.configuration["id"]: cell for cell in self.build(root)}
            command = cells["aihc-native-O2"].compile_command
            self.assertNotIn("--gc", command)
            self.assertNotIn("semispace", command)
            self.assertEqual(command[:2] + command[3:], ["aihc", "build", "-O2", "-o", str(cells["aihc-native-O2"].artifact.parent), "--build-root", str(cells["aihc-native-O2"].build_dir)])

    def test_stats_plumbing_per_family(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cells = {cell.configuration["id"]: cell for cell in self.build(root)}
            native = cells["aihc-native-O2"]
            self.assertEqual(native.run_environment, {"AIHC_RTS_STATS": native.stats_file})
            self.assertEqual(native.stats_format, "aihc")
            wasm = cells["aihc-wasm-O2"]
            self.assertIn(f"AIHC_RTS_STATS={wasm.stats_file}", wasm.run_command)
            ghc = cells["ghc-native-O2"]
            self.assertEqual(ghc.compile_command[0], "/toolchains/bin/ghc-9.14.1")
            self.assertEqual(ghc.run_environment, {})
            self.assertIn(f"-t{ghc.stats_file}", ghc.run_command)
            self.assertEqual(ghc.stats_format, "ghc")

    def test_expands_configured_aihc_builds(self):
        with patch.dict(os.environ, {"AIHC_BENCH_WASM_CLANG": "/toolchain/bin"}):
            builds = _configured_aihc_builds(self.config, "test-platform")

        self.assertEqual(
            [(target, optimization) for target, _, optimization, _ in builds],
            [("test-native", "O2"), ("wasm32-wasip3", "O2"), ("test-native", "O0"), ("test-native", "O1"), ("test-native", "Os")],
        )
        self.assertEqual(builds[1][3]["AIHC_WASM_CLANG"], "/toolchain/bin/clang")

    def test_aihc_compiles_with_the_toolchains_hsc2hs(self):
        """aihc build looks for a bare hsc2hs, which the runner's environment
        lacks; the flake ships it only under the GHC release's suffix."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            toolchains = root / "toolchains"
            (toolchains / "bin").mkdir(parents=True)
            for tool in ("ghc-9.14.1", "hsc2hs-9.14.1", "hsc2hs-9.14.1-wasm"):
                (toolchains / "bin" / tool).touch()
            hsc2hs = str(toolchains / "bin" / "hsc2hs-9.14.1")
            (root / "example.hs").write_text("main = putStrLn \"ok\"\n")
            # compare --config keeps only the AIHC configurations it was given,
            # so the tool cannot be looked up through a GHC configuration.
            aihc_only = {**self.config, "configurations": [c for c in self.config["configurations"] if c["compiler_family"] == "aihc"]}
            with patch.dict(os.environ, {"AIHC_BENCH_TOOLCHAINS": str(toolchains)}):
                cells = {
                    cell.configuration["id"]: cell
                    for cell in build_cells(self.config, "test-platform", {"sha": "abc123"}, root / "worktree", root, {"example": "example-experiment"})
                }
                compared = build_cells(aihc_only, "test-platform", {"sha": "abc123"}, root / "worktree", root, {"example": "example-experiment"})
                builds = _configured_aihc_builds(self.config, "test-platform")
                with patch.dict(os.environ, {"AIHC_HSC2HS": "/opt/hsc2hs"}):
                    overridden = build_cells(aihc_only, "test-platform", {"sha": "abc123"}, root / "worktree", root, {"example": "example-experiment"})
        for name in ("aihc-native-O2", "aihc-wasm-O2"):
            self.assertEqual(cells[name].compile_environment["AIHC_HSC2HS"], hsc2hs)
        self.assertNotIn("AIHC_HSC2HS", cells["ghc-native-O2"].compile_environment)
        self.assertTrue(all(cell.compile_environment["AIHC_HSC2HS"] == hsc2hs for cell in compared))
        # Store preparation installs packages too, and needs the same tool.
        self.assertTrue(all(environment["AIHC_HSC2HS"] == hsc2hs for *_, environment in builds))
        # An operator's own choice is left alone.
        self.assertTrue(all("AIHC_HSC2HS" not in cell.compile_environment for cell in overridden))

    def test_store_is_added_only_to_aihc_compile_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = root / "store"
            cells = self.build(root, store=store)

        for cell in cells:
            command = cell.compile_command or []
            if cell.configuration["compiler_family"] == "aihc" and command:
                self.assertIn("--store", command)
                self.assertEqual(command[command.index("--store") + 1], str(store))
            else:
                self.assertNotIn("--store", command)

    def test_prepares_runtimes_and_installs_libraries(self):
        completed = subprocess.CompletedProcess([], 0, "", "")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worktree = root / "worktree"
            _core_libs(worktree, ["aihc-base"])
            store = root / "store"
            with (
                patch.dict(os.environ, {"AIHC_BENCH_WASM_CLANG": "/toolchain/bin"}),
                patch("aihc_bench.runner.run_command", return_value=completed) as run,
            ):
                self.assertEqual(_prepare_aihc_store(self.config, "test-platform", worktree, root, store, 30, compiler=COMPILER.program), {})

        commands = [call.args[0] for call in run.call_args_list]
        # One runtime per target and GC, whatever optimization levels use it.
        runtimes = [command for command in commands if "prepare-runtime" in command]
        self.assertEqual(
            [(command[command.index("--target") + 1], command[command.index("--gc") + 1]) for command in runtimes],
            [("test-native", "semispace"), ("wasm32-wasip3", "semispace")],
        )
        # aihc-base once per target and optimization level, since the level is
        # part of an installed package's identity.
        installs = [command for command in commands if "install" in command]
        levels = [next(item for item in command if item.startswith("-O")) for command in installs]
        # Every core library, once per target and optimization level, since the
        # level is part of an installed package's identity.
        self.assertEqual(
            sorted(set(zip([command[command.index("--target") + 1] for command in installs], levels))),
            sorted({("test-native", "-O2"), ("wasm32-wasip3", "-O2"), ("test-native", "-O0"), ("test-native", "-O1"), ("test-native", "-Os")}),
        )
        # Preparing the runtime and installing the core libraries are
        # compilations too, so aihc gets every core there as well.
        for command in runtimes + installs:
            self.assertEqual(command[-3:], ["+RTS", "-N", "-RTS"])
        # A core library is a local path, so only --immutable puts it in the
        # store where aihc build resolves it as a core standin; without it the
        # install lands under the worktree and the build compiles it again.
        self.assertTrue(all("/core-libs/" in command[2] for command in installs))
        self.assertTrue(all("--immutable" in command for command in installs))
        self.assertEqual(run.call_args_list[1].args[3]["AIHC_WASM_CLANG"], "/toolchain/bin/clang")

    def test_a_packaged_runtime_is_installed_not_prepared(self):
        completed = subprocess.CompletedProcess([], 0, "", "")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worktree = root / "worktree"
            _core_libs(worktree, ["aihc-base", "aihc-rts"])
            with (
                patch.dict(os.environ, {"AIHC_BENCH_WASM_CLANG": "/toolchain/bin"}),
                patch("aihc_bench.runner.run_command", return_value=completed) as run,
            ):
                self.assertEqual(_prepare_aihc_store(self.config, "test-platform", worktree, root, root / "store", 30, compiler=COMPILER.program), {})
        commands = [call.args[0] for call in run.call_args_list]
        # aihc-prim depends on aihc-rts, so installing aihc-base builds the
        # runtime; there is no prepare-runtime command to call any more.
        self.assertEqual([command for command in commands if "prepare-runtime" in command], [])
        # Two core libraries across the five target/level combinations.
        self.assertEqual(len([command for command in commands if "install" in command]), 10)

    def test_failed_wasm_preparation_only_affects_wasm_cells(self):
        def fake_run(command, cwd, timeout, environment=None):
            if "prepare-runtime" in command and "wasm32-wasip3" in command:
                return subprocess.CompletedProcess(command, 1, "", "no sysroot")
            return subprocess.CompletedProcess(command, 0, "", "")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch("aihc_bench.runner.run_command", side_effect=fake_run):
                errors = _prepare_aihc_store(self.config, "test-platform", root / "worktree", root, root / "store", 30, compiler=COMPILER.program)
            self.assertEqual(list(errors), ["wasm32-wasip3"])
            self.assertIn("no sysroot", errors["wasm32-wasip3"])
            (root / "example.hs").write_text("main = putStrLn \"ok\"\n")
            cells = {cell.configuration["id"]: cell for cell in build_cells(
                self.config, "test-platform", {"sha": "abc123"}, root / "worktree", root, {"example": "example-experiment"},
                aihc_store=root / "store", aihc_setup_errors=errors,
            )}
        self.assertIsNotNone(cells["aihc-wasm-O2"].setup_error)
        self.assertIsNone(cells["aihc-native-O2"].setup_error)
        self.assertIsNone(cells["ghc-native-O2"].setup_error)

    def test_compile_records_the_size_and_measurement_carries_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cells = [cell for cell in self.build(root) if cell.configuration["id"] == "ghc-native-O2"]

            commands = []

            def fake_compile(command, cwd, timeout, environment=None):
                commands.append(command)
                if command[0] == "llvm-strip":
                    Path(command[-1]).write_bytes(b"bin")
                else:
                    Path(command[-1]).write_bytes(b"binary")
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch("aihc_bench.runner.run_command", side_effect=fake_compile):
                compiled = compile_cells(cells, root, 30)
            by_id = {cell.configuration["id"]: outcome for cell, outcome in compiled}
            self.assertEqual([command[0] for command in commands], ["/toolchains/bin/ghc-9.14.1", "llvm-strip"])
            # Artifact size is recorded after stripping.
            self.assertEqual(by_id["ghc-native-O2"]["artifact_bytes"], 3)
            self.assertTrue(by_id["ghc-native-O2"]["stripped"])
            self.assertNotIn("wall_time_ns", by_id["ghc-native-O2"])

            def fake_measure(command, cwd, expected, timeout, runs, invoke, output_file=None):
                return {"status": "measured", "metrics": [{"metric": "wall_time", "unit": "ns", "status": "ok", "estimate": 1, "samples": [1]}]}

            with patch("aihc_bench.runner.measure", side_effect=fake_measure):
                results = {result["configuration"]: result for result in measure_cells(compiled, root, {"process_timeout_seconds": 1, "runs": 2})}
            self.assertEqual(results["ghc-native-O2"]["optimization"], "O2")
            self.assertEqual([item["metric"] for item in results["ghc-native-O2"]["measurement"]["metrics"]], ["wall_time", "artifact_size"])

    def test_every_program_is_compiled_from_scratch(self):
        """Only installed dependencies are shared: an artifact or a build
        directory of an earlier run must not reach a result."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cells = [cell for cell in self.build(root) if cell.configuration["id"] == "ghc-native-O2"]
            cell = cells[0]
            cell.artifact.parent.mkdir(parents=True, exist_ok=True)
            cell.artifact.write_bytes(b"stale artifact")
            cell.build_dir.mkdir(parents=True, exist_ok=True)
            (cell.build_dir / "dist").mkdir()
            (cell.build_dir / "dist" / "warm").write_bytes(b"incremental state")

            commands = []

            def fake_compile(command, cwd, timeout, environment=None):
                commands.append(command[0])
                if command[0] == "llvm-strip":
                    Path(command[-1]).write_bytes(b"bin")
                else:
                    self.assertFalse((cell.build_dir / "dist").exists(), "build directory was not cleared")
                    Path(command[-1]).write_bytes(b"binary")
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch("aihc_bench.runner.run_command", side_effect=fake_compile):
                (_, outcome), = compile_cells(cells, root, 30)
            self.assertEqual(commands, ["/toolchains/bin/ghc-9.14.1", "llvm-strip"])
            self.assertNotIn("cached", outcome)

    @staticmethod
    def _write_artifact(command):
        """What the command of a cell leaves behind, for a fake ``run_command``."""
        if command[0] in ("llvm-strip", "wasm-tools"):
            Path(command[-1]).write_bytes(b"bin")
        elif command[0] == "wasmtime":
            Path(command[command.index("-o") + 1]).write_bytes(b"machine code")
        elif command[0] == "aihc":
            directory = Path(command[command.index("-o") + 1])
            (directory / ("example.wasm" if "wasm" in directory.name else "example")).write_bytes(b"binary")
        else:
            Path(command[-1]).write_bytes(b"binary")
        return subprocess.CompletedProcess(command, 0, "", "")

    def test_compiles_run_at_the_same_time_and_share_the_store(self):
        """What a compile costs is not published, so the compiles do not need
        the machine for themselves, and a dependency that one installed is
        there for the next."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = root / "store"
            store.mkdir()
            cells = self.build(root, store=store)
            self.assertEqual({cell.compile_command[cell.compile_command.index("--store") + 1] for cell in cells if "--store" in cell.compile_command}, {str(store)})
            # Three compiles must be in progress for any of them to go on.
            together = threading.Barrier(3, timeout=10)
            lock = threading.Lock()
            concurrent = peak = 0
            found = []

            def fake_compile(command, cwd, timeout, environment=None):
                nonlocal concurrent, peak
                if command[0] in ("aihc", "/toolchains/bin/ghc-9.14.1"):
                    with lock:
                        concurrent += 1
                        peak = max(peak, concurrent)
                    together.wait()
                    with lock:
                        found.append(len(list(store.iterdir())))
                        (store / f"dependency-{len(found)}").mkdir()
                        concurrent -= 1
                return self._write_artifact(command)

            with patch("aihc_bench.runner.run_command", side_effect=fake_compile):
                compiled = compile_cells(cells, root, 30, jobs=3)
            self.assertEqual(peak, 3)
            self.assertEqual(found, list(range(len(cells))), "the store was reset")
            self.assertEqual([outcome["status"] for _, outcome in compiled], ["compiled"] * len(cells))
            self.assertEqual([cell for cell, _ in compiled], cells, "outcomes follow the cells, not the clock")

    def test_a_machine_fault_stops_the_other_compiles(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sleeper = root / "sleeper"
            sleeper.write_text("#!/bin/sh\necho $$ > pid; exec sleep 60\n")
            killed = root / "killed"
            # It dies as the kernel kills a compiler, once the other one runs.
            killed.write_text("#!/bin/sh\nwhile [ ! -s pid ]; do sleep 0.01; done; kill -9 $$\n")
            for script in (sleeper, killed):
                script.chmod(0o755)
            native = next(cell for cell in self.build(root) if cell.configuration["id"] == "ghc-native-O2")
            cells = [replace(native, compile_command=[str(script)], compile_cwd=root) for script in (sleeper, killed, sleeper)]
            started = time.monotonic()
            with self.assertRaises(MachineFault):
                compile_cells(cells, root, 60, jobs=2)
            self.assertLess(time.monotonic() - started, 30)
            with self.assertRaises(ProcessLookupError):
                os.kill(int((root / "pid").read_text()), 0)

    def test_the_threads_of_all_compiles_share_the_cores(self):
        with patch("aihc_bench.runner.os.cpu_count", return_value=12):
            self.assertEqual(compile_parallelism(3, 100), (3, 4))
            self.assertEqual(compile_parallelism(5, 100), (5, 2))
            # One program gets every core, whatever the machine could take.
            self.assertEqual(compile_parallelism(0, 1), (1, 12))
            self.assertEqual(compile_parallelism(50, 100), (50, 1))
        self.config["configurations"] = [aihc_configuration("native", compile=["aihc", "+RTS", "-N{threads}", "-RTS"])]
        with tempfile.TemporaryDirectory() as directory:
            (cell,) = self.build(Path(directory), threads=4)
        self.assertIn("-N4", cell.compile_command)

    def test_a_compiler_that_does_not_lock_its_downloads_gets_a_cache_per_compile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worktree = root / "worktree"
            caches = release_cache_directory(root, worktree)
            self.assertIsNotNone(caches)
            index = root / "home" / "aihc" / "hackage-index"
            index.mkdir(parents=True)
            (index / "index.txt").write_text("the index")
            cells = self.build(root)
            together = threading.Barrier(2, timeout=10)
            used = []

            def fake_compile(command, cwd, timeout, environment=None):
                if command[0] == "aihc":
                    cache = Path(environment["XDG_CACHE_HOME"])
                    self.assertEqual((cache / "aihc" / "hackage-index" / "index.txt").read_text(), "the index")
                    used.append(cache.name)
                    if len(used) <= 2:
                        together.wait()
                        self.assertEqual(set(used[:2]), {"0", "1"})
                elif command[0] == "/toolchains/bin/ghc-9.14.1":
                    self.assertNotIn("XDG_CACHE_HOME", environment)
                return self._write_artifact(command)

            with patch.dict(os.environ, {"XDG_CACHE_HOME": str(root / "home")}), patch("aihc_bench.runner.run_command", side_effect=fake_compile):
                compiled = compile_cells(cells, root, 30, jobs=2, release_caches=caches)
            self.assertEqual({outcome["status"] for _, outcome in compiled}, {"compiled"})
            self.assertEqual(set(used), {"0", "1"})
            (worktree / RELEASE_LOCK_MODULE).parent.mkdir(parents=True)
            (worktree / RELEASE_LOCK_MODULE).touch()
            self.assertIsNone(release_cache_directory(root, worktree))

    def test_strip_tool_follows_the_artifact_kind(self):
        native, temporary = strip_command(Path("/a/program"))
        self.assertEqual(native, ["llvm-strip", "/a/program"])
        self.assertIsNone(temporary)
        wasm, temporary = strip_command(Path("/a/program.wasm"))
        self.assertEqual(wasm[:3], ["wasm-tools", "strip", "--all"])
        self.assertEqual(temporary, Path("/a/program.wasm.stripped"))

    def test_wasm_artifacts_are_stripped_through_a_temporary_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cells = [cell for cell in self.build(root) if cell.configuration["id"] == "aihc-wasm-O2"]

            def fake_compile(command, cwd, timeout, environment=None):
                if command[0] == "wasm-tools":
                    self.assertEqual(command[:3], ["wasm-tools", "strip", "--all"])
                    Path(command[-1]).write_bytes(b"small")
                elif command[0] == "wasmtime":
                    Path(command[command.index("-o") + 1]).write_bytes(b"machine code")
                else:
                    Path(command[command.index("-o") + 1], "example.wasm").write_bytes(b"large module")
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch("aihc_bench.runner.run_command", side_effect=fake_compile):
                (cell, outcome), = compile_cells(cells, root, 30)
            self.assertEqual(outcome["status"], "compiled")
            # The size is that of the stripped Wasm, not of the machine code.
            self.assertEqual(outcome["artifact_bytes"], 5)
            self.assertEqual(cell.artifact.read_bytes(), b"small")
            self.assertFalse(cell.artifact.with_name("example.wasm.stripped").exists())

    def test_wasm_artifacts_are_precompiled_after_the_strip(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cells = [cell for cell in self.build(root) if cell.configuration["id"] == "aihc-wasm-O2"]
            (cell,) = cells
            self.assertEqual(cell.precompiled, cell.artifact.with_name("example.cwasm"))
            self.assertEqual(cell.precompile_command, ["wasmtime", "compile", "-o", str(cell.precompiled), str(cell.artifact)])
            self.assertEqual(cell.run_command[-1], str(cell.precompiled))
            # A stale precompiled file from an earlier run must not survive.
            cell.precompiled.parent.mkdir(parents=True)
            cell.precompiled.write_bytes(b"stale")
            commands = []

            def fake_compile(command, cwd, timeout, environment=None):
                commands.append(command[0])
                if command[0] == "wasm-tools":
                    Path(command[-1]).write_bytes(b"small")
                elif command[0] == "wasmtime":
                    self.assertFalse(cell.precompiled.exists())
                    self.assertEqual(cell.artifact.read_bytes(), b"small", "precompiled before stripping")
                    Path(command[command.index("-o") + 1]).write_bytes(b"machine code")
                else:
                    Path(command[command.index("-o") + 1], "example.wasm").write_bytes(b"large module")
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch("aihc_bench.runner.run_command", side_effect=fake_compile):
                (_, outcome), = compile_cells(cells, root, 30)
            self.assertEqual(commands, ["aihc", "wasm-tools", "wasmtime"])
            self.assertEqual(outcome["status"], "compiled")
            self.assertTrue(outcome["precompiled"])
            self.assertEqual(cell.precompiled.read_bytes(), b"machine code")

    def test_native_cells_have_no_precompile_step(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cells = {cell.configuration["id"]: cell for cell in self.build(root)}
            for identifier in ("aihc-native-O2", "ghc-native-O2"):
                self.assertIsNone(cells[identifier].precompiled)
                self.assertIsNone(cells[identifier].precompile_command)
                self.assertEqual(cells[identifier].run_command[0], str(cells[identifier].artifact))

    def test_precompile_failure_fails_the_compile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cells = [cell for cell in self.build(root) if cell.configuration["id"] == "aihc-wasm-O2"]

            def fake_compile(command, cwd, timeout, environment=None):
                if command[0] == "wasm-tools":
                    Path(command[-1]).write_bytes(b"small")
                elif command[0] == "wasmtime":
                    return subprocess.CompletedProcess(command, 1, "", "unsupported feature")
                else:
                    Path(command[command.index("-o") + 1], "example.wasm").write_bytes(b"large module")
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch("aihc_bench.runner.run_command", side_effect=fake_compile):
                (_, outcome), = compile_cells(cells, root, 30)
            self.assertEqual(outcome["status"], "compile_failed")
            self.assertIn("unsupported feature", outcome["stderr"])

            def silent(command, cwd, timeout, environment=None):
                if command[0] == "wasm-tools":
                    Path(command[-1]).write_bytes(b"small")
                elif command[0] != "wasmtime":
                    Path(command[command.index("-o") + 1], "example.wasm").write_bytes(b"large module")
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch("aihc_bench.runner.run_command", side_effect=silent):
                (_, outcome), = compile_cells(cells, root, 30)
            self.assertEqual(outcome["status"], "compile_failed")
            self.assertIn("did not write", outcome["stderr"])

    def test_a_benchmark_compile_timeout_overrides_the_default(self):
        self.config["benchmarks"][0]["compile_timeout_seconds"] = 1800
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cells = [cell for cell in self.build(root) if cell.configuration["id"] == "ghc-native-O2"]
            timeouts = []

            def time_out(command, cwd, timeout, environment=None):
                timeouts.append(timeout)
                raise subprocess.TimeoutExpired(command, timeout)

            with patch("aihc_bench.runner.run_command", side_effect=time_out):
                (_, outcome), = compile_cells(cells, root, 30)
            self.assertEqual(timeouts, [1800.0])
            self.assertEqual(outcome["status"], "compile_timed_out")
            self.assertIn("1800 seconds", outcome["stderr"])

    def test_strip_failure_fails_the_compile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cells = [cell for cell in self.build(root) if cell.configuration["id"] == "ghc-native-O2"]

            def fake_compile(command, cwd, timeout, environment=None):
                if command[0] == "llvm-strip":
                    return subprocess.CompletedProcess(command, 1, "", "not an object file")
                Path(command[-1]).write_bytes(b"binary")
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch("aihc_bench.runner.run_command", side_effect=fake_compile):
                (_, outcome), = compile_cells(cells, root, 30)
            self.assertEqual(outcome["status"], "compile_failed")
            self.assertIn("llvm-strip", outcome["stderr"])
            self.assertIn("not an object file", outcome["stderr"])

    def test_a_compiler_killed_by_the_kernel_is_a_machine_fault(self):
        """Nothing a compiler does ends in SIGKILL; worker-m1's did, 24 times a commit."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cells = [cell for cell in self.build(root) if cell.configuration["id"] == "aihc-native-O2"]
            with patch("aihc_bench.runner.run_command", return_value=subprocess.CompletedProcess([], -9, "", "")):
                with self.assertRaises(MachineFault) as raised:
                    compile_cells(cells, root, 30)
        self.assertIn("aihc-native-O2", str(raised.exception))

    def test_a_compiler_that_crashes_is_still_a_compile_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cells = [cell for cell in self.build(root) if cell.configuration["id"] == "aihc-native-O2"]
            with patch("aihc_bench.runner.run_command", return_value=subprocess.CompletedProcess([], -11, "", "")):
                (_, outcome), = compile_cells(cells, root, 30)
        self.assertEqual(outcome["status"], "compile_failed")
        self.assertEqual(outcome["exit_code"], -11)

    def test_code_signatures_are_checked_around_the_strip(self):
        """A bad signature from the compiler is its result; one after stripping is the machine's."""

        def fake_compile(command, cwd, timeout, environment=None):
            if command[0] != "llvm-strip":
                Path(command[-1]).write_bytes(b"binary")
            return subprocess.CompletedProcess(command, 0, "", "")

        bad = {"/a/program": "invalid signature (code or signature have been modified)"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cells = [cell for cell in self.build(root) if cell.configuration["id"] == "ghc-native-O2"]
            with (
                patch("aihc_bench.runner.run_command", side_effect=fake_compile),
                patch("aihc_bench.runner.signature_failures", side_effect=[bad]),
            ):
                (_, outcome), = compile_cells(cells, root, 30)
            self.assertEqual(outcome["status"], "compile_failed")
            self.assertIn("invalid code signature", outcome["stderr"])
            with (
                patch("aihc_bench.runner.run_command", side_effect=fake_compile),
                patch("aihc_bench.runner.signature_failures", side_effect=[{}, bad]),
                self.assertRaises(MachineFault),
            ):
                compile_cells(cells, root, 30)

    def test_setup_killed_by_the_kernel_is_a_machine_fault(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worktree = _core_libs(root / "worktree", ["aihc-base", "aihc-rts"])
            with (
                patch("aihc_bench.runner.run_command", return_value=subprocess.CompletedProcess([], -9, "", "")),
                self.assertRaises(MachineFault),
            ):
                _prepare_aihc_store(self.config, "test-platform", worktree, root, root / "store", 30, compiler=COMPILER.program)

    def test_compile_commands_run_the_built_compiler(self):
        config = {
            **self.config,
            "configurations": [aihc_configuration("native", compile=["{aihc}", "build", "{source}", "-o", "{artifact_dir}"])],
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "example.hs").write_text("main = putStrLn \"ok\"\n")
            (cell,) = build_cells(
                config, "test-platform", {"sha": "abc123"}, root / "worktree", root, {"example": "e"}, compiler=COMPILER.program
            )
        self.assertEqual(cell.compile_command[:2], [str(COMPILER.program), "build"])

    def test_every_core_library_is_installed_ahead_of_the_compiles(self):
        """AIHC's core libraries are the compiler's own, as base and the
        other wired-in packages are GHC's. Every benchmark needs them, so
        compiles that start together would each build them. Preparing
        aihc-base alone leaves out aihc-internal and aihc-template-haskell,
        which a benchmark reaches through bytestring."""
        completed = subprocess.CompletedProcess([], 0, "", "")
        config = load_config(REPO_ROOT / "benchmark.json")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worktree = root / "worktree"
            names = ["aihc-base", "aihc-internal", "aihc-prim", "aihc-rts", "aihc-template-haskell"]
            _core_libs(worktree, names)
            with patch("aihc_bench.runner.run_command", return_value=completed) as run:
                _prepare_aihc_store(config, "aarch64-darwin", worktree, REPO_ROOT, root / "store", 30, compiler=COMPILER.program)
        installed = {command[2] for command in (call.args[0] for call in run.call_args_list) if "install" in command}
        self.assertEqual(installed, {str(worktree / "core-libs" / name) for name in names})



class RunCommitFaultTests(unittest.TestCase):
    """What the machine gets wrong is never recorded; what the commit gets wrong is."""

    commit = {"sha": "c" * 40, "ordinal": 1, "committed_at": "2026-10-02T00:00:00Z", "subject": "s"}
    config = {"measurement": {"compile_timeout_seconds": 30}, "setup_timeout_seconds": 30, "aihc_compiler_marker": "bin/aihc/aihc.cabal", "configurations": []}

    def run_commit(self, directory, **patches):
        database = Database(Path(directory) / "state.sqlite3")
        database.replace_commits([self.commit])
        defaults = {
            "hold_hackage_index": None,
            "hackage_index_identity": None,
            "path_exists": True,
            "pin_runner_environment": [],
            "create_worktree": None,
            "remove_worktree": None,
        }
        stack = []
        for name, value in {**defaults, **patches}.items():
            if isinstance(value, BaseException):
                stack.append(patch(f"aihc_bench.runner.{name}", side_effect=value))
            else:
                stack.append(patch(f"aihc_bench.runner.{name}", return_value=value))
        for item in stack:
            item.start()
        try:
            return database, lambda: run_commit(
                database=database,
                config=self.config,
                experiments={"example": "example-experiment"},
                suite="suite",
                platform_id="test-platform",
                machine={"machine_id": "m"},
                commit=self.commit,
                aihc_repository=Path(directory) / "repo",
                root=Path(directory),
            )
        finally:
            self.addCleanup(lambda: [item.stop() for item in stack])

    def test_a_machine_fault_leaves_the_commit_to_be_measured_again(self):
        for name in ("pin_runner_environment", "build_compiler"):
            with self.subTest(fault_in=name), tempfile.TemporaryDirectory() as directory:
                database, run = self.run_commit(directory, **{name: MachineFault("store path collected")})
                with self.assertRaises(MachineFault):
                    run()
                self.assertEqual(database.terminal_attempts("example-experiment", "test-platform"), [])
                database.close()

    def test_a_compiler_that_does_not_build_is_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            database, run = self.run_commit(directory, build_compiler=CompilerDoesNotBuild("type error in Main.hs"))
            (envelope,) = run()
            self.assertEqual(envelope["unavailable_reason"], "build_failed")
            (attempt,) = database.terminal_attempts("example-experiment", "test-platform")
            self.assertEqual(attempt["detail"], "type error in Main.hs")
            database.close()

    def test_the_store_and_the_cells_know_whether_the_compiler_has_a_dependency_level(self):
        with tempfile.TemporaryDirectory() as directory:
            database, run = self.run_commit(
                directory, build_compiler=replace(COMPILER, dependency_level=True), wasm_environment_for_commit={}, compile_parallelism=(1, 1),
                _prepare_aihc_store={}, build_cells=MachineFault("the end of this test"),
            )
            with self.assertRaisesRegex(MachineFault, "the end of this test"):
                run()
            for step in (runner._prepare_aihc_store, runner.build_cells):
                self.assertIs(step.call_args.kwargs["dependency_level"], True)
            database.close()


class HackageIndexWarmingTests(unittest.TestCase):
    """A measured commit must never refresh AIHC's Hackage index itself.

    The refresh runs the measured compiler's own code, so a commit from before
    ai-haskell-compiler/aihc#2057 heap-overflows on it. Whether a historical
    commit built would otherwise depend on how old the cache happened to be
    when it was scheduled, and a failure is terminal until ``forget``.
    """

    config = {
        "aihc_ref": "origin/main",
        "platforms": {"test-platform": {"aihc_native_target": "test-native"}},
    }

    def test_holding_the_index_keeps_a_long_run_on_one_hackage(self):
        """AIHC refetches a day-old index. A sweep runs for days, so without
        this the commits measured after the refresh resolve against a
        different Hackage than the ones before it, inside one series."""
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            table = cache / "index.txt"
            table.write_text("a 1.0 entry\n", encoding="utf-8")
            (cache / "01-index.tar").write_bytes(b"tar")
            stale = time.time() - 40 * 60 * 60
            os.utime(table, (stale, stale))
            with patch("aihc_bench.runner.hackage_index_cache", return_value=table):
                hold_hackage_index()
            self.assertLess(time.time() - table.stat().st_mtime, 60)

    def test_holding_an_incomplete_index_does_nothing(self):
        """Without the tarball AIHC treats the cache as incomplete and
        refetches whatever the table's timestamp says, so touching the table
        would only hide that the cache needs rebuilding."""
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            table = cache / "index.txt"
            table.write_text("a 1.0 entry\n", encoding="utf-8")
            stale = time.time() - 40 * 60 * 60
            os.utime(table, (stale, stale))
            with patch("aihc_bench.runner.hackage_index_cache", return_value=table):
                hold_hackage_index()
            self.assertGreater(time.time() - table.stat().st_mtime, 30 * 60 * 60)

    def test_the_index_identity_changes_with_the_index(self):
        """Two machines resolving against different indexes published numbers
        that looked comparable, because a result said nothing about which
        Hackage chose its versions."""
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            derived = cache / "index.txt"
            derived.write_text("a 1.0\n", encoding="utf-8")
            with patch("aihc_bench.runner.hackage_index_cache", return_value=derived):
                first = hackage_index_identity()
                derived.write_text("a 1.1\n", encoding="utf-8")
                second = hackage_index_identity()
            self.assertIsNotNone(first)
            self.assertNotEqual(first["sha256"], second["sha256"])

    def test_the_index_identity_is_absent_without_a_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            derived = Path(directory) / "index.txt"
            with patch("aihc_bench.runner.hackage_index_cache", return_value=derived):
                self.assertIsNone(hackage_index_identity())

    def test_a_fresh_index_is_left_alone(self):
        with tempfile.TemporaryDirectory() as directory:
            derived = Path(directory) / "index.txt"
            derived.write_text("a 1.0\n", encoding="utf-8")
            (Path(directory) / "01-index.tar").write_bytes(b"tar")
            with (
                patch("aihc_bench.runner.hackage_index_cache", return_value=derived),
                patch("aihc_bench.runner.run_command") as run,
            ):
                self.assertIsNone(warm_hackage_index(self.config, "test-platform", Path("/repo"), Path("/root"), 30))
            run.assert_not_called()

    def test_warming_fetches_before_resolving_the_ref(self):
        """aihc_ref resolves against the local clone.

        A clone last fetched before the fix landed resolves to a compiler that
        still retains the tarball, so warming would build the very compiler it
        exists to keep away from the refresh -- which is exactly what happened
        on worker-desktop.
        """
        with tempfile.TemporaryDirectory() as directory:
            derived = Path(directory) / "absent.txt"
            order = []
            with (
                patch("aihc_bench.runner.hackage_index_cache", return_value=derived),
                patch("aihc_bench.runner.fetch", side_effect=lambda r: order.append("fetch")),
                patch("aihc_bench.runner.rev_parse", side_effect=lambda r, ref: order.append("resolve") or "f" * 40),
                patch("aihc_bench.runner.create_worktree"),
                patch("aihc_bench.runner.remove_worktree"),
                patch("aihc_bench.runner.build_compiler", return_value=COMPILER),
                patch("aihc_bench.runner.run_command", return_value=subprocess.CompletedProcess([], 0, "", "")),
            ):
                warm_hackage_index(self.config, "test-platform", Path("/repo"), Path(directory) / "root", 30)
            self.assertEqual(order, ["fetch", "resolve"])

    def test_warming_survives_a_fetch_failure(self):
        """The ref already in the clone is still the best available."""
        with tempfile.TemporaryDirectory() as directory:
            derived = Path(directory) / "absent.txt"
            with (
                patch("aihc_bench.runner.hackage_index_cache", return_value=derived),
                patch("aihc_bench.runner.fetch", side_effect=GitError("no network")),
                patch("aihc_bench.runner.rev_parse", return_value="f" * 40),
                patch("aihc_bench.runner.create_worktree"),
                patch("aihc_bench.runner.remove_worktree"),
                patch("aihc_bench.runner.build_compiler", return_value=COMPILER),
                patch("aihc_bench.runner.run_command", return_value=subprocess.CompletedProcess([], 0, "", "")) as run,
            ):
                self.assertIsNone(
                    warm_hackage_index(self.config, "test-platform", Path("/repo"), Path(directory) / "root", 30)
                )
            run.assert_called_once()

    def test_a_held_table_does_not_hide_an_old_tarball(self):
        """hold_hackage_index touches the table on every commit, so the
        table's time says when the last run was, not how old the index is.
        Judged by the table, one worker's index stayed at 2026-09-18 for three
        weeks while doctor called it an hour old; the compiler, which also
        reads the table's time, must be shown the real age or it refreshes
        nothing either."""
        with tempfile.TemporaryDirectory() as directory:
            derived = Path(directory) / "index.txt"
            derived.write_text("a 1.0\n", encoding="utf-8")
            tarball = Path(directory) / "01-index.tar"
            tarball.write_bytes(b"tar")
            old = time.time() - INDEX_WARM_AGE_SECONDS - 60
            os.utime(tarball, (old, old))
            with (
                patch("aihc_bench.runner.hackage_index_cache", return_value=derived),
                patch("aihc_bench.runner.fetch"),
                patch("aihc_bench.runner.rev_parse", return_value="f" * 40),
                patch("aihc_bench.runner.create_worktree"),
                patch("aihc_bench.runner.remove_worktree"),
                patch("aihc_bench.runner.build_compiler", return_value=COMPILER),
                patch(
                    "aihc_bench.runner.run_command",
                    return_value=subprocess.CompletedProcess([], 0, "", ""),
                ) as run,
            ):
                self.assertIsNone(warm_hackage_index(self.config, "test-platform", Path("/repo"), Path(directory) / "root", 30))
            run.assert_called_once()
            self.assertGreater(time.time() - derived.stat().st_mtime, 365 * 24 * 60 * 60)

    def test_a_stale_index_is_refreshed_with_the_current_compiler(self):
        with tempfile.TemporaryDirectory() as directory:
            derived = Path(directory) / "index.txt"
            derived.write_text("a 1.0\n", encoding="utf-8")
            tarball = Path(directory) / "01-index.tar"
            tarball.write_bytes(b"tar")
            old = time.time() - INDEX_WARM_AGE_SECONDS - 60
            os.utime(tarball, (old, old))
            root = Path(directory) / "root"
            with (
                patch("aihc_bench.runner.hackage_index_cache", return_value=derived),
                patch("aihc_bench.runner.fetch"),
                patch("aihc_bench.runner.rev_parse", return_value="f" * 40),
                patch("aihc_bench.runner.create_worktree"),
                patch("aihc_bench.runner.remove_worktree") as remove,
                patch("aihc_bench.runner.build_compiler", return_value=COMPILER),
                patch(
                    "aihc_bench.runner.run_command",
                    return_value=subprocess.CompletedProcess([], 0, "", ""),
                ) as run,
            ):
                self.assertIsNone(warm_hackage_index(self.config, "test-platform", Path("/repo"), root, 30))
            command = run.call_args.args[0]
            self.assertEqual(command[:3], [str(COMPILER.program), "install", "bytestring"])
            self.assertIn("--target", command)
            self.assertEqual(command[command.index("--target") + 1], "test-native")
            # The worktree is cleaned up even on the happy path.
            remove.assert_called_once()

    def test_a_missing_index_is_fetched(self):
        with tempfile.TemporaryDirectory() as directory:
            derived = Path(directory) / "absent.txt"
            with (
                patch("aihc_bench.runner.hackage_index_cache", return_value=derived),
                patch("aihc_bench.runner.fetch"),
                patch("aihc_bench.runner.rev_parse", return_value="f" * 40),
                patch("aihc_bench.runner.create_worktree"),
                patch("aihc_bench.runner.remove_worktree"),
                patch("aihc_bench.runner.build_compiler", return_value=COMPILER),
                patch("aihc_bench.runner.run_command", return_value=subprocess.CompletedProcess([], 0, "", "")) as run,
            ):
                self.assertIsNone(
                    warm_hackage_index(self.config, "test-platform", Path("/repo"), Path(directory) / "root", 30)
                )
            run.assert_called_once()

    def test_a_failed_warming_is_reported_not_fatal(self):
        with tempfile.TemporaryDirectory() as directory:
            derived = Path(directory) / "absent.txt"
            with (
                patch("aihc_bench.runner.hackage_index_cache", return_value=derived),
                patch("aihc_bench.runner.fetch"),
                patch("aihc_bench.runner.rev_parse", return_value="f" * 40),
                patch("aihc_bench.runner.create_worktree"),
                patch("aihc_bench.runner.remove_worktree") as remove,
                patch("aihc_bench.runner.build_compiler", return_value=COMPILER),
                patch("aihc_bench.runner.run_command", return_value=subprocess.CompletedProcess([], 1, "", "boom")),
            ):
                self.assertEqual(
                    warm_hackage_index(self.config, "test-platform", Path("/repo"), Path(directory) / "root", 30),
                    "boom",
                )
            remove.assert_called_once()

    def test_the_cache_path_follows_xdg(self):
        with patch.dict(os.environ, {"XDG_CACHE_HOME": "/xdg"}):
            self.assertEqual(hackage_index_cache(), Path("/xdg/aihc/hackage-index/index.txt"))


if __name__ == "__main__":
    unittest.main()


class BaselineTests(unittest.TestCase):
    """Every AIHC number is a ratio against GHC.

    A commit measured without a baseline is not a partial result but a useless
    one, and recording it as available hides a broken machine behind a
    benchmark that merely looks empty -- one M1 published seventeen commits of
    AIHC-only results that way.
    """

    def _pair(self, benchmark, configuration, status, **extra):
        cell = SimpleNamespace(benchmark={"id": benchmark}, configuration=configuration)
        return (cell, {"status": status, **extra})

    BASELINE = {"id": "ghc-9.14.1-native-O2", "baseline": True}
    OTHER_BASELINE = {"id": "ghc-9.14.1-wasm-O2", "baseline": True}
    # Every configured GHC configuration is a baseline, so this one is
    # hypothetical: it guards the branch, not a configuration that exists.
    NOT_BASELINE = {"id": "ghc-9.14.1-native-O2-unblessed"}
    AIHC = {"id": "aihc-native-semispace-O2"}

    def test_a_compiled_baseline_is_enough(self):
        compiled = [self._pair("example", self.BASELINE, "compiled")]
        require_baseline(compiled, ["example"])

    def test_one_baseline_surviving_is_enough(self):
        """A single broken backend is a partial result, not a useless one."""
        compiled = [
            self._pair("example", self.BASELINE, "compiled"),
            self._pair("example", self.OTHER_BASELINE, "compile_failed", stderr="wasm-ld missing"),
        ]
        require_baseline(compiled, ["example"])

    def test_every_baseline_failing_stops_the_run(self):
        compiled = [
            self._pair("example", self.BASELINE, "compile_failed", stderr="ghc-pkg ... not found\nsecond line"),
            self._pair("example", self.AIHC, "compiled"),
        ]
        with self.assertRaises(MissingBaseline) as raised:
            require_baseline(compiled, ["example"])
        message = str(raised.exception)
        self.assertIn("example", message)
        self.assertIn("ghc-9.14.1-native-O2", message)
        self.assertIn("ghc-pkg", message)
        self.assertNotIn("second line", message)

    def test_the_compile_failure_is_reported_over_an_excluded_backend(self):
        """Unavailable cells are recorded before any compile runs. Reporting
        the first outcome with a reason blamed MicroHs's excluded Wasm backend
        for a stop caused by GHC failing on a stale cabal index, on two
        workers, and sent people to fix the wrong thing."""
        compiled = [
            self._pair("example", {"id": "ghc-9.14.1-wasm-O2", "baseline": True}, "unavailable", reason="unsupported_backend"),
            self._pair("example", self.BASELINE, "compile_failed", stderr="Error: [Cabal-7159]\nLatest known index-state is older"),
        ]
        with self.assertRaises(MissingBaseline) as raised:
            require_baseline(compiled, ["example"])
        message = str(raised.exception)
        self.assertIn("ghc-9.14.1-native-O2: Error: [Cabal-7159]", message)
        self.assertNotIn("unsupported_backend", message)

    def test_a_non_baseline_ghc_does_not_substitute(self):
        """Ratios are computed against the baseline, not any GHC at all.

        No unblessed GHC configuration is configured today, so this guards
        the branch against one being added without `baseline: true`.
        """
        compiled = [
            self._pair("example", self.BASELINE, "compile_failed", stderr="boom"),
            self._pair("example", self.NOT_BASELINE, "compiled"),
        ]
        with self.assertRaises(MissingBaseline):
            require_baseline(compiled, ["example"])

    def test_a_benchmark_with_no_baseline_cells_stops_the_run(self):
        compiled = [self._pair("example", self.AIHC, "compiled")]
        with self.assertRaises(MissingBaseline) as raised:
            require_baseline(compiled, ["example"])
        self.assertIn("no baseline configuration ran", str(raised.exception))

    def test_each_benchmark_is_checked(self):
        """snappy-roundtrip served no GHC series for two days while the other
        benchmarks on the same machine were fine."""
        compiled = [
            self._pair("fine", self.BASELINE, "compiled"),
            self._pair("broken", self.BASELINE, "compile_failed", stderr="unknown package: snappy-hs"),
        ]
        require_baseline(compiled, ["fine"])
        with self.assertRaises(MissingBaseline) as raised:
            require_baseline(compiled, ["fine", "broken"])
        self.assertIn("broken", str(raised.exception))


class BaselineReuseTests(unittest.TestCase):
    """A GHC configuration's inputs are the benchmark, the toolchain and the
    machine -- never the AIHC commit under test. Measuring it again for every
    AIHC commit re-derives a number that cannot have moved."""

    EXPERIMENTS = {"example": "example-v1-abc"}
    ENVIRONMENT = {"id": "test-platform-aaaa"}

    @staticmethod
    def _recently(hours_ago=1.0):
        """A timestamp relative to now.

        A fixed one passes only until the reuse window slides past it: these
        tests were written with 2026-09-19T12:00:00 and began failing a day
        later, when the then twenty-four hour window no longer reached it.
        """
        return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - hours_ago * 3600))

    def _database(self, entries, environment_id="test-platform-aaaa", finished_at=None):
        finished_at = finished_at or self._recently()
        class Stub:
            def results_measured_since(self, experiment_id, platform_id, wanted_id, since):
                if wanted_id != environment_id or finished_at < since:
                    return []
                return [dict(entry, _measured_at=finished_at, _measured_for="cafe" * 10) for entry in entries]

        return Stub()

    def _ghc(self, configuration="ghc-9.14.1-native-O2", status="measured"):
        return {
            "benchmark": "example",
            "configuration": configuration,
            "compiler_family": "ghc",
            "baseline": True,
            "compile": {"status": "compiled", "artifact_bytes": 3_000},
            "measurement": {"status": status, "metrics": [{"metric": name} for name in sorted(INVOCATION_METRIC_NAMES)]},
        }

    def test_a_baseline_without_a_current_metric_is_not_reused(self):
        """Measured before instruction counts were recorded, it would leave their ratios empty."""
        entry = self._ghc()
        entry["measurement"]["metrics"] = [metric for metric in entry["measurement"]["metrics"] if metric["metric"] != "instructions"]
        database = self._database([entry])
        self.assertEqual(reusable_baselines(database, {}, self.EXPERIMENTS, "test-platform", self.ENVIRONMENT), {})

    def test_a_recent_ghc_result_is_reused(self):
        database = self._database([self._ghc()])
        reusable = reusable_baselines(database, {}, self.EXPERIMENTS, "test-platform", self.ENVIRONMENT)
        self.assertEqual(list(reusable), [("example", "ghc-9.14.1-native-O2")])

    def test_aihc_is_never_reused(self):
        """Its compiler is the commit under test, which is the whole point."""
        aihc = dict(self._ghc(configuration="aihc-native-semispace-O2"), compiler_family="aihc")
        database = self._database([aihc])
        self.assertEqual(reusable_baselines(database, {}, self.EXPERIMENTS, "test-platform", self.ENVIRONMENT), {})

    def test_a_failed_result_is_not_reused(self):
        """A failure is a question about this machine now.

        The statuses here are the ones the runner really produces: a
        measurement ends measured (converged, nonconverged or budget before
        runs were a fixed count), and anything else
        names a failure. A fixture that invents "ok" passes against a
        predicate that never matches a real result.
        """
        for status in ("timed_out", "run_failed", "validation_failed", "unavailable"):
            with self.subTest(status=status):
                database = self._database([self._ghc(status=status)])
                self.assertEqual(
                    reusable_baselines(database, {}, self.EXPERIMENTS, "test-platform", self.ENVIRONMENT), {}
                )

    def test_every_completed_status_is_reusable(self):
        """Results recorded before runs were a fixed count still measured."""
        for status in ("measured", "converged", "nonconverged", "budget"):
            with self.subTest(status=status):
                database = self._database([self._ghc(status=status)])
                self.assertEqual(
                    len(reusable_baselines(database, {}, self.EXPERIMENTS, "test-platform", self.ENVIRONMENT)), 1
                )

    def test_another_environment_does_not_supply_a_baseline(self):
        database = self._database([self._ghc()], environment_id="other-environment")
        self.assertEqual(reusable_baselines(database, {}, self.EXPERIMENTS, "test-platform", self.ENVIRONMENT), {})

    def test_reuse_can_be_switched_off(self):
        database = self._database([self._ghc()])
        config = {"baseline_reuse_hours": 0}
        self.assertEqual(reusable_baselines(database, config, self.EXPERIMENTS, "test-platform", self.ENVIRONMENT), {})

    def test_a_result_older_than_the_window_is_measured_again(self):
        """The machine drifts even when the benchmark and toolchain do not."""
        database = self._database([self._ghc()], finished_at="2020-01-01T00:00:00")
        self.assertEqual(reusable_baselines(database, {}, self.EXPERIMENTS, "test-platform", self.ENVIRONMENT), {})

    def test_a_baseline_lasts_a_month(self):
        """A GHC baseline costs as much to compile as the AIHC side of a
        commit, and a daily window paid it again every day on every machine
        for a number whose inputs had not changed."""
        database = self._database([self._ghc()], finished_at=self._recently(hours_ago=20 * 24))
        self.assertEqual(len(reusable_baselines(database, {}, self.EXPERIMENTS, "test-platform", self.ENVIRONMENT)), 1)
        database = self._database([self._ghc()], finished_at=self._recently(hours_ago=40 * 24))
        self.assertEqual(reusable_baselines(database, {}, self.EXPERIMENTS, "test-platform", self.ENVIRONMENT), {})

    def test_a_reused_result_says_where_it_came_from(self):
        """Its run time is another moment's, so the entry has to say so."""
        entry = dict(self._ghc(), _measured_at="2026-09-19T12:00:00", _measured_for="f" * 40)
        result = reused_result(entry)
        self.assertEqual(result["reused_from"], {"commit_sha": "f" * 40, "measured_at": "2026-09-19T12:00:00"})
        self.assertNotIn("_measured_at", result)
        self.assertEqual(result["compile"]["artifact_bytes"], 3_000)

    def test_a_reused_baseline_satisfies_the_guard(self):
        """It compiled and ran on this machine, inside the window."""
        cell = SimpleNamespace(benchmark={"id": "example"}, configuration={"id": "aihc-native-semispace-O2"})
        compiled = [(cell, {"status": "compiled"})]
        require_baseline(compiled, ["example"], satisfied={"example"})

    def test_without_a_reused_baseline_the_guard_still_stops_the_run(self):
        cell = SimpleNamespace(benchmark={"id": "example"}, configuration={"id": "aihc-native-semispace-O2"})
        with self.assertRaises(MissingBaseline):
            require_baseline([(cell, {"status": "compiled"})], ["example"], satisfied=set())


class PhaseTimingTests(unittest.TestCase):
    """A commit's cost was visible per cell only, so building the compiler and
    preparing its stores -- which happen once per commit and can dominate it --
    left no trace."""

    def test_each_phase_is_timed_separately(self):
        phases = Phases()
        with phases.timing("compiler_build"):
            time.sleep(0.01)
        with phases.timing("measure"):
            pass
        record = phases.record()
        self.assertEqual(sorted(record["phases_ns"]), ["compiler_build", "measure"])
        self.assertGreater(record["phases_ns"]["compiler_build"], record["phases_ns"]["measure"])
        self.assertEqual(record["total_ns"], sum(record["phases_ns"].values()))

    def test_a_phase_entered_twice_accumulates(self):
        phases = Phases()
        for _ in range(2):
            with phases.timing("compile"):
                pass
        self.assertEqual(len(phases.elapsed_ns), 1)

    def test_a_failing_phase_is_still_timed(self):
        """A commit that dies in the compiler build is exactly the one whose
        cost needs explaining."""
        phases = Phases()
        with self.assertRaises(ValueError):
            with phases.timing("compiler_build"):
                raise ValueError("boom")
        self.assertIn("compiler_build", phases.elapsed_ns)


class CoreLibraryPreparationTests(unittest.TestCase):
    """GHC never rebuilds its wired-in closure for a benchmark, and AIHC's own
    lock marks the same set "source": "core". All of them are
    prepared, not only aihc-base."""

    def _worktree(self, root, names):
        core = Path(root) / "core-libs"
        core.mkdir(parents=True)
        for name in names:
            package = core / name
            package.mkdir()
            (package / f"{name}.cabal").write_text("name: " + name, encoding="utf-8")
        return Path(root)

    def test_every_core_library_is_prepared(self):
        with tempfile.TemporaryDirectory() as directory:
            worktree = self._worktree(
                directory, ["aihc-base", "aihc-internal", "aihc-prim", "aihc-rts", "aihc-template-haskell"]
            )
            names = [path.name for path in core_library_paths(worktree)]
            self.assertEqual(sorted(names[1:]), ["aihc-internal", "aihc-prim", "aihc-rts", "aihc-template-haskell"])

    def test_aihc_base_is_prepared_first(self):
        """Nothing on a target builds without it, so its failure is the one
        that makes the target unavailable."""
        with tempfile.TemporaryDirectory() as directory:
            worktree = self._worktree(directory, ["aihc-template-haskell", "aihc-base", "aihc-internal"])
            self.assertEqual(core_library_paths(worktree)[0].name, "aihc-base")

    def test_the_set_is_read_from_the_tree(self):
        """It moves with the compiler: aihc-rts became one of them in #2142."""
        with tempfile.TemporaryDirectory() as directory:
            worktree = self._worktree(directory, ["aihc-base", "aihc-future-library"])
            self.assertIn("aihc-future-library", [path.name for path in core_library_paths(worktree)])

    def test_a_directory_without_a_cabal_file_is_not_a_package(self):
        with tempfile.TemporaryDirectory() as directory:
            worktree = self._worktree(directory, ["aihc-base"])
            (worktree / "core-libs" / "scratch").mkdir()
            self.assertEqual([path.name for path in core_library_paths(worktree)], ["aihc-base"])

    def test_no_core_libs_directory_prepares_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(core_library_paths(Path(directory)), [])
class ContentionTests(unittest.TestCase):
    """Run time moves under contention, in a way that is
    indistinguishable afterwards from a change in the compiler. Both happened
    on these machines: a second sweep beside the continuous service, and a
    laptop measuring while other work compiled on it."""

    @staticmethod
    def _settled(loads):
        """Samples spaced over the part of the phase the verdict looks at."""
        return [(SETTLE_SECONDS + 10.0 * index, load) for index, load in enumerate(loads)]

    def test_an_idle_machine_says_nothing(self):
        self.assertIsNone(contention_note(self._settled([1.0, 0.9, 1.1])))
        self.assertIsNone(contention_note(self._settled([CONTENDED_LOAD] * 3)))

    def test_a_shared_machine_is_named_with_its_load(self):
        note = contention_note(self._settled([6.0, 6.2, 5.9]))
        self.assertIsNotNone(note)
        self.assertIn("6.0", note)
        self.assertIn("not idle", note)

    def test_a_platform_without_load_average_says_nothing(self):
        """Absent evidence is not evidence of contention."""
        self.assertIsNone(contention_note(None))
        self.assertIsNone(contention_note([]))

    def test_the_suites_own_compiling_does_not_count_as_contention(self):
        """The load average is a one-minute decaying mean and the phase before
        this one compiles on every core, so early samples measure the suite's
        own work. Judging them -- as the peak did, and then the median over
        the whole phase -- warned on 11 of the first 12 commits on a worker
        that ``ps`` showed running nothing else. This is that machine: an hour
        of compiling at load 8, then an idle measurement.
        """
        decaying = [(elapsed, 1.0 + 30.0 * math.exp(-elapsed / 60.0)) for elapsed in range(0, 300, 5)]
        self.assertIsNone(contention_note(decaying))

    def test_contention_lasting_the_whole_measurement_is_caught(self):
        """Something really sharing the machine is there throughout, so it is
        still there once the suite's own decay has gone."""
        shared = [(elapsed, 4.0 + 8.0 * math.exp(-elapsed / 60.0)) for elapsed in range(0, 300, 5)]
        self.assertIsNotNone(contention_note(shared))

    def test_a_measurement_too_short_to_settle_gives_no_verdict(self):
        """Under two time constants there is no sample the decay has left
        alone, and a guess either way is worse than silence."""
        self.assertIsNone(contention_note([(elapsed, 9.0) for elapsed in (0.0, 30.0, 60.0, 90.0)]))

    def test_an_even_number_of_samples_averages_the_middle_two(self):
        self.assertIsNone(contention_note(self._settled([1.0, 1.0, 3.0, 3.0])))
        self.assertIsNotNone(contention_note(self._settled([1.0, 3.0, 3.0, 3.0])))

    def test_measurement_records_the_load_it_saw_and_when(self):
        cell = SimpleNamespace(
            benchmark={"id": "example", "expected_stdout": "ok\n"},
            configuration={
                "id": "ghc-9.14.1-native-O2", "compiler_family": "ghc", "compiler_version": "9.14.1",
                "backend": "native", "gc": "ghc-rts", "optimization": "O2",
            },
            commit_sha="f" * 40, run_command=["true"], run_environment={}, stats_file=None,
            stats_format=None, build_dir=Path("/tmp"), artifact=Path("/tmp/x"), store_archive=None,
            run_cwd=None, output_file=None,
        )
        samples: list = []
        with patch("aihc_bench.runner.machine_load", return_value=4.5), patch(
            "aihc_bench.runner.measure", return_value={"status": "measured", "metrics": []}
        ):
            measure_cells([(cell, {"status": "compiled"})], Path("/tmp"), {
                "process_timeout_seconds": 1, "runs": 2
            }, samples)
        self.assertEqual([load for _, load in samples], [4.5])
        self.assertLess(samples[0][0], 1.0)


class FailureReportingTests(unittest.TestCase):
    """Taking the first line of stderr reported a deprecation warning as the
    reason a sweep stopped, while the error three lines below said the
    machine's Hackage index was too old to resolve the benchmark."""

    CABAL_STALE_INDEX = """Warning: Specifying an absolute path to the project file is deprecated. Use
--project-dir to set the project's directory.
Configuration is affected by cabal.project at '/tmp/build'.
Error: [Cabal-7159]
Latest known index-state for 'hackage.haskell.org' (2026-09-14T10:40:12Z) is older than the requested index-state (2026-09-17T04:58:45Z).
"""

    def test_the_error_is_reported_not_the_warning_above_it(self):
        self.assertEqual(first_meaningful_line(self.CABAL_STALE_INDEX), "Error: [Cabal-7159]")

    def test_resolver_preamble_is_skipped(self):
        text = "Resolving dependencies...\nError: [Cabal-7107]\nCould not resolve dependencies:\n"
        self.assertEqual(first_meaningful_line(text), "Error: [Cabal-7107]")

    def test_an_unrecognised_message_is_still_reported(self):
        """A message this does not recognise must not be swallowed."""
        self.assertEqual(first_meaningful_line("segmentation fault\nmore\n"), "segmentation fault")

    def test_all_noise_falls_back_to_the_first_line(self):
        self.assertEqual(first_meaningful_line("Warning: one\nWarning: two\n"), "Warning: one")

    def test_empty_output_is_empty(self):
        self.assertEqual(first_meaningful_line("   \n\n"), "")


class SilentBenchmarkTests(unittest.TestCase):
    """A benchmark whose cells all compile but none measure is invisible.

    Its run is recorded available -- the compiler worked -- and it carries no
    measurements, so the site has nothing to plot. aihc-cpp-stackage sat like
    that from the day it was added: every cell built and ran, every one failed
    validation against an expected tally that was wrong, and nothing said so.
    """

    def _cell(self, benchmark, status):
        return {"benchmark": benchmark, "configuration": f"{benchmark}-cfg-{status}", "measurement": {"status": status}}

    def test_a_benchmark_measuring_nothing_is_named_with_its_reasons(self):
        results = [self._cell("cpp", "validation_failed")] * 3 + [self._cell("cpp", "run_failed")]
        silent = unmeasured_benchmarks(results, ["cpp"])
        self.assertEqual(silent, {"cpp": {"validation_failed": 3, "run_failed": 1}})

    def test_one_measured_cell_is_enough_to_stay_quiet(self):
        """A partially broken benchmark still publishes, so it is visible and
        not this problem."""
        results = [self._cell("cpp", "validation_failed"), self._cell("cpp", "measured")]
        self.assertEqual(unmeasured_benchmarks(results, ["cpp"]), {})

    def test_every_completed_status_counts_as_measured(self):
        for status in ("measured", "converged", "nonconverged", "budget"):
            with self.subTest(status=status):
                self.assertEqual(unmeasured_benchmarks([self._cell("cpp", status)], ["cpp"]), {})

    def test_a_benchmark_with_no_cells_is_not_reported(self):
        """It was not measured this commit at all, which is inheritance or a
        benchmark filled in later, not silence."""
        self.assertEqual(unmeasured_benchmarks([], ["cpp"]), {})

    def test_other_benchmarks_are_judged_separately(self):
        results = [self._cell("cpp", "validation_failed"), self._cell("snappy", "measured")]
        self.assertEqual(sorted(unmeasured_benchmarks(results, ["cpp", "snappy"])), ["cpp"])


class RemoveCommitDataTests(unittest.TestCase):
    def test_removes_per_commit_data_and_keeps_shared_caches(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("aihc-stores", "artifacts", "stats", "gcroots", "wasi-sysroot-34.0"):
                (root / ".cache" / name / "x").mkdir(parents=True)
            remove_commit_data(root)
            self.assertEqual(
                sorted(path.name for path in (root / ".cache").iterdir()), ["gcroots", "wasi-sysroot-34.0"]
            )

    def test_missing_cache_is_fine(self):
        with tempfile.TemporaryDirectory() as directory:
            remove_commit_data(Path(directory))
