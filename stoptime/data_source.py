"""The data-source interface: the only place Stop Time touches a bus service.

Everything else in the project (collector, forecasting, journal, family page)
works on the plain shapes defined here. A data source is any object with the
four methods of :class:`BusDataSource`. This repository ships one, the
simulated route in :mod:`stoptime.demo_source`. To track a real bus you add one
more file that implements the same four methods; see
``docs/connect-your-portal.md``.

The shapes are ``TypedDict`` declarations, so at run time they are ordinary
dicts. A source may add extra keys; the rest of the project ignores them.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, TypedDict

from stoptime.errors import StopTimeError

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOCAL_CONFIG_PATH = PROJECT_ROOT / "config.local.json"
DATA_SOURCE_ENV = "STOPTIME_DATA_SOURCE"
DEMO_SOURCE_NAME = "demo"
_SPEC = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_]*$")


class Student(TypedDict, total=False):
    """A child whose bus the signed-in user is allowed to see."""

    student_id: str  # required; stable and unique within this source
    display_name: str  # what the user types to pick the student, for example "Sam Demo"
    school_label: str  # optional; shown when several students are listed
    access: str  # "granted" when the user may view this child; others are ignored


class Stop(TypedDict, total=False):
    """A place on a trip, with its scheduled clock time."""

    latitude: float  # decimal degrees
    longitude: float
    scheduled_time: str  # local scheduled time: "15:40", "3:40 PM" or "3:40PM"


class Bus(TypedDict, total=False):
    bus_id: str  # stable id of the bus; used to check the live fix is the right bus
    bus_label: str  # the number painted on the bus, if the source has one


class Trip(TypedDict, total=False):
    """One scheduled run for a student, in one direction.

    ``family_stop`` is where the family waits and ``school_stop`` is the school
    end of the run. For a ``to_school`` trip the bus ends at the school; for a
    ``from_school`` trip it ends at the family's stop. The arrival Stop Time
    estimates is always the bus reaching ``family_stop``.
    """

    trip_id: str
    direction: str  # "to_school" or "from_school"
    route_label: str  # the bus route's public label
    run_label: str  # the run within the route
    bus: Bus
    family_stop: Stop
    school_stop: Stop


class LivePosition(TypedDict, total=False):
    """The latest GPS fix of the bus for a trip."""

    latitude: float
    longitude: float
    reported_at: str  # when the bus reported this fix: ISO 8601 with offset, or epoch ms
    bus_id: str  # which bus the source says this fix belongs to


class BusDataSource(Protocol):
    """Read-only access to one family's bus data.

    Rules every implementation must follow:

    * Read only. Never create, change, approve or delete anything.
    * Never be asked for data faster than every 30 seconds; the collector
      enforces this, and an implementation must not add background polling.
    * Raise :class:`stoptime.errors.DataSourceError` for failures, with a
      message that holds no account details. Set ``status`` to the HTTP-style
      status when there is one, and leave it ``None`` for network failures.
    * Keep credentials in memory only.

    The class is constructed once per collector run as
    ``Source(email, password, debug=False)``. Set a class attribute
    ``requires_login = False`` if the source needs no account.
    """

    def sign_in(self) -> None:
        """Start a session. Called once, before any other method.

        Raise ``DataSourceError`` on bad credentials. Renewing an expiring
        session later is the source's own job, inside the other methods.
        """

    def get_students(self) -> List[Student]:
        """Return every student the account can see, with an ``access`` value.

        Called once per run after ``sign_in``.
        """

    def get_trips(self, student: Student) -> List[Trip]:
        """Return today's scheduled trips for one student.

        Called at startup and about every ten minutes while collecting, so the
        collector notices a changed bus or stop. An empty list means "no trips
        right now" and is retried; it is not an error.
        """

    def get_live_bus(self, student: Student, trip: Trip) -> Optional[LivePosition]:
        """Return the bus's latest GPS fix, or ``None`` when there is none.

        Called every 30 seconds or more while a trip is being watched. The trip
        may be minimal (``direction``, ``bus.bus_id`` and the family's stop
        coordinates) because recovery code rebuilds it from saved facts, so use
        only those fields to look the bus up.
        """


class IdentityCheckedSource:
    """Wrap a source so every live fix carries evidence about which bus it is.

    The forecast never trusts a fix unless the bus that reported it is the bus
    assigned to the trip. This wrapper compares the assigned ``bus_id`` with
    the one in the fix and stores the outcome under ``_vehicle_identity``.
    ``load_data_source`` applies it to every source, so adapters do not.
    """

    def __init__(self, inner: BusDataSource):
        self._inner = inner

    @property
    def inner(self) -> BusDataSource:
        return self._inner

    def sign_in(self) -> None:
        self._inner.sign_in()

    def get_students(self) -> List[Student]:
        return self._inner.get_students()

    def get_trips(self, student: Student) -> List[Trip]:
        return self._inner.get_trips(student)

    def get_live_bus(self, student: Student, trip: Trip) -> Optional[Dict[str, Any]]:
        fix = self._inner.get_live_bus(student, trip)
        if not isinstance(fix, dict):
            return None
        live: Dict[str, Any] = dict(fix)
        bus: Dict[str, Any] = dict(trip.get("bus") or {})
        expected = str(bus.get("bus_id") or "").strip()
        observed = str(live.get("bus_id") or "").strip()
        state = (
            "missing" if not observed
            else "matched" if observed.casefold() == expected.casefold()
            else "mismatch"
        )
        # Exact ids stay here for diagnostics. Callers use the state and the
        # presence flags and never substitute the assigned id for an observed one.
        live["_vehicle_identity"] = {
            "assigned_vehicle_id": expected,
            "observed_vehicle_id": observed or None,
            "assigned_id_present": bool(expected),
            "observed_id_present": bool(observed),
            "state": state,
        }
        return live


def local_config() -> Dict[str, Any]:
    """Read ``config.local.json`` (ignored by Git), or return an empty dict.

    The file holds ``"dataSource"`` and, for an adapter that needs them, any
    extra settings the adapter reads for itself.
    """
    try:
        raw = json.loads(LOCAL_CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise StopTimeError(f"Could not read {LOCAL_CONFIG_PATH.name}: {exc}") from None
    return raw if isinstance(raw, dict) else {}


def configured_data_source_name(cli_value: Optional[str] = None) -> str:
    """The data source to use: --data-source, then the environment, then config.

    Returns an empty string when none is configured.
    """
    for candidate in (
        cli_value,
        os.environ.get(DATA_SOURCE_ENV),
        local_config().get("dataSource"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return ""


def source_factory(name: str) -> Callable[..., Any]:
    """Resolve ``demo`` or ``module:ClassName`` to a source class."""
    if not name:
        raise StopTimeError(
            "No data source is configured. Try the simulated route with "
            "--data-source demo, or add your own adapter and set \"dataSource\" "
            "in config.local.json (see docs/connect-your-portal.md)."
        )
    if name == DEMO_SOURCE_NAME:
        from stoptime.demo_source import DemoSource

        return DemoSource
    if not _SPEC.match(name):
        raise StopTimeError(
            f"Data source {name!r} must be 'demo' or 'module:ClassName', "
            "for example 'my_portal_adapter:PortalSource'."
        )
    module_name, class_name = name.split(":")
    for folder in (str(PROJECT_ROOT), os.getcwd()):
        if folder not in sys.path:
            sys.path.insert(0, folder)
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise StopTimeError(
            f"Could not import data source module {module_name!r}: {exc}. "
            "Put the adapter file next to README.md or on PYTHONPATH."
        ) from None
    factory = getattr(module, class_name, None)
    if factory is None:
        raise StopTimeError(f"Data source module {module_name!r} has no {class_name!r}.")
    return factory  # type: ignore[no-any-return]


def source_needs_login(name: str) -> bool:
    """Whether the named source wants an email and password (unknown means yes)."""
    if not name:
        return True
    return bool(getattr(source_factory(name), "requires_login", True))


def load_data_source(
    name: str, email: str, password: str, *, debug: bool = False,
) -> IdentityCheckedSource:
    """Construct the named source and wrap it with the identity check."""
    factory = source_factory(name)
    return IdentityCheckedSource(factory(email, password, debug=debug))
