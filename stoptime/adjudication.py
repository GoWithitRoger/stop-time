"""Private append-only journey identity adjudication ledger.

The ledger contains no coordinates or account data.  It records an owner's
bounded decision about an opaque journey identifier (or a legacy time scope).
New records use the canonical ``toSchool``/``fromSchool`` direction vocabulary.
Persisted ``morning``/``afternoon`` scope rows are normalized only while being
read; the append-only evidence file is never rewritten.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import stat
import uuid
from pathlib import Path
from typing import Any, Dict, Optional


STATUSES = {"invalid", "valid"}
REASONS = {
    "user_confirmed_identity_anomaly",
    "user_confirmed_identity",
    "identity_anomaly",
    "user_confirmed_correction",
    "automated_validation",
    "legacy_import",
}
RECORD_FIELDS = {"id", "adjudicatedAt", "status", "reason", "journeyId", "scope", "supersedes"}
CANONICAL_DIRECTIONS = {"toSchool", "fromSchool"}
_LEGACY_DIRECTION_MAP = {"morning": "toSchool", "afternoon": "fromSchool"}


def _timestamp() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _private_file(path: Path, *, create: bool = False) -> bool:
    try:
        if path.is_symlink():
            return False
        if create and not path.exists():
            return True
        st = path.stat()
        return stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600
    except OSError:
        return False


def _normalize_direction(value: Any, *, allow_legacy: bool = True) -> Optional[str]:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value in CANONICAL_DIRECTIONS:
        return value
    if allow_legacy:
        return _LEGACY_DIRECTION_MAP.get(value)
    return None


def _normalized_record(record: Dict[str, Any]) -> Dict[str, Any]:
    """Return a read-boundary copy with legacy scope directions canonicalized."""

    result = dict(record)
    if isinstance(result.get("scope"), dict):
        result["scope"] = dict(result["scope"])
        result["scope"]["direction"] = _normalize_direction(result["scope"].get("direction"))
    return result


def _target(record: Dict[str, Any]) -> tuple:
    if "journeyId" in record:
        return ("journeyId", record["journeyId"])
    scope = record.get("scope") or {}
    return ("scope", tuple(scope.get(k) for k in ("serviceDate", "direction", "startedAt", "endedAt")))


def _validate_scope(scope: Any, *, allow_legacy: bool = True) -> bool:
    if not isinstance(scope, dict) or set(scope) != {"serviceDate", "direction", "startedAt", "endedAt"}:
        return False
    if not all(isinstance(scope[k], str) and scope[k].strip() for k in scope):
        return False
    try:
        dt.date.fromisoformat(scope["serviceDate"])
    except ValueError:
        return False
    if _normalize_direction(scope["direction"], allow_legacy=allow_legacy) is None:
        return False
    try:
        start = dt.datetime.fromisoformat(scope["startedAt"].replace("Z", "+00:00"))
        end = dt.datetime.fromisoformat(scope["endedAt"].replace("Z", "+00:00"))
        if start.tzinfo is None or end.tzinfo is None:
            return False
    except ValueError:
        return False
    return start.astimezone(dt.timezone.utc) <= end.astimezone(dt.timezone.utc)


def validate_record(record: Any) -> Dict[str, Any]:
    """Validate and normalize one persisted or imported adjudication record."""

    if not isinstance(record, dict):
        raise ValueError("Adjudication record must be an object")
    if not set(record) <= RECORD_FIELDS:
        raise ValueError("Unknown adjudication fields")
    required = {"id", "adjudicatedAt", "status", "reason"}
    if not required <= set(record):
        raise ValueError("Adjudication record is missing required fields")
    if not isinstance(record["id"], str):
        raise ValueError("Invalid adjudication id")
    try:
        uuid.UUID(record["id"])
    except (ValueError, AttributeError):
        raise ValueError("Invalid adjudication id") from None
    if not isinstance(record["status"], str) or not isinstance(record["reason"], str) or record["status"] not in STATUSES or record["reason"] not in REASONS:
        raise ValueError("Invalid adjudication status or reason")
    try:
        stamp = dt.datetime.fromisoformat(record["adjudicatedAt"].replace("Z", "+00:00"))
    except (TypeError, ValueError):
        raise ValueError("adjudicatedAt must be an ISO timestamp") from None
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("adjudicatedAt must include timezone")
    journey_id = record.get("journeyId")
    has_journey_field = "journeyId" in record
    has_scope_field = "scope" in record
    has_id = isinstance(journey_id, str) and bool(journey_id.strip())
    if has_id and (len(journey_id) > 128 or any(ord(c) < 0x20 or c.isspace() for c in journey_id)):
        raise ValueError("journeyId must be a bounded opaque identifier")
    has_scope = _validate_scope(record.get("scope"))
    if has_journey_field == has_scope_field or has_id != has_journey_field or has_scope != has_scope_field:
        raise ValueError("Exactly one journeyId or bounded scope is required")
    if "supersedes" in record:
        try:
            uuid.UUID(record["supersedes"])
        except (ValueError, TypeError, AttributeError):
            raise ValueError("Invalid supersedes id") from None
    return _normalized_record(record)


class JourneyAdjudicationLedger:
    """Append-only adjudications with exact journey/scope matching."""

    def __init__(self, path: Path):
        self.path = Path(path).expanduser()

    def _records(self) -> list[Dict[str, Any]]:
        if not self.path.exists():
            return []
        if not _private_file(self.path):
            raise OSError("Adjudication ledger must be a private regular file")
        rows: list[Dict[str, Any]] = []
        with self.path.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                rows.append(validate_record(json.loads(line)))
        return rows

    def records(self) -> list[Dict[str, Any]]:
        return list(self._records())

    def append(
        self,
        *,
        status: str,
        reason: str,
        journey_id: Optional[str] = None,
        service_date: Optional[str] = None,
        direction: Optional[str] = None,
        started_at: Optional[str] = None,
        ended_at: Optional[str] = None,
        supersedes: Optional[str] = None,
        adjudicated_at: Optional[str] = None,
        record_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        rec: Dict[str, Any] = {
            "id": record_id or str(uuid.uuid4()),
            "adjudicatedAt": adjudicated_at or _timestamp(),
            "status": status,
            "reason": reason,
        }
        if journey_id is not None:
            rec["journeyId"] = journey_id
        elif all(value is not None for value in (service_date, direction, started_at, ended_at)):
            if direction not in CANONICAL_DIRECTIONS:
                raise ValueError("direction must be toSchool or fromSchool")
            rec["scope"] = {
                "serviceDate": service_date,
                "direction": direction,
                "startedAt": started_at,
                "endedAt": ended_at,
            }
        else:
            raise ValueError("Provide journey_id or complete bounded scope")
        if supersedes is not None:
            rec["supersedes"] = supersedes
        rec = validate_record(rec)
        prior = self._records()
        if any(item["id"] == rec["id"] for item in prior):
            raise ValueError("Duplicate adjudication id")
        effective = {_target(item): item for item in prior}
        current = effective.get(_target(rec))
        if current is not None and supersedes != current["id"]:
            raise ValueError("Changing an existing target requires supersedes pointing to its latest record")
        if supersedes is not None and not any(
            item["id"] == supersedes and _target(item) == _target(rec) for item in prior
        ):
            raise ValueError("supersedes must target an existing record with the same scope")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path.parent.chmod(0o700)
        if self.path.exists() and not _private_file(self.path):
            raise OSError("Adjudication ledger must be a private regular file")
        fd = os.open(
            self.path,
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, (json.dumps(rec, separators=(",", ":")) + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        return rec

    def append_record(self, record: Dict[str, Any]) -> Dict[str, Any]:
        rec = validate_record(record)
        kwargs: Dict[str, Any] = {
            "status": rec["status"],
            "reason": rec["reason"],
            "journey_id": rec.get("journeyId"),
            "supersedes": rec.get("supersedes"),
            "adjudicated_at": rec["adjudicatedAt"],
            "record_id": rec["id"],
        }
        if "scope" in rec:
            scope = rec["scope"]
            kwargs.update(
                service_date=scope["serviceDate"],
                direction=scope["direction"],
                started_at=scope["startedAt"],
                ended_at=scope["endedAt"],
            )
        return self.append(**kwargs)

    def effective_records(self) -> list[Dict[str, Any]]:
        effective: dict[tuple, Dict[str, Any]] = {}
        for rec in self._records():
            effective[_target(rec)] = rec
        return list(effective.values())

    def decision_for(
        self,
        journey_id: Optional[str],
        service_date: Optional[str],
        direction: Optional[str],
        observed_at: Optional[str] = None,
    ) -> Optional[str]:
        normalized_direction = _normalize_direction(direction)
        try:
            observed = dt.datetime.fromisoformat(observed_at.replace("Z", "+00:00")) if observed_at else None
        except (TypeError, ValueError):
            return None
        if observed is not None and (observed.tzinfo is None or observed.utcoffset() is None):
            return None
        effective = self.effective_records()
        if journey_id:
            exact = [item for item in effective if item.get("journeyId") == journey_id]
            if exact:
                return exact[-1]["status"]
        matches: list[Dict[str, Any]] = []
        for rec in effective:
            scope = rec.get("scope")
            if not scope or scope["serviceDate"] != service_date or scope["direction"] != normalized_direction:
                continue
            if observed is None:
                continue
            try:
                start = dt.datetime.fromisoformat(scope["startedAt"].replace("Z", "+00:00"))
                end = dt.datetime.fromisoformat(scope["endedAt"].replace("Z", "+00:00"))
            except ValueError:
                continue
            if start.tzinfo is None or end.tzinfo is None:
                continue
            instant = observed.astimezone(dt.timezone.utc)
            if start.astimezone(dt.timezone.utc) <= instant <= end.astimezone(dt.timezone.utc):
                matches.append(rec)
        return matches[-1]["status"] if matches else None

    def is_excluded(self, journey_id: Any, service_date: Any, direction: Any, observed_at: Any = None) -> bool:
        return self.decision_for(journey_id, service_date, direction, observed_at) == "invalid"

    def summary(self) -> Dict[str, Any]:
        rows = self.effective_records()
        return {
            "records": len(rows),
            "valid": sum(row["status"] == "valid" for row in rows),
            "invalid": sum(row["status"] == "invalid" for row in rows),
            "identityAnomalies": sum(row["reason"] == "user_confirmed_identity_anomaly" for row in rows),
        }


def load_effective_records(path: Path) -> list[Dict[str, Any]]:
    return JourneyAdjudicationLedger(path).effective_records()


def main(argv=None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=Path)
    parser.add_argument("status", choices=sorted(STATUSES))
    parser.add_argument("reason", choices=sorted(REASONS))
    parser.add_argument("--journey-id")
    parser.add_argument("--service-date")
    parser.add_argument("--direction", choices=sorted(CANONICAL_DIRECTIONS))
    parser.add_argument("--started-at")
    parser.add_argument("--ended-at")
    parser.add_argument("--supersedes")
    args = parser.parse_args(argv)
    print(
        json.dumps(
            JourneyAdjudicationLedger(args.path).append(
                status=args.status,
                reason=args.reason,
                journey_id=args.journey_id,
                service_date=args.service_date,
                direction=args.direction,
                started_at=args.started_at,
                ended_at=args.ended_at,
                supersedes=args.supersedes,
            ),
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
