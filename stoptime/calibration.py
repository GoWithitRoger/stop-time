"""Small, private, restart-safe daily calibration workflow.

This module owns model *evidence* and immutable fitted bundles.  It does not
implement arrival prediction: callers provide the already-computed paired
candidate values (or use :class:`Journal` for outcome reconciliation), while
``HistoryModel`` remains the predictor boundary.  Every fit and evaluation is
chronological and keyed so rerunning a completed day cannot add evidence twice.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence


ALGORITHM_VERSION = "continuous-eta-v1"
POLICY_VERSION = "continuous-eta-policy-v1"
NOMINAL_COVERAGE_PERCENT = 80.0
_WILSON_Z_90 = 1.2815515655446004
LIFECYCLE_STATES = {
    "completed_eligible", "no_service", "incomplete", "no_gps",
    "identity_invalid", "arrival_unconfirmed", "already_processed",
}


def _value(item: Mapping[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in item:
            return item[name]
    return default


def _date(value: Any) -> Optional[dt.date]:
    if isinstance(value, dt.date) and not isinstance(value, dt.datetime):
        return value
    try:
        return dt.date.fromisoformat(str(value)[:10]) if value else None
    except (TypeError, ValueError):
        return None


def _timestamp(value: Any) -> Optional[dt.datetime]:
    if isinstance(value, dt.datetime):
        parsed = value
    elif value:
        raw = str(value).strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            parsed = dt.datetime.fromisoformat(raw)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(dt.timezone.utc)


def _finite(value: Any) -> Optional[float]:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _text(value: Any) -> Optional[str]:
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _quantile(values: Iterable[float], fraction: float) -> Optional[float]:
    ordered = sorted(float(value) for value in values if _finite(value) is not None)
    if not ordered:
        return None
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * fraction
    lower, upper = math.floor(position), math.ceil(position)
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def wilson_lower_bound(successes: int, trials: int, confidence: float = 0.90) -> Optional[float]:
    """Return the one-sided Wilson lower bound as a fraction."""

    if trials <= 0 or successes < 0 or successes > trials:
        return None
    # The policy uses a one-sided 90% bound.  Keep the general argument useful
    # for callers, but avoid a dependency on a statistics package.
    z = _WILSON_Z_90 if confidence == 0.90 else 1.6448536269514722
    n = float(trials)
    p = successes / n
    denominator = 1 + z * z / n
    center = p + z * z / (2 * n)
    spread = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)
    return max(0.0, (center - spread) / denominator)


def _digest(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def bundle_version(
    *,
    algorithm_version: str,
    policy_version: str,
    target_scope: Mapping[str, Any],
    training_cutoff: Optional[str],
    feature_cutoff: Optional[str],
    input_digests: Iterable[str],
) -> str:
    """Derive the fitted-data identity independently from algorithm identity."""

    payload = {
        "algorithmVersion": algorithm_version,
        "policyVersion": policy_version,
        "targetScope": dict(target_scope),
        "trainingCutoff": training_cutoff,
        "featureCutoff": feature_cutoff,
        "inputDigests": sorted(str(value) for value in input_digests),
    }
    return "bundle-" + _digest(payload)


@dataclass(frozen=True)
class CalibrationPolicy:
    algorithm_version: str = ALGORITHM_VERSION
    policy_version: str = POLICY_VERSION
    correction_min_training: int = 5
    correction_min_holdout: int = 8
    interval_min_training: int = 20
    interval_min_evaluation: int = 30
    interval_nominal_coverage: float = NOMINAL_COVERAGE_PERCENT
    interval_wilson_lower: float = 0.70
    interval_max_width_ratio: float = 1.25
    correction_min_mae_improvement: float = 0.5
    correction_min_relative_improvement: float = 0.10


def classify_lifecycle(status: str, *, effective_evidence: Optional[bool] = None) -> dict[str, Any]:
    """Classify one explicit terminal-day input without inspecting partial rows.

    ``status`` is the caller-owned run classification.  A caller that reports
    ``completed`` may explicitly set ``effective_evidence=False`` when an
    arrival is not confirmed; absent that override the explicit completed
    status is accepted.  No count of rows, GPS samples, or forecasts is used to
    infer completion.
    """

    normalized = _text(status)
    aliases = {
        "completed": "completed_eligible",
        "completed_eligible": "completed_eligible",
        "no-service": "no_service", "no_service": "no_service",
        "no-data": "no_data", "no_data": "no_data",
        "no-gps": "no_gps", "no_gps": "no_gps",
        "identity-invalid": "identity_invalid", "identity_invalid": "identity_invalid",
        "arrival-unconfirmed": "arrival_unconfirmed", "arrival_unconfirmed": "arrival_unconfirmed",
        "already-processed": "already_processed", "already_processed": "already_processed",
        "incomplete": "incomplete",
    }
    state = aliases.get(normalized or "")
    if state is None:
        raise ValueError("unsupported lifecycle status")
    if state == "completed_eligible" and effective_evidence is False:
        state = "arrival_unconfirmed"
    return {
        "state": state,
        "eligible": state == "completed_eligible",
        "explicitStatus": normalized,
        "effectiveEvidence": effective_evidence,
        "reason": "explicit_status" if state == "completed_eligible" else state,
    }


class CalibrationStore:
    """Owner-only immutable bundles plus an atomically replaced pointer."""

    _lock = threading.RLock()

    def __init__(self, root: str | Path):
        self.root = Path(root)
        if self.root.exists() and self.root.is_symlink():
            raise OSError("calibration store cannot be a symlink")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root, 0o700)
        self.bundle_dir = self.root / "bundles"
        self.bundle_dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(self.bundle_dir, 0o700)
        self.pointer_path = self.root / "active.json"
        self.receipt_path = self.root / "receipts.jsonl"

    @staticmethod
    def _atomic_json(path: Path, value: Mapping[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(value, handle, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, path)
        except BaseException:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    @staticmethod
    def _read(path: Path) -> Optional[dict[str, Any]]:
        try:
            with path.open(encoding="utf-8") as handle:
                value = json.load(handle)
            return dict(value) if isinstance(value, Mapping) else None
        except FileNotFoundError:
            return None

    def active(self) -> Optional[dict[str, Any]]:
        return self._read(self.pointer_path)

    load_active = active
    active_pointer = active

    def bundle(self, version: str) -> Optional[dict[str, Any]]:
        if not version or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-" for char in version):
            raise ValueError("invalid bundle version")
        return self._read(self.bundle_dir / f"{version}.json")

    def receipt(self, run_key: str) -> Optional[dict[str, Any]]:
        if not self.receipt_path.exists():
            return None
        with self.receipt_path.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if value.get("runKey") == run_key:
                    return value
        return None

    def write_receipt(self, receipt: Mapping[str, Any]) -> dict[str, Any]:
        run_key = str(receipt.get("runKey") or "")
        if not run_key:
            raise ValueError("receipt requires runKey")
        with self._lock:
            prior = self.receipt(run_key)
            if prior is not None:
                return prior
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            encoded = (json.dumps(dict(receipt), ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()
            fd = os.open(self.receipt_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, encoded)
                os.fsync(fd)
            finally:
                os.close(fd)
            return dict(receipt)

    def write_bundle(self, bundle: Mapping[str, Any]) -> str:
        version = str(bundle.get("bundleVersion") or "")
        if not version.startswith("bundle-"):
            raise ValueError("bundle requires a derived bundleVersion")
        path = self.bundle_dir / f"{version}.json"
        if path.exists():
            return version
        self._atomic_json(path, dict(bundle))
        return version

    def promote(self, bundle: Mapping[str, Any], *, reason: str = "accepted") -> dict[str, Any]:
        """Write a bundle, then move only the pointer; failed writes cannot promote."""

        with self._lock:
            version = self.write_bundle(bundle)
            prior = self.active()
            pointer = {
                "schemaVersion": 1,
                "bundleVersion": version,
                "componentVersions": dict(bundle.get("componentVersions") or {}),
                "previousBundleVersion": prior.get("bundleVersion") if prior else None,
                "reason": reason,
                "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            }
            self._atomic_json(self.pointer_path, pointer)
            return pointer

    def rollback(self, bundle_version: Optional[str] = None, *, component: Optional[str] = None) -> Optional[dict[str, Any]]:
        """Move the pointer to an existing immutable bundle only."""

        with self._lock:
            pointer = self.active()
            if pointer is None:
                return None
            target = bundle_version or pointer.get("previousBundleVersion")
            if not target or self.bundle(str(target)) is None:
                return None
            bundle = self.bundle(str(target)) or {}
            components = dict(pointer.get("componentVersions") or {})
            if component:
                candidate = (bundle.get("componentVersions") or {}).get(component)
                if not candidate:
                    return None
                components[component] = candidate
                target = pointer.get("bundleVersion")
            next_pointer = dict(pointer)
            next_pointer.update({"bundleVersion": target, "componentVersions": components, "reason": "rollback"})
            self._atomic_json(self.pointer_path, next_pointer)
            return next_pointer

    def active_released_parameters(
        self,
        scope: Optional[Mapping[str, Any]] = None,
        *,
        direction: Optional[str] = None,
        target_identity: Optional[str] = None,
        target_event: Optional[str] = None,
        algorithm_version: str = ALGORITHM_VERSION,
        policy_version: str = POLICY_VERSION,
    ) -> Optional[dict[str, Any]]:
        """Read only released correction/interval parameters for one scope.

        The helper follows component pointers rather than assuming every
        component lives in the bundle named by ``bundleVersion``.  It returns
        ``None`` on absent/corrupt state, algorithm or policy mismatch, or an
        incomplete scope, and never mutates the store.
        """

        requested = dict(scope or {})
        for key, value in (("direction", direction), ("targetIdentity", target_identity), ("targetEvent", target_event)):
            if value is not None:
                requested[key] = value
        required_scope = {"direction", "targetIdentity", "targetEvent"}
        if not required_scope <= set(requested) or any(not _text(requested.get(key)) for key in required_scope):
            return None
        pointer = self.active()
        if not pointer or not pointer.get("bundleVersion"):
            return None
        root_bundle = self.bundle(str(pointer["bundleVersion"]))
        if not root_bundle or root_bundle.get("algorithmVersion") != algorithm_version or root_bundle.get("policyVersion") != policy_version:
            return None
        root_scope = root_bundle.get("targetScope")
        if not isinstance(root_scope, Mapping) or any(root_scope.get(key) != requested[key] for key in required_scope):
            return None
        versions = dict(pointer.get("componentVersions") or {})
        result: dict[str, Any] = {
            "algorithmVersion": algorithm_version,
            "policyVersion": policy_version,
            "bundleVersion": pointer.get("bundleVersion"),
            "scope": {key: requested[key] for key in sorted(required_scope)},
        }
        correction_bundle = self.bundle(str(versions.get("correction") or pointer["bundleVersion"]))
        interval_bundle = self.bundle(str(versions.get("interval") or pointer["bundleVersion"]))
        correction = (correction_bundle or {}).get("components", {}).get("correction", {})
        final_leg = correction.get("finalLeg", {}) if isinstance(correction, Mapping) else {}
        if isinstance(correction, Mapping) and correction.get("state") == "released" and isinstance(final_leg, Mapping) and _finite(final_leg.get("offsetMinutes")) is not None:
            result["correction"] = {"finalLeg": dict(final_leg)}
        interval = (interval_bundle or {}).get("components", {}).get("interval", {})
        if isinstance(interval, Mapping) and interval.get("state") == "released_80" and _finite(interval.get("residualLowMinutes")) is not None and _finite(interval.get("residualHighMinutes")) is not None:
            result["interval"] = {
                key: interval[key]
                for key in (
                    "residualLowMinutes", "residualHighMinutes", "supportJourneys",
                    "trainingCutoff", "featureCutoff", "nominalCoveragePercent",
                    "fullCoveragePercent", "wilsonLower90Percent", "wilsonConfidence",
                    "medianWidth", "bestNonInferiorMedianWidth", "widthRatio",
                    "widthGatePassed", "widthRatioLimit",
                )
                if key in interval
            }
        return result

    released_parameters = active_released_parameters


class DailyCalibrator:
    """Build and validate one completed service day at a time."""

    def __init__(
        self,
        store: CalibrationStore | str | Path,
        *,
        journal: Any = None,
        policy: Optional[CalibrationPolicy] = None,
    ):
        self.store = store if isinstance(store, CalibrationStore) else CalibrationStore(store)
        self.journal = journal
        self.policy = policy or CalibrationPolicy()

    def _normalize(self, records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        for item in records:
            if not isinstance(item, Mapping):
                continue
            day = _date(_value(item, "serviceDate", "service_date"))
            journey = _value(item, "journeyId", "journey_id", default="")
            if day is None or not journey:
                continue
            evidence = _timestamp(_value(item, "featureCutoff", "feature_cutoff", "evidenceAt", "evidence_at", "observedAt", "observed_at"))
            actual = _finite(_value(item, "actualMinutes", "actual_minutes", "actual", "remainingMinutes", "remaining_minutes"))
            baseline = _finite(_value(item, "baselinePrediction", "baseline_prediction", "baseline", "prediction", "predictedMinutes", "predicted_minutes"))
            correction = _finite(_value(item, "correctionPrediction", "correction_prediction", "correctedPrediction", "corrected_prediction"))
            residual = _finite(_value(item, "residual", "signedResidual", "signed_residual"))
            if residual is None and actual is not None and baseline is not None:
                residual = actual - baseline
            actual_low = _finite(_value(item, "actualLow", "actual_low"))
            actual_high = _finite(_value(item, "actualHigh", "actual_high"))
            baseline_interval_width = _finite(_value(
                item, "baselineIntervalWidth", "baseline_interval_width",
                "eligibleIntervalWidth", "eligible_interval_width",
                "bestNonInferiorWidth", "best_noninferior_width",
            ))
            baseline_interval_method = _text(_value(
                item, "baselineIntervalMethod", "baseline_interval_method",
                "eligibleIntervalMethod", "eligible_interval_method",
            ))
            baseline_interval_eligible = bool(_value(
                item, "baselineIntervalEligible", "baseline_interval_eligible",
                default=False,
            ))
            target_scope = _value(item, "targetScope", "target_scope", "scope", default=None)
            if not isinstance(target_scope, Mapping):
                target_scope = {}
            stop_order = _value(item, "stopOrder", "stop_order", default=None)
            if stop_order is not None and isinstance(stop_order, (list, tuple)):
                stop_order = list(stop_order)
            else:
                stop_order = None
            normalized.append({
                "serviceDate": day.isoformat(), "journeyId": str(journey),
                "direction": _value(item, "direction", default=""),
                "targetEvent": _value(item, "targetEvent", "target_event", default="geofence"),
                "targetIdentity": _value(item, "targetIdentity", "target_identity", default=""),
                "evidenceAt": evidence.isoformat(timespec="seconds") if evidence else None,
                "actual": actual, "baseline": baseline, "correction": correction,
                "residual": residual, "actualLow": actual_low, "actualHigh": actual_high,
                "baselineIntervalWidth": baseline_interval_width,
                "baselineIntervalMethod": baseline_interval_method,
                "baselineIntervalEligible": baseline_interval_eligible,
                "targetScope": dict(target_scope),
                "stopOrder": stop_order,
                "eligible": bool(_value(item, "eligible", default=True)),
                "base": dict(_value(item, "base", default={}) or {}) if isinstance(_value(item, "base", default={}), Mapping) else {},
            })
        return sorted(normalized, key=lambda row: (row["serviceDate"], row["journeyId"], row["evidenceAt"] or ""))

    def _journal_records(self) -> list[dict[str, Any]]:
        """Derive immutable paired rows from Journal's read/scoring boundary.

        This is intentionally a read-only adapter.  It does not reconstruct a
        predictor or alter forecasts; each issued numeric forecast is paired
        with the exact effective outcome for its journey and target event.
        """

        if self.journal is None or not hasattr(self.journal, "_db"):
            return []
        try:
            effective, _ = self.journal._effective_outcomes()
            rows: list[dict[str, Any]] = []
            for outcome in effective:
                if outcome.get("identity_evidence_state") == "invalid":
                    continue
                actual_at = _timestamp(outcome.get("actual_at"))
                if actual_at is None:
                    continue
                forecasts = self.journal._db.execute(
                    "SELECT issued_at,estimate_minutes,journey_id,service_date,direction,target_event,provenance_json "
                    "FROM forecasts WHERE (record_kind='forecast' OR record_kind IS NULL) "
                    "AND journey_id=? AND service_date=? AND direction IN (?,?) AND target_event=? "
                    "AND estimate_minutes IS NOT NULL AND issued_at<? ORDER BY issued_at,rowid",
                    (
                        outcome.get("journey_id"), outcome.get("service_date"), outcome.get("direction"),
                        "morning" if outcome.get("direction") == "toSchool" else "afternoon",
                        outcome.get("target_event"), outcome.get("actual_at"),
                    ),
                )
                scoped_forecasts = []
                scope_hashes = set()
                for forecast in forecasts:
                    try:
                        provenance = json.loads(forecast["provenance_json"] or "{}")
                        target = provenance.get("target") if isinstance(provenance, Mapping) else None
                        direct_hash = target.get("identityHash") if isinstance(target, Mapping) else None
                    except (TypeError, ValueError, json.JSONDecodeError):
                        continue
                    direct_hash = (
                        direct_hash.lower().removeprefix("sha256:") if isinstance(direct_hash, str)
                        and re.fullmatch(r"(?:sha256:)?[0-9a-fA-F]{64}", direct_hash)
                        else None
                    )
                    if direct_hash:
                        scope_hashes.add(direct_hash)
                    traffic = provenance.get("traffic") if isinstance(provenance, Mapping) else None
                    if isinstance(traffic, Mapping) and traffic.get("requestShape") in (None, "direct_target"):
                        destination = traffic.get("destinationIdentity")
                        if isinstance(destination, str) and re.fullmatch(r"geo:-?\d+\.\d{4},-?\d+\.\d{4}", destination):
                            scope_hashes.add(hashlib.sha256(destination.encode("utf-8")).hexdigest())
                    scoped_forecasts.append((forecast, direct_hash))
                # Legacy issued forecasts predate target.identityHash.  A
                # unique exact-journey direct-target traffic destination is
                # persisted target evidence; conflicting destinations cannot
                # supply a scope for forecasts that lack their own hash.
                recovered_hash = next(iter(scope_hashes)) if len(scope_hashes) == 1 else None
                for forecast, direct_hash in scoped_forecasts:
                    target_identity = direct_hash or recovered_hash
                    if target_identity is None:
                        continue
                    issued = _timestamp(forecast["issued_at"])
                    baseline = _finite(forecast["estimate_minutes"])
                    if issued is None or baseline is None:
                        continue
                    rows.append({
                        "serviceDate": forecast["service_date"], "journeyId": forecast["journey_id"],
                        "direction": ("toSchool" if forecast["direction"] == "morning" else "fromSchool" if forecast["direction"] == "afternoon" else forecast["direction"]),
                        "targetEvent": forecast["target_event"],
                        "targetIdentity": target_identity.lower(),
                        "targetScope": {"targetIdentity": target_identity.lower()},
                        "evidenceAt": issued.isoformat(timespec="seconds"),
                        "actualMinutes": (actual_at - issued).total_seconds() / 60.0,
                        "baselinePrediction": baseline,
                    })
            return rows
        except (AttributeError, OSError, TypeError):
            return []

    def _evaluation_key(self, *, cohort: str, row: Mapping[str, Any], training_cutoff: Optional[str], paired_baseline: str) -> str:
        return "eval-" + _digest({
            "policyVersion": self.policy.policy_version, "cohort": cohort,
            "heldOutJourney": row.get("journeyId"), "evidenceInstant": row.get("evidenceAt"),
            "direction": row.get("direction"), "targetEvent": row.get("targetEvent"),
            "targetIdentity": row.get("targetIdentity"), "targetScope": dict(row.get("targetScope") or {}),
            "fittedTrainingCutoff": training_cutoff,
            "pairedBaseline": paired_baseline,
        })

    def _scope(self, day: dt.date, rows: Sequence[Mapping[str, Any]], direction: Optional[str], target_identity: Optional[str]) -> dict[str, Any]:
        return {
            "serviceDate": day.isoformat(),
            "direction": direction or next((str(row.get("direction")) for row in rows if row.get("direction")), ""),
            "targetIdentity": target_identity or next((str(row.get("targetIdentity")) for row in rows if row.get("targetIdentity")), ""),
            "targetEvent": next((str(row.get("targetEvent")) for row in rows if row.get("targetEvent")), "geofence"),
        }

    @staticmethod
    def _one_row_per_journey(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Collapse dense checkpoints to one deterministic journey evidence row."""

        selected: dict[str, Mapping[str, Any]] = {}
        for row in rows:
            key = str(row.get("journeyId") or "")
            if not key:
                continue
            prior = selected.get(key)
            if prior is None or str(row.get("evidenceAt") or "") >= str(prior.get("evidenceAt") or ""):
                selected[key] = row
        return [dict(selected[key]) for key in sorted(selected)]

    def run_day(
        self,
        service_date: str | dt.date,
        records: Optional[Iterable[Mapping[str, Any]]] = None,
        *,
        direction: Optional[str] = None,
        target_identity: Optional[str] = None,
        status: str = "completed",
        outcome_cutoff: Optional[str] = None,
        failure: Optional[str] = None,
        effective_evidence: Optional[bool] = None,
    ) -> dict[str, Any]:
        day = _date(service_date)
        if day is None:
            raise ValueError("service_date must be an ISO date")
        lifecycle = classify_lifecycle(status, effective_evidence=effective_evidence)
        normalized = self._normalize(records or ())
        if records is None and self.journal is not None:
            normalized = self._normalize(self._journal_records())
        scope = self._scope(day, normalized, direction, target_identity)
        # A calibration cohort is never allowed to combine geofence truth with
        # curb, handoff, or departure truth (nor to combine directions or
        # target identities). Empty legacy fields are accepted as unknown, but
        # an explicit divergent value is excluded rather than reclassified.
        normalized = [
            row for row in normalized
            if (not row.get("direction") or row.get("direction") == scope["direction"])
            and (not row.get("targetIdentity") or row.get("targetIdentity") == scope["targetIdentity"])
            and row.get("targetEvent") == scope["targetEvent"]
        ]
        chronological_rows = [row for row in normalized if _date(row["serviceDate"]) and _date(row["serviceDate"]) <= day]
        prior_rows = self._one_row_per_journey([row for row in chronological_rows if _date(row["serviceDate"]) < day and row["eligible"]])
        current_rows = self._one_row_per_journey([row for row in chronological_rows if row["serviceDate"] == day.isoformat() and row["eligible"]])
        feature_cutoffs = [row["evidenceAt"] for row in chronological_rows if row.get("evidenceAt")]
        feature_cutoff = max(feature_cutoffs) if feature_cutoffs else None
        outcome_cutoff = outcome_cutoff or max((row["evidenceAt"] for row in current_rows if row.get("evidenceAt")), default=None)
        input_digest = _digest(chronological_rows)
        version = bundle_version(
            algorithm_version=self.policy.algorithm_version,
            policy_version=self.policy.policy_version,
            target_scope=scope,
            training_cutoff=(day - dt.timedelta(days=1)).isoformat(),
            feature_cutoff=feature_cutoff,
            input_digests=(input_digest,),
        )
        run_key = "|".join((day.isoformat(), scope["direction"], _digest(scope["targetIdentity"]), version, outcome_cutoff or "none"))
        prior_receipt = self.store.receipt(run_key)
        if prior_receipt is not None:
            return prior_receipt
        if failure:
            receipt = self._receipt(run_key, day, scope, version, "failure", failure, None, lifecycle)
            return self.store.write_receipt(receipt)
        if not lifecycle["eligible"] or not current_rows:
            reason = lifecycle["state"] if not lifecycle["eligible"] else "no_data"
            receipt = self._receipt(run_key, day, scope, version, reason, reason, None, lifecycle)
            return self.store.write_receipt(receipt)

        prior_bundle = self.store.active()
        prior_model = self.store.bundle(prior_bundle.get("bundleVersion")) if prior_bundle else None
        bundle = self._build_bundle(day, scope, chronological_rows, prior_rows, current_rows, version, run_key, prior_model)
        try:
            self.store.promote(bundle, reason=bundle["promotionReason"])
        except (OSError, ValueError, TypeError) as exc:
            receipt = self._receipt(run_key, day, scope, version, "failure", f"atomic_promotion_failed:{type(exc).__name__}", bundle, lifecycle)
            return self.store.write_receipt(receipt)
        receipt = self._receipt(run_key, day, scope, version, "updated", bundle["promotionReason"], bundle, lifecycle)
        return self.store.write_receipt(receipt)

    update_day = run_day
    run = run_day
    calibrate = run_day

    def active_released_parameters(self, *args: Any, **kwargs: Any) -> Optional[dict[str, Any]]:
        """Read the active released forecast parameters without changing state."""

        return self.store.active_released_parameters(*args, **kwargs)

    def _receipt(self, run_key: str, day: dt.date, scope: Mapping[str, Any], version: str, state: str, reason: str, bundle: Optional[Mapping[str, Any]], lifecycle: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
        return {
            "schemaVersion": 1, "runKey": run_key, "serviceDate": day.isoformat(),
            "targetScope": dict(scope), "state": state, "reason": reason,
            "bundleVersion": version, "algorithmVersion": self.policy.algorithm_version,
            "policyVersion": self.policy.policy_version,
            "componentStates": dict((bundle or {}).get("components") or {}),
            "lifecycle": dict(lifecycle or {}),
            "updated": state == "updated",
        }

    def _build_bundle(
        self,
        day: dt.date,
        scope: Mapping[str, Any],
        all_rows: Sequence[Mapping[str, Any]],
        prior_rows: Sequence[Mapping[str, Any]],
        current_rows: Sequence[Mapping[str, Any]],
        version: str,
        run_key: str,
        prior_bundle: Optional[Mapping[str, Any]],
    ) -> dict[str, Any]:
        prior_components = dict((prior_bundle or {}).get("components") or {})
        valid_prior = [row for row in prior_rows if row.get("residual") is not None]
        base_candidate = {
            "state": "cold_start" if not prior_bundle else ("accepted" if len(valid_prior) >= 5 else "provisional"),
            "supportJourneys": len({row["journeyId"] for row in prior_rows}),
            "trainingCutoff": (day - dt.timedelta(days=1)).isoformat(),
            "featureCutoff": max((row["evidenceAt"] for row in prior_rows if row.get("evidenceAt")), default=None),
            "structurallyValid": all(
                row.get("journeyId") and row.get("serviceDate") and
                (row.get("baseline") is None or _finite(row.get("baseline")) is not None) and
                (row.get("actual") is None or _finite(row.get("actual")) is not None)
                and (row.get("stopOrder") is None or all(
                    _finite(value) is not None for value in row["stopOrder"]
                ) and list(row["stopOrder"]) == sorted(row["stopOrder"]))
                for row in prior_rows
            ),
        }
        prior_base = prior_components.get("base") if isinstance(prior_components.get("base"), Mapping) else None
        if prior_base and base_candidate["structurallyValid"] and prior_base.get("state") in {"accepted", "retained"}:
            base_candidate["state"] = "accepted"
        elif prior_base and not base_candidate["structurallyValid"]:
            base_candidate = dict(prior_base)
            base_candidate["state"] = "retained"

        # Point correction is evaluated only against paired held-out values.
        point_rows = [row for row in current_rows if row.get("actual") is not None and row.get("baseline") is not None]
        training_for_point = [row for row in prior_rows if row.get("actual") is not None and row.get("baseline") is not None]

        def asof_training(heldout: Mapping[str, Any], *, residuals: bool = False) -> list[dict[str, Any]]:
            """Select one latest eligible training observation per journey as of a holdout."""

            heldout_day = _date(heldout.get("serviceDate"))
            heldout_evidence = heldout.get("evidenceAt")
            if heldout_day is None or not heldout_evidence:
                return []
            selected: dict[str, dict[str, Any]] = {}
            for item in all_rows:
                item_day = _date(item.get("serviceDate"))
                if (
                    not item.get("eligible")
                    or item_day is None
                    or item_day >= heldout_day
                    or not item.get("evidenceAt")
                    or item["evidenceAt"] > heldout_evidence
                    or (item.get("residual") is None if residuals else item.get("actual") is None or item.get("baseline") is None)
                ):
                    continue
                journey = str(item.get("journeyId") or "")
                if not journey:
                    continue
                previous = selected.get(journey)
                if previous is None or (item.get("evidenceAt"), item.get("serviceDate")) > (previous.get("evidenceAt"), previous.get("serviceDate")):
                    selected[journey] = dict(item)
            return [selected[key] for key in sorted(selected)]

        point_evals: list[dict[str, Any]] = []
        for row in point_rows:
            if not row.get("evidenceAt"):
                continue
            fitting_rows = asof_training(row)
            if len(fitting_rows) < self.policy.correction_min_training:
                continue
            fitted_offset = _quantile(
                (item["actual"] - item["baseline"] for item in fitting_rows), 0.5
            )
            if fitted_offset is None:
                continue
            corrected = row["baseline"] + fitted_offset
            key = self._evaluation_key(cohort="final_leg_correction", row=row, training_cutoff=(day - dt.timedelta(days=1)).isoformat(), paired_baseline="raw")
            point_evals.append({"key": key, "journeyId": row["journeyId"], "serviceDate": row["serviceDate"], "baselineError": row["baseline"] - row["actual"], "correctionError": corrected - row["actual"], "fittedOffsetMinutes": fitted_offset, "trainingJourneys": len(fitting_rows), "trainingCutoff": (day - dt.timedelta(days=1)).isoformat(), "featureCutoff": max(item["evidenceAt"] for item in fitting_rows)})
        prior_point_evals = list((prior_bundle or {}).get("validation", {}).get("pointEvaluations", []))
        point_map = {item.get("key"): item for item in prior_point_evals if item.get("key")}
        point_map.update({item["key"]: item for item in point_evals})
        points = list(point_map.values())
        baseline_abs = [abs(float(item["baselineError"])) for item in points]
        correction_abs = [abs(float(item["correctionError"])) for item in points]
        baseline_mae = sum(baseline_abs) / len(baseline_abs) if baseline_abs else None
        correction_mae = sum(correction_abs) / len(correction_abs) if correction_abs else None
        improvement = (baseline_mae - correction_mae) if baseline_mae is not None and correction_mae is not None else None
        relative = improvement / baseline_mae if baseline_mae and improvement is not None else None
        correction_state = "experimental"
        if len(points) >= self.policy.correction_min_holdout and improvement is not None and relative is not None and improvement >= self.policy.correction_min_mae_improvement and relative >= self.policy.correction_min_relative_improvement:
            correction_state = "released"
        prior_correction = prior_components.get("correction") if isinstance(prior_components.get("correction"), Mapping) else None
        if prior_correction and prior_correction.get("state") == "released" and len(points) >= 8:
            recent = points[-8:]
            if sum(1 for item in recent if abs(float(item["correctionError"])) <= abs(float(item["baselineError"]))) < 4:
                correction_state = "revoked"
        correction_component = {
            "state": correction_state, "version": version if correction_state == "released" else (prior_correction or {}).get("version"),
            "supportJourneys": len({item["journeyId"] for item in points}),
            "finalLeg": {"state": correction_state, "maeImprovementMinutes": improvement, "relativeImprovement": relative},
            "perLeg": {"state": "experimental", "supportJourneys": 0},
            "curb": {"state": "experimental", "supportJourneys": 0},
        }
        if correction_state == "released":
            released_training = [item for item in training_for_point if item.get("residual") is not None and item.get("evidenceAt")]
            released_offset = _quantile((item["residual"] for item in released_training), 0.5)
            if released_offset is None:
                correction_component["state"] = "experimental"
                correction_component["version"] = None
                correction_component["finalLeg"] = {"state": "experimental"}
            else:
                correction_component["finalLeg"].update({
                    "offsetMinutes": released_offset,
                    "supportJourneys": len({item["journeyId"] for item in released_training}),
                    "trainingCutoff": (day - dt.timedelta(days=1)).isoformat(),
                    "featureCutoff": max(item["evidenceAt"] for item in released_training),
                })

        # Nested interval calibration.  A day's truth is appended only after
        # its bounds have been constructed from strictly earlier service days.
        old_interval_evals = list((prior_bundle or {}).get("validation", {}).get("intervalEvaluations", []))
        eval_map = {item.get("key"): item for item in old_interval_evals if item.get("key")}
        current_interval: list[dict[str, Any]] = []
        for row in current_rows:
            if row.get("actual") is None or row.get("baseline") is None:
                continue
            training = [item for item in asof_training(row, residuals=True) if item["journeyId"] != row["journeyId"]]
            training_residuals = [float(item["residual"]) for item in training if _finite(item.get("residual")) is not None]
            if len({item["journeyId"] for item in training}) < self.policy.interval_min_training:
                continue
            low_residual = _quantile(training_residuals, 0.10)
            high_residual = _quantile(training_residuals, 0.90)
            if low_residual is None or high_residual is None:
                continue
            low = row["baseline"] + low_residual
            high = row["baseline"] + high_residual
            actual_low = row.get("actualLow") if row.get("actualLow") is not None else row["actual"]
            actual_high = row.get("actualHigh") if row.get("actualHigh") is not None else row["actual"]
            key = self._evaluation_key(cohort="interval_80", row=row, training_cutoff=(day - dt.timedelta(days=1)).isoformat(), paired_baseline="raw")
            current_interval.append({
                "key": key, "journeyId": row["journeyId"], "serviceDate": row["serviceDate"],
                "trainingJourneys": len({item["journeyId"] for item in training}), "low": low, "high": high,
                "actualLow": actual_low, "actualHigh": actual_high,
                "full": low <= actual_low and high >= actual_high,
                "overlap": max(low, actual_low) <= min(high, actual_high),
                "width": high - low,
                "baselineWidth": row.get("baselineIntervalWidth"),
                "baselineMethod": row.get("baselineIntervalMethod"),
                "baselineEligible": row.get("baselineIntervalEligible", False),
            })
        eval_map.update({item["key"]: item for item in current_interval})
        intervals = sorted(eval_map.values(), key=lambda item: (item.get("serviceDate", ""), item.get("journeyId", ""), item.get("key", "")))
        full = sum(1 for item in intervals if item.get("full"))
        coverage = full / len(intervals) if intervals else None
        lower = wilson_lower_bound(full, len(intervals)) if intervals else None
        candidate_width = _quantile((item["width"] for item in intervals), 0.5)
        comparable_widths = [
            float(item["baselineWidth"]) for item in intervals
            if item.get("baselineEligible") is True and _finite(item.get("baselineWidth")) is not None
            and float(item["baselineWidth"]) >= 0 and item.get("baselineMethod")
        ]
        baseline_methods = {item.get("baselineMethod") for item in intervals if item.get("baselineEligible") is True and item.get("baselineMethod")}
        width_baseline_available = (
            len(comparable_widths) == len(intervals)
            and len(baseline_methods) == 1
            and candidate_width is not None
            and bool(comparable_widths)
        )
        best_noninferior_width = _quantile(comparable_widths, 0.5) if width_baseline_available else None
        width_ratio = candidate_width / best_noninferior_width if candidate_width is not None and best_noninferior_width and best_noninferior_width > 0 else None
        width_gate_passed = bool(
            width_baseline_available and best_noninferior_width is not None
            and candidate_width is not None
            and candidate_width <= self.policy.interval_max_width_ratio * best_noninferior_width
        )
        width_gate_reason = (
            "passed" if width_gate_passed else
            "interval_width_baseline_missing_or_incomparable" if not width_baseline_available else
            "interval_width_exceeds_noninferior_baseline"
        )
        interval_state = "released_80" if (
            len(intervals) >= self.policy.interval_min_evaluation
            and coverage is not None and coverage >= 0.80
            and lower is not None and lower >= self.policy.interval_wilson_lower
            and width_gate_passed
        ) else "provisional"
        prior_interval = prior_components.get("interval") if isinstance(prior_components.get("interval"), Mapping) else None
        if prior_interval and prior_interval.get("state") == "released_80" and coverage is not None and coverage < 0.70:
            interval_state = "revoked"
        interval_component = {
            "state": interval_state, "version": version if interval_state == "released_80" else (prior_interval or {}).get("version"),
            "nominalCoveragePercent": NOMINAL_COVERAGE_PERCENT if interval_state == "released_80" else None,
            "trainingJourneys": max((item.get("trainingJourneys", 0) for item in intervals), default=0),
            "evaluationJourneys": len({item.get("journeyId") for item in intervals}),
            "fullCoveragePercent": coverage * 100 if coverage is not None else None,
            "wilsonLower90Percent": lower * 100 if lower is not None else None,
            "wilsonConfidence": "one_sided_90_percent",
            "medianWidth": candidate_width,
            "bestNonInferiorMedianWidth": best_noninferior_width,
            "widthRatio": width_ratio,
            "widthGatePassed": width_gate_passed,
            "widthGateReason": width_gate_reason,
            "widthRatioLimit": self.policy.interval_max_width_ratio,
            "calibrationTrainingJourneys": self.policy.interval_min_training,
            "independentEvaluationJourneys": self.policy.interval_min_evaluation,
        }
        if interval_state == "released_80":
            released_training = [
                item for item in prior_rows
                if _finite(item.get("residual")) is not None and item.get("evidenceAt")
            ]
            residual_low = _quantile((item["residual"] for item in released_training), 0.10)
            residual_high = _quantile((item["residual"] for item in released_training), 0.90)
            if residual_low is None or residual_high is None:
                interval_component["state"] = "provisional"
                interval_component["version"] = None
            else:
                interval_component.update({
                    "residualLowMinutes": residual_low,
                    "residualHighMinutes": residual_high,
                    "supportJourneys": len({item["journeyId"] for item in released_training}),
                    "trainingCutoff": (day - dt.timedelta(days=1)).isoformat(),
                    "featureCutoff": max(item["evidenceAt"] for item in released_training),
                })
        components = {"base": base_candidate, "correction": correction_component, "interval": interval_component}
        component_versions = {name: (version if value.get("state") in {"accepted", "released", "released_80", "cold_start", "provisional"} else value.get("version")) for name, value in components.items()}
        day_index = len({_date(row["serviceDate"]) for row in all_rows if _date(row["serviceDate"]) and _date(row["serviceDate"]) <= day})
        promotion_reason = "cold_start_base" if not prior_bundle else "base_advanced_independent_components"
        if correction_state == "released":
            promotion_reason += "+correction_released"
        if interval_state == "released_80":
            promotion_reason += "+interval_released_80"
        return {
            "schemaVersion": 1, "algorithmVersion": self.policy.algorithm_version,
            "policyVersion": self.policy.policy_version, "bundleVersion": version,
            "runKey": run_key, "targetScope": dict(scope),
            "trainingCutoff": (day - dt.timedelta(days=1)).isoformat(),
            "featureCutoff": max((row["evidenceAt"] for row in prior_rows if row.get("evidenceAt")), default=None),
            "outcomeCutoff": max((row["evidenceAt"] for row in current_rows if row.get("evidenceAt")), default=None),
            "dayIndex": day_index,
            "coldStartBehavior": "schedule_pre_live" if day_index <= 1 else ("basic_route_history" if day_index <= 3 else ("provisional_stops" if day_index <= 5 else "accepted_components")),
            "components": components, "componentVersions": component_versions,
            "validation": {
                "pointEvaluations": points,
                "point": {"holdoutJourneys": len({item["journeyId"] for item in points}), "baselineMae": baseline_mae, "correctionMae": correction_mae, "maeImprovementMinutes": improvement, "relativeImprovement": relative},
                "intervalEvaluations": intervals,
                "interval": interval_component,
            },
            "inputDigest": _digest(all_rows), "priorAcceptedBundleVersion": (prior_bundle or {}).get("bundleVersion"),
            "promotionReason": promotion_reason,
        }


# Friendly functional entry point for small integrations and scripts.
def calibrate_day(store: CalibrationStore | str | Path, service_date: str | dt.date, records: Iterable[Mapping[str, Any]], **kwargs: Any) -> dict[str, Any]:
    return DailyCalibrator(store).run_day(service_date, records, **kwargs)


__all__ = [
    "ALGORITHM_VERSION", "POLICY_VERSION", "NOMINAL_COVERAGE_PERCENT",
    "LIFECYCLE_STATES", "classify_lifecycle",
    "CalibrationPolicy", "CalibrationStore", "DailyCalibrator",
    "bundle_version", "wilson_lower_bound", "calibrate_day",
]
