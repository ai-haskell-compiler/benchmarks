import contextlib
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from functools import partial

from aihc_bench.compare import CompareError, Side
from aihc_bench.database import Database
from aihc_bench.process import ProcessMeasurement, run_command_counted
from aihc_bench.runner import build_cells, compile_cells, with_own_store
from aihc_bench.score import (
    LEVEL_WEIGHTS,
    MEASUREMENT_METHOD,
    Weights,
    baseline_is_complete,
    compile_interleaved,
    compile_offline,
    format_score,
    run_score,
    score_report,
    select_score_configuration,
)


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
        "compile": ["compiler", "build", "{source}", "--output", "{artifact}", "+RTS", "-N", "-RTS"],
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
        configuration("aihc-native-O0", profile="O0"),
        configuration("aihc-native-O2"),
        configuration("aihc-wasm-O2", backend="wasm"),
        configuration("ghc-native-O2", family="ghc"),
    ],
}


def side(compile_cost, run_cost, size, status="ok", field="instructions"):
    """One side of a result: three compiles and three runs with a little spread."""
    spread = (1.0, 1.001, 0.999)
    return {
        "status": status,
        "compile_samples": [{field: compile_cost * factor, "cpu_time_ns": 7, "artifact_bytes": size} for factor in spread],
        "samples": [{field: run_cost * factor, "cpu_time_ns": 7} for factor in spread],
    }


def entry(benchmark, level, a, b):
    return {"benchmark": benchmark, "configuration": f"aihc-native-{level}", "optimization": level, "sides": [a, b]}


def every_level(a, b, benchmark="fib"):
    return [entry(benchmark, level, a, b) for level in LEVEL_WEIGHTS]


class ScoreTests(unittest.TestCase):
    def test_each_level_weighs_compile_run_and_size_with_its_own_exponents(self):
        # B compiles 10% slower, runs 20% faster, and is 5% larger.
        score = score_report(every_level(side(1000, 1000, 1000), side(1100, 800, 1050)))
        levels = {level["level"]: level for level in score["levels"]}
        self.assertEqual((score["compile_metric"], score["run_metric"]), ("instructions", "instructions"))
        self.assertAlmostEqual(levels["O0"]["change"], 1.1 * 0.8 ** 0.25 - 1, places=6)
        self.assertAlmostEqual(levels["O1"]["change"], 1.1 * 0.8 * 1.05 ** 0.25 - 1, places=6)
        self.assertAlmostEqual(levels["O2"]["change"], 0.8 - 1, places=6)
        self.assertAlmostEqual(levels["Os"]["change"], 1.05 - 1, places=6)
        self.assertEqual({name: level["verdict"] for name, level in levels.items()}, {"O0": "worse", "O1": "better", "O2": "better", "Os": "worse"})
        self.assertAlmostEqual(levels["O1"]["compile"], 0.1, places=6)
        self.assertAlmostEqual(levels["O1"]["run"], -0.2, places=6)

    def test_the_level_score_is_the_geometric_mean_over_the_benchmarks(self):
        results = [entry("fib", "O2", side(1, 1000, 1), side(1, 500, 1)), entry("fact", "O2", side(1, 1000, 1), side(1, 2000, 1))]
        (level,) = score_report(results)["levels"]
        self.assertAlmostEqual(level["change"], 0.0, places=6)
        self.assertEqual(level["verdict"], "no difference")

    def test_a_change_below_the_minimum_effect_gets_no_verdict(self):
        results = [entry("fib", "O2", side(1, 100000, 1), side(1, 99700, 1))]
        self.assertEqual(score_report(results)["levels"][0]["verdict"], "no difference")
        self.assertEqual(score_report(results, minimum_effect=0.001)["levels"][0]["verdict"], "better")

    def test_the_minimum_effect_is_a_change_of_the_score_and_not_of_its_logarithm(self):
        # A ratio of 0.99502 is a decrease of 0.498%, below the minimum of 0.5%.
        results = [entry("fib", "O2", side(1, 1000000, 1), side(1, 995020, 1))]
        self.assertEqual(score_report(results)["levels"][0]["verdict"], "no difference")
        results = [entry("fib", "O2", side(1, 1000000, 1), side(1, 994900, 1))]
        self.assertEqual(score_report(results)["levels"][0]["verdict"], "better")

    def test_one_sample_has_no_interval_and_the_minimum_effect_decides(self):
        def once(cost):
            return {"status": "ok", "compile_samples": [{"artifact_bytes": 1}], "samples": [{"instructions": cost}]}

        for cost, verdict in ((990, "better"), (996, "no difference"), (1010, "worse")):
            (level,) = score_report([entry("fib", "O2", once(1000), once(cost))])["levels"]
            self.assertEqual((level["interval"], level["verdict"]), (None, verdict))

    def test_a_change_inside_the_noise_gets_no_verdict(self):
        a = {"status": "ok", "compile_samples": [{"artifact_bytes": 1}], "samples": [{"instructions": value} for value in (100, 140, 90, 120, 105)]}
        b = {"status": "ok", "compile_samples": [{"artifact_bytes": 1}], "samples": [{"instructions": value} for value in (95, 135, 88, 99, 125)]}
        (level,) = score_report([entry("fib", "O2", a, b)])["levels"]
        self.assertLess(level["change"], -0.005)
        self.assertLess(level["interval"][0], 0)
        self.assertGreater(level["interval"][1], 0)
        self.assertEqual(level["verdict"], "no difference")

    def test_a_benchmark_that_only_side_b_fails_makes_the_level_worse(self):
        results = [
            entry("fib", "O2", side(1, 1000, 1), side(1, 500, 1)),
            entry("fact", "O2", side(1, 1000, 1), side(1, 500, 1, status="validation_failed")),
            entry("fib", "Os", side(1, 1, 1000, status="compile_failed"), side(1, 1, 900)),
        ]
        levels = {level["level"]: level for level in score_report(results)["levels"]}
        self.assertEqual(levels["O2"]["verdict"], "worse")
        self.assertEqual(levels["O2"]["broken"], ["fact: validation_failed"])
        # A benchmark that side A fails says nothing about the change.
        self.assertEqual(levels["Os"]["verdict"], "no result")
        self.assertEqual(levels["Os"]["excluded"], ["fib: compile_failed"])

    def test_the_allocated_bytes_are_in_the_report_and_not_in_the_score(self):
        a, b = side(1000, 1000, 1000), side(1000, 1000, 1000)
        for sample in a["samples"]:
            sample["allocated_bytes"] = 200
        for sample in b["samples"]:
            sample["allocated_bytes"] = 150
        score = score_report([entry("fib", "O1", a, b), entry("fact", "O1", side(1, 1, 1), side(1, 1, 1))])
        (level,) = score["levels"]
        self.assertAlmostEqual(level["change"], 0.0, places=6)
        # A benchmark without the number does not count.
        self.assertAlmostEqual(level["allocated"], -0.25, places=6)
        report = {"sides": [{"label": "main", "sha": None}, {"label": "worktree", "sha": None}], "rounds": 3, "compile_rounds": 3, "score": score}
        self.assertIn("allocated -25.00%", format_score(report))

    def test_one_missing_instruction_count_moves_every_cell_to_cpu_time(self):
        a, b = side(1000, 1000, 1000), side(900, 900, 1000)
        b["samples"][1]["instructions"] = None
        # Other work on the machine only adds CPU time, so the minimum counts
        # and the slow samples of side B do not.
        for sample, cpu in zip(b["samples"], (90, 95, 50)):
            sample["cpu_time_ns"] = cpu
        for sample, cpu in zip(a["samples"], (100, 101, 103)):
            sample["cpu_time_ns"] = cpu
        score = score_report([entry("fib", "O1", a, b)])
        self.assertEqual((score["compile_metric"], score["run_metric"]), ("instructions", "cpu_time"))
        self.assertAlmostEqual(score["levels"][0]["run"], -0.5, places=6)
        report = {"sides": [{"label": "main", "sha": "a" * 40}, {"label": "worktree", "sha": None}], "rounds": 3, "compile_rounds": 3, "score": score}
        text = format_score(report)
        self.assertIn("no instruction counts", text)
        self.assertIn("verdict for B: better", text)
        self.assertIn("| `-O1` | compile 1, run 1, size 0.25 | 1 |", format_score(report, markdown=True))

    def test_selection_keeps_one_aihc_configuration_for_each_level(self):
        selected = select_score_configuration(CONFIG, levels=["O0", "O2"])
        self.assertEqual([item["id"] for item in selected["configurations"]], ["aihc-native-O0", "aihc-native-O2"])
        selected = select_score_configuration(CONFIG, benchmarks=["fib"], levels=["O2"], backend="wasm")
        self.assertEqual([item["id"] for item in selected["configurations"]], ["aihc-wasm-O2"])
        self.assertEqual([item["id"] for item in selected["benchmarks"]], ["fib"])
        with self.assertRaises(CompareError):
            select_score_configuration(CONFIG)  # no O1 and no Os configuration
        with self.assertRaises(CompareError):
            select_score_configuration(CONFIG, benchmarks=["nope"], levels=["O2"])
        doubled = dict(CONFIG, configurations=CONFIG["configurations"] + [configuration("aihc-native-other-O2")])
        with self.assertRaises(CompareError):
            select_score_configuration(doubled, levels=["O2"])


    def test_macos_leaves_out_the_benchmarks_that_read_many_files(self):
        reader = {"id": "reader-v1", "package": "aihc-cpp-stackage", "source": "reader", "expected_stdout": "ok\n"}
        config = dict(CONFIG, benchmarks=[*CONFIG["benchmarks"], reader])
        everywhere = select_score_configuration(config, levels=["O2"], platform_id="x86_64-linux")
        self.assertEqual(([item["id"] for item in everywhere["benchmarks"]], everywhere["left_out"]), (["fib", "fact", "reader-v1"], []))
        macos = select_score_configuration(config, levels=["O2"], platform_id="aarch64-darwin")
        self.assertEqual(([item["id"] for item in macos["benchmarks"]], macos["left_out"]), (["fib", "fact"], ["reader-v1"]))
        with self.assertRaisesRegex(CompareError, "the counts include the kernel"):
            select_score_configuration(config, benchmarks=["reader-v1"], levels=["O2"], platform_id="aarch64-darwin")


class CompileTests(unittest.TestCase):
    def _cells(self, root):
        (root / "fib.hs").write_text("main = putStrLn \"ok\"\n")
        selected = select_score_configuration(CONFIG, benchmarks=["fib"], levels=["O0", "O2"])
        with patch.dict(os.environ, {"AIHC_BENCH_TOOLCHAINS": "/toolchains"}):
            return selected, [
                build_cells(selected, "test-platform", {"sha": label * 10}, root / label, root, {"fib": "compare"})
                for label in ("aaaa", "bbbb")
            ]

    def test_compiles_alternate_and_a_level_without_compile_weight_compiles_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            selected, sides = self._cells(root)
            calls = []
            entered = []

            def compile_all(cells, root_, timeout, run=None):
                (cell,) = cells
                calls.append((cell.configuration["optimization"], cell.commit_sha[:1]))
                self.assertIs(run, run_command_counted)
                return [(cell, {"status": "compiled", "wall_time_ns": 9, "cpu_time_ns": 5, "instructions": 100 + len(calls), "artifact_bytes": 10})]

            @contextlib.contextmanager
            def enter_side(index):
                entered.append(index)
                yield

            compiled, samples = compile_interleaved(sides, selected, root, 3, LEVEL_WEIGHTS, enter_side, compile_all=compile_all, log=lambda _: None)

        self.assertEqual([call for call in calls if call[0] == "O0"], [("O0", "a"), ("O0", "b"), ("O0", "b"), ("O0", "a"), ("O0", "a"), ("O0", "b")])
        self.assertEqual([call for call in calls if call[0] == "O2"], [("O2", "a"), ("O2", "b")])
        self.assertEqual(entered, [0 if side == "a" else 1 for _, side in calls])
        self.assertEqual([len(side) for side in samples[("fib", "aihc-native-O0")]], [3, 3])
        self.assertEqual([len(side) for side in samples[("fib", "aihc-native-O2")]], [1, 1])
        self.assertEqual([[outcome["status"] for _, outcome in side.values()] for side in compiled], [["compiled", "compiled"]] * 2)

    def test_a_cell_that_fails_to_compile_is_not_compiled_again(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            selected, sides = self._cells(root)
            calls = []

            def compile_all(cells, root_, timeout, run=None):
                (cell,) = cells
                calls.append((cell.configuration["optimization"], cell.commit_sha[:1]))
                failed = calls[-1] == ("O0", "b")
                return [(cell, {"status": "compile_failed", "stderr": "boom"} if failed else {"status": "compiled", "cpu_time_ns": 5, "artifact_bytes": 10})]

            compiled, samples = compile_interleaved(
                sides, selected, root, 3, LEVEL_WEIGHTS, lambda _: contextlib.nullcontext(), compile_all=compile_all, log=lambda _: None
            )

        self.assertEqual(calls.count(("O0", "a")), 1)
        # The offline compile and the one with the network, and no later round.
        self.assertEqual(calls.count(("O0", "b")), 2)
        self.assertEqual(compiled[1][("fib", "aihc-native-O0")][1]["status"], "compile_failed")
        self.assertEqual(samples[("fib", "aihc-native-O0")][1], [])

    def test_compiles_at_the_same_time_each_start_from_the_prepared_store(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            selected, sides = self._cells(root)
            # A compiler that shows its store, installs a dependency, and fails.
            script = root / "compiler.sh"
            script.write_text('for store; do :; done; ls "$store" >&2; touch "$store/dependency"; exit 1\n')
            prepared = root / "store"
            prepared.mkdir()
            (prepared / "aihc-base").write_text("core")
            isolated = [
                [
                    with_own_store(replace(cell, compile_command=["/bin/sh", str(script), str(prepared)], compile_cwd=root), prepared, root / "cells" / f"{index}-{cell.configuration['id']}")
                    for cell in cells
                ]
                for index, cells in enumerate(sides)
            ]
            compiled, _ = compile_interleaved(isolated, selected, root, 1, LEVEL_WEIGHTS, lambda _: contextlib.nullcontext(), jobs=3, log=lambda _: None)
            left = list((root / "cells").iterdir()), sorted(path.name for path in prepared.iterdir())

        self.assertEqual([outcome["stderr"] for side in compiled for _, outcome in side.values()], ["aihc-base\n"] * 4)
        self.assertEqual(left, ([], ["aihc-base"]))

    def test_only_a_compile_without_the_network_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, sides = self._cells(root)
            commands = []
            cache = set()

            def compile_all(cells, root_, timeout, run=None):
                (cell,) = cells
                commands.append(cell.compile_command)
                if "--offline" in cell.compile_command and not cache:
                    return [(cell, {"status": "compile_failed", "stderr": "the network is disabled"})]
                cache.add("package")
                return [(cell, {"status": "compiled", "instructions": 100 if "--offline" in cell.compile_command else 154})]

            first = compile_offline(compile_all, sides[0][0], root, 5)
            self.assertEqual((first["instructions"], len(commands)), (100, 3))
            second = compile_offline(compile_all, sides[0][0], root, 5)
            self.assertEqual((second["instructions"], len(commands)), (100, 4))
            self.assertEqual(commands[0][:3], ["compiler", "build", "--offline"])

    def _score(self, root, database, log, instructions=True, fresh=False, label_b="bbbb", platform="test-platform", dependency_level_b=False):
        """One whole score with fake compilers: B compiles 10% cheaper and runs 20% cheaper."""
        selected = select_score_configuration(CONFIG, benchmarks=["fib"], levels=["O0", "O2"])
        selected["platforms"] = {platform: CONFIG["platforms"]["test-platform"]}
        built, compiles, runs = [], [], []

        def build_side_cells(side, config, platform_id, root_, log_, isolated):
            built.append(side.label)
            with patch.dict(os.environ, {"AIHC_BENCH_TOOLCHAINS": "/toolchains"}):
                return build_cells(
                    config, platform_id, {"sha": side.label * 10}, root / side.label, root_, {"fib": "compare"},
                    dependency_level=dependency_level_b and side.label == label_b,
                )

        def compile_all(cells, root_, timeout, run=None):
            (cell,) = cells
            label = cell.commit_sha[:4]
            compiles.append(label)
            self.assertEqual(cell.compile_environment["AIHC_CACHE"], "off")
            self.assertIn("-N1", cell.compile_command)
            self.assertNotIn("-N", cell.compile_command)
            cost = 1000 if label == "aaaa" else 900
            return [(cell, {"status": "compiled", "cpu_time_ns": cost, "instructions": cost if instructions else None, "artifact_bytes": 10})]

        def invoke(command, cwd, timeout, environment_overrides=None, stats_file=None, stats_format=None):
            label = "aaaa" if "aaaaaaaa" in command[0] else "bbbb"
            runs.append(label)
            cost = 1000 if label == "aaaa" else 800
            return ProcessMeasurement(
                command=[], wall_time_ns=cost, cpu_time_ns=cost, peak_rss_bytes=1, exit_code=0, stdout=b"ok\n", stderr=b"", timed_out=False,
                instructions=cost if instructions else None,
            )

        sides = (Side("aaaa", "a" * 40, root / "aaaa", False), Side(label_b, None, root / label_b, False))
        with (
            patch("aihc_bench.score.build_side_cells", side_effect=build_side_cells),
            patch("aihc_bench.score.compile_cells", side_effect=AssertionError("the fake compiles")),
            patch("aihc_bench.score.side_environment", return_value={}),
            patch("aihc_bench.score.compile_interleaved", side_effect=partial(compile_interleaved, compile_all=compile_all)),
        ):
            report = run_score(
                config=selected, platform_id=platform, root=root, aihc_repository=root, sides=sides, rounds=2, compile_rounds=2,
                baselines=None if fresh else database, experiments={"fib": "fib-experiment"}, invoke=invoke, log=log.append,
            )
        return report, built, compiles, runs

    def test_a_second_score_against_the_same_commit_measures_only_side_b(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "fib.hs").write_text("main = putStrLn \"ok\"\n")
            database = Database(root / "state.sqlite3")
            log = []
            first, built, compiles, runs = self._score(root, database, log)
            self.assertEqual(built, ["aaaa", "bbbb"])
            self.assertEqual((compiles.count("aaaa"), runs.count("aaaa")), (3, 6))
            self.assertEqual(first["stored_baseline_cells"], 0)

            second, built, compiles, runs = self._score(root, database, log)
            self.assertEqual(built, ["bbbb"])
            self.assertEqual((compiles.count("aaaa"), runs.count("aaaa")), (0, 0))
            self.assertEqual((compiles.count("bbbb"), runs.count("bbbb")), (3, 6))
            self.assertEqual(second["stored_baseline_cells"], 2)
            self.assertEqual(second["score"], first["score"])
            self.assertIn("2 of 2 cells come from the stored baseline", format_score(second))
            levels = {level["level"]: level for level in second["score"]["levels"]}
            self.assertAlmostEqual(levels["O0"]["change"], 0.9 * 0.8 ** 0.25 - 1, places=6)
            self.assertAlmostEqual(levels["O2"]["change"], -0.2, places=6)

            # Another experiment id means another benchmark source: no reuse.
            with patch.object(database, "score_baseline", wraps=lambda *key: None):
                _, built, _, _ = self._score(root, database, log)
            self.assertEqual(built, ["aaaa", "bbbb"])
            # --fresh-baseline gives no database.
            _, built, _, _ = self._score(root, database, log, fresh=True)
            self.assertEqual(built, ["aaaa", "bbbb"])
            database.close()

    def test_a_stored_baseline_needs_a_larger_change_on_macos(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "fib.hs").write_text("main = putStrLn \"ok\"\n")
            database = Database(root / "state.sqlite3")
            effects = [
                self._score(root, database, [], platform=platform)[0]["score"]["minimum_effect"]
                for platform in ("aarch64-darwin", "aarch64-darwin", "x86_64-linux", "x86_64-linux")
            ]
            database.close()
        self.assertEqual(effects, [0.005, 0.02, 0.005, 0.005])

    def test_paths_of_different_lengths_stop_the_score(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "fib.hs").write_text("main = putStrLn \"ok\"\n")
            database = Database(root / "state.sqlite3")
            message = "the paths of the two sides have different lengths"
            with self.assertRaisesRegex(CompareError, message):
                self._score(root, database, [], label_b="bbbbb")
            # A stored side A has the lengths of its paths.
            self._score(root, database, [])
            with self.assertRaisesRegex(CompareError, message):
                self._score(root, database, [], label_b="bbbbb")
            database.close()

    def test_the_level_of_the_dependencies_is_not_a_path(self):
        """A side A from before the option does not have it, and a side B of today does."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "fib.hs").write_text("main = putStrLn \"ok\"\n")
            report, _, _, _ = self._score(root, None, [], fresh=True, dependency_level_b=True)
            self.assertEqual({level["level"]: level["verdict"] for level in report["score"]["levels"]}["O0"], "better")

    def test_a_side_a_without_instruction_counts_is_not_stored(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "fib.hs").write_text("main = putStrLn \"ok\"\n")
            database = Database(root / "state.sqlite3")
            log = []
            first, _, _, _ = self._score(root, database, log, instructions=False)
            self.assertEqual(first["score"]["run_metric"], "cpu_time")
            _, built, _, _ = self._score(root, database, log, instructions=False)
            self.assertEqual(built, ["aaaa", "bbbb"])
            database.close()

    def test_baseline_is_complete_needs_an_instruction_count_in_every_sample(self):
        good = {"status": "ok", "method": MEASUREMENT_METHOD, "path_lengths": {"compile command": [8]}, "compile_samples": [{"instructions": 5}], "samples": [{"instructions": 7}, {"instructions": 8}]}
        self.assertTrue(baseline_is_complete(good))
        self.assertFalse(baseline_is_complete(None))
        self.assertFalse(baseline_is_complete(dict(good, status="run_failed")))
        # A side A from before a change of the method has other costs.
        self.assertFalse(baseline_is_complete({key: value for key, value in good.items() if key != "method"}))
        self.assertFalse(baseline_is_complete(dict(good, samples=[{"instructions": 7}, {"instructions": None}])))
        self.assertFalse(baseline_is_complete(dict(good, compile_samples=[])))
        # A score that asks for more samples than the record has measures side A again.
        self.assertTrue(baseline_is_complete(good, compiles=1, runs=2))
        self.assertFalse(baseline_is_complete(good, compiles=2, runs=2))
        self.assertFalse(baseline_is_complete(good, compiles=1, runs=3))

    def test_compile_cells_records_what_a_counted_compile_cost(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, sides = self._cells(root)
            cell = sides[0][0]

            def counted(command, cwd, timeout, environment=None):
                cell.artifact.write_bytes(b"binary")
                completed = subprocess.CompletedProcess(command, 0, "", "")
                completed.cpu_time_ns = 1234
                completed.instructions = 5678
                return completed

            with patch("aihc_bench.runner.run_command", return_value=subprocess.CompletedProcess([], 0, "", "")):
                ((_, outcome),) = compile_cells([cell], root, 30, run=counted)
                ((_, plain),) = compile_cells([cell], root, 30, run=lambda command, *_: counted(command, None, 0) and subprocess.CompletedProcess(command, 0, "", ""))

        self.assertEqual((outcome["status"], outcome["cpu_time_ns"], outcome["instructions"]), ("compiled", 1234, 5678))
        self.assertNotIn("cpu_time_ns", plain)

    def test_a_counted_command_reports_cpu_time_and_times_out_like_run_command(self):
        with tempfile.TemporaryDirectory() as directory:
            done = run_command_counted([sys.executable, "-c", "print(sum(range(200000)))"], Path(directory), 30)
            self.assertEqual((done.returncode, done.stdout.strip()), (0, str(sum(range(200000)))))
            self.assertGreater(done.cpu_time_ns, 0)
            self.assertTrue(done.instructions is None or done.instructions > 0)
            failed = run_command_counted([sys.executable, "-c", "import sys; sys.stderr.write('no'); sys.exit(3)"], Path(directory), 30)
            self.assertEqual((failed.returncode, failed.stderr), (3, "no"))
            with self.assertRaises(subprocess.TimeoutExpired):
                run_command_counted([sys.executable, "-c", "import time; time.sleep(30)"], Path(directory), 0.2)


if __name__ == "__main__":
    unittest.main()
