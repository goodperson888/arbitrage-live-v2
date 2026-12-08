"""Round evidence and additive v1 migration; never rewrites past audit events."""

from __future__ import annotations

import json
from collections import defaultdict, deque
from decimal import Decimal as D
from uuid import uuid4

from .common import dec
from .core import run_config_hash


def enrich(account):
    account.setdefault("cycleId", uuid4().hex)
    account.setdefault("cycleInvested", "0")
    account.setdefault("cycleFees", "0")


def close_cycle(state, inst, account, reason, now):
    enrich(account)
    if account["cycleTrades"] or dec(account["cycleInvested"]):
        key = account["cycleId"]
        state["cycles"][key] = dict(
            id=key,
            instanceId=inst["id"],
            status=reason,
            createdUs=now,
            pnl=account["cyclePnl"],
            invested=account["cycleInvested"],
            fees=account["cycleFees"],
            trades=account["cycleTrades"],
            lastLevel=account["step"] + 1,
            negativeWin=reason == "win" and dec(account["cyclePnl"]) < 0,
            configHash=inst["configHash"],
            contentHash=inst["contentHash"],
            legacy=False,
        )
    account.update(cycleId=uuid4().hex, cycleInvested="0", cycleFees="0")


def migrate(store, state):
    if state.get("accountingVersion") == 2:
        return
    # The working set deliberately excludes old history. Scan durable entities,
    # rather than inferring totals from the API's recent 100 records.
    recent, opened = {}, defaultdict(list)
    for key, inst in state["instances"].items():
        recent[key] = deque(maxlen=inst["account"].get("cycleTrades", 0))
    receivable = D(0)
    for (body,) in store.db.execute("SELECT body FROM entities WHERE kind='positions' ORDER BY rowid"):
        p = store._decode(body)
        if p["status"] == "OPEN":
            opened[p["instanceId"]].append(p)
        else:
            if p["instanceId"] in recent:
                recent[p["instanceId"]].append(p)
            receivable += dec(p.get("payout", "0"))
    for key, inst in state["instances"].items():
        a = inst["account"]
        enrich(a)
        positions = [*recent[key], *opened[key]]
        a["cycleInvested"] = str(sum((dec(p["cost"]) for p in positions), D(0)))
        a["cycleFees"] = str(sum((dec(p.get("fee", "0")) for p in positions), D(0)))
        a["cycleMigration"] = "按完整成交历史恢复；旧轮次逐笔费用若无证据则标未知"
        enrich(inst["observer"])
        inst["legacyConfigHash"] = inst["configHash"]
        inst["config"].setdefault("capitalMode", "custom")
        inst["config"]["riskVersion"] = 2
        inst["configHash"] = run_config_hash(state["bundles"][inst["contentHash"]], inst["config"])
    previous = defaultdict(lambda: {"completedPnl": D(0), "gapPnl": D(0), "failurePnl": D(0)})
    for seq, at, body in store.db.execute(
        "SELECT seq,at_us,body FROM events WHERE kind='OFFICIAL_SETTLEMENT' ORDER BY seq"
    ):
        event = json.loads(body)
        key, a = event.get("instanceId"), event.get("account", {})
        if key not in state["instances"]:
            continue
        for field, reason in (("completedPnl", "win"), ("gapPnl", "gap"), ("failurePnl", "failure")):
            total = dec(a.get(field, "0"))
            # Win can finish a zero-net round too; infer from official winner.
            position = event.get("payout", "0")
            ended = total != previous[key][field] or (reason == "win" and dec(position) > 0)
            if ended:
                cycle_id = f"legacy:{seq}:{reason}"
                net = total - previous[key][field]
                state["cycles"][cycle_id] = dict(
                    id=cycle_id,
                    instanceId=key,
                    status=reason,
                    createdUs=at,
                    pnl=str(net),
                    invested=None,
                    fees=None,
                    trades=None,
                    lastLevel=None,
                    negativeWin=reason == "win" and net < 0,
                    legacy=True,
                    detail="旧版结算事件恢复净收益；未记录的轮次投入与费用不作推测",
                )
            previous[key][field] = total
    state["payoutReceivable"] = str(receivable)
    state["accountingVersion"] = 2
    state["config"].setdefault("capitalMode", "custom")
    state["config"]["riskVersion"] = 2
    store.event(
        "CAPITAL_RISK_MIGRATED",
        version=2,
        preservedAudit=True,
        meaning="保留旧档位/亏损/冻结与原配置hash；升级下一单全损投影，原硬限额不变",
    )
