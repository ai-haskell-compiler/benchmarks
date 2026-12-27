from __future__ import annotations

import contextlib
import ctypes
import functools
import locale as locale_module
import os
import resource
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, Optional, Sequence

from . import counters
from .stats import StatsError, read_stats_file


@dataclass(frozen=True)
class ProcessMeasurement:
    command: list
    wall_time_ns: int
    cpu_time_ns: int
    peak_rss_bytes: int
    exit_code: int
    stdout: bytes
    stderr: bytes
    timed_out: bool
    runtime_stats: Optional[Dict[str, int]] = None
    stats_error: Optional[str] = None
    instructions: Optional[int] = None
    cycles: Optional[int] = None
    environment: Dict[str, str] = field(default_factory=dict)


class _AlarmExpired(Exception):
    pass


# Every child process runs under a fixed locale so tool output is byte-stable
# across machines, but that locale must be UTF-8: ``aihc`` writes core files
# containing characters like U+2200 FOR ALL, and a GHC-compiled program under
# ``LC_ALL=C`` gets ASCII output handles and dies with
# ``commitAndReleaseBuffer: invalid argument``.  ``C.UTF-8`` is the neutral
# choice and exists on glibc; macOS needs one of the fallbacks.
_UTF8_LOCALES = ("C.UTF-8", "C.utf8", "en_US.UTF-8", "en_US.utf8")


@functools.lru_cache(maxsize=1)
def utf8_locale() -> Optional[str]:
    """The most neutral UTF-8 locale this machine supports, or ``None``.

    Probing with ``setlocale`` is what the child's libc will do, so a name
    accepted here is a name the child accepts too.  The process locale is
    restored before returning; ``None`` means no candidate was supported and
    the caller should surface that rather than silently fall back to ``C``.
    """
    previous = locale_module.setlocale(locale_module.LC_CTYPE)
    try:
        for candidate in _UTF8_LOCALES:
            try:
                locale_module.setlocale(locale_module.LC_CTYPE, candidate)
            except locale_module.Error:
                continue
            return candidate
        return None
    finally:
        locale_module.setlocale(locale_module.LC_CTYPE, previous)


def _base_environment() -> Dict[str, str]:
    """A child environment with a deterministic, UTF-8 locale."""
    environment = os.environ.copy()
    environment["LC_ALL"] = utf8_locale() or "C.UTF-8"
    return environment



#: ``ADDR_NO_RANDOMIZE`` of ``personality(2)``, and the argument that only asks.
_ADDR_NO_RANDOMIZE = 0x0040000
_PERSONALITY_QUERY = 0xFFFFFFFF


@contextlib.contextmanager
def fixed_address_layout() -> Iterator[None]:
    """Give each process that starts in this block the same address layout.

    Linux puts the stack, the heap and the libraries at random addresses, and
    the instruction count of a program changes with them by up to 0.25%. With
    a fixed layout, two runs of a program retire the same number to one part
    in a million. A child inherits the personality of the runner, so the
    runner sets its own and puts it back.

    This does nothing in a container that does not permit the call, and on
    macOS, where it did not decrease the spread of the runs. For the compiles
    on macOS, see ``exec_at_fixed_addresses``.
    """
    if not sys.platform.startswith("linux"):
        yield
        return
    personality = ctypes.CDLL(None, use_errno=True).personality
    personality.argtypes = [ctypes.c_ulong]
    previous = personality(_PERSONALITY_QUERY)
    changed = previous != -1 and personality(previous | _ADDR_NO_RANDOMIZE) != -1
    try:
        yield
    finally:
        if changed:
            personality(previous)


#: The flags of ``posix_spawn`` on macOS: replace the calling process, and do
#: not randomize the addresses. The second one is not in the public headers.
#: ``lldb`` uses it.
_POSIX_SPAWN_SETEXEC = 0x0040
_POSIX_SPAWN_DISABLE_ASLR = 0x0100


def exec_at_fixed_addresses(argv: Sequence[str], environment: Dict[str, str]) -> None:
    """Replace this process with a command at fixed addresses, on macOS.

    This is for ``preexec_fn`` of ``subprocess``. The instruction count of
    the compiler changes with the addresses. With fixed ones, the standard deviation of the instruction count of a compile
    decreased by 30% to 72% in seven comparisons on an Apple M4 Pro. If the
    call fails, this returns and ``subprocess`` starts the command as usual.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    attributes = ctypes.c_void_p()
    libc.posix_spawnattr_init(ctypes.byref(attributes))
    libc.posix_spawnattr_setflags(ctypes.byref(attributes), ctypes.c_short(_POSIX_SPAWN_SETEXEC | _POSIX_SPAWN_DISABLE_ASLR))
    arguments = (ctypes.c_char_p * (len(argv) + 1))(*map(os.fsencode, argv), None)
    variables = (ctypes.c_char_p * (len(environment) + 1))(*(os.fsencode(f"{name}={value}") for name, value in environment.items()), None)
    libc.posix_spawnp(None, os.fsencode(argv[0]), None, ctypes.byref(attributes), arguments, variables)


def run_measured(
    command: Iterable[str],
    cwd: Path,
    timeout_seconds: float,
    environment_overrides: Optional[Dict[str, str]] = None,
    stats_file: Optional[str] = None,
    stats_format: Optional[str] = None,
    open_counters: Callable[[], counters.CounterSession] = counters.open_session,
    before_exec: Optional[Callable[[Sequence[str], Dict[str, str]], None]] = None,
) -> ProcessMeasurement:
    """Run one benchmark process and measure it through ``wait4``.

    Instruction and cycle counts come from ``open_counters`` (see
    ``counters``) and are read once the process has exited, before it is
    reaped; a timed-out process has none.

    ``stats_file`` names a file the process may write runtime statistics to.
    It is removed before the process starts, so a file present afterwards was
    written by this invocation. A process that writes nothing is measured
    without runtime statistics rather than failing.

    ``before_exec`` gets the command and its environment in the new process,
    before the command starts there.
    """
    argv = list(command)
    if not argv:
        raise ValueError("cannot run an empty command")
    environment = _base_environment()
    environment.update(environment_overrides or {})
    if stats_file:
        try:
            os.unlink(stats_file)
        except FileNotFoundError:
            pass

    with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file, open_counters() as session:
        start = time.perf_counter_ns()
        process = subprocess.Popen(
            argv,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=stdout_file,
            stderr=stderr_file,
            start_new_session=True,
            env=environment,
            preexec_fn=functools.partial(before_exec, argv, environment) if before_exec else None,
        )
        timed_out = False
        usage = None
        status = 0
        counts = None
        previous_handler = signal.getsignal(signal.SIGALRM)

        def expire(_signum: int, _frame: object) -> None:
            raise _AlarmExpired()

        try:
            signal.signal(signal.SIGALRM, expire)
            signal.setitimer(signal.ITIMER_REAL, timeout_seconds)
            session.wait_exited(process.pid)
            counts = session.read(process.pid)
            _, status, usage = os.wait4(process.pid, 0)
        except _AlarmExpired:
            timed_out = True
            counts = None
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            _, status, usage = os.wait4(process.pid, 0)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_handler)

        finish = time.perf_counter_ns()
        exit_code = os.waitstatus_to_exitcode(status)
        process.returncode = exit_code
        stdout_file.seek(0)
        stderr_file.seek(0)
        stdout = stdout_file.read()
        stderr = stderr_file.read()

    peak_rss = int(usage.ru_maxrss) if usage else 0
    if not sys.platform.startswith(("darwin", "freebsd")):
        peak_rss *= 1024
    cpu_time_ns = round((usage.ru_utime + usage.ru_stime) * 1_000_000_000) if usage else 0

    runtime_stats = None
    stats_error = None
    if stats_file and not timed_out and exit_code == 0:
        try:
            runtime_stats = read_stats_file(stats_file, stats_format)
        except StatsError as error:
            stats_error = str(error)
    if stats_file:
        try:
            os.unlink(stats_file)
        except FileNotFoundError:
            pass

    return ProcessMeasurement(
        command=argv,
        wall_time_ns=finish - start,
        cpu_time_ns=cpu_time_ns,
        peak_rss_bytes=peak_rss,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        runtime_stats=runtime_stats,
        stats_error=stats_error,
        instructions=counts[0] if counts else None,
        cycles=counts[1] if counts else None,
        environment=dict(environment_overrides or {}),
    )


#: The soft limit on open files every compiler and program the suite runs
#: gets, when the hard limit allows it. The systemd user manager on the Linux
#: workers gives a service 65536; launchd on macOS gives it 256, and the
#: MicroHs benchmark compiled by AIHC died there with ``openFile: resource
#: exhausted (Too many open files)`` at O2 and Os while the same program
#: compiled by GHC ran. Whether a runtime closes a file handle at end of
#: input or waits for its collector is a property of the compiler, and it
#: shows up in the measured numbers either way; a limit that differs by
#: platform would hide it on one machine and fail the cell on another.
OPEN_FILES_LIMIT = 65536


def raise_open_files_limit() -> int:
    """Raise this process's soft open-file limit, inherited by every child.

    Returns the soft limit in force afterwards.
    """
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = OPEN_FILES_LIMIT if hard == resource.RLIM_INFINITY else min(OPEN_FILES_LIMIT, hard)
    if soft != resource.RLIM_INFINITY and soft < wanted:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
        except (ValueError, OSError):
            return soft
        return wanted
    return soft


def run_command_counted(
    command: Iterable[str],
    cwd: Path,
    timeout_seconds: float,
    environment_overrides: Optional[Dict[str, str]] = None,
) -> subprocess.CompletedProcess:
    """``run_command`` that also says what the command cost.

    The result has two more attributes: ``cpu_time_ns``, the user and system
    time of the command and of the children it waited for, and
    ``instructions``, which is ``None`` on a machine without counters. On
    Linux the instructions include every child. On macOS they are those of
    the command's own process, so the C compiler and the linker that a
    compiler starts are not in them. On macOS the command runs at fixed
    addresses.

    A command that runs out of time raises ``subprocess.TimeoutExpired``, as
    ``run_command`` does.
    """
    argv = list(command)
    before_exec = exec_at_fixed_addresses if sys.platform == "darwin" else None
    measured = run_measured(argv, cwd, timeout_seconds, environment_overrides, before_exec=before_exec)
    if measured.timed_out:
        raise subprocess.TimeoutExpired(argv, timeout_seconds)
    completed = subprocess.CompletedProcess(
        argv,
        measured.exit_code,
        measured.stdout.decode("utf-8", errors="replace"),
        measured.stderr.decode("utf-8", errors="replace"),
    )
    completed.cpu_time_ns = measured.cpu_time_ns  # type: ignore[attr-defined]
    completed.instructions = measured.instructions  # type: ignore[attr-defined]
    return completed


def run_measured_fixed(*arguments: Any, **options: Any) -> ProcessMeasurement:
    """``run_measured`` with a fixed address layout, for the runs of ``score``."""
    with fixed_address_layout():
        return run_measured(*arguments, **options)


def run_command(
    command: Iterable[str],
    cwd: Path,
    timeout_seconds: float,
    environment_overrides: Optional[Dict[str, str]] = None,
) -> subprocess.CompletedProcess:
    """Run a command to completion, killing its whole process tree on timeout.

    ``subprocess.run(timeout=...)`` kills only the direct child and then
    waits for its pipes to close, which the grandchildren still hold open:
    a cabal build timed out in ``compile_with_cabal.py`` kept cabal and ghc
    running, and the call returned only when they finished, so the timeout
    never cut a slow compile short. The command gets a session of its own
    and the timeout kills that whole process group instead.
    """
    environment = _base_environment()
    environment.update(environment_overrides or {})
    with subprocess.Popen(
        list(command),
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout_seconds)
        except BaseException:
            # A timeout, or the runner itself being interrupted: the new
            # session no longer receives the terminal's SIGINT, so nothing
            # else would stop the tree.
            _kill_process_group(process)
            raise
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


def remove_stale_cabal_semaphores(shared_memory: Path = Path("/dev/shm")) -> int:
    """Delete the jobserver semaphores that killed cabal builds left behind.

    Cabal names its ``-jsem`` semaphore ``cabal_semaphore_<one character>`` and
    fails with ``semOpen: already exists`` when the name is taken. A build
    killed on a timeout (SIGKILL to its process group) never unlinks it, so
    they pile up in ``/dev/shm`` until every GHC compile on the machine fails,
    which surfaced as a baseline guard error and no uploads. Nothing is
    removed while any cabal process is alive, because it could own one.
    Returns the number removed; a machine without ``/dev/shm`` removes none.
    """
    if not shared_memory.is_dir():
        return 0
    stale = sorted(shared_memory.glob("sem.cabal_semaphore_*"))
    if not stale:
        return 0
    try:
        running = subprocess.run(["pgrep", "-x", "cabal"], capture_output=True, check=False).returncode == 0
    except OSError:
        return 0
    if running:
        return 0
    removed = 0
    for path in stale:
        try:
            path.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def _kill_process_group(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        process.kill()
    try:
        # Collect what was written; a descendant that left the group could
        # still hold a pipe, so this does not wait on it for long.
        process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        pass
