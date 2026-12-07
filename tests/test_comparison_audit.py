from copy import deepcopy
from decimal import Decimal as D

import pytest

from arbitrage_live_v2 import audit
from arbitrage_live_v2.common import Rejected, canonical
from conftest import NOW, START, activate, drain, fill, placed


def test_decision_identity_provenance_and_local_times_survive_entire_lifecycle(env):
    instance, key = placed(env, "martin11")
    order = env.store.read()["orders"][key]
    evidence = order["comparisonEvidence"]
    decision_id = order["decisionId"]
    assert evidence["decisionId"] == decision_id
    assert evidence["instanceId"] == instance and evidence["strategyId"] == "HOST_TEST"
    assert evidence["provenance"]["accountId"] == "source-only"
    assert evidence["provenance"]["registryFingerprint"] == "a" * 64
    assert evidence["definitionHash"] and evidence["sourceHash"] and evidence["configHash"]
    assert evidence["budget"] == "2" and evidence["step"] == 0
    assert evidence["initialCapital"] == "100" and evidence["sizing"] == "martin11"
    assert evidence["accountBefore"]["cash"] == "100"
    assert evidence["market"]["slug"] == "btc-updown-5m-1800000000"
    assert evidence["market"]["conditionId"] == order["market"]["conditionId"]
    assert evidence["market"]["tokenByOutcome"][order["side"]] == order["tokenId"]
    assert evidence["decisionUs"] == evidence["submittedUs"] == evidence["acknowledgedUs"] == NOW
    assert evidence["confirmedUs"] is None and evidence["exchangeExecutionUs"] is None
    assert evidence["shadowImplemented"] is False

    env.engine.apply_report(key, dict(terminal=True, fills=[fill()], originalQuantity="2"))
    snap = deepcopy(env.feed.value)
    snap["labels"] = {snap["market"]["marketId"]: dict(
        winner="UP", receivedUs=START + 301000000, source="CLOB tokens.winner",
        conditionId=snap["market"]["conditionId"])}
    env.engine.tick(snap, START + 360000000)
    state = env.store.read()
    assert state["positions"][key]["decisionId"] == decision_id
    assert next(iter(state["fills"].values()))["decisionId"] == decision_id
    assert state["orders"][key]["comparisonEvidence"]["confirmedUs"] == NOW
    assert state["positions"][key]["status"] == "RESOLVED"
    kinds = {"ATTEMPT", "ORDER_INTENT", "ORDER_SUBMITTING", "ORDER_ACK", "FILL_CONFIRMED", "OFFICIAL_SETTLEMENT"}
    events = [row for row in env.store.events_after()["items"] if row["type"] in kinds]
    assert {row["type"] for row in events} == kinds
    assert all(row["details"]["decisionId"] == decision_id for row in events)
    assert next(e for e in events if e["type"] == "FILL_CONFIRMED")["details"]["exchangeExecutionUs"] is None
    env.store.verify_events()


def test_observation_has_a_distinct_identity_and_never_looks_like_shadow(env):
    instance = activate(env)
    env.engine.tick(env.feed.value, NOW)
    observed = next(row for row in env.store.events() if row["type"] == "OBSERVED_INTENT")
    pending = observed["details"]["intent"]
    assert pending["comparisonEvidence"]["mode"] == "observe"
    assert pending["comparisonEvidence"]["submittedUs"] is None
    assert pending["comparisonEvidence"]["shadowImplemented"] is False
    assert pending["decisionId"] != audit.decision_id(instance, pending, "live")
    assert not env.store.read()["orders"] and env.transport.posts == 0


def test_audit_snapshot_is_bounded_redacted_and_does_not_mutate_inputs(env):
    value = deepcopy(env.feed.value)
    for book in value["books"].values():
        book["asks"] = [[".40", str(i + 1)] for i in range(40)]
    value["feed"]["timeSync"]["API_SECRET"] = "never-log-me"
    value["data"]["five"]["PRIVATE_KEY"] = "never-log-me"
    before = deepcopy(value)
    result = audit.snapshot_evidence(value, NOW, features={"signature": "never-log-me"})
    assert value == before
    assert result["books"]["UP"]["capturedAskLevels"] == 20
    assert result["books"]["UP"]["totalAskLevels"] == 40
    assert result["books"]["UP"]["coverage"] == "top20_only"
    assert "never-log-me" not in canonical(result).decode()
    assert result["featureCoverage"] == "bounded_excerpt_not_full_core_input"


def test_full_budget_quote_is_kept_when_required_depth_exceeds_snapshot_limit(env):
    activate(env, live=True)
    for book in env.feed.value["books"].values():
        book["asks"] = [[".40", ".10"] for _ in range(100)]
    env.engine.tick(now=NOW)
    drain(env.engine)
    order = next(iter(env.store.read()["orders"].values()))
    assert order["status"] == "ACKNOWLEDGED" and env.transport.posts == 1
    assert D(order["quote"]["quantity"]) > D("2")  # More than the first 20 tiny levels.
    snapshot = order["comparisonEvidence"]["submissionSnapshot"]
    assert snapshot["books"]["UP"]["coverage"] == "top20_only"
    assert snapshot["books"]["UP"]["totalAskLevels"] == 100
    assert D(snapshot["fullBudgetQuote"]["quantity"]) == D(order["quote"]["quantity"])


def test_legacy_order_without_optional_evidence_keeps_idempotent_money_behavior(env):
    instance, key = placed(env)
    before = env.store.db.execute("SELECT seq,body,hash FROM events ORDER BY seq").fetchall()
    with env.store.transaction() as state:
        for field in ("decisionId", "comparisonEvidence"):
            state["orders"][key].pop(field, None)
            state["instances"][instance]["account"]["pending"].pop(field, None)
    report = dict(terminal=False, fills=[fill()], originalQuantity="5")
    env.engine.apply_report(key, report)
    env.engine.apply_report(key, report)
    state = env.store.read()
    assert len(state["fills"]) == 1
    assert D(state["instances"][instance]["account"]["cash"]) == D("99.1664")
    assert "decisionId" not in next(iter(state["fills"].values()))
    assert "decisionId" not in state["orders"][key]
    assert env.store.db.execute("SELECT seq,body,hash FROM events WHERE seq<=? ORDER BY seq",
                                (before[-1][0],)).fetchall() == before
    env.store.verify_events()


def test_evidence_failure_is_explicit_and_never_changes_send_or_replays(env, monkeypatch):
    def broken(*args, **kwargs):
        raise ValueError("API_SECRET=must-not-be-recorded")

    monkeypatch.setattr(audit, "snapshot_evidence", broken)
    # decision_evidence catches the diagnostic failure; submission uses the real
    # safe snapshot helper already imported by the host.
    _, key = placed(env)
    order = env.store.read()["orders"][key]
    assert order["comparisonEvidence"]["coverage"] == "unavailable"
    assert order["comparisonEvidence"]["errorType"] == "ValueError"
    assert env.transport.posts == 1 and order["status"] == "ACKNOWLEDGED"
    assert "must-not-be-recorded" not in canonical(env.store.events()).decode()
    report = dict(terminal=False, fills=[fill()], originalQuantity="5")
    env.engine.apply_report(key, report)
    env.engine.apply_report(key, report)
    assert len(env.store.read()["fills"]) == 1
    assert env.transport.posts == 1


def test_incremental_event_pages_are_ordered_complete_and_do_not_rewrite_old_chain(env):
    before = env.store.db.execute("SELECT * FROM events ORDER BY seq").fetchall()
    with env.store.transaction():
        for i in range(7):
            env.store.event("SYNTHETIC_COMPARISON", sample=i)
    sequence, after, more = [], 0, True
    while more:
        page = env.store.events_after(after, 3)
        assert len(page["items"]) <= 3
        sequence.extend(page["items"])
        after, more = page["nextAfterSeq"], page["hasMore"]
    assert [row["seq"] for row in sequence] == list(range(1, after + 1))
    assert sequence[-1]["seq"] == page["latestSeq"]
    assert all(a["hash"] == b["previousHash"] for a, b in zip(sequence, sequence[1:]))
    assert env.store.events_after(after)["items"] == []
    assert env.store.events_after(after)["nextAfterSeq"] == after
    assert isinstance(env.store.events(), list)  # Existing descending interface.
    assert env.store.db.execute("SELECT * FROM events WHERE seq<=? ORDER BY seq",
                                (before[-1][0],)).fetchall() == before
    env.store.verify_events()


@pytest.mark.parametrize("after,limit", [(-1, 1), (True, 1), (0, 0), (0, 501), (0, "1"), (2**63, 1)])
def test_incremental_event_cursor_and_page_size_are_strictly_bounded(env, after, limit):
    with pytest.raises(Rejected):
        env.store.events_after(after, limit)
