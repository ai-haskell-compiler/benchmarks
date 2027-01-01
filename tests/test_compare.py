import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aihc_bench.compare import (
    CompareError,
    Side,
    bootstrap_ratio,
    build_side_cells,
    format_report,
    measure_interleaved,
    prepare_side,
    run_compare,
    select_configuration,
    summarize,
)
from aihc_bench.database import Database
from aihc_bench.process import ProcessMeasurement
from aihc_bench.toolchain import Compiler
from aihc_bench.runner import build_cells, compile_cells


def configuration(identifier, family="aihc", profile="O2", backend="native"):
    return {
        "id": identifier,
        "compiler_family": family,
        "compiler_version": "commit" if family == "aihc" else "9.14.1",
        "backend": backend,
        "gc": "semispace",
        "optimization": profile,
        "aihc_target": "{aihc_native_target}",
        "runtime_stats": "aihc",
        "compile": ["compiler", "{source}", "--output", "{artifact}"],
        "run": ["{artifact}"],
    }


CONFIG = {
    "platforms": {"test-platform": {"aihc_native_target": "test-native"}},
    "measurement": {"process_timeout_seconds": 5, "compile_timeout_seconds": 5, "runs": 5},
    "setup_timeout_seconds": 5,
    "benchmarks": [
        {"id": "fib", "package": "fib", "source": "fib.hs", "expected_stdout": "ok\n"},
        {"id": "fact", "package": "fact", "source": "fact.hs", "expected_stdout": "ok\n"},
    ],
    "configurations": [
        configuration("aihc-native-O2"),
        configuration("aihc-native-O0", profile="O0"),
        configuration("ghc-native-O2", family="ghc"),
    ],
}


def sample(wall, stats=None):
    return ProcessMeasurement(command=[], wall_time_ns=wall, cpu_time_ns=wall - 5, peak_rss_bytes=1000, exit_code=0, stdout=b"ok\n", stderr=b"", timed_out=False, runtime_stats=stats)


class CompareTests(unittest.TestCase):
    def test_selection_defaults_to_aihc_and_filters(self):
        selected = select_configuration(CONFIG)
        self.assertEqual([item["id"] for item in selected["configurations"]], ["aihc-native-O2", "aihc-native-O0"])
        selected = select_configuration(CONFIG, benchmarks=["fib"], configurations=["ghc-native-O2"], profile="O2")
        self.assertEqual([item["id"] for item in selected["benchmarks"]], ["fib"])
        self.assertEqual([item["id"] for item in selected["configurations"]], ["ghc-native-O2"])
        with self.assertRaises(CompareError):
            select_configuration(CONFIG, benchmarks=["nope"])
        with self.assertRaises(CompareError):
            select_configuration(CONFIG, configurations=["ghc-native-O2"], profile="O0")

    def test_summary_reports_medians_ratio_and_interval(self):
        a = [{"wall_time_ns": value, "cpu_time_ns": value, "peak_rss_bytes": 10, "allocated_bytes": 100} for value in (100, 102, 98, 101, 99)]
        b = [{"wall_time_ns": value, "cpu_time_ns": value, "peak_rss_bytes": 10, "allocated_bytes": 90} for value in (80, 82, 78, 81, 79)]
        metrics = {metric["metric"]: metric for metric in summarize(a, b)}
        self.assertEqual(metrics["wall_time"]["a"], 100)
        self.assertEqual(metrics["wall_time"]["b"], 80)
        self.assertAlmostEqual(metrics["wall_time"]["ratio"], 0.8)
        self.assertTrue(metrics["wall_time"]["significant"])
        self.assertLess(metrics["wall_time"]["ci"][1], 1.0)
        self.assertAlmostEqual(metrics["allocated_bytes"]["ratio"], 0.9)
        self.assertIsNone(metrics["peak_heap"]["ratio"])
        self.assertFalse(summarize(a, a)[0]["significant"])

    def test_bootstrap_is_deterministic_and_bounded(self):
        first = bootstrap_ratio([10, 11, 12], [10, 11, 12], seed=1)
        second = bootstrap_ratio([10, 11, 12], [10, 11, 12], seed=1)
        self.assertEqual(first, second)
        self.assertLessEqual(first[0], 1.0)
        self.assertGreaterEqual(first[1], 1.0)

    def test_measurement_interleaves_sides_and_records_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("fib.hs", "fact.hs"):
                (root / name).write_text("main = putStrLn \"ok\"\n")
            selected = select_configuration(CONFIG, profile="O2")
            with patch.dict(os.environ, {"AIHC_BENCH_TOOLCHAINS": "/toolchains"}):
                sides = []
                for label in ("aaaa", "bbbb"):
                    cells = build_cells(selected, "test-platform", {"sha": label * 10}, root / label, root, {b["id"]: "compare" for b in selected["benchmarks"]})
                    sides.append([(cell, {"status": "compiled", "artifact_bytes": 1}) for cell in cells])
            sides[1][1] = (sides[1][1][0], {"status": "compile_failed", "stderr": "boom"})

            calls = []

            def invoke(command, cwd, timeout, environment_overrides=None, stats_file=None, stats_format=None):
                calls.append(command[0])
                wall = 100 if "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" in command[0] else 90
                return sample(wall, {"peak_heap_bytes": 5, "allocated_bytes": 7, "gc_count": 1, "gc_time_ns": 2})

            results = measure_interleaved((sides[0], sides[1]), selected, root, rounds=3, invoke=invoke, log=lambda _: None)

        by_key = {(entry["benchmark"], entry["configuration"]): entry for entry in results}
        fib = by_key[("fib", "aihc-native-O2")]
        self.assertEqual([side["status"] for side in fib["sides"]], ["ok", "ok"])
        self.assertEqual(len(fib["sides"][0]["samples"]), 3)
        wall = next(metric for metric in fib["metrics"] if metric["metric"] == "wall_time")
        self.assertAlmostEqual(wall["ratio"], 0.9)
        heap = next(metric for metric in fib["metrics"] if metric["metric"] == "peak_heap")
        self.assertEqual(heap["a"], 5)
        fact = by_key[("fact", "aihc-native-O2")]
        self.assertEqual(fact["sides"][1]["status"], "compile_failed")
        self.assertEqual(fact["sides"][0]["samples"], [])
        # one warm-up round plus three measured rounds, two sides each, one runnable cell
        self.assertEqual(len(calls), 8)
        self.assertNotEqual(calls[0], calls[1])
        self.assertEqual(calls[0], calls[2])

    def test_prepare_side_passes_root_and_store_to_store_preparation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "fib.hs").write_text("main = putStrLn \"ok\"\n")
            selected = select_configuration(CONFIG, benchmarks=["fib"], profile="O2")
            side = Side("old", "a" * 40, root / "wt-a", False)
            seen = {}

            def fake_prepare(config, platform_id, worktree, root_, store, timeout_seconds, compiler, **options):
                seen.update(root=root_, store=store, timeout=timeout_seconds, compiler=compiler)
                return {}

            def fake_compile(cells, root_, timeout, **options):
                return [(cell, {"status": "compiled", "artifact_bytes": 1}) for cell in cells]

            with (
                patch.dict(os.environ, {"AIHC_BENCH_TOOLCHAINS": "/toolchains"}),
                patch("aihc_bench.compare.build_compiler", return_value=Compiler(Path("/store/aihc/bin/aihc"), Path("/store/aihc"))),
                patch("aihc_bench.compare._prepare_aihc_store", side_effect=fake_prepare),
                patch("aihc_bench.compare.compile_cells", side_effect=fake_compile),
            ):
                prepare_side(side, selected, "test-platform", root, root, lambda _: None)
            self.assertIsInstance(seen["root"], Path)
            self.assertEqual(seen["root"], root)
            self.assertIsInstance(seen["store"], Path)
            self.assertEqual(seen["store"], root / ".cache" / "compare-stores" / ("a" * 40))
            self.assertIsInstance(seen["timeout"], float)
            self.assertEqual(seen["timeout"], 5.0)

    def test_a_side_starts_from_the_prepared_store_and_shares_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "fib.hs").write_text("main = putStrLn \"ok\"\n")
            selected = select_configuration(CONFIG, benchmarks=["fib"], profile="O2")
            side = Side("old", "a" * 40, root / "wt-a", False)
            store = root / ".cache" / "compare-stores" / ("a" * 40)
            # A dependency that an earlier comparison installed.
            store.mkdir(parents=True)
            (store / "dependency").write_text("old")
            contents = []

            def fake_prepare(config, platform_id, worktree, root_, store_, timeout_seconds, compiler, **options):
                store_.mkdir(parents=True, exist_ok=True)
                (store_ / "aihc-base").write_text("core")
                return {}

            def compiler(command, cwd, timeout, environment=None):
                contents.append(sorted(path.name for path in store.iterdir()))
                (store / "dependency").write_text("new")
                return subprocess.CompletedProcess(command, 1, "", "")

            with (
                patch.dict(os.environ, {"AIHC_BENCH_TOOLCHAINS": "/toolchains"}),
                patch("aihc_bench.compare.build_compiler", return_value=Compiler(Path("/store/aihc/bin/aihc"), Path("/store/aihc"))),
                patch("aihc_bench.compare._prepare_aihc_store", side_effect=fake_prepare),
            ):
                cells = build_side_cells(side, selected, "test-platform", root, lambda _: None)
            for _ in range(2):
                compile_cells(cells[:1], root, 5, run=compiler)
            self.assertEqual(contents, [["aihc-base"], ["aihc-base", "dependency"]])

    def test_the_two_sides_start_their_compilers_from_equally_long_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            executable = root / "nix-store" / "bin" / "aihc"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"\x7fELF")
            wrapper = root / "wrapper"
            wrapper.write_text(f'#!/bin/sh\nexport A=1\n\nexec {executable} +RTS -M4G -RTS "$@"\n')
            checkout = root / "a-developer-checkout"
            checkout.mkdir()
            subprocess.run(["git", "init", "-q", str(checkout)], check=True)
            (checkout / ".gitignore").write_text("build\n")
            (checkout / "build").write_text("ignored")
            (checkout / "library").write_text("not committed yet")
            selected = select_configuration(CONFIG, benchmarks=["fib"], profile="O2")
            sides = (
                Side("old", "a" * 40, root / ".cache" / "compare" / ("a" * 40), True),
                Side("worktree", None, checkout, False, compiler=executable),
            )
            with (
                patch.dict(os.environ, {"AIHC_BENCH_TOOLCHAINS": "/toolchains"}),
                patch("aihc_bench.compare.build_compiler", return_value=Compiler(wrapper, wrapper)),
                patch("aihc_bench.compare.takes_dependency_level", return_value=True),
                patch("aihc_bench.compare._prepare_aihc_store", return_value={}) as prepare,
            ):
                cells = [build_side_cells(side, selected, "test-platform", root, lambda _: None, isolated=True)[0] for side in sides]
            compilers = [call.kwargs["compiler"] for call in prepare.call_args_list]
            self.assertEqual([path.read_bytes() for path in compilers], [b"\x7fELF"] * 2)
            self.assertEqual(len(str(compilers[0])), len(str(compilers[1])))
            self.assertEqual(len(str(cells[0].compile_cwd)), len(str(cells[1].compile_cwd)))
            self.assertEqual(sorted(path.name for path in cells[1].compile_cwd.iterdir()), [".gitignore", "library"])

    def test_a_store_without_a_core_library_stops_the_score(self):
        def run(command, cwd, timeout, environment=None):
            failed = command[1] == "build"
            return subprocess.CompletedProcess(command, int(failed), "", "first line\nNo space left on device" if failed else "")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            executable = root / "aihc"
            executable.write_bytes(b"\x7fELF")
            core = root / "core"
            core.mkdir()
            selected = dict(select_configuration(CONFIG, benchmarks=["fib"], profile="O2"), _core_dir=str(core))
            side = Side("old", "a" * 40, root / "checkout", True, compiler=executable)
            with (
                patch.dict(os.environ, {"AIHC_BENCH_TOOLCHAINS": "/toolchains"}),
                patch("aihc_bench.compare.takes_dependency_level", return_value=True),
                patch("aihc_bench.runner.run_command", side_effect=run),
                self.assertRaisesRegex(CompareError, "No space left on device"),
            ):
                build_side_cells(side, selected, "test-platform", root, lambda _: None, isolated=True)

    def test_the_dependencies_have_the_level_of_the_profile_at_O0(self):
        """The default of aihc for the dependencies at -O0 is -O1. An older compiler refuses the option."""
        option = "--dependency-optimization=0"
        for profile, usage, expected in (("O0", "[--dependency-optimization LEVEL]", 1), ("O0", "[--store PATH]", 0), ("O2", "[--dependency-optimization LEVEL]", 0)):
            with self.subTest(profile=profile, usage=usage), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                executable = root / "aihc"
                executable.write_text(f"#!/bin/sh\necho 'Usage: aihc $1 {usage}'\n")
                executable.chmod(0o755)
                (root / "core").mkdir()
                (root / "checkout" / "core-libs" / "aihc-base").mkdir(parents=True)
                (root / "checkout" / "core-libs" / "aihc-base" / "aihc-base.cabal").touch()
                selected = dict(select_configuration(CONFIG, benchmarks=["fib"], profile=profile), _core_dir=str(root / "core"))
                side = Side("old", "a" * 40, root / "checkout", True, compiler=executable)
                with (
                    patch.dict(os.environ, {"AIHC_BENCH_TOOLCHAINS": "/toolchains"}),
                    patch("aihc_bench.runner.run_command", return_value=subprocess.CompletedProcess([], 0, "", "")) as run,
                ):
                    (cell,) = build_side_cells(side, selected, "test-platform", root, lambda _: None)
                commands = {command[1]: command for command in (call.args[0] for call in run.call_args_list)}
                # The level is a part of the key of a store entry, so the
                # commands that fill the store need the option too.
                self.assertEqual([commands[name].count(option) for name in ("install", "build")], [expected] * 2)
                self.assertEqual(cell.compile_command.count(option), expected)

    def test_prepare_side_gives_the_commit_wasm_sysroot_to_the_store_and_restores_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "fib.hs").write_text("main = putStrLn \"ok\"\n")
            selected = select_configuration(CONFIG, benchmarks=["fib"], profile="O2")
            side = Side("new", "a" * 40, root / "wt-a", False)
            seen = {}

            def fake_prepare(config, platform_id, worktree, root_, store, timeout_seconds, compiler, **options):
                seen["sysroot"] = os.environ.get("AIHC_WASM_SYSROOT")
                return {}

            def fake_compile(cells, root_, timeout, **options):
                seen["compile_sysroot"] = os.environ.get("AIHC_WASM_SYSROOT")
                return [(cell, {"status": "compiled", "artifact_bytes": 1}) for cell in cells]

            with (
                patch.dict(os.environ, {"AIHC_BENCH_TOOLCHAINS": "/toolchains", "AIHC_WASM_SYSROOT": "/flake-sysroot"}),
                patch("aihc_bench.compare.wasm_environment_for_commit", return_value={"AIHC_WASM_SYSROOT": "/wasip3-sysroot"}) as wasm,
                patch("aihc_bench.compare.build_compiler", return_value=Compiler(Path("/store/aihc/bin/aihc"), Path("/store/aihc"))),
                patch("aihc_bench.compare._prepare_aihc_store", side_effect=fake_prepare),
                patch("aihc_bench.compare.compile_cells", side_effect=fake_compile),
            ):
                prepare_side(side, selected, "test-platform", root, root, lambda _: None)
                after = os.environ.get("AIHC_WASM_SYSROOT")
            self.assertEqual(wasm.call_args.args[:2], (root, "a" * 40))
            self.assertEqual(seen, {"sysroot": "/wasip3-sysroot", "compile_sysroot": "/wasip3-sysroot"})
            self.assertEqual(after, "/flake-sysroot")

    def test_run_compare_cleans_up_and_records_locally(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "fib.hs").write_text("main = putStrLn \"ok\"\n")
            selected = select_configuration(CONFIG, benchmarks=["fib"], profile="O2")
            sides = (Side("old", "a" * 40, root / "wt-a", True), Side("new", "b" * 40, root / "wt-b", True))
            removed = []

            def fake_compile(cells, root_, timeout, **options):
                return [(cell, {"status": "compiled", "artifact_bytes": 1}) for cell in cells]

            with (
                patch.dict(os.environ, {"AIHC_BENCH_TOOLCHAINS": "/toolchains"}),
                patch("aihc_bench.compare.create_worktree"),
                patch("aihc_bench.compare.remove_worktree", side_effect=lambda repo, path: removed.append(path)),
                patch("aihc_bench.compare.build_compiler", return_value=Compiler(Path("/store/aihc/bin/aihc"), Path("/store/aihc"))),
                patch("aihc_bench.compare._prepare_aihc_store", return_value={}),
                patch("aihc_bench.compare.compile_cells", side_effect=fake_compile),
            ):
                report = run_compare(
                    config=selected, platform_id="test-platform", root=root, aihc_repository=root, sides=sides, rounds=2,
                    invoke=lambda *args, **kwargs: sample(100), log=lambda _: None,
                )
            self.assertEqual(removed, [root / "wt-a", root / "wt-b"])
            self.assertEqual([side["label"] for side in report["sides"]], ["old", "new"])
            database = Database(root / "state.sqlite3")
            database.record_adhoc(report)
            self.assertEqual(database.adhoc_runs()[0]["a_label"], "old")
            self.assertEqual(database.pending_uploads("exp", "plat"), [])
            database.close()

            text = format_report(report)
            self.assertIn("A = old (aaaaaaaaaaaa), B = new (bbbbbbbbbbbb)", text)
            self.assertIn("wall_time", text)
            markdown = format_report(report, markdown=True)
            self.assertIn("| fib | `aihc-native-O2` | wall_time |", markdown)


if __name__ == "__main__":
    unittest.main()
