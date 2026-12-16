"""A virtual clock for the demo, so days of bus service run in seconds.

Inside ``virtual_time(start)`` the standard clock functions the collector uses
(``time.time``, ``time.monotonic``, ``time.sleep`` and ``datetime.datetime.now``)
read and advance a clock that moves only when the collector sleeps. A 30-second
wait therefore costs no real time, while every timestamp the collector records
is a realistic one. This is for the demo and tests only; nothing in the
collector knows about it.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import time
from typing import Any, Iterator, Optional


class VirtualClock:
    """A clock that only moves when asked."""

    def __init__(self, start_epoch: float):
        self.epoch = float(start_epoch)
        self.monotonic = 1000.0

    def advance(self, seconds: float) -> None:
        if seconds > 0:
            self.epoch += seconds
            self.monotonic += seconds


@contextlib.contextmanager
def virtual_time(start: dt.datetime) -> Iterator[VirtualClock]:
    """Run the block with the clock starting at ``start`` (timezone-aware)."""
    if start.tzinfo is None:
        raise ValueError("start must be timezone-aware")
    clock = VirtualClock(start.timestamp())
    real_datetime = dt.datetime
    saved = (time.time, time.monotonic, time.sleep, dt.datetime)

    class _Meta(type):
        def __instancecheck__(cls, instance: Any) -> bool:
            return isinstance(instance, real_datetime)

        def __subclasscheck__(cls, subclass: Any) -> bool:
            return issubclass(subclass, real_datetime)

    class _VirtualDatetime(real_datetime, metaclass=_Meta):  # type: ignore[misc]
        @classmethod
        def now(cls, tz: Optional[dt.tzinfo] = None) -> Any:  # type: ignore[override]
            return real_datetime.fromtimestamp(clock.epoch, tz)

        @classmethod
        def utcnow(cls) -> Any:
            return real_datetime.fromtimestamp(clock.epoch, dt.timezone.utc).replace(tzinfo=None)

    time.time = lambda: clock.epoch  # type: ignore[assignment]
    time.monotonic = lambda: clock.monotonic  # type: ignore[assignment]
    time.sleep = clock.advance  # type: ignore[assignment]
    dt.datetime = _VirtualDatetime  # type: ignore[misc]
    try:
        yield clock
    finally:
        time.time, time.monotonic, time.sleep, dt.datetime = saved  # type: ignore[misc]
