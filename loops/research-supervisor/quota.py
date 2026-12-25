"""Passive subscription-quota observation and admission.

``quota_admission`` decides from one ``account/rateLimits/read`` result whether a start is admitted.
No read reserves capacity. Response shapes were read from Codex 0.162.0 (tag ``rust-v0.162.0``,
``app-server-protocol/src/protocol/v2/account.rs`` and ``app-server/src/request_processors/account_processor.rs``);
nothing here calls Codex. A permission that cannot be proved is unknown, and unknown never admits.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import math
from pathlib import Path
import sys
from types import MappingProxyType
from typing import Mapping

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bench.manifest import canonical_json, sha256_text
from bench.trial_records import require_quantity, require_text

RATE_LIMITS_METHOD = "account/rateLimits/read"
# Parameters of a passive read as of Codex 0.162.0: no automatic reserve fallback (``supportsLunaReserve``) and
# no separate reset-credit lookup. Wrap in ``dict()`` to serialise. This module sends nothing; ``quota_reader.py`` sends
# the request, under the standing authority of the launch it belongs to, and nowhere else.
RATE_LIMITS_PARAMS = MappingProxyType({"supportsLunaReserve": False, "excludeResetCreditDetails": True})
# As of Codex 0.162.0 the backend's base limit is the "codex" bucket and ``ordinaryUsageAllowed`` is that
# limit's permission. The response carries no permission for any additional bucket, so only this one is admitted.
ORDINARY_BUCKET = "codex"
# How old a read may be and still be reused locally. It bounds reuse and promises nothing about validity.
QUOTA_MAX_AGE_SECONDS = 900
# How far ahead of ``now`` a read's request time may sit. Both times come from this host's clock, so the only
# legitimate difference is a clock step or the gap between taking the two readings: a few seconds covers that
# (chosen, not measured) and adds under one percent to the age bound. A larger tolerance would only lengthen how
# long a read with an untrustworthy time can be admitted.
CLOCK_SKEW_SECONDS = 5


class QuotaParseError(ValueError):
    """A usage response does not have the shape Codex 0.162.0 defines. Messages name fields, never values.
    Faults in the caller's own arguments raise a plain ``ValueError``."""


class QuotaVerdict(str, Enum):
    ALLOWED = "allowed"
    DENIED = "denied"
    UNKNOWN = "unknown"


class QuotaReason(str, Enum):
    ORDINARY_USAGE_ALLOWED = "ordinary_usage_allowed"
    ORDINARY_USAGE_DENIED = "ordinary_usage_denied"
    NO_OBSERVATION = "no_observation"
    ROUTE_CHANGED = "route_changed"
    ACCOUNT_UNPROVED = "account_unproved"
    ACCOUNT_MISMATCH = "account_mismatch"
    OBSERVED_IN_FUTURE = "observed_in_future"
    STALE_OBSERVATION = "stale_observation"
    WINDOW_RESET = "window_reset"
    BUCKET_NOT_OBSERVED = "bucket_not_observed"
    WINDOW_NOT_OBSERVED = "window_not_observed"
    BUCKET_ATTRIBUTION_UNPROVED = "bucket_attribution_unproved"
    PERMISSION_UNAVAILABLE = "permission_unavailable"
    CONTRADICTORY_OBSERVATION = "contradictory_observation"


@dataclass(frozen=True)
class QuotaRoute:
    """What an admission is for: an opaque identity of the evaluation route, the account it runs under and the
    window of the ordinary bucket that matters. The window is named by the caller, never derived from a model
    name."""

    route_id: str
    account_id: str
    window_minutes: int

    def __post_init__(self) -> None:
        require_text(self.route_id, "route id")
        require_text(self.account_id, "account id")
        require_quantity(self.window_minutes, "window minutes", integral=True)
        if not self.window_minutes:
            raise ValueError("a route names a window of positive length")


@dataclass(frozen=True)
class QuotaWindow:
    used_percent: float
    window_minutes: int | None
    resets_at: int | None  # seconds since the epoch


@dataclass(frozen=True)
class QuotaBucket:
    bucket: str
    windows: tuple[QuotaWindow, ...]
    reached_type: str | None

    def window(self, minutes: int) -> QuotaWindow | None:
        return next((window for window in self.windows if window.window_minutes == minutes), None)


@dataclass(frozen=True)
class QuotaObservation:
    """One usage read. ``requested_at`` bounds how old its permission can be: the answer is no older than
    the request."""

    account_id: str | None
    route_id: str
    requested_at: float
    received_at: float
    ordinary_usage_allowed: bool | None
    permission_bucket: str | None  # the bucket ordinary_usage_allowed describes, when proved
    buckets: tuple[QuotaBucket, ...]

    def bucket(self, bucket: str) -> QuotaBucket | None:
        return next((item for item in self.buckets if item.bucket == bucket), None)

    @property
    def account_digest(self) -> str | None:
        """The account as a short digest; the account id itself never leaves this record."""
        return sha256_text(self.account_id)[:16] if self.account_id is not None else None

    @property
    def evidence_sha256(self) -> str:
        """Identity of what was observed: account, route, times, permission, buckets, windows and resets,
        with no age relative to a clock, so the same read always has the same digest."""
        return sha256_text(canonical_json({
            "account": self.account_digest, "route": self.route_id, "requested_at": self.requested_at,
            "received_at": self.received_at, "allowed": self.ordinary_usage_allowed, "permission_bucket": self.permission_bucket,
            "buckets": [[bucket.bucket, bucket.reached_type,
                         [[window.window_minutes, window.used_percent, window.resets_at] for window in bucket.windows]]
                        for bucket in self.buckets]}))

    def projection(self, *, now: float) -> dict[str, object]:
        return {
            "account": self.account_digest, "route": self.route_id, "requested_at": self.requested_at,
            "received_at": self.received_at, "evidence_sha256": self.evidence_sha256,
            "ordinary_usage_allowed": self.ordinary_usage_allowed, "permission_bucket": self.permission_bucket,
            "observed_age_seconds": now - self.requested_at,
            "buckets": [{"bucket": bucket.bucket, "reached_type": bucket.reached_type,
                         "windows": [{"window_minutes": window.window_minutes, "used_percent": window.used_percent,
                                      "resets_at": window.resets_at} for window in bucket.windows]}
                        for bucket in self.buckets],
        }


@dataclass(frozen=True)
class QuotaDecision:
    """An admission result. Only ``ALLOWED`` admits; a decision is a reading, never a reservation."""

    verdict: QuotaVerdict
    reason: QuotaReason
    observed_age_seconds: float | None = None
    reusable_until: float | None = None  # ALLOWED: the read may be reused until then
    reobserve_at: float | None = None  # DENIED: observed reset time, which does not promise capacity
    observed_at: float | None = None  # when the decided read was requested; None without an observation
    evidence_sha256: str | None = None  # the decided observation's identity; None without one

    @property
    def admits(self) -> bool:
        return self.verdict is QuotaVerdict.ALLOWED

    def projection(self) -> dict[str, object]:
        return {"verdict": self.verdict.value, "reason": self.reason.value, "admits": self.admits,
                "observed_age_seconds": self.observed_age_seconds, "observed_at": self.observed_at,
                "evidence_sha256": self.evidence_sha256, "reusable_until": self.reusable_until,
                "reobserve_at": self.reobserve_at}


def _optional(raw: Mapping, name: str, kind: type) -> object:
    value = raw.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, kind):
        raise QuotaParseError(f"{name} has the wrong type")
    return value


def _window(raw: object) -> QuotaWindow | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise QuotaParseError("a window is not an object")
    used = raw.get("usedPercent")
    if isinstance(used, bool) or not isinstance(used, (int, float)) or not math.isfinite(used) or used < 0:
        raise QuotaParseError("usedPercent is not a non-negative number")
    return QuotaWindow(float(used), _optional(raw, "windowDurationMins", int), _optional(raw, "resetsAt", int))


def _bucket(bucket: str, raw: object) -> QuotaBucket:
    if not isinstance(raw, Mapping):
        raise QuotaParseError("a bucket snapshot is not an object")
    windows = tuple(window for window in (_window(raw.get("primary")), _window(raw.get("secondary"))) if window is not None)
    return QuotaBucket(bucket, windows, _optional(raw, "rateLimitReachedType", str))


def parse_rate_limits_response(response: Mapping, *, route_id: str, requested_at: float,
                               received_at: float) -> QuotaObservation:
    """Decode the ``result`` of ``account/rateLimits/read`` (Codex 0.162.0) bound to a route and times.

    Banners, credit details and display names are dropped. A response of the wrong shape raises
    ``QuotaParseError``, which the caller treats as no observation.
    """
    require_text(route_id, "route id")
    require_quantity(requested_at, "request time")
    require_quantity(received_at, "receipt time")
    if requested_at > received_at:
        raise ValueError("a read is received no earlier than it is requested")
    if not isinstance(response, Mapping):
        raise QuotaParseError("the response is not an object")
    allowed = response.get("ordinaryUsageAllowed")
    if allowed is not None and not isinstance(allowed, bool):
        raise QuotaParseError("ordinaryUsageAllowed is neither a boolean nor null")
    account = _optional(response, "accountId", str)
    single = response.get("rateLimits")
    if not isinstance(single, Mapping):
        raise QuotaParseError("rateLimits is missing")
    by_id = response.get("rateLimitsByLimitId")
    if by_id is not None and not isinstance(by_id, Mapping):
        raise QuotaParseError("rateLimitsByLimitId is not an object")
    single_id = _optional(single, "limitId", str) or ORDINARY_BUCKET
    snapshots = dict(by_id or {})
    snapshots.setdefault(single_id, single)
    buckets = tuple(_bucket(str(name), snapshot) for name, snapshot in sorted(snapshots.items()))
    return QuotaObservation(account, route_id, requested_at, received_at, allowed,
                            ORDINARY_BUCKET if single_id == ORDINARY_BUCKET else None, buckets)


def quota_admission(observation: QuotaObservation | None, *, now: float, route: QuotaRoute) -> QuotaDecision:
    """Whether a passive read admits a start on ``route`` at ``now`` (seconds since the epoch).

    Only the backend's own permission for the ordinary bucket allows, and backend denial denies. Anything
    that cannot be proved is unknown, and unknown never admits: no observation, another route or account,
    a read older than ``QUOTA_MAX_AGE_SECONDS`` or stamped ahead of ``now`` by more than ``CLOCK_SKEW_SECONDS``,
    a window that reset since the read, a bucket or window the read did not show, a permission that is null or
    not proved to describe the ordinary bucket. A percentage never admits: a full route window, or a
    reached-limit marker, can only turn an allowed read into unknown. Token counts and model names are never
    consulted.
    """
    require_quantity(now, "now")
    if not isinstance(observation, QuotaObservation):
        return QuotaDecision(QuotaVerdict.UNKNOWN, QuotaReason.NO_OBSERVATION)
    evidence = {"observed_at": observation.requested_at, "evidence_sha256": observation.evidence_sha256}

    def unknown(reason: QuotaReason, age: float | None = None) -> QuotaDecision:
        return QuotaDecision(QuotaVerdict.UNKNOWN, reason, observed_age_seconds=age, **evidence)

    if observation.route_id != route.route_id:
        return unknown(QuotaReason.ROUTE_CHANGED)
    if observation.account_id is None:
        return unknown(QuotaReason.ACCOUNT_UNPROVED)
    if observation.account_id != route.account_id:
        return unknown(QuotaReason.ACCOUNT_MISMATCH)
    age = now - observation.requested_at
    if age < -CLOCK_SKEW_SECONDS:
        return unknown(QuotaReason.OBSERVED_IN_FUTURE, age)
    if age > QUOTA_MAX_AGE_SECONDS:
        return unknown(QuotaReason.STALE_OBSERVATION, age)
    bucket = observation.bucket(ORDINARY_BUCKET)
    if bucket is None:
        return unknown(QuotaReason.BUCKET_NOT_OBSERVED, age)
    window = bucket.window(route.window_minutes)
    if window is None or window.resets_at is None:
        return unknown(QuotaReason.WINDOW_NOT_OBSERVED, age)
    resets = [item.resets_at for item in bucket.windows if item.resets_at is not None]
    if any(reset <= now for reset in resets):
        return unknown(QuotaReason.WINDOW_RESET, age)
    if observation.permission_bucket != ORDINARY_BUCKET:
        return unknown(QuotaReason.BUCKET_ATTRIBUTION_UNPROVED, age)
    if observation.ordinary_usage_allowed is None:
        return unknown(QuotaReason.PERMISSION_UNAVAILABLE, age)
    if observation.ordinary_usage_allowed is False:
        return QuotaDecision(QuotaVerdict.DENIED, QuotaReason.ORDINARY_USAGE_DENIED, age, reobserve_at=float(min(resets)), **evidence)
    if bucket.reached_type is not None or window.used_percent >= 100:
        return unknown(QuotaReason.CONTRADICTORY_OBSERVATION, age)
    return QuotaDecision(QuotaVerdict.ALLOWED, QuotaReason.ORDINARY_USAGE_ALLOWED, age,
                         reusable_until=min(observation.requested_at + QUOTA_MAX_AGE_SECONDS, float(min(resets))), **evidence)
