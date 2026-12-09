import json
import shutil
import tempfile
import unittest
from pathlib import Path

from aihc_bench.config import ConfigError, benchmark_experiment_id, experiment_ids, load_config, suite_key


def write_sample_package(root, main_contents="main = pure ()"):
    package = root / "sample"
    package.mkdir(exist_ok=True)
    (package / "sample.cabal").write_text(
        "cabal-version: 2.4\nname: sample\nversion: 0.1.0.0\nbuild-type: Simple\n\n"
        "executable sample\n  main-is: Main.hs\n  build-depends: base\n  default-language: Haskell2010\n",
        encoding="utf-8",
    )
    (package / "Main.hs").write_text(main_contents, encoding="utf-8")
    return package


def write_config(root, configuration):
    write_sample_package(root)
    config_path = root / "benchmark.json"
    config_path.write_text(json.dumps({
        "schema_version": 2,
        "suite_id": "test",
        "measurement": {"runs": 5, "compile_timeout_seconds": 600},
        "setup_timeout_seconds": 1800,
        "platforms": {"aarch64-darwin": {}},
        "benchmarks": [{"id": "sample", "package": "sample", "source": "sample", "expected_stdout": "ok\n"}],
        "configurations": [configuration],
    }), encoding="utf-8")
    return config_path


BASE = {
    "id": "config",
    "compiler_family": "ghc",
    "compiler_version": "9.14.1",
    "backend": "native",
    "gc": "ghc-rts",
    "optimization": "O2",
    "compile": ["ghc"],
    "run": ["{artifact}"],
}


class ConfigTests(unittest.TestCase):
    def test_the_core_package_is_part_of_every_experiment(self):
        """The core libraries are built outside the timed compile, so which
        ones they are decides what a compile time covers."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = write_config(root, BASE)
            without = experiment_ids(load_config(config_path))
            core = root / "core"
            core.mkdir()
            for name in ("core-libraries.cabal", "aihc.lock", "cabal.project.freeze"):
                (core / name).write_text("first", encoding="utf-8")
            document = json.loads(config_path.read_text(encoding="utf-8"))
            document["core_libraries"] = "core"
            config_path.write_text(json.dumps(document), encoding="utf-8")
            loaded = load_config(config_path)
            self.assertEqual(loaded["_core_dir"], str(core.resolve()))
            first = experiment_ids(loaded)
            (core / "cabal.project.freeze").write_text("second", encoding="utf-8")
            second = experiment_ids(load_config(config_path))
            self.assertNotEqual(without["sample"], first["sample"])
            self.assertNotEqual(first["sample"], second["sample"])
            (core / "aihc.lock").unlink()
            with self.assertRaisesRegex(ConfigError, "has no aihc.lock"):
                load_config(config_path)

    def test_benchmark_source_content_changes_experiment_id(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = write_config(root, BASE)
            main_file = root / "sample" / "Main.hs"
            main_file.write_text("first", encoding="utf-8")
            first = experiment_ids(load_config(config_path))
            main_file.write_text("second", encoding="utf-8")
            second = experiment_ids(load_config(config_path))
            self.assertNotEqual(first["sample"], second["sample"])
            self.assertTrue(first["sample"].startswith("sample-"))

    def test_adding_a_benchmark_keeps_the_other_experiments(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = write_config(root, BASE)
            before = load_config(config_path)
            first = experiment_ids(before)
            shutil.copytree(root / "sample", root / "other")
            raw = json.loads(config_path.read_text(encoding="utf-8"))
            raw["benchmarks"].append({"id": "other", "package": "sample", "source": "other", "expected_stdout": "ok\n"})
            config_path.write_text(json.dumps(raw), encoding="utf-8")
            after = load_config(config_path)
            second = experiment_ids(after)
            self.assertEqual(second["sample"], first["sample"])
            self.assertEqual(list(second), ["sample", "other"])
            self.assertNotEqual(suite_key(before), suite_key(after))
            self.assertTrue(suite_key(after).startswith("test-"))
            # The suite key depends only on the set of experiments, not their order.
            raw["benchmarks"].reverse()
            config_path.write_text(json.dumps(raw), encoding="utf-8")
            self.assertEqual(suite_key(load_config(config_path)), suite_key(after))

    def test_configurations_change_every_experiment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = load_config(write_config(root, BASE))
            benchmark = config["benchmarks"][0]
            first = benchmark_experiment_id(config, benchmark)
            config["configurations"][0]["compile"] = ["ghc", "-O2"]
            self.assertNotEqual(first, benchmark_experiment_id(config, benchmark))

    def test_configurations_are_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_sample_package(root)
            for broken in (
                {**BASE, "optimization": "O3"},
                {**BASE, "runtime_stats": "rust"},
                {key: value for key, value in BASE.items() if key != "optimization"},
            ):
                with self.assertRaises(ConfigError):
                    load_config(write_config(root, broken))
            self.assertTrue(load_config(write_config(root, {**BASE, "runtime_stats": "ghc"})))

    def test_aihc_since_must_be_a_timestamp(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = write_config(root, BASE)
            config = json.loads(config_path.read_text(encoding="utf-8"))
            for broken in ("yesterday", 20260901):
                config_path.write_text(json.dumps({**config, "aihc_since": broken}), encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load_config(config_path)
            config_path.write_text(json.dumps({**config, "aihc_since": "2026-09-01"}), encoding="utf-8")
            self.assertEqual(load_config(config_path)["aihc_since"], "2026-09-01")

    def test_corpus_benchmarks_carry_the_corpus_in_their_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = write_config(root, BASE)
            document = json.loads(config_path.read_text(encoding="utf-8"))
            document["benchmarks"].append({"id": "sweep", "package": "sample", "source": "sample", "corpus_env": "SWEEP_CORPUS", "expected_stdout": "ok\n"})
            config_path.write_text(json.dumps(document), encoding="utf-8")
            (root / "corpus").mkdir()
            (root / "corpus" / "list.txt").write_text("one\n", encoding="utf-8")
            before = experiment_ids(load_config(config_path))
            (root / "corpus" / "list.txt").write_text("two\n", encoding="utf-8")
            after = experiment_ids(load_config(config_path))
            # The corpus is the sweep's input, so changing it restarts the sweep
            # and nothing else.
            self.assertNotEqual(before["sweep"], after["sweep"])
            self.assertEqual(before["sample"], after["sample"])

    def test_corpus_sources_scope_the_corpus_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = write_config(root, BASE)
            document = json.loads(config_path.read_text(encoding="utf-8"))
            document["benchmarks"].append(
                {"id": "cpp", "package": "sample", "source": "sample", "corpus_env": "CPP_CORPUS", "corpus_sources": ["corpus/cpp", "corpus/stackage"], "expected_stdout": "ok\n"}
            )
            document["benchmarks"].append(
                {"id": "parser", "package": "sample", "source": "sample", "corpus_env": "PARSER_CORPUS", "corpus_sources": ["corpus/parser", "corpus/stackage"], "expected_stdout": "ok\n"}
            )
            config_path.write_text(json.dumps(document), encoding="utf-8")
            for name in ("cpp", "parser", "stackage"):
                (root / "corpus" / name).mkdir(parents=True)
                (root / "corpus" / name / "list.txt").write_text("one\n", encoding="utf-8")
            before = experiment_ids(load_config(config_path))
            (root / "corpus" / "parser" / "list.txt").write_text("two\n", encoding="utf-8")
            after = experiment_ids(load_config(config_path))
            # Each corpus benchmark measures its own corpus: a change to one
            # restarts that benchmark and leaves the other's history valid.
            self.assertNotEqual(before["parser"], after["parser"])
            self.assertEqual(before["cpp"], after["cpp"])
            # The shared snapshot pin is part of both.
            (root / "corpus" / "stackage" / "list.txt").write_text("two\n", encoding="utf-8")
            shared = experiment_ids(load_config(config_path))
            self.assertNotEqual(after["parser"], shared["parser"])
            self.assertNotEqual(after["cpp"], shared["cpp"])
            self.assertEqual(after["sample"], shared["sample"])

    def test_corpus_sources_are_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = write_config(root, BASE)
            document = json.loads(config_path.read_text(encoding="utf-8"))
            (root / "corpus" / "parser").mkdir(parents=True)
            benchmark = document["benchmarks"][0]
            for broken in ("corpus/parser", [], [""], ["corpus/missing"]):
                benchmark["corpus_env"] = "PARSER_CORPUS"
                benchmark["corpus_sources"] = broken
                config_path.write_text(json.dumps(document), encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load_config(config_path)
            # The directories only mean something for a benchmark that reads a corpus.
            del benchmark["corpus_env"]
            benchmark["corpus_sources"] = ["corpus/parser"]
            config_path.write_text(json.dumps(document), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(config_path)
            benchmark["corpus_env"] = "PARSER_CORPUS"
            config_path.write_text(json.dumps(document), encoding="utf-8")
            self.assertTrue(load_config(config_path))

    def test_corpus_fields_are_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = write_config(root, BASE)
            document = json.loads(config_path.read_text(encoding="utf-8"))
            document["benchmarks"][0]["corpus_env"] = ""
            config_path.write_text(json.dumps(document), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(config_path)
            with self.assertRaises(ConfigError):
                load_config(write_config(root, {**BASE, "corpus_options": "--dir {corpus}"}))
            self.assertTrue(load_config(write_config(root, {**BASE, "corpus_options": ["--dir", "{corpus}"]})))

    def test_a_package_benchmark_takes_its_package_from_the_flake(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = write_config(root, BASE)
            document = json.loads(config_path.read_text(encoding="utf-8"))
            # The benchmark directory holds only pins: no .cabal file.
            (root / "pins").mkdir()
            (root / "pins" / "cabal.project.freeze").write_text("constraints: any.text ==2.1.3\n", encoding="utf-8")
            (root / "corpus" / "tool").mkdir(parents=True)
            (root / "corpus" / "tool" / "package.nix").write_text("one\n", encoding="utf-8")
            document["benchmarks"].append({
                "id": "tool", "package": "tool", "source": "pins",
                "package_env": "TOOL_PACKAGE", "package_sources": ["corpus/tool"],
                "run_arguments": ["-o", "{output}"], "expected_stdout": "",
                "expected_output_sha256": "0" * 64,
            })
            config_path.write_text(json.dumps(document), encoding="utf-8")
            before = experiment_ids(load_config(config_path))
            (root / "corpus" / "tool" / "package.nix").write_text("two\n", encoding="utf-8")
            after = experiment_ids(load_config(config_path))
            self.assertNotEqual(before["tool"], after["tool"])
            self.assertEqual(before["sample"], after["sample"])
            tool = document["benchmarks"][1]
            for key, broken in (
                ("package_sources", []),
                ("package_sources", ["corpus/missing"]),
                ("run_arguments", "-o {output}"),
                ("run_arguments", ["-o", "result.c"]),
                ("expected_output_sha256", "ABC"),
                ("run_directory", ""),
                ("output_name", "../escape.c"),
            ):
                original = tool[key] if key in tool else None
                tool[key] = broken
                config_path.write_text(json.dumps(document), encoding="utf-8")
                with self.assertRaises(ConfigError, msg=f"{key}={broken!r}"):
                    load_config(config_path)
                if original is None:
                    del tool[key]
                else:
                    tool[key] = original
            config_path.write_text(json.dumps(document), encoding="utf-8")
            self.assertTrue(load_config(config_path))

    def test_precompile_is_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for bad in ("wasmtime compile", [], ["wasmtime", 1]):
                with self.assertRaises(ConfigError):
                    load_config(write_config(root, {**BASE, "precompile": bad}))
            self.assertTrue(load_config(write_config(root, {**BASE, "precompile": ["wasmtime", "compile", "-o", "{precompiled}", "{artifact}"]})))

    def test_process_timeout_override_is_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = write_config(root, BASE)
            document = json.loads(config_path.read_text(encoding="utf-8"))
            document["benchmarks"][0]["process_timeout_seconds"] = 0
            config_path.write_text(json.dumps(document), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(config_path)
            document["benchmarks"][0]["process_timeout_seconds"] = 120
            config_path.write_text(json.dumps(document), encoding="utf-8")
            self.assertEqual(load_config(config_path)["benchmarks"][0]["process_timeout_seconds"], 120)

    def test_compile_timeout_override_is_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = write_config(root, BASE)
            document = json.loads(config_path.read_text(encoding="utf-8"))
            document["benchmarks"][0]["compile_timeout_seconds"] = -1
            config_path.write_text(json.dumps(document), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(config_path)
            document["benchmarks"][0]["compile_timeout_seconds"] = 1800
            config_path.write_text(json.dumps(document), encoding="utf-8")
            self.assertEqual(load_config(config_path)["benchmarks"][0]["compile_timeout_seconds"], 1800)

    def test_profile_argument_is_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = write_config(root, BASE)
            document = json.loads(config_path.read_text(encoding="utf-8"))
            document["benchmarks"][0]["profile_argument"] = "O2"
            config_path.write_text(json.dumps(document), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(config_path)
            document["benchmarks"][0]["profile_argument"] = True
            config_path.write_text(json.dumps(document), encoding="utf-8")
            self.assertTrue(load_config(config_path)["benchmarks"][0]["profile_argument"])

    def test_unsupported_backends_are_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = write_config(root, BASE)
            document = json.loads(config_path.read_text(encoding="utf-8"))
            for invalid in ("native", [], [""], ["wasm"]):
                document["benchmarks"][0]["unsupported_backends"] = invalid
                config_path.write_text(json.dumps(document), encoding="utf-8")
                with self.assertRaises(ConfigError, msg=repr(invalid)):
                    load_config(config_path)
            document["benchmarks"][0]["unsupported_backends"] = ["native"]
            config_path.write_text(json.dumps(document), encoding="utf-8")
            self.assertEqual(load_config(config_path)["benchmarks"][0]["unsupported_backends"], ["native"])

    def test_repository_configuration_loads(self):
        config = load_config(Path(__file__).resolve().parents[1] / "benchmark.json")
        profiles = {(item["compiler_family"], item["optimization"]) for item in config["configurations"]}
        self.assertEqual(profiles, {(family, profile) for family in ("aihc", "ghc") for profile in ("O0", "O1", "O2", "Os")})
        baselines = {(item["backend"], item["optimization"]) for item in config["configurations"] if item.get("baseline")}
        self.assertEqual(baselines, {(backend, profile) for backend in ("native", "llvm", "wasm") for profile in ("O0", "O1", "O2", "Os")})
        for item in config["configurations"]:
            self.assertIn(item.get("runtime_stats"), {"ghc", "aihc"})
            # Every backend builds the benchmark's Cabal package through the
            # dependency-aware scripts, so a Hackage dependency such as
            # snappy-hs is compiled for Wasm exactly like for native code.
            if item["compiler_family"] == "ghc":
                self.assertNotIn("nix", item["compile"])
                self.assertEqual(item["compile"][0], "python3")
                self.assertIn("compile_with_cabal.py", item["compile"][1])
                ghc = item["compile"][item["compile"].index("--ghc") + 1]
                self.assertTrue(ghc.startswith("{toolchains}/bin/ghc-"))
                self.assertEqual(ghc.endswith("-wasm"), item["backend"] == "wasm")
                self.assertIn("--ghc-option=-rtsopts", item["compile"])
                self.assertEqual(item["compile"][item["compile"].index("--optimization") + 1], item["optimization"])
            if item["compiler_family"] == "aihc":
                # aihc build reads the package directory itself; the runner
                # adds only --store and --build-root.
                self.assertEqual(item["compile"][:3], ["{aihc}", "build", "{source}"])
                self.assertEqual(item["compile"][item["compile"].index("--target") + 1], item["aihc_target"])
                self.assertEqual(item["compile"][item["compile"].index("--gc") + 1], item["gc"])
                self.assertIn(f"-{item['optimization']}", item["compile"])
                self.assertEqual(item["compile"][item["compile"].index("-o") + 1], "{artifact_dir}")


if __name__ == "__main__":
    unittest.main()
