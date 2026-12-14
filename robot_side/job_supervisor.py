# -*- coding: utf-8 -*-
"""Robot-Side PGID Process Supervisor & Disk Guard (Pure Python 3.6.9, ZERO torch imports).

Spawns child processes with start_new_session=True (no shell interpolation, no PTY),
persists (boot_id, pid, pgid, proc_start_ticks) identity under state_dir/jobs/<job_id>.json,
isolates rosbag recorders under SIGINT_ONLY (never SIGKILL even on E-STOP), and rotates logs.
"""

from contextlib import contextmanager
import inspect
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, BinaryIO, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

try:
    from robot_side.safety_constants import (
        BAG_FINALIZE_TIMEOUT_SEC,
        RECORDER_AUTO_STOP_MB,
        STOP_POLICIES,
        STOP_POLICY_SIGINT_ONLY,
        STOP_POLICY_SIGINT_THEN_TERM,
    )
except ImportError:
    from safety_constants import (  # type: ignore
        BAG_FINALIZE_TIMEOUT_SEC,
        RECORDER_AUTO_STOP_MB,
        STOP_POLICIES,
        STOP_POLICY_SIGINT_ONLY,
        STOP_POLICY_SIGINT_THEN_TERM,
    )

TERMINAL_JOB_STATES = ("STOPPED", "EXITED", "STALE")


class PreSpawnRejectionError(ValueError):
    """Raised strictly before any child process is spawned (safe to release claims)."""


class DuplicateJobError(PreSpawnRejectionError):
    """Raised when start_job is called for a job_id whose process is still verified ALIVE."""


def _spawn_with_posix_detached_log_pump(
    argv_list,
    resolved_cwd,
    merged_env,
    log_path,
    log_max_bytes,
    log_backups,
    popen_fn=subprocess.Popen,
    pipe_fn=os.pipe,
    close_fn=os.close,
):
    # type: (List[str], str, Dict[str, str], str, int, int, Callable[..., Any], Callable[[], Tuple[int, int]], Callable[[int], None]) -> Any
    """Spawn target job piped into a detached rotating --log-pump process without leaking pipe fds."""
    r_fd, w_fd = pipe_fn()
    r_fd_open = True
    w_fd_open = True
    proc = None
    try:
        try:
            proc = popen_fn(
                argv_list,
                cwd=resolved_cwd,
                env=merged_env,
                stdin=subprocess.DEVNULL,
                stdout=w_fd,
                stderr=w_fd,
                start_new_session=True,
                close_fds=True,
            )
        finally:
            close_fn(w_fd)
            w_fd_open = False

        try:
            popen_fn(
                [
                    sys.executable,
                    os.path.abspath(__file__),
                    "--log-pump",
                    log_path,
                    str(log_max_bytes),
                    str(log_backups),
                ],
                stdin=r_fd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
        finally:
            close_fn(r_fd)
            r_fd_open = False

        return proc
    except Exception:
        if w_fd_open:
            try:
                close_fn(w_fd)
            except OSError:
                pass
        if r_fd_open:
            try:
                close_fn(r_fd)
            except OSError:
                pass
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
        raise


def parse_proc_stat_start_ticks(stat_text):
    # type: (str) -> Optional[int]
    """Extract field 22 (starttime in clock ticks) from Linux /proc/<pid>/stat content.

    Handles process comm names containing spaces or nested parentheses by splitting
    after the final ')' character.
    """
    if not stat_text:
        return None
    rparen = stat_text.rfind(")")
    if rparen < 0:
        return None
    fields_after_comm = stat_text[rparen + 1 :].strip().split()
    # Field 3 is fields_after_comm[0]; Field 22 is index 22 - 3 == 19.
    if len(fields_after_comm) <= 19:
        return None
    try:
        return int(fields_after_comm[19])
    except ValueError:
        return None


def read_system_boot_id(proc_root="/proc"):
    # type: (str) -> str
    boot_id_path = os.path.join(proc_root, "sys", "kernel", "random", "boot_id")
    if os.path.isfile(boot_id_path):
        try:
            with open(boot_id_path, "r", encoding="utf-8") as fh:
                val = fh.read().strip()
                if val:
                    return val
        except OSError:
            pass
    return "local-boot-fallback"


def read_live_proc_start_ticks(pid, proc_root="/proc"):
    # type: (int, str) -> Optional[int]
    """Return kernel process start ticks for live pid, or None if process is not alive."""
    pid_int = int(pid)
    if pid_int <= 0:
        return None

    stat_path = os.path.join(proc_root, str(pid_int), "stat")
    if os.path.isfile(stat_path):
        try:
            with open(stat_path, "r", encoding="utf-8", errors="replace") as fh:
                return parse_proc_stat_start_ticks(fh.read())
        except OSError:
            return None

    if os.name == "nt":
        return _read_windows_proc_start_ticks(pid_int)

    return None


def _read_windows_proc_start_ticks(pid):
    # type: (int) -> Optional[int]
    import ctypes
    import ctypes.wintypes as wt

    process_query_limited_information = 0x1000
    still_active = 259
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(process_query_limited_information, False, int(pid))
    if not handle:
        return None
    try:
        exit_code = wt.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return None
        if int(exit_code.value) != still_active:
            return None
        ct = wt.FILETIME()
        et = wt.FILETIME()
        kt = wt.FILETIME()
        ut = wt.FILETIME()
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(ct),
            ctypes.byref(et),
            ctypes.byref(kt),
            ctypes.byref(ut),
        ):
            return None
        return (int(ct.dwHighDateTime) << 32) | int(ct.dwLowDateTime)
    finally:
        kernel32.CloseHandle(handle)


def default_disk_free_mib(target_path):
    # type: (str) -> float
    usage = shutil.disk_usage(target_path)
    return float(usage.free) / (1024.0 * 1024.0)


def _default_signal_pgid(pgid, sig_name, proc=None):
    # type: (int, str, Any) -> None
    """Send signal to process group on POSIX; use Popen terminate/kill shim on Windows."""
    if os.name == "posix":
        sig_map = {
            "SIGINT": signal.SIGINT,
            "SIGTERM": signal.SIGTERM,
            "SIGKILL": getattr(signal, "SIGKILL", 9),
        }
        sig_num = sig_map[sig_name]
        try:
            os.killpg(int(pgid), sig_num)
        except ProcessLookupError:
            return
        return

    # Windows unit-test fallback shim (task-2-brief.md Step 3)
    if proc is not None:
        if proc.poll() is not None:
            return
        if sig_name in ("SIGINT", "SIGTERM"):
            proc.send_signal(signal.SIGTERM)
        else:
            proc.kill()
        return

    try:
        if sig_name == "SIGINT" and hasattr(signal, "CTRL_BREAK_EVENT"):
            try:
                os.kill(int(pgid), signal.CTRL_BREAK_EVENT)
            except OSError:
                os.kill(int(pgid), signal.SIGTERM)
        else:
            os.kill(int(pgid), signal.SIGTERM)
    except OSError:
        return


class RotatingJobLogWriter(object):
    """Binary size-bounded log writer keeping at most backup_count rotated files."""

    def __init__(self, log_path, max_bytes=5242880, backup_count=3):
        # type: (str, int, int) -> None
        self._log_path = str(log_path)
        self._max_bytes = max(64, int(max_bytes))
        self._backup_count = max(0, int(backup_count))
        self._lock = threading.Lock()
        parent_dir = os.path.dirname(self._log_path)
        if parent_dir and not os.path.isdir(parent_dir):
            os.makedirs(parent_dir, exist_ok=True)
        self._fh = open(self._log_path, "ab")  # type: Optional[BinaryIO]
        self._current_size = int(os.path.getsize(self._log_path))

    def _rotate_unlocked(self):
        # type: () -> None
        if self._fh is not None:
            self._fh.flush()
            self._fh.close()
            self._fh = None

        if self._backup_count <= 0:
            self._fh = open(self._log_path, "wb")
            self._current_size = 0
            return

        oldest = "{}.{}".format(self._log_path, self._backup_count)
        if os.path.exists(oldest):
            try:
                os.remove(oldest)
            except OSError:
                pass

        for idx in range(self._backup_count - 1, 0, -1):
            src = "{}.{}".format(self._log_path, idx)
            dst = "{}.{}".format(self._log_path, idx + 1)
            if os.path.exists(src):
                os.replace(src, dst)

        if os.path.exists(self._log_path):
            os.replace(self._log_path, "{}.1".format(self._log_path))

        self._fh = open(self._log_path, "wb")
        self._current_size = 0

    def write(self, data):
        # type: (bytes) -> None
        if not data:
            return
        with self._lock:
            if self._fh is None:
                return
            if len(data) <= self._max_bytes:
                if self._current_size > 0 and (self._current_size + len(data)) > self._max_bytes:
                    self._rotate_unlocked()
                if self._fh is not None:
                    self._fh.write(data)
                    self._fh.flush()
                    self._current_size += len(data)
                return

            # Oversized single chunk: split so no file ever exceeds _max_bytes
            offset = 0
            total = len(data)
            while offset < total:
                if self._current_size >= self._max_bytes:
                    self._rotate_unlocked()
                space = self._max_bytes - self._current_size
                piece = data[offset : offset + space]
                if self._fh is not None:
                    self._fh.write(piece)
                    self._fh.flush()
                    self._current_size += len(piece)
                offset += len(piece)

    def close(self):
        # type: () -> None
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.flush()
                finally:
                    self._fh.close()
                    self._fh = None


def _pump_stream_to_rotating_log(stream, log_path, max_bytes, backup_count):
    # type: (Any, str, int, int) -> None
    writer = None  # type: Optional[RotatingJobLogWriter]
    try:
        try:
            writer = RotatingJobLogWriter(log_path, max_bytes=max_bytes, backup_count=backup_count)
        except Exception:
            pass
        while True:
            line = stream.readline()
            if not line:
                break
            if isinstance(line, str):
                raw = line.encode("utf-8", errors="replace")
            else:
                raw = line
            if writer is not None:
                try:
                    writer.write(raw)
                except Exception:
                    try:
                        writer.close()
                    except Exception:
                        pass
                    writer = None
                    # Keep draining after any log I/O failure so the child
                    # neither blocks on a full pipe nor receives SIGPIPE.
    finally:
        try:
            stream.close()
        except Exception:
            pass
        if writer is not None:
            try:
                writer.close()
            except Exception:
                pass


def _monitor_signal_handler(signum, frame):
    # type: (int, Any) -> None
    # The OS delivers group signals directly to the child. Stay alive to reap it.
    pass


def _exec_monitor(exit_json_path, boot_id, log_path, max_bytes, backup_count, child_argv):
    # type: (str, str, str, int, int, List[str]) -> int
    monitor_signals = [signal.SIGINT]
    if os.name == "posix":
        monitor_signals.append(signal.SIGTERM)
    elif hasattr(signal, "SIGBREAK"):
        monitor_signals.append(signal.SIGBREAK)
    for sig in monitor_signals:
        # Python handlers reset to SIG_DFL at exec; SIG_IGN would survive exec.
        signal.signal(sig, _monitor_signal_handler)
    try:
        child = subprocess.Popen(
            child_argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            close_fds=True,
        )
        child_ticks = read_live_proc_start_ticks(int(child.pid))
    except OSError as exc:
        sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}) + "\n")
        sys.stdout.flush()
        sys.stdout.close()
        return 1

    monitor_ticks = read_live_proc_start_ticks(os.getpid())
    if monitor_ticks is None:
        monitor_ticks = 1
    sys.stdout.write(json.dumps({
        "ok": True,
        "monitor_pid": int(os.getpid()),
        "child_pid": int(child.pid),
        "child_start_ticks": int(child_ticks) if child_ticks is not None else None,
        "monitor_ticks": int(monitor_ticks),
    }) + "\n")
    sys.stdout.flush()
    # Release the one-line handshake pipe before draining the worker's logs.
    with open(os.devnull, "wb") as devnull:
        os.dup2(devnull.fileno(), 1)
    sys.stdout.close()

    try:
        auto_stop_mib = float(os.environ.get("JETAUTO_MONITOR_AUTO_STOP_MIB", "0") or 0)
        if not math.isfinite(auto_stop_mib):
            raise ValueError("non-finite disk threshold")
    except (ValueError, OverflowError):
        auto_stop_mib = float(RECORDER_AUTO_STOP_MB)
    try:
        poll_sec = float(os.environ.get("JETAUTO_MONITOR_DISK_POLL_SEC", "2.0"))
        if not math.isfinite(poll_sec) or poll_sec <= 0:
            raise ValueError("invalid disk poll interval")
    except (ValueError, OverflowError):
        poll_sec = 2.0
    disk_poll_stop = threading.Event()
    if auto_stop_mib > 0:
        def watch_recorder_disk():
            # This monitor and the recorder share a dedicated process group.
            # Interrupt once only; never escalate while rosbag finalizes its index.
            target = os.path.dirname(os.path.abspath(exit_json_path))
            while not disk_poll_stop.wait(poll_sec) and child.poll() is None:
                try:
                    free_mib = default_disk_free_mib(target)
                except OSError:
                    free_mib = -1.0
                if not math.isfinite(free_mib) or free_mib < auto_stop_mib:
                    try:
                        if os.name == "posix":
                            os.killpg(os.getpgrp(), signal.SIGINT)
                        else:
                            os.kill(os.getpid(), signal.CTRL_BREAK_EVENT)
                    except OSError:
                        pass
                    return
        disk_thread = threading.Thread(target=watch_recorder_disk, daemon=True)
        disk_thread.start()

    try:
        _pump_stream_to_rotating_log(child.stdout, log_path, max_bytes, backup_count)
    except Exception:
        pass
    rc = int(child.wait())
    disk_poll_stop.set()
    result = {
        "boot_id": boot_id, "pid": os.getpid(), "proc_start_ticks": int(monitor_ticks),
        "child_pid": int(child.pid), "exit_code": rc, "finished_at": time.time(),
    }
    try:
        with open(exit_json_path + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(result, fh, sort_keys=True)
        os.replace(exit_json_path + ".tmp", exit_json_path)
    except OSError:
        try:
            os.remove(exit_json_path + ".tmp")
        except OSError:
            pass
    return 0


def _spawn_with_detached_exit_monitor(
    argv_list, resolved_cwd, merged_env, exit_json_path, boot_id,
    log_path, log_max_bytes, log_backups,
):
    # type: (List[str], str, Dict[str, str], str, str, str, int, int) -> Tuple[Any, int, int, int, Optional[int]]
    options = {}  # type: Dict[str, Any]
    if os.name == "posix":
        options["start_new_session"] = True
    else:
        options["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        proc = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--exec-monitor", exit_json_path,
             boot_id, log_path, str(log_max_bytes), str(log_backups), "--"] + argv_list,
            cwd=resolved_cwd,
            env=merged_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            **options
        )
    except OSError as exc:
        raise PreSpawnRejectionError(str(exc))
    try:
        handshake = json.loads(proc.stdout.readline().decode("utf-8"))
        if not handshake.get("ok"):
            raise PreSpawnRejectionError(handshake.get("error") or "Monitor failed to spawn child")
        ticks = int(handshake["monitor_ticks"])
        mon_pid = int(handshake.get("monitor_pid", proc.pid))
        child_pid = int(handshake["child_pid"])
        child_ticks = handshake.get("child_start_ticks")
        if child_ticks is not None:
            child_ticks = int(child_ticks)
    except Exception:
        proc.wait(timeout=5)
        raise
    finally:
        proc.stdout.close()
    # Retain Popen for reaping, but never treat the monitor's rc as the child's rc.
    proc._is_exit_monitor = True
    return (proc, mon_pid, ticks, child_pid, child_ticks)


def _validate_job_id(job_id):
    # type: (str) -> str
    cleaned = str(job_id or "").strip()
    if not cleaned:
        raise PreSpawnRejectionError("job_id must be non-empty")
    if "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise PreSpawnRejectionError("Invalid job_id (path separators forbidden): {}".format(cleaned))
    return cleaned


class JobSupervisorCore(object):
    """Manages robot-side child process lifecycles with PGID & start-ticks verification."""

    def __init__(
        self,
        state_dir,
        boot_id_fn=None,
        disk_free_mib_fn=None,
        log_max_bytes=5242880,
        log_backups=3,
        proc_start_ticks_fn=None,
        signal_fn=None,
        sigint_only_timeout_sec=BAG_FINALIZE_TIMEOUT_SEC,
        int_grace_sec=1.0,
        term_grace_sec=1.0,
    ):
        # type: (str, Optional[Callable[[], str]], Optional[Callable[[], float]], int, int, Optional[Callable[[int], Optional[int]]], Optional[Callable[[int, str, Any], None]], float, float, float) -> None
        self._state_dir = os.path.abspath(str(state_dir))
        self._jobs_dir = os.path.join(self._state_dir, "jobs")
        self._logs_dir = os.path.join(self._state_dir, "logs")
        os.makedirs(self._jobs_dir, exist_ok=True)
        os.makedirs(self._logs_dir, exist_ok=True)

        self._boot_id_fn = boot_id_fn if boot_id_fn is not None else read_system_boot_id
        self._disk_free_mib_fn = (
            disk_free_mib_fn
            if disk_free_mib_fn is not None
            else (lambda: default_disk_free_mib(self._state_dir))
        )
        self._proc_start_ticks_fn = (
            proc_start_ticks_fn
            if proc_start_ticks_fn is not None
            else read_live_proc_start_ticks
        )
        self._signal_fn = signal_fn if signal_fn is not None else _default_signal_pgid

        self._log_max_bytes = int(log_max_bytes)
        self._log_backups = int(log_backups)
        self._sigint_only_timeout_sec = float(sigint_only_timeout_sec)
        self._int_grace_sec = float(int_grace_sec)
        self._term_grace_sec = float(term_grace_sec)
        self._recorder_auto_stop_mib = RECORDER_AUTO_STOP_MB

        self._lock = threading.RLock()
        self._held_file_locks = {}  # type: Dict[str, int]
        self._live_procs = {}  # type: Dict[str, Tuple[subprocess.Popen, str, int]]
        self._log_threads = {}  # type: Dict[str, threading.Thread]

    @contextmanager
    def _job_file_lock(self, job_id):
        # type: (str) -> Iterator[None]
        clean_id = _validate_job_id(job_id)
        with self._lock:
            depth = int(self._held_file_locks.get(clean_id, 0))
            if depth > 0:
                self._held_file_locks[clean_id] = depth + 1
                reentered = True
            else:
                reentered = False
        if reentered:
            try:
                yield
            finally:
                with self._lock:
                    new_depth = int(self._held_file_locks.get(clean_id, 1)) - 1
                    if new_depth <= 0:
                        self._held_file_locks.pop(clean_id, None)
                    else:
                        self._held_file_locks[clean_id] = new_depth
            return

        lock_path = os.path.join(self._jobs_dir, "{}.lock".format(clean_id))
        fh = open(lock_path, "a+b")
        locked = False
        try:
            if os.fstat(fh.fileno()).st_size == 0:
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                deadline = time.monotonic() + 30.0
                while True:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.02)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                locked = True
            with self._lock:
                self._held_file_locks[clean_id] = 1
            try:
                yield
            finally:
                with self._lock:
                    new_depth = int(self._held_file_locks.get(clean_id, 1)) - 1
                    if new_depth <= 0:
                        self._held_file_locks.pop(clean_id, None)
                    else:
                        self._held_file_locks[clean_id] = new_depth
        finally:
            try:
                if locked:
                    fh.seek(0)
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                fh.close()

    def _job_json_path(self, job_id):
        # type: (str) -> str
        return os.path.join(self._jobs_dir, "{}.json".format(_validate_job_id(job_id)))

    def _persist_record(self, record):
        # type: (Dict[str, Any]) -> None
        target_path = self._job_json_path(record["job_id"])
        tmp_path = target_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(record, fh, indent=2, sort_keys=True)
        os.replace(tmp_path, target_path)

    def _load_record(self, job_id):
        # type: (str) -> Dict[str, Any]
        path = self._job_json_path(job_id)
        if not os.path.isfile(path):
            raise KeyError("Unknown job_id: {}".format(job_id))
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def _read_persisted_exit_code(self, record):
        # type: (Dict[str, Any]) -> Optional[int]
        path = os.path.join(self._jobs_dir, "{}.exit.json".format(
            _validate_job_id(record["job_id"])))
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                return None
            if (data.get("boot_id") != record.get("boot_id")
                    or int(data.get("pid", -1)) != int(record.get("pid", -1))
                    or int(data.get("proc_start_ticks", -1))
                    != int(record.get("proc_start_ticks", -1))):
                return None
            rc = data.get("exit_code")
            return rc if type(rc) is int else None
        except (OSError, ValueError, TypeError):
            return None

    def _populate_exit_code(self, record):
        # type: (Dict[str, Any]) -> None
        if record.get("exit_code") is None:
            record["exit_code"] = self._read_persisted_exit_code(record)
        if record.get("exit_code") is None and "SIGKILL" in record.get("signals_sent", []):
            record["exit_code"] = -9

    def _get_verified_proc(self, record):
        # type: (Dict[str, Any]) -> Optional[subprocess.Popen]
        entry = self._live_procs.get(record["job_id"])
        if entry is None:
            return None
        proc, boot_id, start_ticks = entry
        if getattr(proc, "_is_exit_monitor", False):
            proc.poll()
            return None
        if (
            proc.pid == record.get("pid")
            and boot_id == record.get("boot_id")
            and int(start_ticks) == int(record.get("proc_start_ticks", -1))
        ):
            return proc
        return None

    def _finish_log_thread(self, job_id, timeout_sec=1.5):
        # type: (str, float) -> None
        thread = self._log_threads.pop(job_id, None)
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout_sec)

    def _is_verified_child_alive(self, record):
        # type: (Dict[str, Any]) -> bool
        child_pid = record.get("child_pid")
        child_ticks = record.get("child_start_ticks")
        return (
            child_pid is not None
            and child_ticks is not None
            and self._proc_start_ticks_fn(int(child_pid)) == int(child_ticks)
        )

    def _check_identity(self, record):
        # type: (Dict[str, Any]) -> Tuple[str, Optional[int]]
        """Verify stored (boot_id, pid, proc_start_ticks) against the live OS."""
        current_boot = str(self._boot_id_fn())
        if record.get("boot_id") != current_boot:
            return ("STALE_BOOT", None)

        if record.get("pid") is None:
            return ("UNPERSISTED_SPAWN", None)

        persisted_rc = self._read_persisted_exit_code(record)
        if persisted_rc is not None:
            return ("DEAD", persisted_rc)

        proc = self._get_verified_proc(record)
        if proc is not None and proc.poll() is not None:
            return ("DEAD", int(proc.returncode))

        live_ticks = self._proc_start_ticks_fn(int(record["pid"]))
        if live_ticks is None:
            if self._is_verified_child_alive(record):
                return ("ALIVE", None)
            exit_code = None  # type: Optional[int]
            if proc is not None and proc.poll() is not None:
                exit_code = int(proc.returncode)
            return ("DEAD", exit_code)

        if int(live_ticks) != int(record.get("proc_start_ticks", -1)):
            if os.name != "posix" and self._is_verified_child_alive(record):
                return ("ALIVE", None)
            return ("STALE_TICKS", None)

        return ("ALIVE", None)

    def _wait_for_exit(self, record, timeout_sec):
        # type: (Dict[str, Any], float) -> bool
        proc = self._get_verified_proc(record)
        deadline = time.monotonic() + max(0.01, float(timeout_sec))
        while time.monotonic() < deadline:
            if proc is not None and proc.poll() is not None:
                return True
            status, _ = self._check_identity(record)
            if status != "ALIVE":
                return True
            time.sleep(0.02)
        if proc is not None and proc.poll() is not None:
            return True
        status_end, _ = self._check_identity(record)
        return status_end != "ALIVE"

    def start_job(
        self,
        job_id,
        role,
        argv,
        cwd,
        env,
        stop_policy,
        detached_log_pump=False,
        path_checks=None,
    ):
        # type: (str, str, List[str], str, Dict[str, str], str, bool, Optional[Sequence[Dict[str, Any]]]) -> Dict[str, Any]
        clean_id = _validate_job_id(job_id)
        role_clean = str(role or "").strip()
        if not role_clean:
            raise PreSpawnRejectionError("role must be non-empty")
        if stop_policy not in STOP_POLICIES:
            raise PreSpawnRejectionError(
                "Invalid stop_policy {!r}; expected one of {}".format(
                    stop_policy, STOP_POLICIES
                )
            )
        if role_clean == "recorder" and stop_policy != STOP_POLICY_SIGINT_ONLY:
            raise PreSpawnRejectionError("Recorder jobs MUST use stop_policy='SIGINT_ONLY'")
        if not argv or not isinstance(argv, (list, tuple)):
            raise PreSpawnRejectionError("argv must be a non-empty list of strings")

        for chk in (path_checks or []):
            root = str(chk.get("root") or "")
            candidate = str(chk.get("path") or "")
            is_dir = bool(chk.get("directory", False))
            real_root = os.path.realpath(root)
            real_path = os.path.realpath(candidate)
            try:
                contained = os.path.commonpath([real_root, real_path]) == real_root
            except ValueError:
                contained = False
            if not contained or (not is_dir and real_path == real_root):
                raise PreSpawnRejectionError("Resolved robot path escapes declared root: {!r} -> {!r} (root {!r})".format(
                    candidate, real_path, real_root))

        argv_list = [str(item) for item in argv]
        resolved_cwd = os.path.abspath(str(cwd)) if cwd else os.getcwd()
        merged_env = os.environ.copy()
        for k, v in (env or {}).items():
            merged_env[str(k)] = str(v)
        if detached_log_pump and role_clean == "recorder":
            merged_env["JETAUTO_MONITOR_AUTO_STOP_MIB"] = str(self._recorder_auto_stop_mib)
            merged_env.setdefault("JETAUTO_MONITOR_DISK_POLL_SEC", "2.0")

        log_path = os.path.join(self._logs_dir, "{}.log".format(clean_id))
        boot_id = str(self._boot_id_fn())

        with self._lock, self._job_file_lock(clean_id):
            existing_json_path = self._job_json_path(clean_id)
            if os.path.isfile(existing_json_path):
                existing_rec = self._load_record(clean_id)
                if existing_rec.get("cancelled_before_start"):
                    raise PreSpawnRejectionError(
                        "Job {!r} was cancelled before spawn".format(clean_id)
                    )
                if existing_rec.get("state") not in TERMINAL_JOB_STATES:
                    id_state, dead_rc = self._check_identity(existing_rec)
                    if id_state == "ALIVE":
                        raise DuplicateJobError(
                            "Job {!r} is already running (pid={}, pgid={})".format(
                                clean_id,
                                existing_rec.get("pid"),
                                existing_rec.get("pgid"),
                            )
                        )
                    if id_state == "UNPERSISTED_SPAWN":
                        raise RuntimeError(
                            "Job {!r} has an unconfirmed post-spawn record on this boot".format(
                                clean_id
                            )
                        )
                    if id_state in ("STALE_BOOT", "STALE_TICKS"):
                        existing_rec["state"] = "STALE"
                        existing_rec["stale_reason"] = id_state.lower()
                    else:
                        existing_rec["state"] = "EXITED"
                        existing_rec["exit_code"] = dead_rc
                    self._live_procs.pop(clean_id, None)
                    self._finish_log_thread(clean_id, timeout_sec=0.2)
                    self._persist_record(existing_rec)
                else:
                    self._live_procs.pop(clean_id, None)
                    self._finish_log_thread(clean_id, timeout_sec=0.2)
            elif clean_id in self._live_procs:
                live_proc, _, _ = self._live_procs[clean_id]
                if live_proc.poll() is None:
                    raise DuplicateJobError(
                        "Job {!r} is already running (pid={})".format(
                            clean_id, live_proc.pid
                        )
                    )
                self._live_procs.pop(clean_id, None)
                self._finish_log_thread(clean_id, timeout_sec=0.2)

            monitor_pid = None  # type: Optional[int]
            monitor_ticks = None  # type: Optional[int]
            child_pid = None  # type: Optional[int]
            child_ticks = None  # type: Optional[int]
            exit_json_path = os.path.join(self._jobs_dir, "{}.exit.json".format(clean_id))
            for old_path in (exit_json_path, exit_json_path + ".tmp"):
                try:
                    os.remove(old_path)
                except FileNotFoundError:
                    pass
            starting_record = {
                "job_id": clean_id,
                "role": role_clean,
                "argv": argv_list,
                "cwd": resolved_cwd,
                "stop_policy": stop_policy,
                "pid": None,
                "pgid": None,
                "boot_id": boot_id,
                "proc_start_ticks": None,
                "child_pid": None,
                "child_start_ticks": None,
                "state": "STARTING",
                "exit_code": None,
                "log_path": log_path,
                "signals_sent": [],
                "started_at": time.time(),
            }
            try:
                self._persist_record(starting_record)
            except OSError as exc:
                raise PreSpawnRejectionError(str(exc))

            try:
                if detached_log_pump:
                    proc, monitor_pid, monitor_ticks, child_pid, child_ticks = _spawn_with_detached_exit_monitor(
                        argv_list=argv_list,
                        resolved_cwd=resolved_cwd,
                        merged_env=merged_env,
                        exit_json_path=exit_json_path,
                        boot_id=boot_id,
                        log_path=log_path,
                        log_max_bytes=self._log_max_bytes,
                        log_backups=self._log_backups,
                    )
                else:
                    try:
                        proc = subprocess.Popen(
                            argv_list,
                            cwd=resolved_cwd,
                            env=merged_env,
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            start_new_session=True,
                        )
                    except OSError as exc:
                        raise PreSpawnRejectionError(str(exc))
            except PreSpawnRejectionError:
                try:
                    os.remove(existing_json_path)
                except OSError:
                    pass
                raise

            pid = int(monitor_pid) if monitor_pid is not None else int(proc.pid)
            if hasattr(os, "getpgid"):
                try:
                    pgid = int(os.getpgid(pid))
                except OSError:
                    pgid = pid
            else:
                pgid = int(proc.pid)

            ticks = monitor_ticks if monitor_ticks is not None else self._proc_start_ticks_fn(pid)
            if ticks is None:
                ticks = 1

            if not detached_log_pump and proc.stdout is not None:
                pump_thread = threading.Thread(
                    target=_pump_stream_to_rotating_log,
                    args=(proc.stdout, log_path, self._log_max_bytes, self._log_backups),
                    name="log-pump-{}".format(clean_id),
                    daemon=True,
                )
                pump_thread.start()
                self._log_threads[clean_id] = pump_thread

            record = {
                "job_id": clean_id,
                "role": role_clean,
                "argv": argv_list,
                "cwd": resolved_cwd,
                "stop_policy": stop_policy,
                "pid": pid,
                "pgid": pgid,
                "boot_id": boot_id,
                "proc_start_ticks": int(ticks),
                "child_pid": child_pid,
                "child_start_ticks": child_ticks,
                "state": "RUNNING",
                "exit_code": None,
                "log_path": log_path,
                "signals_sent": [],
                "started_at": time.time(),
            }
            try:
                self._persist_record(record)
            except Exception:
                best_effort_sig = "SIGINT" if stop_policy == STOP_POLICY_SIGINT_ONLY else "SIGKILL"
                try:
                    self._signal_fn(int(pgid), best_effort_sig, proc)
                except Exception:
                    pass
                raise
            self._live_procs[clean_id] = (proc, boot_id, int(ticks))
            return dict(record)

    def start_group_with_rollback(self, specs, readiness_fn):
        # type: (List[Dict[str, Any]], Callable[..., bool]) -> List[Dict[str, Any]]
        if not specs:
            return []

        started_records = []  # type: List[Dict[str, Any]]
        arity = 1
        try:
            sig = inspect.signature(readiness_fn)
            positional = [
                p
                for p in sig.parameters.values()
                if p.kind
                in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                )
            ]
            if len(positional) >= 2:
                arity = 2
        except (TypeError, ValueError):
            arity = 1

        for spec in specs:
            job_id = str(spec.get("job_id") or spec.get("id") or "")
            role = str(spec.get("role") or "worker")
            default_policy = (
                STOP_POLICY_SIGINT_ONLY
                if role == "recorder"
                else STOP_POLICY_SIGINT_THEN_TERM
            )
            stop_policy = str(spec.get("stop_policy") or default_policy)
            cwd = str(spec.get("cwd") or os.getcwd())
            env = dict(spec.get("env") or {})
            argv = list(spec.get("argv") or [])

            try:
                rec = self.start_job(
                    job_id=job_id,
                    role=role,
                    argv=argv,
                    cwd=cwd,
                    env=env,
                    stop_policy=stop_policy,
                )
                started_records.append(rec)
            except Exception as exc:
                self._rollback_started(started_records)
                raise RuntimeError(
                    "Failed spawning job {!r} in group: {}".format(job_id, exc)
                )

            ready_ok = False
            ready_err = None  # type: Optional[Exception]
            try:
                if arity >= 2:
                    ready_ok = bool(readiness_fn(rec, spec))
                else:
                    ready_ok = bool(readiness_fn(rec))
            except Exception as exc:
                ready_ok = False
                ready_err = exc

            if not ready_ok:
                self._rollback_started(started_records)
                if ready_err is not None:
                    raise RuntimeError(
                        "Readiness error on job {!r} (group rolled back): {}".format(
                            job_id, ready_err
                        )
                    )
                raise RuntimeError(
                    "Readiness check failed for job {!r}; rolled back {} started job(s)".format(
                        job_id, len(started_records)
                    )
                )

        return started_records

    def _rollback_started(self, started_records):
        # type: (Sequence[Dict[str, Any]]) -> None
        for rec in reversed(list(started_records)):
            try:
                self.stop_job(rec["job_id"], estop=False)
            except Exception:
                pass

    def stop_job(self, job_id, estop=False):
        # type: (str, bool) -> Dict[str, Any]
        clean_id = _validate_job_id(job_id)
        with self._lock, self._job_file_lock(clean_id):
            json_path = self._job_json_path(clean_id)
            if not os.path.isfile(json_path):
                tombstone = {
                    "job_id": clean_id,
                    "state": "STOPPED",
                    "timed_out": False,
                    "exit_code": None,
                    "boot_id": str(self._boot_id_fn()),
                    "cancelled_before_start": True,
                    "signals_sent": [],
                }
                self._persist_record(tombstone)
                return dict(tombstone)
            record = self._load_record(clean_id)
            if record.get("state") in TERMINAL_JOB_STATES:
                if record.get("state") != "STALE" and record.get("exit_code") is None:
                    self._populate_exit_code(record)
                    if record.get("exit_code") is not None:
                        self._persist_record(record)
                return dict(record)

            identity_state, dead_rc = self._check_identity(record)
            if identity_state == "UNPERSISTED_SPAWN":
                return dict(record)
            if identity_state in ("STALE_BOOT", "STALE_TICKS"):
                record["state"] = "STALE"
                record["stale_reason"] = identity_state.lower()
                self._live_procs.pop(record["job_id"], None)
                self._finish_log_thread(record["job_id"], timeout_sec=0.2)
                self._persist_record(record)
                return dict(record)

            if identity_state == "DEAD":
                record["state"] = "EXITED"
                record["exit_code"] = dead_rc
                self._populate_exit_code(record)
                self._live_procs.pop(record["job_id"], None)
                self._finish_log_thread(record["job_id"])
                self._persist_record(record)
                return dict(record)

            proc = self._get_verified_proc(record)
            signals_sent = list(record.get("signals_sent") or [])

            def send_verified(sig_name):
                # type: (str) -> None
                chk, _ = self._check_identity(record)
                if chk != "ALIVE":
                    return
                target_pgid = int(record["pgid"])
                target_proc = proc
                if os.name != "posix" and self._signal_fn is _default_signal_pgid:
                    monitor_ticks = self._proc_start_ticks_fn(int(record["pid"]))
                    if monitor_ticks != record.get("proc_start_ticks"):
                        if not self._is_verified_child_alive(record):
                            return
                        # The monitor PID may have been reused. Only target the
                        # surviving child whose creation time still matches.
                        target_pgid = int(record["child_pid"])
                        target_proc = None
                signals_sent.append(sig_name)
                record["signals_sent"] = list(signals_sent)
                self._signal_fn(target_pgid, sig_name, target_proc)

            if record.get("stop_policy") == STOP_POLICY_SIGINT_ONLY:
                # CRITICAL SAFETY CONTRACT: NEVER escalate recorder to SIGTERM or SIGKILL,
                # even when estop=True!
                send_verified("SIGINT")
                exited = self._wait_for_exit(record, self._sigint_only_timeout_sec)
                if exited:
                    if proc is not None:
                        try:
                            proc.wait(timeout=0.5)
                        except Exception:
                            pass
                        record["exit_code"] = proc.returncode
                    self._populate_exit_code(record)
                    record["state"] = "STOPPED"
                    record["timed_out"] = False
                    self._live_procs.pop(record["job_id"], None)
                    self._finish_log_thread(record["job_id"])
                else:
                    record["state"] = "FINALIZE_TIMEOUT"
                    record["timed_out"] = True
                self._persist_record(record)
                return dict(record)

            # STOP_POLICY_SIGINT_THEN_TERM escalation: SIGINT -> SIGTERM -> SIGKILL
            int_wait = min(0.25, self._int_grace_sec) if estop else self._int_grace_sec
            term_wait = min(0.30, self._term_grace_sec) if estop else self._term_grace_sec

            send_verified("SIGINT")
            if not self._wait_for_exit(record, int_wait):
                send_verified("SIGTERM")
                if not self._wait_for_exit(record, term_wait):
                    send_verified("SIGKILL")
                    self._wait_for_exit(record, 0.5)

            if proc is not None:
                try:
                    proc.wait(timeout=0.5)
                except Exception:
                    pass
                record["exit_code"] = proc.returncode
            self._populate_exit_code(record)
            record["state"] = "STOPPED"
            record["timed_out"] = False
            self._live_procs.pop(record["job_id"], None)
            self._finish_log_thread(record["job_id"])
            self._persist_record(record)
            return dict(record)

    def reconcile_jobs(self):
        # type: () -> Dict[str, Dict[str, Any]]
        with self._lock:
            results = {}  # type: Dict[str, Dict[str, Any]]
            if not os.path.isdir(self._jobs_dir):
                return results

            for fname in sorted(os.listdir(self._jobs_dir)):
                if not fname.endswith(".json") or fname.endswith(".exit.json"):
                    continue
                fpath = os.path.join(self._jobs_dir, fname)
                try:
                    with open(fpath, "r", encoding="utf-8") as fh:
                        record = json.load(fh)
                except (OSError, ValueError):
                    continue

                job_id = str(record.get("job_id") or "")
                if not job_id:
                    continue

                if record.get("state") in TERMINAL_JOB_STATES:
                    if record.get("state") != "STALE" and record.get("exit_code") is None:
                        self._populate_exit_code(record)
                        if record.get("exit_code") is not None:
                            self._persist_record(record)
                    results[job_id] = dict(record)
                    continue

                identity_state, dead_rc = self._check_identity(record)
                if identity_state in ("STALE_BOOT", "STALE_TICKS"):
                    record["state"] = "STALE"
                    record["stale_reason"] = identity_state.lower()
                    self._live_procs.pop(job_id, None)
                    self._persist_record(record)
                elif identity_state == "DEAD":
                    record["state"] = "EXITED"
                    record["exit_code"] = dead_rc
                    self._populate_exit_code(record)
                    self._live_procs.pop(job_id, None)
                    self._finish_log_thread(job_id, timeout_sec=0.5)
                    self._persist_record(record)

                results[job_id] = dict(record)
            return results

    def check_disk_guard(self, auto_stop_mib=RECORDER_AUTO_STOP_MB):
        # type: (int) -> List[str]
        free_mib = float(self._disk_free_mib_fn())
        if free_mib >= float(auto_stop_mib):
            return []

        stopped = []  # type: List[str]
        with self._lock:
            live_jobs = self.reconcile_jobs()
            for job_id, rec in sorted(live_jobs.items()):
                if rec.get("role") == "recorder" and rec.get("state") == "RUNNING":
                    self.stop_job(job_id, estop=False)
                    stopped.append(job_id)
        return stopped

    def stop_all(self, estop=False):
        # type: (bool) -> Dict[str, Dict[str, Any]]
        """Stop all tracked active jobs while preserving recorder SIGINT_ONLY isolation."""
        with self._lock:
            jobs = self.reconcile_jobs()
            results = {}  # type: Dict[str, Dict[str, Any]]
            # Stop controllers/models first, then gracefully finalize recorders via SIGINT
            ordered_ids = sorted(
                jobs.keys(),
                key=lambda jid: (1 if jobs[jid].get("role") == "recorder" else 0, jid),
            )
            for job_id in ordered_ids:
                rec = jobs[job_id]
                if rec.get("state") == "RUNNING":
                    results[job_id] = self.stop_job(job_id, estop=estop)
                else:
                    results[job_id] = dict(rec)
            return results


def handle_cli_request(payload):
    # type: (Dict[str, Any]) -> Dict[str, Any]
    state_dir = str(
        payload.get("state_dir") or os.path.expanduser("~/.jetauto_studio")
    )
    sup = JobSupervisorCore(state_dir=state_dir)
    action = str(payload.get("action") or payload.get("cmd") or "").strip()

    if action == "start_job":
        job = sup.start_job(
            job_id=str(payload["job_id"]),
            role=str(payload["role"]),
            argv=[str(x) for x in payload["argv"]],
            cwd=str(payload.get("cwd") or os.getcwd()),
            env=dict(payload.get("env") or {}),
            stop_policy=str(payload["stop_policy"]),
            detached_log_pump=True,
            path_checks=payload.get("path_checks"),
        )
        return {"ok": True, "job": job}

    if action == "stop_job":
        job = sup.stop_job(
            job_id=str(payload["job_id"]),
            estop=bool(payload.get("estop", False)),
        )
        return {"ok": True, "job": job}

    if action == "stop_all":
        return {"ok": True, "jobs": sup.stop_all(estop=bool(payload.get("estop", False)))}

    if action in ("reconcile_jobs", "list_jobs", "status"):
        return {"ok": True, "jobs": sup.reconcile_jobs()}

    if action == "check_disk_guard":
        auto_stop_mib = int(payload.get("auto_stop_mib", RECORDER_AUTO_STOP_MB))
        return {"ok": True, "stopped_jobs": sup.check_disk_guard(auto_stop_mib=auto_stop_mib)}

    raise ValueError("Unsupported supervisor action: {!r}".format(action))


def main():
    # type: () -> int
    if len(sys.argv) >= 9 and sys.argv[1] == "--exec-monitor" and sys.argv[7] == "--":
        return _exec_monitor(
            sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5]), int(sys.argv[6]),
            sys.argv[8:],
        )
    if len(sys.argv) == 5 and sys.argv[1] == "--log-pump":
        _pump_stream_to_rotating_log(
            sys.stdin.buffer,
            sys.argv[2],
            int(sys.argv[3]),
            int(sys.argv[4]),
        )
        return 0

    raw = sys.stdin.read()
    if not raw.strip():
        sys.stdout.write(json.dumps({"ok": False, "error": "Empty JSON stdin payload"}) + "\n")
        return 1

    try:
        payload = json.loads(raw)
        resp = handle_cli_request(payload)
    except PreSpawnRejectionError as exc:
        sys.stdout.write(
            json.dumps(
                {
                    "ok": False,
                    "error": str(exc),
                    "error_code": "PRE_SPAWN_REJECTED",
                    "spawned": False,
                }
            )
            + "\n"
        )
        return 1
    except KeyError as exc:
        err_msg = exc.args[0] if exc.args and isinstance(exc.args[0], str) else str(exc)
        extra = {}  # type: Dict[str, Any]
        if err_msg.startswith("Unknown job_id: "):
            extra["error_code"] = "UNKNOWN_JOB_ID"
            extra["job_never_recorded"] = True
        else:
            extra["error_code"] = "SUPERVISOR_ERROR"
        out_err = {"ok": False, "error": str(exc)}
        out_err.update(extra)
        sys.stdout.write(json.dumps(out_err) + "\n")
        return 1
    except Exception as exc:
        sys.stdout.write(
            json.dumps(
                {
                    "ok": False,
                    "error": str(exc),
                    "error_code": "SUPERVISOR_ERROR",
                }
            )
            + "\n"
        )
        return 1

    sys.stdout.write(json.dumps(resp) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
