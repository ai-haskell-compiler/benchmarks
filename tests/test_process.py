import os
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from aihc_bench import counters
from aihc_bench.counters import CounterSession
from aihc_bench.process import kill_running_commands, run_command, run_command_counted, run_measured, run_measured_fixed, utf8_locale


@unittest.skipUnless(hasattr(__import__("os"), "wait4"), "wait4 is required")
class ProcessTests(unittest.TestCase):
    def test_captures_complete_process_and_rusage(self):
        result = run_measured([sys.executable, "-c", "print('ok')"], Path("."), 2)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.stdout, b"ok\n")
        self.assertGreater(result.wall_time_ns, 0)
        self.assertGreater(result.cpu_time_ns, 0)
        self.assertGreater(result.peak_rss_bytes, 0)
        self.assertIsNone(result.runtime_stats)

    def test_timeout_kills_the_process_group(self):
        result = run_measured([sys.executable, "-c", "import time; time.sleep(2)"], Path("."), 0.05)
        self.assertTrue(result.timed_out)
        self.assertNotEqual(result.exit_code, 0)
        self.assertIsNone(result.instructions)

    def test_counts_are_read_after_exit_and_before_reaping(self):
        calls = []

        class Recording(CounterSession):
            def wait_exited(self, pid):
                calls.append("exited")

            def read(self, pid):
                # Not yet reaped, so the pid still names the child.
                calls.append(os.waitpid(pid, os.WNOHANG)[0] == 0 or "reaped")
                return 7, 5

            def close(self):
                calls.append("closed")

        result = run_measured([sys.executable, "-c", "pass"], Path("."), 5, open_counters=Recording)
        self.assertEqual((result.instructions, result.cycles), (7, 5))
        self.assertEqual(calls[0], "exited")
        self.assertEqual(calls[-1], "closed")

    @unittest.skipIf(counters.probe().startswith("unavailable"), "no hardware counters on this machine")
    def test_counts_this_machine_s_child(self):
        small = run_measured([sys.executable, "-c", "pass"], Path("."), 10)
        large = run_measured([sys.executable, "-c", "sum(range(3_000_000))"], Path("."), 10)
        self.assertGreater(small.instructions, 0)
        self.assertGreater(small.cycles, 0)
        self.assertGreater(large.instructions, small.instructions + 10_000_000)

    @unittest.skipUnless(sys.platform.startswith("linux"), "only Linux has the personality call")
    def test_a_fixed_run_has_the_same_addresses_each_time(self):
        command = [sys.executable, "-c", "print([line.split()[0] for line in open('/proc/self/maps') if '[stack]' in line])"]
        fixed = {run_measured_fixed(command, Path("."), 10).stdout for _ in range(4)}
        self.assertEqual(len(fixed), 1)
        # The runner has its own setting back.
        self.assertGreater(len({run_measured(command, Path("."), 10).stdout for _ in range(4)}), 1)

    @unittest.skipUnless(sys.platform == "darwin", "only macOS has this flag of posix_spawn")
    def test_a_counted_command_has_the_same_addresses_each_time_on_macos(self):
        command = [sys.executable, "-c", "import ctypes; print(ctypes.cast(ctypes.pythonapi.Py_GetVersion, ctypes.c_void_p).value)"]
        fixed = {run_command_counted(command, Path("."), 10).stdout for _ in range(4)}
        self.assertEqual(len(fixed), 1)
        self.assertGreater(len({run_measured(command, Path("."), 10).stdout for _ in range(4)}), 1)

    def test_reads_stats_written_by_the_process_and_removes_the_file(self):
        with tempfile.TemporaryDirectory() as directory:
            stats_file = os.path.join(directory, "run.stats")
            script = (
                "import json, os; open(os.environ['AIHC_RTS_STATS'], 'w').write(json.dumps("
                "{'schema': 1, 'peak_heap_bytes': 1, 'allocated_bytes': 2, 'gc_count': 3, 'gc_time_ns': 4}))"
            )
            result = run_measured(
                [sys.executable, "-c", script],
                Path("."),
                5,
                environment_overrides={"AIHC_RTS_STATS": stats_file},
                stats_file=stats_file,
                stats_format="aihc",
            )
            self.assertEqual(result.exit_code, 0, result.stderr)
            self.assertEqual(result.runtime_stats, {"peak_heap_bytes": 1, "allocated_bytes": 2, "gc_count": 3, "gc_time_ns": 4})
            self.assertFalse(os.path.exists(stats_file))

    def test_malformed_stats_are_reported_not_fatal(self):
        with tempfile.TemporaryDirectory() as directory:
            stats_file = os.path.join(directory, "run.stats")
            result = run_measured(
                [sys.executable, "-c", f"open({stats_file!r}, 'w').write('garbage')"],
                Path("."),
                5,
                stats_file=stats_file,
                stats_format="ghc",
            )
            self.assertEqual(result.exit_code, 0)
            self.assertIsNone(result.runtime_stats)
            self.assertIn("pair list", result.stats_error)


if __name__ == "__main__":
    unittest.main()


class LocaleTests(unittest.TestCase):
    """The child locale must be deterministic *and* UTF-8.

    ``aihc`` writes core files containing U+2200; under ``LC_ALL=C`` a
    GHC-compiled program gets ASCII output handles and fails with
    ``commitAndReleaseBuffer: invalid argument``, which is how every AIHC
    configuration silently failed to compile.

    Python is not a faithful stand-in for GHC here -- PEP 538 quietly coerces
    the C locale to C.UTF-8 -- so the children below disable that coercion and
    UTF-8 mode, leaving the interpreter to honour the locale the way a
    GHC-compiled binary does.
    """

    #: Defeat PEP 538 coercion and PEP 540 UTF-8 mode in the child.
    _HONOUR_LOCALE = {"PYTHONCOERCECLOCALE": "0", "PYTHONUTF8": "0"}

    _WRITE_FOR_ALL = "import sys; sys.stdout.write('\\u2200')"

    def test_a_utf8_locale_is_available(self):
        self.assertIsNotNone(utf8_locale(), "no UTF-8 locale is supported on this machine")

    def test_children_can_write_non_ascii(self):
        result = run_command(
            [sys.executable, "-c", self._WRITE_FOR_ALL], Path("."), 30, dict(self._HONOUR_LOCALE)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "\u2200")

    def test_measured_children_can_write_non_ascii(self):
        result = run_measured(
            [sys.executable, "-c", self._WRITE_FOR_ALL], Path("."), 30, dict(self._HONOUR_LOCALE)
        )
        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertEqual(result.stdout.decode("utf-8"), "\u2200")

    def test_the_locale_is_pinned_rather_than_inherited(self):
        program = "import os; print(os.environ['LC_ALL'])"
        result = run_command([sys.executable, "-c", program], Path("."), 30)
        self.assertEqual(result.stdout.strip(), utf8_locale())


class RunCommandTimeoutTests(unittest.TestCase):
    def test_a_timeout_kills_the_grandchildren_too(self):
        """cabal and ghc run under compile_with_cabal.py, and hold its pipes:
        a timeout that killed only the script waited for them to finish."""
        grandchild = "import time; time.sleep(60)"
        parent = (
            "import subprocess, sys, time\n"
            f"child = subprocess.Popen([sys.executable, '-c', {grandchild!r}])\n"
            "print(child.pid, flush=True)\n"
            "time.sleep(60)\n"
        )
        start = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            run_command([sys.executable, "-c", parent], Path("."), 1)
        self.assertLess(time.monotonic() - start, 20)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not _sleepers(grandchild):
                break
            time.sleep(0.1)
        self.assertEqual(_sleepers(grandchild), [])


def _sleepers(program: str) -> list:
    listing = subprocess.run(["ps", "-eo", "pid,stat,args"], capture_output=True, text=True, check=True).stdout
    return [line for line in listing.splitlines() if program in line and " Z" not in line]


class OpenFilesLimitTests(unittest.TestCase):
    def test_a_low_soft_limit_is_raised_within_the_hard_limit(self):
        """launchd gives a macOS service 256 open files, and MicroHs compiled
        by AIHC ran out at O2; the Linux services already had 65536."""
        import resource

        from aihc_bench.process import OPEN_FILES_LIMIT, raise_open_files_limit

        original = resource.getrlimit(resource.RLIMIT_NOFILE)
        try:
            soft, hard = original
            low = min(256, soft)
            resource.setrlimit(resource.RLIMIT_NOFILE, (low, hard))
            raised = raise_open_files_limit()
            expected = OPEN_FILES_LIMIT if hard == resource.RLIM_INFINITY else min(OPEN_FILES_LIMIT, hard)
            self.assertEqual(raised, expected)
            self.assertEqual(resource.getrlimit(resource.RLIMIT_NOFILE)[0], expected)
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, original)


class KillRunningCommandsTests(unittest.TestCase):
    def test_a_command_of_another_thread_ends_with_its_children(self):
        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(1) as pool:
            started = Path(directory) / "pid"
            command = pool.submit(run_command, ["sh", "-c", f"sleep 60 & echo $! > {started}; wait"], Path(directory), 60)
            while not (started.is_file() and started.read_text().strip()):
                time.sleep(0.01)
            # The child holds the pipes, so the command ends only when both do.
            # More than once, as ``compile_cells`` does it: the command can
            # start a moment before the thread that waits for it says so.
            deadline = time.monotonic() + 10
            while not command.done() and time.monotonic() < deadline:
                kill_running_commands()
                time.sleep(0.01)
            self.assertEqual(command.result(timeout=0).returncode, -9)
