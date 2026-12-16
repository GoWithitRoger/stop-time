"""Record collector poll cycles that take far longer than they should.

A watch collector normally finishes a poll cycle (request, evaluation, sleep)
within its polling interval plus a few seconds.  On a memory-starved host a
single cycle has taken half an hour with nothing written anywhere.  This module
keeps an owner-only ``<name>-stalls.log`` beside the collector's error log:

* while a cycle is overdue, ``faulthandler`` dumps every thread's Python stack
  to the log each ``limit_seconds``.  The dump runs on a C thread that does not
  need the interpreter lock, so it still fires when the main thread is stuck;
* when an overdue cycle finally ends, one JSON line records its wall time, CPU
  time, major page faults and context switches, which separate "waiting on the
  machine" (long wall time, little CPU, many faults) from "busy in our code".

It only records.  It never restarts or interrupts the collector: a restart
throws away journey state and has to page the whole process back in.  Any
failure to write the log disables the watch rather than disturbing collection.
"""

from __future__ import annotations

import datetime as dt
import faulthandler
import json
import os
import resource
import stat
import time
from pathlib import Path
from typing import Callable, Optional

ROTATE_BYTES = 1024 * 1024
STALL_MARGIN_SECONDS = 90.0


def stall_log_path(error_log: Path) -> Path:
    """Return the stall log that sits beside one collector error log."""

    error_log = Path(error_log)
    return error_log.with_name(error_log.stem.removesuffix("-errors") + "-stalls.log")


def cycle_limit_seconds(interval: float) -> float:
    """A cycle is overdue once it outlasts its sleep by a generous margin."""

    return max(30.0, float(interval)) + STALL_MARGIN_SECONDS


class StallWatch:
    def __init__(
        self,
        path: Path,
        limit_seconds: float,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.path = Path(path)
        self.limit_seconds = float(limit_seconds)
        self._clock = clock
        self._file = None
        self._cycle_offset = 0
        self._cycle_started = 0.0
        self._cycle_started_at = ""
        self._cycle_usage: Optional[resource.struct_rusage] = None
        self._in_cycle = False
        try:
            self._file = self._open()
        except OSError:
            self._file = None

    def _open(self):
        path = self.path
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise OSError("stall log path is not a safe regular file")
        if path.exists() and path.stat().st_size > ROTATE_BYTES:
            os.replace(path, path.with_name(path.name + ".1"))
        flags = os.O_RDWR | os.O_CREAT
        flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise OSError("stall log path is not a regular file")
            os.fchmod(descriptor, 0o600)
            handle = os.fdopen(descriptor, "r+", encoding="utf-8")
        except BaseException:
            os.close(descriptor)
            raise
        handle.seek(0, os.SEEK_END)
        return handle

    @property
    def active(self) -> bool:
        return self._file is not None

    def mark_cycle(self) -> None:
        """Close the previous poll cycle, if any, and start timing the next."""

        self._end_cycle()
        if self._file is None:
            return
        try:
            self._cycle_offset = self._file.tell()
            self._cycle_started_at = _now_iso()
            # Provisional marker: it gives any stack dump a wall-clock time
            # even if the process is killed mid-stall.  A cycle that finishes
            # on time truncates it away again.
            self._file.write(f"cycle started {self._cycle_started_at}\n")
            self._file.flush()
            self._cycle_usage = resource.getrusage(resource.RUSAGE_SELF)
            self._cycle_started = self._clock()
            faulthandler.dump_traceback_later(self.limit_seconds, repeat=True, file=self._file)
            self._in_cycle = True
        except (OSError, ValueError, RuntimeError):
            self._disable()

    def _end_cycle(self) -> None:
        if self._file is None or not self._in_cycle:
            return
        self._in_cycle = False
        try:
            faulthandler.cancel_dump_traceback_later()
            elapsed = self._clock() - self._cycle_started
            if elapsed < self.limit_seconds:
                self._file.seek(self._cycle_offset)
                self._file.truncate()
                return
            after = resource.getrusage(resource.RUSAGE_SELF)
            before = self._cycle_usage or after
            try:
                load = [round(value, 2) for value in os.getloadavg()]
            except OSError:
                load = None
            record = {
                "event": "stalled_cycle",
                "startedAt": self._cycle_started_at,
                "endedAt": _now_iso(),
                "wallSeconds": round(elapsed, 1),
                "limitSeconds": self.limit_seconds,
                "cpuUserSeconds": round(after.ru_utime - before.ru_utime, 2),
                "cpuSystemSeconds": round(after.ru_stime - before.ru_stime, 2),
                "majorFaults": after.ru_majflt - before.ru_majflt,
                "blockInputs": after.ru_inblock - before.ru_inblock,
                "voluntarySwitches": after.ru_nvcsw - before.ru_nvcsw,
                "involuntarySwitches": after.ru_nivcsw - before.ru_nivcsw,
                "loadAverage": load,
            }
            self._file.seek(0, os.SEEK_END)
            self._file.write(json.dumps(record, sort_keys=True) + "\n")
            self._file.flush()
        except (OSError, ValueError, RuntimeError):
            self._disable()

    def _disable(self) -> None:
        self._in_cycle = False
        try:
            faulthandler.cancel_dump_traceback_later()
        except (OSError, ValueError, RuntimeError):
            pass
        handle, self._file = self._file, None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass

    def close(self) -> None:
        self._end_cycle()
        self._disable()


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
