"""Quota parsing and admission on synthetic doubles of ``account/rateLimits/read`` (Codex 0.162.0); no Codex process
and no network. A banner sentinel sits where the real banner sits, so any output that carried it would show it.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

import quota  # noqa: E402
from quota import QuotaParseError, QuotaReason, QuotaRoute, QuotaVerdict  # noqa: E402

EPOCH = datetime(2026, 10, 14, tzinfo=timezone.utc).timestamp()
SECRET = "SECRET-SENTINEL-d41d8cd9"
NOW = int(EPOCH) + 10_000
ROUTE = QuotaRoute(route_id="route-a", account_id="account-1", window_minutes=10080)


def snapshot(bucket: str = "codex", *, primary: tuple[int, int] | None = (40, NOW + 3600),
             secondary: tuple[int, int] | None = (30, NOW + 86_400), reached: str | None = None, sentinel: str | None = None) -> dict:
    """One bucket as the server sends it. With ``sentinel`` every text the decoder never reads is that sentinel, so that any output
    that carried one would show it."""
    def window(item: tuple[int, int] | None, minutes: int):
        return None if item is None else {"usedPercent": item[0], "windowDurationMins": minutes, "resetsAt": item[1]}
    return {"limitId": bucket, "limitName": sentinel, "normalModelSlug": sentinel, "primary": window(primary, 300),
            "secondary": window(secondary, 10080), "credits": {"hasCredits": True, "unlimited": False, "balance": sentinel},
            "individualLimit": None, "spendControlReached": None, "planType": "pro" if sentinel is None else sentinel,
            "rateLimitReachedType": reached}


def read_response(*, allowed: bool | None = True, account: str | None = "account-1", main: dict | None = None,
                  sentinel: str | None = None) -> dict:
    main = main or snapshot(sentinel=sentinel)
    return {"ordinaryUsageAllowed": allowed, "rateLimits": main,
            "rateLimitsByLimitId": {main["limitId"]: main,
                                    "codex_other": snapshot("codex_other", primary=(5, NOW + 60), secondary=None, sentinel=sentinel)},
            "rateLimitResetCredits": {"availableCount": 0, "credits": None}, "accountId": account,
            "rateLimitUpsell": {"banner": SECRET}}


def observe(response: dict | None = None, *, at: float = NOW, route_id: str = "route-a") -> quota.QuotaObservation:
    return quota.parse_rate_limits_response(response or read_response(), route_id=route_id, requested_at=at, received_at=at + 1)


def admit(observation, *, now: float = NOW + 2, route: QuotaRoute = ROUTE) -> quota.QuotaDecision:
    return quota.quota_admission(observation, now=now, route=route)


def spy_hashes(monkeypatch) -> list[str]:
    hashed: list[str] = []
    real = quota.sha256_text

    def spy(text: str) -> str:
        hashed.append(text)
        return real(text)

    monkeypatch.setattr(quota, "sha256_text", spy)
    return hashed


def test_the_passive_read_opts_out_of_reserve_fallback_and_reset_credit_lookup():
    assert quota.RATE_LIMITS_METHOD == "account/rateLimits/read"
    assert dict(quota.RATE_LIMITS_PARAMS) == {"supportsLunaReserve": False, "excludeResetCreditDetails": True}
    with pytest.raises(TypeError):
        quota.RATE_LIMITS_PARAMS["supportsLunaReserve"] = True


def test_the_verdicts_are_spelled_as_the_controller_spells_them():
    assert {verdict.value for verdict in QuotaVerdict} == {"allowed", "denied", "unknown"}
    assert quota.QUOTA_MAX_AGE_SECONDS == 900


def test_a_permitted_fresh_read_admits_and_reserves_nothing():
    observation = observe()
    decision = admit(observation)
    assert decision.verdict is QuotaVerdict.ALLOWED and decision.admits and decision.reason is QuotaReason.ORDINARY_USAGE_ALLOWED
    assert decision.reusable_until == NOW + 900
    assert admit(observation) == decision  # a decision changes no state, so a second admission sees the same
    assert "reservation" not in decision.projection() and decision.projection()["verdict"] == "allowed"


def test_backend_denial_denies_even_at_low_usage():
    decision = admit(observe(read_response(allowed=False, main=snapshot(primary=(1, NOW + 3600), secondary=(1, NOW + 86_400)))))
    assert decision.verdict is QuotaVerdict.DENIED and not decision.admits
    assert decision.reobserve_at == NOW + 3600  # the observed reset: a time to look again, not a promise


def test_null_permission_is_unknown_even_at_low_usage():
    decision = admit(observe(read_response(allowed=None, main=snapshot(primary=(1, NOW + 3600), secondary=(1, NOW + 86_400)))))
    assert decision.verdict is QuotaVerdict.UNKNOWN and decision.reason is QuotaReason.PERMISSION_UNAVAILABLE and not decision.admits


def test_an_observation_over_fifteen_minutes_old_is_stale():
    observation = observe()
    assert admit(observation, now=NOW + quota.QUOTA_MAX_AGE_SECONDS).admits
    decision = admit(observation, now=NOW + quota.QUOTA_MAX_AGE_SECONDS + 0.5)
    assert decision.verdict is QuotaVerdict.UNKNOWN and decision.reason is QuotaReason.STALE_OBSERVATION and not decision.admits


def test_an_observation_ahead_of_now_beyond_the_skew_is_not_admitted():
    skew = quota.CLOCK_SKEW_SECONDS
    assert admit(observe(at=NOW + skew), now=NOW).admits
    decision = admit(observe(at=NOW + skew + 1), now=NOW)
    assert decision.reason is QuotaReason.OBSERVED_IN_FUTURE and not decision.admits
    assert admit(observe(at=NOW + 600)).reason is QuotaReason.OBSERVED_IN_FUTURE


def test_no_observation_is_unknown():
    assert admit(None).reason is QuotaReason.NO_OBSERVATION and not admit(None).admits
    assert admit({"ordinaryUsageAllowed": True}).reason is QuotaReason.NO_OBSERVATION


def test_an_ordinary_bucket_the_read_did_not_show_is_not_replaced_by_another_bucket():
    response = read_response(main=snapshot("codex_other"))
    response["rateLimitsByLimitId"] = None
    decision = admit(observe(response))
    assert decision.verdict is QuotaVerdict.UNKNOWN and decision.reason is QuotaReason.BUCKET_NOT_OBSERVED


def test_a_single_bucket_view_that_is_not_the_ordinary_bucket_proves_no_permission():
    response = read_response(main=snapshot("codex_other", primary=(5, NOW + 60), secondary=None))
    response["rateLimitsByLimitId"]["codex"] = snapshot()
    observation = observe(response)
    assert observation.permission_bucket is None and observation.bucket("codex") is not None
    assert admit(observation).reason is QuotaReason.BUCKET_ATTRIBUTION_UNPROVED


def test_the_window_must_be_the_one_the_route_names():
    route = QuotaRoute("route-a", "account-1", 43200)
    assert admit(observe(), route=route).reason is QuotaReason.WINDOW_NOT_OBSERVED
    no_reset = snapshot(secondary=None)
    no_reset["secondary"] = {"usedPercent": 3, "windowDurationMins": 10080, "resetsAt": None}
    assert admit(observe(read_response(main=no_reset))).reason is QuotaReason.WINDOW_NOT_OBSERVED


def test_a_changed_route_invalidates_reuse():
    assert admit(observe(route_id="route-b")).reason is QuotaReason.ROUTE_CHANGED


def test_the_account_must_be_proved_and_equal():
    assert admit(observe(read_response(account=None))).reason is QuotaReason.ACCOUNT_UNPROVED
    assert admit(observe(read_response(account="account-2"))).reason is QuotaReason.ACCOUNT_MISMATCH


def test_a_window_that_reset_since_the_read_invalidates_reuse():
    observation = observe(read_response(main=snapshot(primary=(99, NOW + 60), secondary=(30, NOW + 86_400))))
    decision = admit(observation, now=NOW + 61)
    assert decision.verdict is QuotaVerdict.UNKNOWN and decision.reason is QuotaReason.WINDOW_RESET
    denied = observe(read_response(allowed=False, main=snapshot(primary=(99, NOW + 60), secondary=(30, NOW + 86_400))))
    assert admit(denied, now=NOW + 61).reason is QuotaReason.WINDOW_RESET  # a past denial is not reused after the reset


def test_a_reached_limit_or_full_window_turns_an_allowed_read_into_unknown():
    reached = observe(read_response(main=snapshot(reached="rate_limit_reached")))
    assert admit(reached).reason is QuotaReason.CONTRADICTORY_OBSERVATION
    full = observe(read_response(main=snapshot(secondary=(100, NOW + 86_400))))
    decision = admit(full)
    assert decision.verdict is QuotaVerdict.UNKNOWN and decision.reason is QuotaReason.CONTRADICTORY_OBSERVATION and not decision.admits
    nearly = observe(read_response(main=snapshot(secondary=(99.9, NOW + 86_400))))
    assert admit(nearly).admits


def test_a_percentage_never_admits_and_never_overrides_the_backend():
    low = snapshot(primary=(1, NOW + 3600), secondary=(1, NOW + 86_400))
    assert admit(observe(read_response(allowed=None, main=low))).verdict is QuotaVerdict.UNKNOWN
    full = snapshot(secondary=(100, NOW + 86_400))
    assert admit(observe(read_response(allowed=False, main=full))).verdict is QuotaVerdict.DENIED
    assert admit(observe(read_response(allowed=None, main=full))).verdict is QuotaVerdict.UNKNOWN


def test_a_malformed_response_raises_without_echoing_values():
    for bad in ({"ordinaryUsageAllowed": "yes", "rateLimits": snapshot()},
                {"ordinaryUsageAllowed": True},
                {"ordinaryUsageAllowed": True, "rateLimits": {"limitId": 5}},
                {"ordinaryUsageAllowed": True, "rateLimits": {**snapshot(), "primary": {"usedPercent": "x"}}},
                {"ordinaryUsageAllowed": True, "rateLimits": snapshot(), "rateLimitsByLimitId": [SECRET]},
                {"ordinaryUsageAllowed": True, "rateLimits": snapshot(), "accountId": {"id": SECRET}},
                [SECRET]):
        with pytest.raises(QuotaParseError) as error:
            observe(bad)
        assert SECRET not in str(error.value)


def test_a_fault_in_the_callers_arguments_is_a_plain_value_error_not_a_parse_error():
    calls = (lambda: quota.parse_rate_limits_response(read_response(), route_id="route-a", requested_at=NOW, received_at=NOW - 1),
             lambda: quota.parse_rate_limits_response(read_response(), route_id="", requested_at=NOW, received_at=NOW),
             lambda: quota.parse_rate_limits_response(read_response(), route_id="route-a", requested_at=float("nan"), received_at=NOW),
             lambda: admit(observe(), now=float("nan")),
             lambda: admit(observe(), now=-1),
             lambda: QuotaRoute("", "account-1", 10080),
             lambda: QuotaRoute("route-a", "account-1", 0))
    for call in calls:
        with pytest.raises(ValueError) as error:
            call()
        assert not isinstance(error.value, QuotaParseError)


def test_the_observation_projection_holds_no_account_id_or_banner():
    projection = observe().projection(now=NOW + 5)
    assert "account-1" not in json.dumps(projection) and SECRET not in json.dumps(projection)
    assert projection["observed_age_seconds"] == 5 and projection["permission_bucket"] == "codex"
    window = {item["window_minutes"]: item for item in projection["buckets"][0]["windows"]}[10080]
    assert window == {"window_minutes": 10080, "used_percent": 30.0, "resets_at": NOW + 86_400}


def test_a_decision_carries_the_identity_of_the_read_it_judged():
    observation = observe()
    decision = admit(observation)
    assert decision.observed_at == observation.requested_at
    assert decision.evidence_sha256 == observation.evidence_sha256 and len(decision.evidence_sha256) == 64
    assert admit(observe()).evidence_sha256 == decision.evidence_sha256  # the same read has the same identity
    for other in (observe(read_response(allowed=False)), observe(read_response(account="account-2")), observe(route_id="route-b"),
                  observe(at=NOW + 1), observe(read_response(main=snapshot(secondary=(31, NOW + 86_400)))),
                  observe(read_response(main=snapshot(secondary=(30, NOW + 86_401))))):
        assert other.evidence_sha256 != decision.evidence_sha256
    assert (admit(None).observed_at, admit(None).evidence_sha256) == (None, None)
    assert admit(observation, route=QuotaRoute("route-b", "account-1", 10080)).evidence_sha256 == decision.evidence_sha256


def test_the_account_id_is_hashed_alone_and_appears_in_no_other_hash_input(monkeypatch):
    hashed = spy_hashes(monkeypatch)
    observation = observe()
    admit(observation)
    observation.projection(now=NOW)
    assert hashed and "account-1" in hashed
    assert all(text == "account-1" or "account-1" not in text for text in hashed)
    assert all(SECRET not in text for text in hashed)
