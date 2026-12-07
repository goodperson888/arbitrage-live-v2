from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal as D
from uuid import uuid4

from .audit import ACCOUNT_FIELDS, decision_evidence, decision_id, evidence_copy, link, snapshot_evidence
from .common import Rejected, canonical, dec, digest, now_us, safe_error
from .core import run_config_hash
from .pricing import fresh, quote_budget
from .transport import DisabledTransport

UNRESOLVED = {"INTENT", "PREPARED", "SUBMITTING", "ACKNOWLEDGED", "PARTIAL", "UNKNOWN", "CANCEL_REQUESTED"}
TERMINAL = {"FILLED", "PARTIAL_FILLED", "CANCELED", "REJECTED"}


def new_account(instance_id, sizing, allocation):
    # Local allocation is a risk limit, never a copy of the paper account's capital.
    return dict(
        id=instance_id,
        sizing=sizing,
        cash=allocation,
        step=0,
        stopped=False,
        failureStopped=False,
        pending=None,
        position=None,
        availableUs=0,
        window=None,
        seenTrigger=None,
        attempted=[],
        noFills=0,
        pnl="0",
        cyclePnl="0",
        cycleTrades=0,
        completedPnl="0",
        completedRounds=0,
        gapPnl="0",
        gapRounds=0,
        failurePnl="0",
        capLossCycles=0,
        stopPnl="0",
        negativeWinCycles=0,
        wins=0,
        losses=0,
        lossStreak=0,
        maxLossStreak=0,
        segmentLossStreak=0,
        maxSegmentLossStreak=0,
        gapPending=False,
        segmentResetPending=False,
    )


def finish_chain(account, reason):
    key = {"win": "completedPnl", "gap": "gapPnl", "failure": "failurePnl", "stop": "stopPnl"}[reason]
    account[key] = str(dec(account[key]) + dec(account["cyclePnl"]))
    if reason == "win":
        account["completedRounds"] += 1
        account["negativeWinCycles"] += int(dec(account["cyclePnl"]) < 0)
    elif reason == "gap":
        account["gapRounds"] += int(account["cycleTrades"] > 0)
    elif reason == "failure":
        account["capLossCycles"] += 1
    account["cyclePnl"], account["cycleTrades"] = "0", 0
    if reason != "stop":
        account["step"] = 0


class Engine:
    def __init__(self, store, core, feed, *, transport=None, allow_live=False, clock=now_us):
        self.store, self.core, self.feed = store, core, feed
        self.transport = transport or DisabledTransport()
        self.allow_live, self.clock = allow_live, clock
        self.live_enabled = False  # Never persisted; restart cannot silently re-enable trading.
        self.session = uuid4().hex
        self.lock = threading.RLock()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="v2-orders")
        self.jobs, self.error = {}, None
        self._last_grid = None
        self.store.verify_events()
        with self.store.transaction() as state:
            state["wallet"]["atUs"] = 0
            if not self.core.error:
                for bundle in state["bundles"].values():
                    try:
                        self.core.validate(canonical(bundle))
                    except Rejected:
                        state["halted"] = "账本中的策略包与当前核心不兼容；保留原实例对账，禁止新增交易"
            for order in state["orders"].values():
                if order["status"] in {"INTENT", "PREPARED"}:
                    # Send was never entered, so this is provably a local cancellation.
                    order.update(status="REJECTED", reserve="0", reason="重启前尚未发送，意图已取消")
                    self._clear_pending(state, order)
                elif order["status"] in UNRESOLVED:
                    order["status"] = "UNKNOWN"
            self.store.event("PROCESS_STARTED", session=self.session, mode="observe", recovery=True)

    def _active(self, state):
        if not state["active"]:
            raise Rejected("请先导入并激活策略")
        return state["instances"][state["active"]]

    def import_bundle(self, raw):
        bundle = self.core.validate(raw)
        with self.store.transaction() as state:
            key = bundle["contentHash"]
            if key not in state["bundles"]:
                state["bundles"][key] = bundle
                self.store.event(
                    "BUNDLE_IMPORTED",
                    contentHash=key,
                    definitionHash=bundle["definitionHash"],
                    strategyId=bundle["strategy"]["id"],
                    runtime=bundle["runtime"],
                )
        return bundle

    def activate(self, content_hash):
        with self.lock, self.store.transaction() as state:
            if content_hash not in state["bundles"]:
                raise Rejected("找不到已验证的策略包")
            bundle = self.core.validate(canonical(state["bundles"][content_hash]))
            self.live_enabled = False
            if state["active"]:
                state["instances"][state["active"]]["status"] = "archived"
            key = uuid4().hex
            config = deepcopy(state["config"])
            state["instances"][key] = dict(
                id=key,
                contentHash=content_hash,
                status="active",
                createdUs=self.clock(),
                config=config,
                configHash=run_config_hash(bundle, config),
                reason="观察模式，等待行情",
                account=new_account(key, bundle["sizing"]["mode"], config["allocation"]),
                observer=new_account(key + ":observe", bundle["sizing"]["mode"], config["allocation"]),
            )
            state["active"] = key
            # Market-level probes remain consumed even when a new instance is selected.
            self.store.event(
                "STRATEGY_ACTIVATED",
                instanceId=key,
                contentHash=content_hash,
                configHash=state["instances"][key]["configHash"],
                mode="observe",
            )
            return key

    def configure(self, changes):
        allowed = {"allocation", "maxOrder", "maxExposure", "maxDailyLoss", "maxDrawdown", "baseAmount"}
        if not isinstance(changes, dict) or set(changes) - allowed:
            raise Rejected("配置包含未知字段")
        config_changes = {
            k: (
                None
                if k == "baseAmount" and v in (None, "")
                else str(dec(v, minimum="0.01", maximum="1000000"))
            )
            for k, v in changes.items()
        }
        with self.lock, self.store.transaction() as state:
            if self.live_enabled:
                raise Rejected("请先暂停实盘，再修改运行配置")
            if any(o["status"] in UNRESOLVED for o in state["orders"].values()) or any(
                p["status"] == "OPEN" for p in state["positions"].values()
            ):
                raise Rejected("存在未决订单或未结算持仓，不能更改其运行金额")
            old = state["config"]
            new = dict(old, **config_changes)
            if dec(new["maxOrder"]) > dec(new["allocation"]) or dec(new["maxExposure"]) > dec(
                new["allocation"]
            ):
                raise Rejected("单笔和总敞口上限不能超过分配资金上限")
            state["config"] = new
            if state["active"]:
                inst = self._active(state)
                for account in (inst["account"], inst["observer"]):
                    account["cash"] = str(
                        dec(account["cash"]) + dec(new["allocation"]) - dec(old["allocation"])
                    )
                    if account["stopped"] and not account["failureStopped"]:
                        account["stopped"] = False
                inst["config"] = deepcopy(new)
                inst["configHash"] = run_config_hash(state["bundles"][inst["contentHash"]], new)
            self.store.event("CONFIG_CHANGED", overrides=config_changes, configHash=digest(new))
        return new

    def pause(self, reason="用户暂停"):
        # Revocation does not wait for an outstanding request to return.
        self.live_enabled = False
        with self.store.transaction() as state:
            for order in state["orders"].values():
                if order["status"] in {"INTENT", "PREPARED"}:
                    order.update(status="REJECTED", reserve="0", reason=reason)
                    self._clear_pending(state, order)
            self.store.event("LIVE_PAUSED", reason=reason)

    def sync_wallet(self):
        wallet = self.transport.wallet()
        opens = self.transport.open_orders()
        with self.store.transaction() as state:
            known = {o.get("remoteId") for o in state["orders"].values()}
            external = [o for o in opens if o["remoteId"] not in known]
            state["wallet"] = dict(wallet, externalOrders=external)
            self.store.event(
                "WALLET_RECONCILED",
                balance=wallet["balance"],
                allowance=wallet["allowance"],
                externalOrderCount=len(external),
            )
        return wallet

    def configure_credentials(self, values):
        if not isinstance(values, dict):
            raise Rejected("凭据请求无效")
        clear = values.get("clear") is True and set(values) == {"clear"}
        with self.lock, self.store.transaction() as state:
            if self.live_enabled:
                raise Rejected("请先暂停实盘，再修改凭据")
            if any(not job.done() for job in self.jobs.values()):
                raise Rejected("账户任务正在进行，请稍后修改凭据")
            if any(o["status"] in UNRESOLVED for o in state["orders"].values()) or any(
                p["status"] == "OPEN" for p in state["positions"].values()
            ):
                raise Rejected("存在未决订单或未结算持仓，不能更换交易账户")
            if not hasattr(type(self.transport), "configure_credentials"):
                raise Rejected("当前执行通道不支持本地凭据配置")
            if clear:
                self.transport.clear_credentials()
            else:
                self.transport.configure_credentials(values)
            state["wallet"] = dict(
                balance=None, allowance=None, atUs=0, status="等待只读核对", externalOrders=[]
            )
            self.store.event("CREDENTIALS_CLEARED" if clear else "CREDENTIALS_CHANGED")
            return self.transport.credential_status()

    def enable(self, confirmation):
        if confirmation != "开启真实交易":
            raise Rejected("请完整输入“开启真实交易”")
        if not self.allow_live:
            raise Rejected("本进程未带 --allow-live；真实交易入口被禁用")
        if not self.transport.real:
            raise Rejected("当前不是实盘transport")
        self.core.require()
        snap, now = self.feed.snapshot(), self.clock()
        with self.lock, self.store.transaction() as state:
            inst = self._active(state)
            self.core.validate(canonical(state["bundles"][inst["contentHash"]]))
            issues = self._gates(state, inst, snap, now, budget=self._budget(inst))
            if issues:
                raise Rejected("；".join(issues))
            if inst["account"]["stopped"]:
                raise Rejected("该实例已停止，请检查失败状态并创建新实例")
            self.live_enabled = True
            self.store.event(
                "LIVE_ENABLED", instanceId=inst["id"], configHash=inst["configHash"], session=self.session
            )

    def _budget(self, inst):
        base = dec(inst["config"]["baseAmount"] or "1")
        return base * (2 ** inst["account"]["step"] if inst["account"]["sizing"] == "martin11" else 1)

    @staticmethod
    def reserves(state):
        return sum((dec(o["reserve"]) for o in state["orders"].values() if o["status"] in UNRESOLVED), D(0))

    @staticmethod
    def exposure(state):
        return Engine.reserves(state) + sum(
            (dec(p["cost"]) for p in state["positions"].values() if p["status"] == "OPEN"), D(0)
        )

    def _gates(self, state, inst, snap, now, *, budget, order_id=None):
        issues, cfg = [], inst["config"]
        if state["halted"]:
            issues.append(state["halted"])
        market = snap.get("market")
        if not market or not market["startUs"] <= now < market["endUs"]:
            issues.append("没有当前BTC五分钟市场")
        clock = snap["feed"].get("timeSync", {})
        if clock.get("status") != "synced" or int(clock.get("uncertaintyUs", 1000001)) > cfg["maxClockUs"]:
            issues.append("校时未就绪或不确定度过大")
        if not all(fresh(snap["books"].get(s), now, cfg["maxBookAgeUs"]) for s in ("UP", "DOWN")):
            issues.append("UP/DOWN盘口不新鲜")
        fee = snap.get("fee")
        if not fee or not 0 <= now - fee["atUs"] <= 30000000:
            issues.append("缺少新鲜真实费率")
        bundle = state["bundles"][inst["contentHash"]]
        if order_id and market:
            spec = bundle["strategy"]["definition"]
            if not spec["minRemaining"] <= (market["endUs"] - now) / 1000000 <= spec["maxRemaining"]:
                issues.append("发送前已超出原策略入场时间范围")
        if "binance_spot" in bundle["requiredData"]["feeds"] and not fresh(snap["feed"].get("spot"), now):
            issues.append("币安Spot不新鲜")
        wallet = state["wallet"]
        if wallet["balance"] is None or not 0 <= now - wallet["atUs"] <= cfg["maxWalletAgeUs"]:
            issues.append("可用余额尚未核对或已过期")
        own_reserve = dec(state["orders"][order_id]["reserve"]) if order_id else D(0)
        if (
            wallet["balance"] is not None
            and min(dec(wallet["balance"]), dec(wallet["allowance"] or 0))
            - self.reserves(state)
            + own_reserve
            < budget
        ):
            issues.append("已核对可用资金或授权额度不足")
        if wallet.get("externalOrders"):
            issues.append("账户存在未纳入V2的外部订单")
        if any(o["status"] in UNRESOLVED and o["id"] != order_id for o in state["orders"].values()):
            issues.append("存在未决订单，先对账")
        if self.exposure(state) - own_reserve + budget > dec(cfg["maxExposure"]):
            issues.append("超出总敞口上限")
        if budget > dec(cfg["maxOrder"]) or budget > dec(inst["account"]["cash"]):
            issues.append("超过单笔上限或实例可分配资金")
        day = datetime.fromtimestamp(now / 1000000, timezone.utc).date().isoformat()
        if -dec(state["daily"].get(day, "0")) >= dec(cfg["maxDailyLoss"]):
            issues.append("达到UTC当日亏损上限")
        if dec(state["peakEquity"]) - dec(state["pnl"]) >= dec(cfg["maxDrawdown"]):
            issues.append("达到已实现回撤上限")
        if not 0 <= inst["account"]["step"] <= 10:
            issues.append("倍投档位非法")
        return issues

    def _gap(self, state, now):
        for inst in state["instances"].values():
            spec = state["bundles"][inst["contentHash"]]["strategy"]["definition"]
            for a in (inst["account"], inst["observer"]):
                if a["position"] or a["pending"]:
                    a["segmentResetPending"] = True
                    if spec["gapReset"]:
                        a["gapPending"] = True
                else:
                    a["segmentLossStreak"] = 0
                    if spec["gapReset"]:
                        finish_chain(a, "gap")
                if spec["gapReset"]:
                    a["window"] = None
        self.store.event("DATA_GAP", at_us=now, reason="连续性中断，未决交易继续对账")

    def tick(self, snapshot=None, now=None):
        now = self.clock() if now is None else now
        if now // 1000000 == self._last_grid:
            return
        self._last_grid = now // 1000000
        snap = self.feed.snapshot(now) if snapshot is None else snapshot
        dispatch = []
        with self.lock, self.store.transaction() as state:
            self._settle(state, snap.get("labels", {}), now)
            try:
                self.core.require()
            except Rejected as exc:
                self.live_enabled = False
                self.error = str(exc)
                if state["active"]:
                    self._active(state)["reason"] = str(exc)
                return
            if state["lastTickUs"] and now - state["lastTickUs"] > 10000000:
                self._gap(state, now)
            state["lastTickUs"] = now
            market = snap.get("market")
            previous = state["market"]
            if market and (not previous or previous["marketId"] != market["marketId"]):
                if previous and market["startUs"] != previous["endUs"]:
                    self._gap(state, now)
                state["market"], state["probes"], state["trail"] = deepcopy(market), {}, []
                for inst in state["instances"].values():
                    inst["account"]["attempted"], inst["observer"]["attempted"] = [], []
            grid = now // 1000000
            if grid == state["grid"]:
                return
            state["grid"] = grid
            healthy = snap["feed"].get("timeSync", {}).get("status") == "synced" and all(
                fresh(snap["books"].get(s), now) for s in ("UP", "DOWN")
            )
            if not healthy:
                state.setdefault("staleSinceUs", now)
            elif state.pop("staleSinceUs", now) < now - 10000000:
                self._gap(state, now)
            if fresh(snap["feed"].get("spot"), now):
                state["trail"].append(deepcopy(snap["feed"]["spot"]))
                state["trail"] = [p for p in state["trail"] if now - p["receivedUs"] <= 65000000]
            if not state["active"]:
                return
            inst = self._active(state)
            if state["halted"]:
                inst["reason"] = state["halted"]
                return
            bundle = state["bundles"][inst["contentHash"]]
            spec, fee = bundle["strategy"]["definition"], snap.get("fee")
            if not fee or not 0 <= now - fee["atUs"] <= 30000000:
                inst["reason"] = "等待市场真实费率"
                return

            def quote(levels, budget, cap):
                return quote_budget(levels, budget, cap, rate=fee["rate"], exponent=fee["exponent"])

            if (
                market
                and healthy
                and spec["minRemaining"] <= (market["endUs"] - now) / 1000000 <= spec["maxRemaining"]
            ):
                result = self.core.probe(
                    spec,
                    market,
                    snap["books"],
                    snap["feed"],
                    snap["data"],
                    now,
                    state["trail"],
                    state["probes"],
                    quote_budget=quote,
                )
                if result:
                    self.store.event("PROBE_SEEN", at_us=now, instanceId=inst["id"], **result)
            live = self.live_enabled
            account = inst["account"] if live else inst["observer"]
            account_before = {key: deepcopy(account.get(key)) for key in ACCOUNT_FIELDS}
            events = []

            def emit(kind, **details):
                events.append(kind)
                if kind == "ATTEMPT" and account.get("pending"):
                    pending = account["pending"]
                    try:
                        pending["decisionId"] = decision_id(inst["id"], pending, "live" if live else "observe")
                    except Exception:
                        pass  # An evidence gap must not change strategy or send behavior.
                    pending["comparisonEvidence"] = decision_evidence(
                        inst, bundle, pending, snap, account_before, "live" if live else "observe")
                    details.update(decisionId=pending.get("decisionId"),
                                   comparisonEvidence=deepcopy(pending["comparisonEvidence"]))
                self.store.event(
                    kind,
                    at_us=now,
                    instanceId=inst["id"],
                    mode="live" if live else "observe",
                    account=deepcopy(account),
                    **details,
                )

            reason = self.core.decide(
                account,
                spec,
                market,
                snap["books"],
                snap["feed"],
                snap["data"],
                now,
                state["trail"],
                state["probes"],
                emit=emit,
                finish_chain=lambda r: finish_chain(account, r),
                quote_budget=quote,
                base_amount=inst["config"]["baseAmount"] or "1",
                order_delay_us=0 if live else 300000,
            )
            inst["reason"] = reason
            if live and account["stopped"]:
                self.live_enabled = False
                self.store.event("INSTANCE_STOPPED", instanceId=inst["id"], reason=reason)
            if account["pending"] and "ATTEMPT" in events:
                pending = deepcopy(account["pending"])
                if live:
                    issues = self._gates(state, inst, snap, now, budget=dec(pending["budget"]))
                    if issues:
                        inst["reason"] = "；".join(issues)
                        account["pending"] = None
                        self.store.event("RISK_REJECTED", at_us=now, instanceId=inst["id"], reasons=issues,
                                         **link(pending))
                    else:
                        order = self._register(state, inst, pending, fee, quote, snap, now)
                        dispatch.append(order["id"])
                else:
                    account["pending"] = None
                    self.store.event("OBSERVED_INTENT", at_us=now, instanceId=inst["id"], intent=pending,
                                     **link(pending))
                    inst["reason"] = "观察到入场机会；真实下单未开启"
            self.store.observe(
                now,
                dict(
                    instanceId=inst["id"],
                    market=market,
                    books=snap["books"],
                    feed=snap["feed"],
                    data=snap["data"],
                    fee=fee,
                    reason=inst["reason"],
                    configHash=inst["configHash"],
                ),
            )
        for key in dispatch:
            self.enqueue("submit", key)

    def _register(self, state, inst, pending, fee, quote, snap, now):
        key = digest(dict(instance=inst["id"], market=pending["market"]["marketId"], side=pending["side"]))
        if key in state["orders"]:
            raise Rejected("该实例本场方向已存在订单，禁止重复发送")
        result = quote(snap["books"][pending["side"]]["asks"], dec(pending["budget"]), dec(pending["cap"]))
        if not result:
            raise Rejected("最终完整预算深度不足")
        order = dict(
            id=key,
            instanceId=inst["id"],
            market=deepcopy(pending["market"]),
            side=pending["side"],
            tokenId=pending["market"]["tokenByOutcome"][pending["side"]],
            budget=pending["budget"],
            cap=pending["cap"],
            quote=result,
            fee=deepcopy(fee),
            createdUs=now,
            updatedUs=now,
            status="INTENT",
            remoteId=None,
            reserve=pending["budget"],
            confirmedCost="0",
            confirmedQuantity="0",
            configHash=inst["configHash"],
            session=self.session,
        )
        order.update(link(pending))
        if pending.get("comparisonEvidence") is not None:
            order["comparisonEvidence"] = deepcopy(pending["comparisonEvidence"])
        state["orders"][key] = order
        inst["account"]["pending"]["orderId"] = key
        self.store.event("ORDER_INTENT", at_us=now, order=deepcopy(order), **link(order))
        return order

    def enqueue(self, action, order_id=None):
        key = f"{action}:{order_id or 'wallet'}"
        with self.lock:
            if key in self.jobs and not self.jobs[key].done():
                return
            job = {
                "submit": self._submit,
                "reconcile": self._reconcile,
                "cancel": self._cancel,
                "wallet": lambda _: self.sync_wallet(),
            }[action]

            def safe():
                try:
                    job(order_id)
                except Exception as exc:
                    with self.store.transaction() as state:
                        if action == "wallet":
                            state["wallet"].update(atUs=0, status="核对失败")
                        if action == "submit" and order_id in state["orders"]:
                            order = state["orders"][order_id]
                            self.live_enabled = False
                            if order["status"] in {"INTENT", "PREPARED"}:
                                order.update(status="REJECTED", reserve="0", reason=safe_error(exc))
                                self._clear_pending(state, order)
                            elif order["status"] == "SUBMITTING":
                                order.update(status="UNKNOWN", reason=safe_error(exc))
                        self.store.event("JOB_ERROR", action=action, orderId=order_id, reason=safe_error(exc))
                finally:
                    if action == "submit" and hasattr(type(self.transport), "discard"):
                        self.transport.discard(order_id)

            self.jobs = {k: v for k, v in self.jobs.items() if not v.done()}
            self.jobs[key] = self.pool.submit(safe)

    def _submit(self, key):
        order = self.store.read()["orders"][key]
        try:
            prepared = self.transport.prepare(order)
        except Exception as exc:
            with self.store.transaction() as state:
                current = state["orders"][key]
                if current["status"] == "INTENT":
                    current.update(status="REJECTED", reserve="0", reason=safe_error(exc))
                    self._clear_pending(state, current)
                    self.store.event("PREPARE_REJECTED", orderId=key, reason=safe_error(exc), **link(current))
            return
        snap, now = self.feed.snapshot(), self.clock()
        with self.lock, self.store.transaction() as state:
            order = state["orders"][key]
            inst = state["instances"][order["instanceId"]]
            if order["status"] != "INTENT":
                return
            issues = self._gates(state, inst, snap, now, budget=dec(order["budget"]), order_id=key)
            if not self.live_enabled or state["active"] != inst["id"] or order["session"] != self.session:
                issues.append("实盘授权已撤销或策略已切换")
            if (
                not snap["market"]
                or snap["market"]["marketId"] != order["market"]["marketId"]
                or snap["market"]["conditionId"] != order["market"]["conditionId"]
                or snap["market"]["tokenByOutcome"] != order["market"]["tokenByOutcome"]
                or now - order["createdUs"] > 2000000
            ):
                issues.append("信号过期或已换场")
            if snap.get("fee") and any(
                snap["fee"][k] != order["fee"][k] for k in ("rate", "exponent", "tickSize")
            ):
                issues.append("签名前后费用或精度改变")
            if not issues:
                fee = order["fee"]
                quote = quote_budget(
                    snap["books"][order["side"]]["asks"],
                    dec(order["budget"]),
                    dec(order["cap"]),
                    rate=fee["rate"],
                    exponent=fee["exponent"],
                )
                if not quote:
                    issues.append("发送前完整预算深度不足")
            if issues:
                order.update(status="REJECTED", reserve="0", reason="；".join(issues))
                self._clear_pending(state, order)
                self.store.event("SEND_GATE_REJECTED", orderId=key, reasons=issues, **link(order))
                return
            self.core.require()
            order.update(status="SUBMITTING", prepared=prepared, updatedUs=now)
            if order.get("comparisonEvidence"):
                order["comparisonEvidence"].update(
                    submittedUs=now,
                    submissionSnapshot=snapshot_evidence(snap, now, quote=quote),
                    submittedTimeKind="local_durable_dispatch_boundary_not_exchange_receipt")
            self.store.event("ORDER_SUBMITTING", orderId=key, prepared=prepared,
                             comparisonEvidence=evidence_copy(order), **link(order))
        # SUBMITTING is durable before POST, including a process death during the request.
        call_started_us = self.clock()
        try:
            result = self.transport.submit(deepcopy(order))
        except Exception as exc:
            with self.store.transaction() as state:
                state["orders"][key].update(status="UNKNOWN", reason=safe_error(exc), updatedUs=self.clock())
                current = state["orders"][key]
                if current.get("comparisonEvidence"):
                    current["comparisonEvidence"].update(transportCallStartedUs=call_started_us,
                                                         transportReturnedUs=current["updatedUs"])
                self.store.event("ORDER_UNKNOWN", orderId=key, reason=safe_error(exc),
                                 comparisonEvidence=evidence_copy(current), **link(current))
            self.live_enabled = False
            return
        with self.store.transaction() as state:
            order = state["orders"][key]
            if result.get("rejected"):
                order.update(status="REJECTED", reserve="0", reason=str(result.get("code", "rejected")))
                self._clear_pending(state, order)
            elif result.get("remoteId"):
                order.update(
                    status="ACKNOWLEDGED", remoteId=result["remoteId"], tradeIds=result.get("tradeIds", [])
                )
            else:
                order.update(status="UNKNOWN", reason="回执缺少远端ID")
                self.live_enabled = False
            order["updatedUs"] = self.clock()
            if order.get("comparisonEvidence"):
                order["comparisonEvidence"].update(acknowledgedUs=order["updatedUs"],
                                                   acknowledgedTimeKind="local_submit_response_observed",
                                                   transportCallStartedUs=call_started_us,
                                                   transportReturnedUs=order["updatedUs"])
            self.store.event("ORDER_ACK", orderId=key, status=order["status"], remoteId=order["remoteId"],
                             comparisonEvidence=evidence_copy(order), **link(order))

    def _clear_pending(self, state, order):
        account = state["instances"][order["instanceId"]]["account"]
        if account["pending"] and account["pending"].get("orderId") == order["id"]:
            account["pending"] = None

    def reconcile(self, order_id, remote_id=None):
        current = self.store.read()["orders"].get(order_id)
        if not current:
            raise Rejected("订单不存在")
        report = None
        if remote_id:
            if current.get("remoteId") and current["remoteId"] != remote_id:
                raise Rejected("不能改写已知远端ID")
            if not isinstance(remote_id, str) or not remote_id.startswith("0x") or len(remote_id) != 66:
                raise Rejected("远端ID必须是0x加64位十六进制")
            try:
                int(remote_id[2:], 16)
            except ValueError:
                raise Rejected("远端ID包含非十六进制字符") from None
            # Validate the remote identity before persisting a binding; a failed fetch
            # must leave an operator free to correct the ID without editing the ledger.
            report = self.transport.reconcile(dict(current, remoteId=remote_id))
        with self.store.transaction() as state:
            if order_id not in state["orders"]:
                raise Rejected("订单不存在")
            order = state["orders"][order_id]
            if remote_id:
                if order.get("remoteId") not in (None, remote_id):
                    raise Rejected("订单已被另一操作关联，请刷新")
                if any(
                    o["id"] != order_id and o.get("remoteId") == remote_id for o in state["orders"].values()
                ):
                    raise Rejected("远端ID已关联其他本地订单")
                order["remoteId"] = remote_id
                self.store.event(
                    "REMOTE_ID_BOUND", orderId=order_id, remoteId=remote_id, reason="操作员已核验远端关联"
                )
        if report is not None:
            self.apply_report(order_id, report)
        else:
            self.enqueue("reconcile", order_id)

    def _reconcile(self, key):
        order = self.store.read()["orders"][key]
        if order["status"] in {"REJECTED", "CANCELED", "FILLED", "PARTIAL_FILLED"}:
            return
        result = self.transport.reconcile(order)
        self.apply_report(key, result)

    def _cancel(self, key):
        with self.store.transaction() as state:
            order = state["orders"].get(key)
            if not order or order["status"] not in UNRESOLVED:
                raise Rejected("订单已结束或不存在")
            order["status"] = "CANCEL_REQUESTED"
            self.store.event("CANCEL_REQUESTED", orderId=key)
        result = self.transport.cancel(deepcopy(order))
        self.apply_report(key, result)

    def apply_report(self, key, report):
        """Only confirmed, uniquely identified fills affect money; replays are idempotent."""
        with self.store.transaction() as state:
            order = state["orders"][key]
            if order["status"] not in UNRESOLVED:
                return
            inst = state["instances"][order["instanceId"]]
            account = inst["account"]
            for fill in report.get("fills", []):
                if fill["status"] != "CONFIRMED":
                    continue
                unique = order["remoteId"] + ":" + fill["id"]
                evidence = dict(fill, orderId=key, **link(order))
                if unique in state["fills"]:
                    if state["fills"][unique] != evidence:
                        raise Rejected("相同成交ID的回执内容冲突")
                    continue
                quantity = dec(fill["quantity"], minimum="0.000001")
                price, principal, fee = (
                    dec(fill["price"], minimum="0.000001", maximum=1),
                    dec(fill["principal"], minimum=0),
                    dec(fill["fee"], minimum=0),
                )
                if abs(quantity * price - principal) > D("0.000001"):
                    raise Rejected("成交本金与数量价格不一致")
                if price > dec(order["cap"]):
                    state["halted"] = "确认成交价格超过限价，已停止新增交易并保留实际账目"
                    self.live_enabled = False
                cost = principal + fee
                state["fills"][unique] = evidence
                order["confirmedCost"] = str(dec(order["confirmedCost"]) + cost)
                order["confirmedQuantity"] = str(dec(order["confirmedQuantity"]) + quantity)
                account["cash"] = str(dec(account["cash"]) - cost)
                position = state["positions"].setdefault(
                    key,
                    dict(
                        id=key,
                        orderId=key,
                        instanceId=inst["id"],
                        market=order["market"],
                        side=order["side"],
                        quantity="0",
                        cost="0",
                        fee="0",
                        status="OPEN",
                        **link(order),
                    ),
                )
                position["quantity"] = str(dec(position["quantity"]) + quantity)
                position["cost"] = str(dec(position["cost"]) + cost)
                position["fee"] = str(dec(position["fee"]) + fee)
                account["position"] = key
                state["wallet"]["atUs"] = 0
                confirmed_us = self.clock()
                if order.get("comparisonEvidence"):
                    order["comparisonEvidence"].setdefault("firstConfirmedObservedUs", confirmed_us)
                    if order["comparisonEvidence"].get("confirmedUs") is None:
                        order["comparisonEvidence"]["confirmedUs"] = confirmed_us
                    order["comparisonEvidence"]["lastConfirmedObservedUs"] = confirmed_us
                self.store.event("FILL_CONFIRMED", at_us=confirmed_us, orderId=key, fill=evidence,
                                 confirmedObservedUs=confirmed_us, exchangeExecutionUs=None, **link(order))
            cost, quantity = dec(order["confirmedCost"]), dec(order["confirmedQuantity"])
            if cost > dec(order["budget"]) + D("0.000001"):
                state["halted"] = "真实成交超过订单预算，已停止新增交易并保留实际账目"
                self.live_enabled = False
            order["reserve"] = str(max(D(0), dec(order["budget"]) - cost))
            pending_chain = any(f["status"] not in {"CONFIRMED", "FAILED"} for f in report.get("fills", []))
            if report.get("terminal") is True and not pending_chain:
                expected = dec(report.get("originalQuantity", "0"), minimum=0)
                order["status"] = (
                    "FILLED"
                    if quantity and expected and quantity >= expected
                    else "PARTIAL_FILLED"
                    if quantity
                    else "CANCELED"
                )
                order["reserve"] = "0"
                self._clear_pending(state, order)
            else:
                order["status"] = "PARTIAL" if quantity else "ACKNOWLEDGED"
            order["updatedUs"] = self.clock()
            self.store.event(
                "ORDER_RECONCILED",
                orderId=key,
                status=order["status"],
                confirmedQuantity=str(quantity),
                **link(order),
                confirmedCost=str(cost),
                reserve=order["reserve"],
            )

    def _settle(self, state, labels, now):
        for position in state["positions"].values():
            if position["status"] != "OPEN":
                continue
            order = state["orders"][position["orderId"]]
            label = labels.get(position["market"]["marketId"])
            if (
                not label
                or order["status"] in UNRESOLVED
                or now < max(label["receivedUs"], position["market"]["endUs"] + 60000000)
            ):
                continue
            if (
                label.get("source") != "CLOB tokens.winner"
                or label.get("conditionId") != position["market"]["conditionId"]
                or label["winner"] not in {"UP", "DOWN"}
            ):
                raise Rejected("只能使用匹配市场的官方结算")
            inst = state["instances"][position["instanceId"]]
            a = inst["account"]
            won = position["side"] == label["winner"]
            payout = dec(position["quantity"]) if won else D(0)
            pnl = payout - dec(position["cost"])
            a["cash"], a["pnl"] = str(dec(a["cash"]) + payout), str(dec(a["pnl"]) + pnl)
            a["cyclePnl"] = str(dec(a["cyclePnl"]) + pnl)
            a["cycleTrades"] += 1
            a["wins" if won else "losses"] += 1
            for current, maximum in (
                ("lossStreak", "maxLossStreak"),
                ("segmentLossStreak", "maxSegmentLossStreak"),
            ):
                a[current] = 0 if won else a[current] + 1
                a[maximum] = max(a[maximum], a[current])
            if a["segmentResetPending"]:
                a["segmentLossStreak"], a["segmentResetPending"] = 0, False
            cap = not won and a["sizing"] == "martin11" and a["step"] == 10
            if won:
                finish_chain(a, "win")
            elif cap:
                finish_chain(a, "failure")
                a.update(stopped=True, failureStopped=True, stopReason="11档失败，实例停止")
                self.live_enabled = False
            elif a["sizing"] == "martin11":
                a["step"] += 1
            if a["gapPending"] and not won and not cap:
                finish_chain(a, "gap")
            if won or cap or a["gapPending"]:
                a["window"] = None
            a["gapPending"], a["position"] = False, None
            a["availableUs"] = max(label["receivedUs"], position["market"]["endUs"] + 60000000)
            position.update(
                status="RESOLVED",
                payout=str(payout),
                pnl=str(pnl),
                won=won,
                resolution=deepcopy(label),
                resolvedUs=now,
                collateralStatus="待链上赎回；可用资金以余额核对为准" if payout else "无兑付",
            )
            state["pnl"] = str(dec(state["pnl"]) + pnl)
            state["peakEquity"] = str(max(dec(state["peakEquity"]), dec(state["pnl"])))
            day = datetime.fromtimestamp(now / 1000000, timezone.utc).date().isoformat()
            state["daily"][day] = str(dec(state["daily"].get(day, "0")) + pnl)
            state["wallet"]["atUs"] = 0
            self.store.event(
                "OFFICIAL_SETTLEMENT",
                at_us=now,
                instanceId=inst["id"],
                positionId=position["id"],
                winner=label["winner"],
                payout=str(payout),
                pnl=str(pnl),
                nextStep=a["step"],
                account=deepcopy(a),
                orderId=order["id"],
                comparisonEvidence=evidence_copy(order),
                **link(order),
            )

    def state(self):
        state, snap, now = self.store.read(), self.feed.snapshot(), self.clock()
        inst = state["instances"].get(state["active"])
        issues = self._gates(state, inst, snap, now, budget=self._budget(inst)) if inst else ["未激活策略"]
        return dict(
            version="0.1.0",
            session=self.session,
            liveEnabled=self.live_enabled,
            liveAllowed=self.allow_live,
            transport="official" if self.transport.real else "disabled",
            core=self.core.status,
            active=state["active"],
            bundles=list(state["bundles"].values()),
            instances=list(state["instances"].values()),
            orders=list(state["orders"].values()),
            positions=list(state["positions"].values()),
            wallet=state["wallet"],
            config=state["config"],
            pnl=state["pnl"],
            reserve=str(self.reserves(state)),
            exposure=str(self.exposure(state)),
            halted=state["halted"],
            gates=issues,
            market=snap["market"],
            books=snap["books"],
            fee=snap.get("fee"),
            feed=snap["feed"],
            health=snap["health"],
            atUs=now,
            credentialStatus=self.transport.credential_status()
            if hasattr(type(self.transport), "credential_status")
            else {},
            error=self.error,
        )

    def close(self):
        self.pause("进程退出，新增交易停止；重启需重新授权")
        self.pool.shutdown(wait=True, cancel_futures=True)
        if hasattr(type(self.transport), "close"):
            self.transport.close()
