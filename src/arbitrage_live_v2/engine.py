from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal as D
from uuid import uuid4

from . import network, runtime_errors, book_savings, decision_trace, entry_motion, follow_evidence
from . import __version__, accounting, capital, risk, order_rules, readiness, liquidity_guard, execution_retry, entry_status, live_control, entry_audit, clock_recovery
from .audit import ACCOUNT_FIELDS, decision_evidence, decision_id, evidence_copy, link, snapshot_evidence
from .sdk_metadata import MetadataConflict
from .common import Rejected, canonical, dec, digest, now_us, safe_error
from .core import entry_time, run_config_hash
from .pricing import fresh, quote_budget
from . import amounts, availability, incident, local_recheck
from .account_health import AccountHealth, review_step
from . import recovery, manual_test, fok_receipt, fee_review
from .review_diagnostics import ReviewConflict
from .transport import DisabledTransport, rejection_message

UNRESOLVED = {"INTENT", "PREPARED", "SUBMITTING", "ACKNOWLEDGED", "PARTIAL", "UNKNOWN", "CANCEL_REQUESTED"}
TERMINAL = {"FILLED", "PARTIAL_FILLED", "CANCELED", "REJECTED"}


def new_account(instance_id, sizing, allocation):
    # Local allocation is a risk limit, never a copy of the paper account's capital.
    return dict(
        cycleId=uuid4().hex,
        cycleInvested="0",
        cycleFees="0",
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
        lastAttempt=None,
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
    def __init__(self, store, core, feed, *, transport=None, allow_live=False, clock=None, license=None):
        self.license = license
        store.bundle_codec, store.bundle_core = license, core
        self.store, self.core, self.feed = store, core, feed
        self.transport = transport or DisabledTransport()
        self.allow_live, self.clock = allow_live, clock or getattr(feed, "now_us", now_us)
        self.store.clock = lambda: self.clock()
        self._clock_generation = None
        self.clock_hold = None
        self.live_enabled = False  # Never persisted; restart cannot silently re-enable trading.
        self.network_settings = None
        self._binding_remote = 0
        self.manual_ticket = self.manual_authorized = None
        self.session = uuid4().hex
        self.lock = threading.RLock()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="v2-orders")
        self.read_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="v2-account-reads")
        self.metadata_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="v2-public-metadata")
        from .execution_timing import ExecutionTiming
        from .stream_health import SignalBlocks
        from .stream_quality import SchedulingQuality
        self.scheduling = SchedulingQuality()
        self.signal_blocks = SignalBlocks()
        self.timings = ExecutionTiming()
        self.closing = False
        self.jobs, self.error = {}, None
        self.worker_monitor = None
        from .account_setup import AccountSetup

        self.account_memory = None
        self.account_setup = AccountSetup(self)
        self.account_health = AccountHealth()
        self._wallet_read_lock = threading.Lock()
        self._last_grid = None
        self.store.verify_events()
        with self.store.transaction() as state:
            accounting.migrate(self.store, state)
            liquidity_guard.migrate(self.store, state)
            amounts.migrate(self.store, state)
            self._cancel_retries(state, "进程重启，原机会不自动重试")
            state["wallet"]["atUs"] = 0
            if not self.core.error:
                for bundle in state["bundles"].values():
                    try:
                        self.core.validate(canonical(bundle))
                    except Rejected:
                        state["halted"] = "账本中的策略包与当前核心不兼容；保留原实例对账，禁止新增交易"
            for order in state["orders"].values():
                previous = order.get('reconciliation') or {}
                if (previous.get('code') in ('fee_review_queued', 'fee_review_running', 'reviewing')
                        and order['status'] == 'FILLED'):
                    # Completion and its note used to be separate transactions.
                    from .review_diagnostics import LABELS
                    done = bool(order.get('feeReviewed'))
                    code = 'fee_reviewed' if done else 'fee_review_interrupted'
                    self._record_reconciliation(order, 'complete' if done else 'failed', code, LABELS[code])
                if order["status"] in {"INTENT", "PREPARED"}:
                    # Send was never entered, so this is provably a local cancellation.
                    order.update(status="REJECTED", reserve="0", reason="重启前尚未发送，意图已取消")
                    self._clear_pending(state, order)
                elif order["status"] in UNRESOLVED:
                    order["status"] = "UNKNOWN"
            self.store.event("PROCESS_STARTED", session=self.session, mode="observe", recovery=True)
        self.motion = entry_motion.Trail()
        self.follow_samples = follow_evidence.Samples()
        self.execution_diagnostics = None
        self._diagnostic_last_us = 0
        self.diagnostic_error = None
        try:
            from .execution_diagnostics import V2ExecutionDiagnostics
            self.execution_diagnostics = V2ExecutionDiagnostics(self.store)
        except Exception as exc:
            runtime_errors.capture(self.store, 'diagnostics', exc)
            self.diagnostic_error = f'执行诊断暂不可用：{type(exc).__name__}'

    def _active(self, state):
        if not state["active"]:
            raise Rejected("请先导入并激活策略")
        return state["instances"][state["active"]]

    def install_license(self, code):
        if not self.license:
            raise Rejected('内部版无需激活码')
        with self.lock, self.store.transaction() as state:
            self.license.install(code, self.clock())
            self.store.event('LICENSE_INSTALLED', expires=self.license.until)
            return self.license.view(state, state['instances'].get(state['active']), self.clock())

    def import_bundle(self, raw):
        if self.license or raw.startswith(b'AV2E1.'):
            from .entitlement import internal_package, summary
        with self.lock, self.store.transaction() as state:
            if self.license:
                self.license.require(self.clock())
                if not raw.startswith(b'AV2E1.'):
                    raise Rejected('客户版仅支持签名加密的 .strategy.enc 文件')
                bundle = self.license.unpack_bundle(raw.decode('ascii', 'replace').strip(), self.core)
            else:
                if raw.startswith(b'AV2E1.'):
                    raw = internal_package(raw.decode('ascii', 'replace').strip())
                bundle = self.core.validate(raw)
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
        return summary(bundle) if self.license else bundle

    def activate(self, content_hash, *, new_instance=False, instance_id=None):
        with self.lock, self.store.transaction() as state:
            if self.license:
                self.license.require(self.clock())
            if content_hash not in state["bundles"]:
                raise Rejected("找不到已验证的策略包")
            bundle = self.core.validate(canonical(state["bundles"][content_hash]))
            candidates = [i for i in state["instances"].values() if i["contentHash"] == content_hash]
            if instance_id:
                target = state["instances"].get(instance_id)
                if not target or target["contentHash"] != content_hash or new_instance:
                    raise Rejected("恢复实例与策略包不匹配")
            else:
                target = candidates[-1] if candidates and not new_instance else None
            self._disable_live("strategy_switch")
            self._cancel_retries(state, "策略实例已切换，原机会不重试")
            if state["active"]:
                state["instances"][state["active"]]["status"] = "archived"
            if target:
                target["status"] = "active"
                # Restoring cannot resurrect more permissive historical hard limits.
                cfg = dict(target["config"])
                # Restoring a previous automatic instance must respect a later manual ceiling.
                if capital.automatic(cfg) and not capital.automatic(state['config']):
                    cfg.update(capitalMode='custom', **capital.limits(state['config'], 0))
                elif not capital.automatic(cfg) and not capital.automatic(state['config']):
                    cfg.update({k: str(min(dec(cfg[k]), dec(state["config"][k]))) for k in capital.LIMITS})
                capital.rebase(target, cfg)
                target["config"] = cfg
                target["configHash"] = run_config_hash(bundle, cfg)
                target["reason"] = "已恢复原实例；档位/亏损/未完成轮次保留，观察并核对后才能开启"
                if not target["account"]["failureStopped"]:
                    target["account"]["stopped"] = False
                key = target["id"]
                event = "INSTANCE_RESUMED"
            else:
                key, cfg = uuid4().hex, deepcopy(state["config"])
                # A new instance is a new round, not a fresh global allocation.
                basis = '0' if capital.automatic(cfg) else cfg['allocation']
                available = max(D(0), dec(basis) + min(D(0), dec(state["pnl"])) - self.exposure(state))
                target = dict(id=key, contentHash=content_hash, status="active", createdUs=self.clock(),
                              config=cfg, configHash=run_config_hash(bundle, cfg), reason="新实例观察模式，等待行情",
                              account=new_account(key, bundle["sizing"]["mode"], str(available)),
                              observer=new_account(key + ":observe", bundle["sizing"]["mode"], str(available)))
                for account in (target['account'], target['observer']):
                    account['fundedAllocation'] = basis
                state["instances"][key] = target
                event = "INSTANCE_CREATED" if new_instance else "STRATEGY_ACTIVATED"
            state["active"] = key
            self._refresh_auto_capital(state, self.clock())
            self.store.event(event, instanceId=key, contentHash=content_hash,
                             configHash=target["configHash"], cycleId=target["account"]["cycleId"],
                             preservedGlobalPnl=state["pnl"], mode="observe")
            return key

    def _refresh_auto_capital(self, state, now):
        inst = state['instances'].get(state['active'])
        if not capital.automatic(state['config']):
            return
        if self.exposure(state) or any(o['status'] in UNRESOLVED for o in state['orders'].values()):
            return
        if capital.refresh_funding(state, inst, now):
            self.store.event('AUTO_CAPITAL_UPDATED', version=1, ceiling=state['autoCapitalPeak'],
                             instanceId=state['active'], balance=state['wallet']['balance'],
                             allowance=state['wallet']['allowance'])

    def _capital_report(self, state, inst, now, snap=None):
        bundle = state["bundles"][inst["contentHash"]]
        snap = snap or self.feed.snapshot()
        result = risk.report(state, inst, bundle, now, **self._amount_context(bundle, snap, now))
        if self.core.error:
            return result
        result["executionPreview"] = order_rules.preview(
            snap, now, result["plan"]["nextAmount"],
            self.core.runtime.price_cap(bundle["strategy"]["definition"]), inst["config"]["maxBookAgeUs"],
            inst["config"])
        result["executionPolicy"] = liquidity_guard.policy(inst["config"], bundle)
        return result

    def _amount_context(self, bundle, snap, now):
        fee = snap.get("fee")
        if self.core.error or not fee or not 0 <= now - fee["atUs"] <= 30000000:
            return {}
        return dict(fee=fee, cap=self.core.runtime.price_cap(bundle["strategy"]["definition"]))

    @staticmethod
    def _checked_changes(state, changes):
        # Browser drafts belong to one instance, including when another tab switches it.
        if isinstance(changes, dict) and 'expectedInstanceId' in changes:
            changes = changes.copy()
            if changes.pop('expectedInstanceId') != state['active']:
                raise Rejected('当前策略实例已切换，请刷新并重新审阅配置')
        return changes

    def preview_config(self, changes):
        state = self.store.read()
        changes = self._checked_changes(state, changes)
        inst = deepcopy(self._active(state))
        old = inst["config"]
        new = capital.normalize_config(old, changes)
        now = self.clock()
        capital.rebase(inst, new)
        state['config'] = inst['config'] = new
        if (capital.automatic(new) and not self.exposure(state)
                and not any(o['status'] in UNRESOLVED for o in state['orders'].values())):
            capital.refresh_funding(state, inst, now)
        result = self._capital_report(state, inst, now)
        result["config"] = inst["config"]
        result["configHash"] = run_config_hash(state["bundles"][inst["contentHash"]], inst["config"])
        result["saved"] = False
        return result

    def configure(self, changes):
        with self.lock, self.store.transaction() as state:
            if self.live_enabled:
                raise Rejected("请先暂停实盘，再修改运行配置")
            if any(o["status"] in UNRESOLVED for o in state["orders"].values()) or any(
                p["status"] == "OPEN" for p in state["positions"].values()
            ):
                raise Rejected("存在未决订单或未结算持仓，不能更改其运行金额")
            if self.license:
                self.license.require(self.clock())
            changes = self._checked_changes(state, changes)
            old = self._active(state)["config"] if state["active"] else state["config"]
            new = capital.normalize_config(old, changes)
            if state["active"]:
                inst = self._active(state)
                bundle = state["bundles"][inst["contentHash"]]
                account = inst["account"]
                if account["cycleTrades"] or account["step"] or dec(account["cycleInvested"]):
                    if ((new.get("baseAmount") or bundle["sizing"]["baseAmount"]) !=
                            (inst["config"].get("baseAmount") or bundle["sizing"]["baseAmount"])):
                        raise Rejected("未完成轮次不能改变首档金额；请保留当前倍投规则")
                    if amounts.mode(new) != amounts.mode(inst["config"]):
                        raise Rejected("未完成轮次不能改变本金/含费口径；请完成或按原规则结束轮次")
                plan = capital.build_plan(bundle, new, account,
                                          **self._amount_context(bundle, self.feed.snapshot(), self.clock()))
                if new["capitalMode"] == "full" and not plan["fullCompatible"]:
                    raise Rejected(f"完整资金计划限额冲突：需覆盖全部{plan['maxLevels']}档，累计 {plan['fullRound']} U。"
                                   "如只用现有资金，请选择「按可用资金自动分档」或「自定义硬限额」。"
                                   + plan["conflicts"][0]["message"])
                capital.rebase(inst, new)
                for a in (account, inst["observer"]):
                    if a["stopped"] and not a["failureStopped"]:
                        a["stopped"] = False
                previous_hash = inst["configHash"]
                inst["config"] = deepcopy(new)
                inst["configHash"] = run_config_hash(bundle, new)
                self.store.event("INSTANCE_CONFIG_CHANGED", instanceId=inst["id"],
                                 previousConfigHash=previous_hash, configHash=inst["configHash"],
                                 cycleId=account["cycleId"], riskVersion=capital.VERSION)
            # Keep the common execution preset independent of saved instance snapshots.
            # A capital-only edit on a restored strategy must not replace the preset.
            defaults = dict(new)
            preset = state['config']
            groups = (liquidity_guard.RETRY_FIELDS, {'depthReview', 'depthHeadroomEnabled', 'maxDepthUsagePct'},
                      {'minOrderPolicy'}, {'localBookRecheck'})
            for group in groups:
                if group.isdisjoint(changes):
                    for field in group:
                        if field in preset:
                            defaults[field] = preset[field]
                        else:
                            defaults.pop(field, None)
            state["config"] = defaults
            self._refresh_auto_capital(state, self.clock())
            self.store.event("CONFIG_CHANGED", overrides=changes, configHash=digest(defaults), riskVersion=capital.VERSION)
        return new

    def _finish(self, state, inst, account, reason, now):
        if reason == "stop":
            # Core stop is a host funding interruption, not a completed round.
            return
        if account is inst["account"]:
            accounting.close_cycle(state, inst, account, reason, now)
            if self.license and inst['id'] == state['active'] and not self.license.valid(now):
                self._disable_live('license_expired', at_us=now)
        else:
            account.update(cycleId=uuid4().hex, cycleInvested="0", cycleFees="0")
        finish_chain(account, reason)

    def refresh_system_proxy(self, *, preview=False):
        settings = self.network_settings
        if not settings:
            raise Rejected('未配置网络设置接口')
        generation = settings.generation
        if not preview and not settings.automatic:
            return
        # OS calls are outside the trading lock and never part of order submission.
        detected, problem = network.detect()
        with self.lock:
            if self.closing or generation != settings.generation:
                if preview:
                    raise Rejected('线路刚刚变化，请重新检测')
                return
            if (settings.automatic and settings.public_enabled and not settings.switch_failed
                    and getattr(self.feed, 'running', False)):
                settings.system = detected
                route, problem = settings.resolve(detected, problem)
                if route != (settings.pending or settings.active) or problem != settings.problem:
                    self.pause(problem or '系统代理已变化，暂停新增交易；请核对连接后手动开启实盘')
                    settings.stage_system(route, problem)
                    self.apply_pending_network()
            if preview:
                return dict(route=detected, problem=problem)

    def save_network(self, value):
        value = network.normalize(value)
        detected = network.detect() if value['mode'] == 'auto' else None
        if detected and detected[1]:
            raise Rejected(detected[1])
        with self.lock:
            settings = self.network_settings
            hot = (settings.public_enabled and settings.source not in ('cli', 'environment')
                   and getattr(self.feed, 'running', False) and hasattr(type(self.transport), 'switch_proxy'))
            self.pause('本地网络配置已保存，回到观察模式')
            settings.save(value, hot=hot, detected=detected)
            self.apply_pending_network()
            return settings.snapshot()

    def apply_pending_network(self):
        """Drain in-flight requests; never close a sender or a reader mid-request."""
        with self.lock:
            settings = self.network_settings
            if not settings or not settings.pending or self.closing:
                return False
            if self._binding_remote or any(not work.done() for work in self.jobs.values()):
                return False
            resume_reads = (self.transport.connected or self.account_health.retry_initial_connection()
                            or settings.resume_reads)
            value = settings.pending
            with self.store.transaction() as state:
                self._invalidate_wallet(state)
                state['wallet']['status'] = '代理已变更，等待新连接只读核对'
            try:
                self.transport.switch_proxy(network.route_url(value))
                self.feed.request_reconnect(profile=value)
                settings.applied()
            except Exception as exc:
                # Keep the new-order interlock even if only one pool was switched.
                with settings.lock:
                    settings.pending, settings.switch_failed, settings.restart_required = None, True, True
                runtime_errors.capture(self.store, 'feed', exc)
                raise Rejected('代理已保存，连接重建失败，请重启应用。实盘保持关闭') from None
            self.account_health = AccountHealth()
            settings.resume_reads = bool(resume_reads and settings.problem)
            if resume_reads and not settings.problem:
                self.enqueue('wallet')
            return True

    def reconnect_public(self):
        with self.lock:
            if not self.network_settings or not self.network_settings.public_enabled:
                raise Rejected("本进程未开启公共行情，请用观察行情或实盘入口重新启动")
            if self.network_settings.problem:
                raise Rejected(self.network_settings.problem)
            if self.network_settings.restart_required:
                raise Rejected("代理配置已变更，请重启应用使新配置同时用于行情和账户")
            self.pause("用户重连公共行情，保持观察模式；未决订单继续核对")
            result = self.feed.request_reconnect()
            with self.store.transaction():
                self.store.event("PUBLIC_FEED_RECONNECT_REQUESTED")
            return result

    def set_book_savings(self, enabled):
        if type(enabled) is not bool:
            raise Rejected('请选择是否开启盘口省流')
        with self.lock, self.store.transaction() as state:
            state['bookSavings'] = enabled
            self.store.event('BOOK_SAVINGS_CHANGED', enabled=enabled)
            if not enabled:
                self._resume_books()
        return dict(enabled=enabled)

    def _resume_books(self):
        if hasattr(self.feed, 'allow_book_standby'):
            self.feed.allow_book_standby(None, None)

    def pause(self, reason="用户暂停"):
        # Revocation does not wait for an outstanding request to return.
        self.manual_ticket = self.manual_authorized = None
        was_enabled = self.live_enabled
        self.live_enabled = False
        self._resume_books()
        with self.store.transaction() as state:
            self.clock_hold = None
            if was_enabled:
                live_control.record(self.store, live_control.pause_code(reason))
            self._cancel_retries(state, reason)
            for order in state["orders"].values():
                if order["status"] in {"INTENT", "PREPARED"}:
                    order.update(status="REJECTED", reserve="0", reason=reason)
                    order["executionTiming"] = self.timings.snapshot(order["id"], "abandoned")
                    self._clear_pending(state, order)
            self.store.event("LIVE_PAUSED", reason=reason, wasEnabled=was_enabled)

    def _disable_live(self, code, *, at_us=None, clock_reason=None):
        # All callers already hold the transition's Store transaction.
        self.manual_ticket = self.manual_authorized = None
        was_enabled = self.live_enabled
        self.live_enabled = False
        self._resume_books()
        self.clock_hold = None
        if was_enabled:
            live_control.record(self.store, code, at_us=at_us, clock_reason=clock_reason)

    def sync_wallet(self, *, background=False):
        # Direct reviews and queued refreshes share one AccountHealth measurement.
        # Serialize just reads, never hold the order/engine lock across account I/O.
        with self._wallet_read_lock:
            return self._sync_wallet(background=background)

    def _sync_wallet(self, *, background):
        health = self.account_health
        before = self.store.read()
        epoch = before.get('walletEpoch', 0)
        health.begin(self.clock())
        try:
            health.measure('identity', lambda: self._require_account(before))
            if hasattr(type(self.transport), 'prepare_account_read'):
                health.measure('connect', self.transport.prepare_account_read)
            wallet = health.measure('balance', self.transport.wallet)
            if review_step.get() is not None:
                try:
                    for field in ('balance', 'allowance'):
                        dec(wallet.get(field), minimum=0)
                except Rejected:
                    raise ReviewConflict('balance') from None
            opens = health.measure('orders', self.transport.open_orders)
            if review_step.get() is not None and opens:
                raise ReviewConflict('open_orders')
            proof = health.measure('commit', self._identity)
        except Exception as exc:
            now = self.clock()
            data, log, reset, _ = health.finish(now, error=exc)
            if review_step.get() is None:
                runtime_errors.capture(self.store, 'account', exc, stage=data.get('stage'))
            with self.store.transaction() as state:
                state['wallet'].update(atUs=0, status=data['message'])
                if log:
                    self.store.event('ACCOUNT_READ_FAILED', at_us=now, **data)
            if (reset and not self.closing and hasattr(type(self.transport), 'reset_account_reader')
                    and self.transport.reset_account_reader()):
                now = self.clock()
                count = health.reset_done(now)
                with self.store.transaction():
                    self.store.event('ACCOUNT_READER_RESET', at_us=now, resetCount=count, **data)
            if background:
                return None  # The failed sample is already invalidated and audited.
            raise
        with self.store.transaction() as state:
            now = self.clock()
            cfg = state['instances'].get(state['active'], state)['config']
            stale = not 0 <= now-wallet['atUs'] <= cfg['maxWalletAgeUs']
            if stale or epoch != state.get("walletEpoch", 0) or any(o["status"] == "SUBMITTING" for o in state["orders"].values()):
                state["wallet"]["atUs"] = 0
                state['wallet']['status'] = '余额快照已过期，等待重新核对' if stale else '核对期间资金状态变化，结果已丢弃，等待重新核对'
                data, *_ = health.finish(now, discarded=True)
                self.store.event('WALLET_SAMPLE_SUPERSEDED', stale=stale, **data)
                return dict(state["wallet"])
            known = {o.get("remoteId") for o in state["orders"].values()}
            external = [o for o in opens if o["remoteId"] not in known]
            state["wallet"] = dict(wallet, externalOrders=external)
            state.pop('settlementRefreshEpoch', None)
            if proof:
                state["accountIdentity"] = proof.owner
            self._refresh_auto_capital(state, now)
            data, _, _, recovered = health.finish(now)
            if recovered:
                self.store.event('ACCOUNT_READ_RECOVERED', at_us=now, **data)
            self.store.event(
                "WALLET_RECONCILED",
                timingsUs=data['timingsUs'],
                balance=wallet["balance"],
                allowance=wallet["allowance"],
                externalOrderCount=len(external),
            )
        return wallet

    @staticmethod
    def _invalidate_wallet(state):
        state["walletEpoch"] = state.get("walletEpoch", 0) + 1
        state["wallet"]["atUs"] = 0

    def _warm_market(self, _):
        market = self.feed.snapshot().get("market")
        if market and market["startUs"] <= self.clock() < market["endUs"]:
            self.transport.warm_market(deepcopy(market))

    def execution_status(self, state=None, market=None):
        from .execution_timing import summary
        result = self.timings.public_summary() if state is None else summary(list(state["orders"].values()))
        result["sampleScope"] = "current-process" if state is None else "local-history"
        result["lanes"] = dict(send=1, accountRead=1, publicMetadata=1)
        result["metadata"] = (self.transport.metadata_status(market)
                              if hasattr(type(self.transport), "metadata_status") else dict(status="unavailable"))
        return result

    def _credential_guard(self, state, *, ignore_job=None, identity=None):
        if self.live_enabled:
            raise Rejected("请先暂停实盘，再修改凭据")
        if any(key != ignore_job and not job.done() for key, job in self.jobs.items()):
            raise Rejected("账户任务正在进行，请稍后修改凭据")
        if not hasattr(type(self.transport), "configure_credentials"):
            raise Rejected("当前执行通道不支持本地凭据配置")
        if self.license and not self.license.valid(self.clock()):
            inst = state['instances'].get(state['active'])
            if self.license.finishing(state, inst) and state['licensedCycle'].get('owner') != getattr(identity, 'owner', None):
                raise Rejected('到期收尾仅允许恢复原交易账户')
        return recovery.require_same_account(state, identity)

    def _credentials_changed(self, state, event, identity=None):
        self.account_health = AccountHealth()
        external = state["wallet"].get("externalOrders", [])
        state["accountIdentity"] = identity.owner if identity else None
        self._invalidate_wallet(state)
        state["wallet"] = dict(balance=None, allowance=None, atUs=0, status="等待只读核对", externalOrders=external)
        if self.account_memory:
            self.account_memory.changed()
        self.store.event(event, accountContinuityVersion=recovery.VERSION)

    def _identity(self, values=None):
        return self.transport.account_identity(values) if hasattr(type(self.transport), "account_identity") else None

    def _require_account(self, state):
        if hasattr(type(self.transport), "credential_status"):
            if not all(self.transport.credential_status().values()):
                raise recovery.RecoveryError("credentials_missing", "尚未恢复原账户凭据，无法查询平台；请在设置中填写原私钥和原官网交易钱包，点击“仅恢复已有API”")
            recovery.require_same_account(state, self._identity())

    def configure_credentials(self, values):
        if not isinstance(values, dict):
            raise Rejected("凭据请求无效")
        clear = values.get("clear") is True and set(values) == {"clear"}
        with self.lock, self.store.transaction() as state:
            identity = None if clear else self._identity(values)
            restoring = self._credential_guard(state, identity=identity)
            if clear:
                self.transport.clear_credentials()
            else:
                self.transport.configure_credentials(values)
            self._credentials_changed(state, "CREDENTIALS_CLEARED" if clear else
                                      "CREDENTIALS_RESTORED" if restoring else "CREDENTIALS_CHANGED", identity)
            self.account_setup.status = dict(status="idle", message="本地凭据已更新；可单独核对余额或生成／恢复交易API")
            return self.transport.credential_status()

    def enable(self, confirmation, *, consent=False):
        if confirmation != "开启真实交易":
            raise Rejected("请完整输入“开启真实交易”")
        if not self.allow_live:
            raise Rejected("本进程未带 --allow-live；真实交易入口被禁用")
        if not self.transport.real:
            raise Rejected("当前不是实盘transport")
        self.core.require()
        snap, now = self.feed.snapshot(), self.clock()
        with self.lock, self.store.transaction() as state:
            if self.account_setup.status["status"] == "running":
                raise Rejected("正在生成／恢复API凭据，请等待完成后核对余额")
            inst = self._active(state)
            self.core.validate(canonical(state["bundles"][inst["contentHash"]]))
            issues = readiness.failures(self._execution_checks(state, inst, snap, now,
                                                               budget=self._budget(inst)), for_enable=True)
            if issues:
                raise Rejected("；".join(issues))
            if inst["account"]["failureStopped"]:
                raise Rejected("11档失败停止，不能继续此实例")
            inst["account"]["stopped"] = False
            if self._clock_generation is None:
                self._clock_generation = snap['feed']['timeSync'].get('generation') or None
            self.manual_ticket = None
            if self.license and not state.get('finishConsentV1'):
                if consent is not True:
                    raise Rejected('请先确认到期后仅限原轮次继续真实交易，收尾无时间上限')
                state['finishConsentV1'] = True
                self.store.event('LICENSE_FINISH_CONSENT', version=1, instanceId=inst['id'])
            if not self.live_enabled:
                inst.pop('unsentRecheck', None)
                self.follow_samples = follow_evidence.Samples()
            self.live_enabled = True
            self.store.event(
                "LIVE_ENABLED", instanceId=inst["id"], configHash=inst["configHash"], session=self.session
            )

    def _budget(self, inst):
        state = self.store.read()
        return dec(capital.build_plan(state["bundles"][inst["contentHash"]], inst["config"], inst["account"])["nextAmount"])

    @staticmethod
    def reserves(state):
        return sum((dec(o["reserve"]) for o in state["orders"].values() if o["status"] in UNRESOLVED), D(0))

    @staticmethod
    def exposure(state):
        return Engine.reserves(state) + sum(
            (dec(p["cost"]) for p in state["positions"].values() if p["status"] == "OPEN"), D(0)
        )

    def _execution_checks(self, state, inst, snap, now, *, budget, order_id=None, resuming=False, manual_cap=None):
        core_status = self.core.status
        data_status = dict(ready=False, message="共享核心或策略尚未就绪")
        preview = []
        risk_budget = budget
        if inst and core_status["ready"]:
            spec = state["bundles"][inst["contentHash"]]["strategy"]["definition"]
            data_status = self.core.data_status(spec, snap.get("market"), snap["feed"], snap["data"], now,
                                                inst["account"])
            display_id = order_id or (inst["account"].get("pending") or {}).get("orderId") or inst["account"].get("position")
            order = state["orders"].get(display_id) if display_id else None
            nominal = order.get("nominalAmount", budget) if order else budget
            if order:
                risk_budget = order.get("budget", budget)
            price_cap = self.core.runtime.price_cap(spec) if manual_cap is None else manual_cap
            if order_id and order and not order.get('manualTest') and manual_cap is None:
                preview = None  # _send_review checks the original quantity, price, rules and latest book once.
            else:
                preview = order_rules.preview(snap, now, nominal, price_cap,
                                              inst["config"]["maxBookAgeUs"], inst["config"])
            if amounts.mode(inst["config"]) == "principal" and not order and dec(nominal) > 0:
                try:
                    risk_budget = amounts.plan(nominal, price_cap, snap["fee"])["budget"]
                except (Rejected, KeyError, TypeError):
                    pass  # Fee/tick checks below fail closed; this is only a risk lower bound.
        basis = getattr(self.feed, "time_basis", None)
        context = dict(
            core=core_status, liveAllowed=self.allow_live, transportReal=self.transport.real,
            transportConnected=self.transport.connected,
            credentials=self.transport.credential_status()
            if hasattr(type(self.transport), "credential_status") else {},
            setupRunning=self.account_setup.status["status"] == "running",
            networkProblem=self.network_settings.problem if self.network_settings else None,
            networkApplying=bool(self.network_settings and self.network_settings.pending),
            restartRequired=bool(self.network_settings and self.network_settings.restart_required),
            worker=self.worker_monitor() if self.worker_monitor else None,
            error=self.error, basisGeneration=basis.generation if basis else None,
            data=data_status, preview=preview,
        )
        checks = readiness.checks(state, inst, snap, now, budget=risk_budget, context=context, order_id=order_id)
        if self.license and not self.license.allowed(state, inst, now, manual_cap is not None):
            checks.insert(0, dict(id='license', label='设备授权', passed=False,
                                  message='授权未生效、已到期或不属于原收尾轮次与账户',
                                  action='请核对设备授权、原账户及续期状态', target='strategy'))
        if wait := self._post_only_wait(state, now):
            checks.insert(0, dict(id='post_only', label='平台暂限挂单', passed=False, entryOnly=True,
                                  message=wait, action='等待限制结束，不补发旧单', target='orders'))
        hold = self.clock_hold
        if hold and not resuming:
            checks.insert(0, dict(id='clock_hold', label='校时恢复复核', passed=False, message=hold.reason,
                                  action='保持挂起，复核通过后自动继续。可随时手动暂停', target='settings'))
        return checks

    @staticmethod
    def _post_only_wait(state, now):
        remaining = state.get('postOnlyUntilUs', 0) - now
        if remaining > 0:
            return f'平台暂时只允许挂单和撤单，约 {(remaining + 999999) // 1000000} 秒后重新检查新机会，不补发旧单'

    def _suspend_clock(self, state, sync, now, *, correction=False):
        generation = sync.get('generation', 0)
        self.clock_hold = self.clock_hold.restart(generation) if self.clock_hold else clock_recovery.Hold(now, generation)
        self._invalidate_wallet(state)
        if hasattr(type(self.feed), 'expedite_recovery'):
            self.feed.expedite_recovery()
        self._cancel_retries(state, '校时挂起，原机会不重试')
        for order in state['orders'].values():
            if order['status'] in {'INTENT', 'PREPARED'}:
                self._reject_send(state, order, 'SEND_GATE_REJECTED', ['校时挂起，未发送的旧意图已撤销'])
        config = state['instances'].get(state['active'], state)['config']
        self.store.event('LIVE_CLOCK_SUSPENDED', at_us=now, generation=generation, **self.clock_hold.timing(),
                         clockEvidence=incident.clock(sync, now, correction, config['maxClockUs']),
                         anchorDeltaUs=sync.get('anchorDeltaUs') if correction else None,
                         uncertaintyUs=sync.get('uncertaintyUs'))

    def _review_clock(self, state, inst, snap, now):
        hold = self.clock_hold
        if not hold or not self.live_enabled:
            return
        sync = snap['feed']['timeSync']
        if any(o['status'] == 'UNKNOWN' for o in state['orders'].values()):
            self._disable_live('unknown_order', at_us=now)
            return
        if inst['account']['stopped'] or inst['account']['failureStopped']:
            self._disable_live('strategy_stopped', at_us=now)
            return
        previous_sample = hold.sample
        confirmed = hold.observe(sync, now, inst['config'])
        if hold.count == 1 and previous_sample != hold.sample and hasattr(type(self.feed), 'expedite_recovery'):
            self.feed.expedite_recovery(hold.first_at)
        if not confirmed or not hold.market_ready(snap, now):
            return
        if state['wallet']['atUs'] < hold.first_at:
            hold.stage = 'wallet'
            hold.reason = '等待校时后的余额、授权和外部挂单复核'
            health = self.account_health.snapshot()
            if health['consecutiveFailures']:
                hold.reason += ' · 上次失败于' + health['lastError']['message']
            return
        checks = self._execution_checks(state, inst, snap, now, budget=self._budget(inst), resuming=True)
        failed = [c['id'] for c in checks if not c['passed'] and not c.get('entryOnly')]
        if failed:
            if 'risk' in failed and not {'wallet', 'orders', 'fee'} & set(failed):
                self._disable_live('recovery_risk', at_us=now)
                return
            hold.stage = next((key for key in failed if key in clock_recovery.STAGES), 'checks')
            if hold.stage == 'data':
                message = next(c['message'] for c in checks if c['id'] == 'data')
                if snap['feed'].get('candles', {}).get('blocked'):
                    hold.stage = 'candles'
                elif 'ATR' in message:
                    hold.stage = 'atr'
                hold.reason = message
            else:
                hold.reason = '等待复核通过的项目有' + '、'.join(c['label'] for c in checks if c['id'] in failed)
            return
        if inst['account'].get('pending'):
            hold.stage = 'orders'
            hold.reason = '等待未决意图核对完成'
            return
        if self.live_enabled and self.clock_hold is hold:
            self.store.event('LIVE_CLOCK_RESUMED', at_us=now, generation=hold.generation,
                             **hold.timing(), samples=hold.count)
            self.clock_hold = None

    def _gates(self, state, inst, snap, now, *, budget, order_id=None):
        return readiness.failures(self._execution_checks(state, inst, snap, now, budget=budget, order_id=order_id))

    def _gap(self, state, now, *, cause="legacy", **evidence):
        self._cancel_retries(state, "数据连续性中断，原机会不重试")
        for inst in state["instances"].values():
            spec = state["bundles"][inst["contentHash"]]["strategy"]["definition"]
            if spec['mode'] == 't121' and cause == 'feed_recovered':
                # A stale book is a send veto, not a missing strategy tick or skipped market.
                continue
            for a in (inst["account"], inst["observer"]):
                if spec['mode'] == 't121':
                    if a['pending']:
                        # The venue may already have the order. The send gate
                        # invalidates unsent intents; defer the reset until reconciliation.
                        a.update(window=None, segmentResetPending=True, gapPending=True)
                    else:
                        self.core.t121.reset_gap(a, cancel_pending=lambda: None,
                            finish_chain=lambda r, i=inst, acc=a: self._finish(state, i, acc, r, now))
                    continue
                if a["position"] or a["pending"]:
                    a["segmentResetPending"] = True
                    if spec["gapReset"]:
                        a["gapPending"] = True
                else:
                    a["segmentLossStreak"] = 0
                    if spec["gapReset"]:
                        self._finish(state, inst, a, "gap", now)
                if spec["gapReset"]:
                    a["window"] = None
        self.store.event("DATA_GAP", at_us=now, reason="连续性中断，未决交易继续对账",
                         evidenceVersion=entry_audit.VERSION, cause=cause,
                         causeLabel=entry_audit.GAP_LABELS[cause], **evidence)

    def tick(self, snapshot=None, now=None):
        current = now is None and snapshot is None
        now = self.clock() if now is None else now
        if self.execution_diagnostics is not None and not 0 <= now-self._diagnostic_last_us < 250_000:
            try:
                diagnostic = (self.feed.diagnostic_snapshot(now) if hasattr(type(self.feed), 'diagnostic_snapshot') else snapshot)
                if diagnostic is not None:
                    self.execution_diagnostics.snapshot(diagnostic, now)
                self._diagnostic_last_us = now
            except Exception as exc:
                runtime_errors.capture(self.store, 'diagnostics', exc)
                self.execution_diagnostics.observer.health.update(
                    errors=self.execution_diagnostics.observer.health['errors']+1,
                    error=f'诊断采样：{type(exc).__name__}')
        if current:
            now = self.clock()
            if now // 1_000_000 != self._last_grid and hasattr(type(self.feed), 'decision_snapshot'):
                now, snapshot = self.feed.decision_snapshot(self.clock)
        if now // 1000000 == self._last_grid:
            return False
        self._last_grid = now // 1000000
        self.scheduling.add('decision', now % 1_000_000)
        self._tick(snapshot, now)
        if self.license:
            with self.lock:
                self.license.checkpoint(now)
        return True

    def _tick(self, snapshot, now):
        snap = self.feed.snapshot(now) if snapshot is None else snapshot
        dispatch = []
        with self.lock, self.store.transaction() as state:
            self._settle(state, snap.get("labels", {}), now)
            if self.license:
                active = state['instances'].get(state['active'])
                if (self.live_enabled and not self.license.allowed(state, active, now)
                        and not self.license.awaiting_first_fill(state, active)):
                    self._disable_live('license_expired', at_us=now)
                    self._cancel_retries(state, '授权到期，取消尚未发送的新轮次')
            sync = snap['feed'].get('timeSync', {})
            generation = sync.get('generation', 0)
            if generation and generation != self._clock_generation:
                self._cancel_retries(state, "时间基准已更新，原机会不重试")
                previous = self._clock_generation
                self._clock_generation = generation
                state['trail'] = []
                if previous is None:
                    state['probes'] = {}
                state["grid"] = None
                # A different UTC anchor is not an elapsed market/data gap.
                # Do not let the numerical clock correction reset a money cycle.
                state["lastTickUs"] = now
                state.pop("staleSinceUs", None)
                state.pop("staleEvidence", None)
                state.pop("staleLastEvidence", None)
                if previous is not None and self.live_enabled:
                    if clock_recovery.normal_correction(sync, previous):
                        self._suspend_clock(state, sync, now, correction=True)
                    else:
                        self._disable_live('clock_reanchored', at_us=now)
                self.store.event("APPLICATION_CLOCK_ANCHORED", at_us=now, generation=generation,
                                 previousGeneration=previous, returnedToObserve=previous is not None and not self.live_enabled,
                                 anchorDeltaUs=sync.get('anchorDeltaUs'), anchorReason=sync.get('anchorReason'),
                                 previousBoundUs=sync.get('previousBoundUs'),
                                 stopEvidenceVersion=live_control.VERSION,
                                 clockBasis="calibrated-utc", policyVersion=2,
                                 compensationUs=snap["feed"]["timeSync"].get("compensationUs"),
                                 uncertaintyUs=snap["feed"]["timeSync"].get("uncertaintyUs"))
            if self.live_enabled and state['active']:
                active = self._active(state)
                if sync.get('reason') == 'offset_limit' or (self._clock_generation and not generation):
                    reason = 'offset_limit' if sync.get('reason') == 'offset_limit' else 'missing_generation'
                    self._disable_live('clock_reanchored', at_us=now, clock_reason=reason)
                elif not self.clock_hold and not clock_recovery.reliable(sync, now, active['config']):
                    self._suspend_clock(state, sync, now)
            try:
                self.core.require()
            except Rejected as exc:
                self._disable_live("core_unavailable", at_us=now)
                self.error = str(exc)
                if state["active"]:
                    inst = self._active(state)
                    inst["reason"] = str(exc)
                    self._record_decision(state, inst, snap, now)
                else:
                    self._sample_availability(now, snap, state['config'], False, False)
                return
            if state["lastTickUs"] and now - state["lastTickUs"] > 10000000:
                self._gap(state, now, cause="tick_delay", durationUs=now-state["lastTickUs"],
                          lastTickUs=state["lastTickUs"])
            state["lastTickUs"] = now
            market = snap.get("market")
            previous = state["market"]
            if market and (not previous or previous["marketId"] != market["marketId"]):
                self._cancel_retries(state, "市场已切换，原机会不重试")
                if previous and market["startUs"] != previous["endUs"]:
                    self._gap(state, now, cause="market_skip", previousEndUs=previous["endUs"],
                              nextStartUs=market["startUs"], durationUs=market["startUs"]-previous["endUs"])
                state["market"], state["probes"], state["trail"] = deepcopy(market), {}, []
                for inst in state["instances"].values():
                    inst["account"]["attempted"], inst["observer"]["attempted"] = [], []
            grid = now // 1000000
            if grid == state["grid"]:
                return
            state["grid"] = grid
            self.motion.current = None
            if state['active']:
                try:
                    active = self._active(state)
                    definition = state['bundles'][active['contentHash']]['strategy']['definition']
                    self.motion.sample(snap, now, active['id'], self.core.runtime.price_cap(definition))
                except Exception as exc:
                    self.motion.frames.clear()
                    runtime_errors.capture(self.store, 'diagnostics', exc)
            if hasattr(self.feed, 'allow_book_standby'):
                reason = book_savings.standby_reason(state, snap, now, live=self.live_enabled and not self.clock_hold)
                self.feed.allow_book_standby(market, reason)
            healthy = snap["feed"].get("timeSync", {}).get("status") == "synced" and all(
                fresh(snap["books"].get(s), now) for s in ("UP", "DOWN")
            )
            if not healthy:
                health = entry_audit.data_health(snap, now)
                state.setdefault("staleSinceUs", now)
                state.setdefault("staleEvidence", health)
                state["staleLastEvidence"] = health
            else:
                since = state.pop("staleSinceUs", now)
                first = state.pop("staleEvidence", None)
                last = state.pop("staleLastEvidence", None)
                if since < now - 10000000:
                    self._gap(state, now, cause="feed_recovered", durationUs=now-since,
                              startedUs=since, firstUnavailable=first, lastUnavailable=last,
                              recovered=entry_audit.data_health(snap, now))
            if fresh(snap["feed"].get("spot"), now):
                state["trail"].append(deepcopy(snap["feed"]["spot"]))
                state["trail"] = [p for p in state["trail"] if now - p["receivedUs"] <= 65000000]
            if not state["active"]:
                self._sample_availability(now, snap, state['config'], False, False)
                return
            inst = self._active(state)
            suspended = self.clock_hold is not None
            if suspended:
                self._review_clock(state, inst, snap, now)
            if state["halted"]:
                inst["reason"] = state["halted"]
                self._record_decision(state, inst, snap, now)
                return
            bundle = state["bundles"][inst["contentHash"]]
            spec, fee = bundle["strategy"]["definition"], snap.get("fee")
            if snap['feed'].get('candles', {}).get('blocked'):
                inst['reason'] = '已收盘分钟线不连续，等待自动补齐后复核指标'
                self._record_decision(state, inst, snap, now, suspended=suspended)
                return
            fee_ready = bool(fee and 0 <= now - fee["atUs"] <= 30000000)
            if not fee_ready and spec['mode'] != 't121':
                inst["reason"] = "等待市场真实费率"
                self._record_decision(state, inst, snap, now, suspended=suspended)
                return

            def quote(levels, budget, cap):
                return quote_budget(levels, budget, cap, rate=fee["rate"], exponent=fee["exponent"])

            probe_result = None

            def probe_quote(levels, budget, cap):
                nonlocal probe_result
                result = quote(levels, budget, cap)
                probe_result = bool(result)
                return result

            if (
                market
                and healthy
                and spec['mode'] != 't121'
                and entry_time(spec, market, now)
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
                    quote_budget=probe_quote,
                )
                if result:
                    self.store.event("PROBE_SEEN", at_us=now, instanceId=inst["id"], **result)
            if suspended:
                inst['reason'] = (self.clock_hold.reason if self.clock_hold else
                                  '校时复核通过，等待新机会' if self.live_enabled else '已停止实盘，请查看启停记录')
                self._record_decision(state, inst, snap, now, suspended=True, probe_result=probe_result)
                return
            live = self.live_enabled
            if live and (wait := self._post_only_wait(state, now)):
                # Keep feeds, settlement and the shared first-liquidity probe running.
                # Do not consume a new entry or enqueue an intent during the hold.
                inst['reason'] = wait
                self._record_decision(state, inst, snap, now, probe_result=probe_result)
                return
            account = inst["account"] if live else inst["observer"]
            if not live and capital.automatic(inst['config']):
                # Observation consumes no money. Keep its hypothetical budget separate
                # even before the first wallet read, never credit the trading account.
                virtual = dec(inst['config'].get('baseAmount') or bundle['sizing']['baseAmount'])
                virtual *= dec(bundle['sizing']['multiplier']) ** account['step']
                account['cash'] = account['fundedAllocation'] = str(virtual)
            attempted_before = len(account["attempted"])

            wallet_wait = None

            def runtime_quote(levels, budget, cap):
                nonlocal wallet_wait
                # T121 consumes the closed-bar signal even when the venue fee
                # is unavailable. Never consume a submission or quote without it.
                if not fee_ready:
                    return None
                # Let the shared T121 core consume the closed candle and maintain its
                # window. Withhold an executable quote, not the trigger, while stale.
                if live and spec['mode'] == 't121' and not readiness.wallet_ready(state['wallet'], inst['config'], now):
                    wallet_wait = 'settlement_wait' if state.get('settlementRefreshEpoch') else 'wallet_wait'
                    return None
                # Contract: decide appends attempted ONLY after the immutable 1U
                # probe, before its single actual-rung resize. Never distinguish
                # these by value: the first actual rung can also equal 1U.
                if amounts.mode(inst["config"]) == "total" or (
                        spec['mode'] != 't121' and len(account["attempted"]) == attempted_before):
                    return quote(levels, budget, cap)
                book = next((b for b in snap["books"].values() if b and b["asks"] is levels), {})
                metadata = dict(fee, tickSize=book.get("tickSize") or fee["tickSize"])
                try:
                    return amounts.quote(levels, budget, cap, metadata, inst["config"])
                except Rejected:
                    return None

            account_before = {key: deepcopy(account.get(key)) for key in ACCOUNT_FIELDS}
            events = []
            attempt_ns = [None]

            def emit(kind, **details):
                events.append(kind)
                motion = None
                if kind in ('ATTEMPT', 'RESIZE_REJECTED'):
                    motion = self._motion_at(details.get('side'), now)
                    if motion and kind == 'RESIZE_REJECTED':
                        details['entryMotion'] = motion
                if kind == "ATTEMPT" and account.get("pending"):
                    attempt_ns[0] = self.timings.now()
                    pending = account["pending"]
                    if recheck:
                        if pending['side'] != recheck['side'] or dec(pending['budget']) != dec(recheck['nominalAmount']):
                            raise Rejected('原未发送意图的方向或档位已改变')
                        details['recheckOfDecisionId'] = recheck.get('decisionId')
                        pending.update(attempt=2, localRecheckUsed=True, rootOrderId=recheck['id'], retryOf=recheck['id'],
                                       firstCreatedUs=recheck['createdUs'])
                    try:
                        pending["decisionId"] = decision_id(inst["id"], pending, "live" if live else "observe")
                    except Exception:
                        pass  # An evidence gap must not change strategy or send behavior.
                    pending["comparisonEvidence"] = decision_evidence(
                        inst, bundle, pending, snap, account_before, "live" if live else "observe")
                    if motion:
                        pending['comparisonEvidence']['entryMotion'] = motion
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

            retry_handled = live and self._retry_tick(state, inst, snap, now, quote, dispatch)
            recheck = (local_recheck.candidate(state, inst, snap, now, self.session, self.core)
                       if live and spec['mode'] == 't121' else None)
            if recheck:
                # Run the same closed-bar/window/quote checks on a fresh grid.
                # Restore the original market guard even if the quote is still absent.
                account['lastAttempt'] = None
            reason = inst["reason"] if retry_handled else self.core.decide(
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
                finish_chain=lambda r: self._finish(state, inst, account, r, now),
                quote_budget=runtime_quote,
                base_amount=inst["config"]["baseAmount"] or bundle["sizing"]["baseAmount"],
                order_delay_us=0 if live else 300000,
            )
            if recheck:
                account['lastAttempt'] = recheck['market']['marketId']
                if 'ATTEMPT' in events:
                    inst.pop('unsentRecheck', None)
            elif live and not retry_handled and spec['mode'] != 't121' and inst.get('unsentRecheck'):
                # Normal signals take precedence; never suppress a different side to retry an old one.
                recheck = local_recheck.candidate(state, inst, snap, now, self.session, self.core)
                if recheck:
                    pending = local_recheck.inventory_pending(recheck, inst['config'], spec, snap, now, self.core)
                    if pending:
                        inst.pop('unsentRecheck', None)
                        account['pending'] = pending
                        emit('ATTEMPT', marketId=market['marketId'], side=pending['side'], budget=pending['budget'])
                        reason = '本地未发送，盘口恢复后重新判断一次'
                    else:
                        reason = '上次未发送，等待原方向的有效盘口及完整深度'
            if not fee_ready and account['window'] and not account['pending'] and not account['position']:
                reason = '等待市场真实费率'
            if wallet_wait:
                reason = entry_audit.LABELS[wallet_wait]
            elif spec['mode'] == 't121' and reason == '账户已停止、没有窗口或已有持仓/待执行单':
                if account.get('position'):
                    reason = '已有持仓，等待官方结算'
                elif account.get('pending'):
                    reason = '已有待执行意图，等待订单核对'
            inst["reason"] = reason
            if live and account["stopped"]:
                self._disable_live("strategy_stopped", at_us=now)
                self.store.event("INSTANCE_STOPPED", instanceId=inst["id"], reason=reason,
                                 stopEvidenceVersion=live_control.VERSION)
            if account["pending"] and "ATTEMPT" in events:
                pending = deepcopy(account["pending"])
                if live:
                    issues = self._gates(state, inst, snap, now, budget=dec(pending["budget"]))
                    if issues:
                        inst["reason"] = "；".join(issues)
                        account["pending"] = None
                        self.store.event("RISK_REJECTED", at_us=now, instanceId=inst["id"], reasons=issues,
                                         entryMotion=pending['comparisonEvidence'].get('entryMotion'),
                                         cycleId=account["cycleId"], configHash=inst["configHash"],
                                         riskVersion=capital.VERSION,
                                         **link(pending))
                    else:
                        try:
                            order = self._register(state, inst, pending, fee, quote, snap, now,
                                                   identified_ns=attempt_ns[0])
                            dispatch.append(order["id"])
                        except Rejected as exc:
                            account["pending"] = None
                            inst["reason"] = str(exc)
                            self.store.event("EXECUTION_RULE_REJECTED", instanceId=inst["id"],
                                             entryMotion=pending['comparisonEvidence'].get('entryMotion'),
                                             cycleId=account["cycleId"], reason=str(exc), **link(pending))
                else:
                    account["pending"] = None
                    self.store.event("OBSERVED_INTENT", at_us=now, instanceId=inst["id"], intent=pending,
                                     **link(pending))
                    inst["reason"] = "观察到入场机会；真实下单未开启"
            trace = self._record_decision(state, inst, snap, now, live=live, events=events,
                                          retry=retry_handled, probe_result=probe_result)
            self.store.observe(
                now,
                dict(
                    instanceId=inst["id"],
                    market=market,
                    decisionTrace=trace,
                    books=snap["books"],
                    feed=snap["feed"],
                    # The lock-bearing shared candle buffer is kept in the feed;
                    # persist its source bars once per checkpoint, not once per tick.
                    data={k: v for k, v in snap['data'].items() if k != 't121'},
                    fee=fee,
                    reason=inst["reason"],
                    configHash=inst["configHash"],
                ),
            )
        for key in dispatch:
            self.enqueue("submit", key)

    def _register(self, state, inst, pending, fee, quote, snap, now, *, identified_ns=None, manual_request=None):
        attempt = pending.get("attempt", 1)
        identity = dict(instance=inst["id"], market=pending["market"]["marketId"], side=pending["side"])
        if attempt > 1:
            identity.update(rootOrderId=pending["rootOrderId"], attempt=attempt)
        if manual_request:
            identity.update(manualRequest=manual_request)
        key = digest(identity)
        if key in state["orders"]:
            raise Rejected("该实例本场方向已存在订单，禁止重复发送")
        rules = order_rules.constraints(fee, snap["books"][pending["side"]], inst["config"])
        venue_cap = order_rules.execution_cap(pending["cap"], rules)
        result = amounts.quote(snap["books"][pending["side"]]["asks"], dec(pending["budget"]),
                               venue_cap, rules, inst["config"])
        if not result:
            raise Rejected("最终完整预算深度不足")
        total_budget = result.get("budget", pending["budget"])
        execution = order_rules.check(total_budget, venue_cap, result, rules)
        liquidity = liquidity_guard.require(snap["books"][pending["side"]]["asks"], total_budget,
                                            venue_cap, fee, inst["config"], quantity=result.get("shares"))
        projection = risk.project(state, inst, now, total_budget)
        if not projection["allowed"]:
            raise Rejected("；".join(v["message"] for v in projection["issues"]))
        order = dict(
            execution=execution,
            orderType=rules['orderType'],
            attempt=attempt,
            entryStep=inst['account']['step'],
            localRecheckUsed=bool(pending.get('localRecheckUsed')),
            rootOrderId=pending.get("rootOrderId", key),
            retryOf=pending.get("retryOf"),
            retryContext=deepcopy(pending.get("retryContext")),
            firstCreatedUs=pending.get("firstCreatedUs", now),
            decisionUs=pending["decisionUs"],
            features=deepcopy(pending.get("features", {})),
            executionPolicy=liquidity_guard.policy(inst["config"], state['bundles'][inst['contentHash']]),
            liquidity=liquidity,
            cycleId=inst["account"]["cycleId"],
            riskVersion=capital.VERSION,
            riskProjection=projection,
            id=key,
            instanceId=inst["id"],
            market=deepcopy(pending["market"]),
            side=pending["side"],
            tokenId=pending["market"]["tokenByOutcome"][pending["side"]],
            budget=str(total_budget),
            nominalAmount=pending["budget"],
            amountMode=amounts.mode(inst["config"]),
            amountPolicyVersion=amounts.VERSION,
            feeReserve=execution.get("feeReserve"),
            cap=str(venue_cap),
            strategyCap=pending["cap"],
            quote=result,
            fee=deepcopy(fee),
            createdUs=now,
            updatedUs=now,
            status="INTENT",
            remoteId=None,
            reserve=str(total_budget),
            confirmedCost="0",
            confirmedQuantity="0",
            configHash=inst["configHash"],
            session=self.session,
            clockGeneration=snap["feed"].get("timeSync", {}).get("generation", 0),
            bookGeneration=snap["feed"].get("bookGeneration", 0),
            publicGeneration=snap["feed"].get("publicRecovery", {}).get("generation", 0),
        )
        order.update(link(pending))
        if pending.get("comparisonEvidence") is not None:
            order["comparisonEvidence"] = deepcopy(pending["comparisonEvidence"])
            order['comparisonEvidence']['orderType'] = rules['orderType']
            order["comparisonEvidence"]["liveExecutionAmount"] = dict(
                version=amounts.VERSION, mode=order["amountMode"], nominalAmount=order["nominalAmount"],
                principal=execution["principal"], feeReserve=order["feeReserve"], totalBudget=order["budget"],
                shares=execution["shares"], accounting="confirmed_principal_plus_confirmed_fee_once")
        if manual_request:
            order.update(manualTest=True, cycleId='manual-' + key)
            return order
        inst["account"]["pending"]["orderId"] = key
        self._record_intent(state, order, identified_ns)
        return order

    def _record_intent(self, state, order, identified_ns):
        key = order['id']
        state["orders"][key] = order
        self.timings.begin(key, identified_ns)
        order["executionTiming"] = self.timings.snapshot(key)
        self.store.event("ORDER_INTENT", at_us=order['createdUs'], order=deepcopy(order), **link(order))

    def _cancel_retries(self, state, reason, inst=None):
        for item in ([inst] if inst else state["instances"].values()):
            item.pop('unsentRecheck', None)
            retry = item.pop("executionRetry", None)
            if retry:
                self.store.event("FOK_RETRY_STOPPED", instanceId=item["id"], reason=reason, retry=retry)

    def _retry_tick(self, state, inst, snap, now, quote, dispatch):
        retry = inst.get("executionRetry")
        if not retry:
            return False
        order = state["orders"].get(retry["orderId"])
        spec = state["bundles"][inst["contentHash"]]["strategy"]["definition"]
        reason = ("缺少明确零成交原订单，原机会不重试" if not execution_retry.proven_zero(order) else
                  execution_retry.validate(retry, order, inst, snap, now, self.session, self.core,
                                           spec, state["trail"]))
        if reason:
            self._cancel_retries(state, reason, inst)
            inst["reason"] = reason
            return True
        if now < retry["dueUs"]:
            inst["reason"] = f"FOK明确零成交，等待第{retry['attempt'] - 1 - int(retry.get('localRecheckUsed', False))}次重试；档位不变"
            return True
        pending = execution_retry.intent(order, retry, now)
        inst["account"]["pending"] = pending  # Select the actual side in the shared execution checks.
        issues = self._gates(state, inst, snap, now, budget=dec(retry["budget"]))
        if issues:
            inst["account"]["pending"] = None
            inst["reason"] = "重试暂不可执行：" + "；".join(issues)
            if retry.get("lastWaitReason") != inst["reason"]:
                retry["lastWaitReason"] = inst["reason"]
                self.store.event("FOK_RETRY_WAITING", instanceId=inst["id"], reason=inst["reason"], retry=retry)
            return True  # No POST; never extend the original deadline.
        try:
            new = self._register(state, inst, pending, snap["fee"], quote, snap, now)
        except Rejected as exc:
            inst["account"]["pending"] = None
            self._cancel_retries(state, str(exc), inst)
            inst["reason"] = str(exc)
        else:
            inst.pop("executionRetry", None)
            inst["reason"] = f"同一机会第{new['attempt'] - 1 - int(new['localRecheckUsed'])}次重试，金额和倍投档位保持"
            self.store.event("FOK_RETRY_INTENT", orderId=new["id"], retryOf=order["id"],
                             rootOrderId=new["rootOrderId"], attempt=new["attempt"], **link(new))
            dispatch.append(new["id"])
        return True

    def enqueue(self, action, order_id=None, *, review=None):
        key = f"{action}:{order_id or 'wallet'}"
        with self.lock:
            if self.closing:
                raise Rejected("应用正在退出，不再接受执行或查询任务")
            if self.account_setup.status["status"] == "running":
                raise Rejected("正在生成／恢复API凭据，请等待完成后再执行账户操作")
            if self.network_settings and self.network_settings.problem:
                raise Rejected(self.network_settings.problem)
            if key in self.jobs and not self.jobs[key].done():
                return
            job = {
                "submit": self._submit,
                "reconcile": self._reconcile,
                "review_rejection": lambda key: self._review_rejection(key, review),
                "review_fee": lambda key: fee_review.run(self, key, review),
                "cancel": self._cancel,
                "wallet": lambda _: self.sync_wallet(background=True),
                "prewarm": self._warm_market,
            }[action]

            queued_ns = time.monotonic_ns()

            def safe():
                try:
                    if action == 'wallet':
                        self.scheduling.add('wallet', (time.monotonic_ns() - queued_ns) // 1000)
                    if action == "submit":
                        self.timings.mark(order_id, "workerStarted")
                    job(order_id)
                except Exception as exc:
                    with self.store.transaction() as state:
                        if action == "wallet":
                            state["wallet"].update(atUs=0, status="核对失败")
                        if action == "submit" and order_id in state["orders"]:
                            order = state["orders"][order_id]
                            self._disable_live("execution_error")
                            if order["status"] in {"INTENT", "PREPARED"}:
                                order.update(status="REJECTED", reserve="0", reason=safe_error(exc))
                                self._clear_pending(state, order)
                            elif order["status"] == "SUBMITTING":
                                order.update(status="UNKNOWN", reason=safe_error(exc))
                        self.store.event("JOB_ERROR", action=action, orderId=order_id, reason=safe_error(exc))
                    runtime_errors.capture(self.store, 'account' if action == 'wallet' else action, exc)
                finally:
                    if action == "submit" and hasattr(type(self.transport), "discard"):
                        self.transport.discard(order_id)

            self.jobs = {k: v for k, v in self.jobs.items() if not v.done()}
            pool = self.pool if action == "submit" else self.metadata_pool if action == "prewarm" else self.read_pool
            if action == "submit":
                self.timings.mark(order_id, "queued")
            self.jobs[key] = pool.submit(safe)
            return True

    def _send_review(self, state, order, snap, now, *, final=False):
        inst = state["instances"][order["instanceId"]]
        if order.get('manualTest'):
            issues = []
            try:
                manual_test.checks(self, state, inst, snap, now, order)
            except Rejected as exc:
                issues.append(str(exc))
        else:
            issues = self._gates(state, inst, snap, now, budget=dec(order["budget"]), order_id=order["id"])
            if not self.live_enabled:
                issues.append("实盘授权已撤销或策略已切换")
        if state["active"] != inst["id"] or order["session"] != self.session:
            issues.append("实盘授权已撤销或策略已切换")
        if order.get("clockGeneration", 0) != snap["feed"].get("timeSync", {}).get("generation", 0):
            issues.append("应用时间基准已重新校准；旧订单意图失效，等待新行情与新机会")
        if order.get("bookGeneration", 0) != snap["feed"].get("bookGeneration", 0):
            issues.append("盘口订阅已更换，旧订单意图失效，等待新机会")
        if order.get("publicGeneration", 0) != snap["feed"].get("publicRecovery", {}).get("generation", 0):
            issues.append("公共连接已重建；旧订单意图失效，等待新行情与新机会")
        if order.get("executionPolicy") != liquidity_guard.policy(inst["config"], state['bundles'][inst['contentHash']]):
            issues.append("执行规则或盘口占比配置已改变；旧意图不再发送")
        if order.get("amountMode", "total") != amounts.mode(inst["config"]):
            issues.append("本金/含费口径已改变；旧意图不再发送")
        if order.get('localRecheckUsed') and not order.get('retryContext'):
            old = state['orders'].get(order.get('retryOf'))
            if (not local_recheck.valid(state, inst, old, snap, now, self.session, self.core, order_id=order['id'])
                    or old['side'] != order['side'] or old['nominalAmount'] != order['nominalAmount']):
                issues.append('原未发送证据、信号或档位已改变，取消本地复判')
        if order.get("retryContext"):
            if not execution_retry.proven_zero(state["orders"].get(order.get("retryOf"))):
                issues.append("前次订单不再具有明确零成交证据，禁止重试")
            spec = state["bundles"][inst["contentHash"]]["strategy"]["definition"]
            reason = execution_retry.validate(order["retryContext"], order, inst, snap, now, self.session,
                                              self.core, spec, state["trail"], order_id=order["id"])
            if reason:
                issues.append(reason)
        market = snap.get("market")
        if (not market or market["marketId"] != order["market"]["marketId"]
                or market["conditionId"] != order["market"]["conditionId"]
                or market["tokenByOutcome"] != order["market"]["tokenByOutcome"]
                or now - order["createdUs"] > 2000000):
            issues.append("信号过期或已换场")
        quote = None
        if not issues:
            try:
                rules = order_rules.constraints(snap["fee"], snap["books"][order["side"]], inst["config"])
                if rules != order["execution"]["rules"]:
                    raise Rejected("签名前后费用、tick或最小订单份额改变；等待下一机会")
                spec = state['bundles'][inst['contentHash']]['strategy']['definition']
                quote = liquidity_guard.review_depth(snap['books'][order['side']], order, snap['fee'],
                                                     inst['config'], final=final, ask_min=spec.get('askMin', 0))
                # Validate the original order that will actually be signed/sent.
                order_rules.check(order["budget"], order["cap"], order["quote"], rules)
            except Rejected as exc:
                if isinstance(exc, liquidity_guard.BookMoved):
                    order['localBookVeto'] = True
                issues.append(str(exc))
        return issues, quote

    def _reject_send(self, state, order, phase, issues, snap=None, now=None):
        self.timings.mark(order['id'], 'blocked')
        order['rejectStage'] = phase
        if snap:
            config = state['instances'][order['instanceId']]['config']
            order['localDepth'] = liquidity_guard.local_depth(snap, now, order, config)
        order.update(status="REJECTED", reserve="0", reason="；".join(issues))
        order["executionTiming"] = self.timings.snapshot(order["id"], "rejected")
        self._clear_pending(state, order)
        inst = state['instances'][order['instanceId']]
        if not order.get('manualTest'):
            inst['reason'] = order['reason']
        recheck = bool(self.live_enabled and not self.clock_hold and local_recheck.eligible(order))
        if recheck:
            inst['unsentRecheck'] = order['id']
            inst['reason'] += '；未发送，本场保留一次重新判断机会'
        self.store.event(phase, localRecheck=recheck, orderId=order["id"], reasons=issues, cycleId=order["cycleId"],
                         orderType=order.get('orderType'),
                         entryMotion=(order.get('comparisonEvidence') or {}).get('entryMotion'),
                         configHash=order["configHash"], riskVersion=capital.VERSION,
                         localDepth=order.get('localDepth'), metadataReview=order.get('metadataReview'),
                         executionTiming=deepcopy(order["executionTiming"]), **link(order))

    def _submit(self, key):
        with self.lock, self.store.transaction(review_key=key) as state:
            self.timings.mark(key, 'signLoaded')
            snap, now = self.feed.snapshot(), self.clock()
            order = state["orders"][key]
            if order["status"] != "INTENT":
                return
            issues, _ = self._send_review(state, order, snap, now)
            if issues:
                self._reject_send(state, order, "SIGN_GATE_REJECTED", issues, snap, now)
                return
            order["signRiskProjection"] = risk.project(state, state["instances"][order["instanceId"]],
                                                       now, order["budget"], order_id=key)
        evidence = None
        try:
            self.timings.mark(key, "prepareStarted")
            try:
                prepared = self.transport.prepare(deepcopy(order))
            except MetadataConflict as conflict:
                # seed() failed BEFORE signing. One public lookup; never retry a POST.
                self.timings.mark(key, 'refreshStarted')
                evidence = dict(differences=conflict.differences, result='failed')
                try:
                    self.transport.warm_market(deepcopy(order['market']))
                finally:
                    self.timings.mark(key, 'refreshEnded')
                with self.lock, self.store.transaction(review_key=key) as state:
                    order = state['orders'][key]
                    if order['status'] != 'INTENT':
                        return
                    snap, now = self.feed.snapshot(), self.clock()
                    evidence['result'] = 'rechecking'
                    order['metadataReview'] = evidence
                    issues, _ = self._send_review(state, order, snap, now)
                    if issues:
                        evidence['result'] = 'blocked'
                        self._reject_send(state, order, 'SIGN_GATE_REJECTED', issues, snap, now)
                        return
                evidence['result'] = 'unverified'
                try:
                    prepared = self.transport.prepare(dict(deepcopy(order), _requireFreshMetadata=True))
                except MetadataConflict as repeated:
                    evidence.update(result='conflict', remaining=repeated.differences)
                    raise
                evidence['result'] = 'verified'
        except Exception as exc:
            self.timings.mark(key, "prepared")
            with self.store.transaction(review_key=key) as state:
                current = state["orders"][key]
                if current["status"] == "INTENT":
                    if evidence:
                        current['metadataReview'] = evidence
                    reason = safe_error(exc)
                    if evidence and evidence['result'] == 'failed':
                        reason = '预热市场参数冲突，公开参数重查失败；未签名发送'
                    self._reject_send(state, current, "PREPARE_REJECTED", [reason])
            runtime_errors.capture(self.store, 'prepare', exc)
            return
        self.timings.mark(key, "prepared")
        self.timings.mark(key, "reviewStarted")
        with self.lock, self.store.transaction(review_key=key) as state:
            self.timings.mark(key, 'finalLoaded')
            snap, now = self.feed.snapshot(), self.clock()
            order = state["orders"][key]
            if evidence:
                order['metadataReview'] = evidence
            if order["status"] != "INTENT":
                if hasattr(type(self.transport), "discard"):
                    self.transport.discard(key)
                return
            issues, quote = self._send_review(state, order, snap, now, final=True)
            if self.license and not issues:
                current = state['instances'][order['instanceId']]
                if (not self.license.allowed(state, current, self.clock(), bool(order.get('manualTest')))
                        or (not order.get('manualTest') and current['account']['cycleId'] != order['cycleId'])):
                    issues.append('设备授权已到期或原轮次已结束，取消发送')
            if issues:
                self._reject_send(state, order, "SEND_GATE_REJECTED", issues, snap, now)
                if hasattr(type(self.transport), "discard"):
                    self.transport.discard(key)
                return
            self.core.require()
            if order.get('manualTest'):
                self.manual_authorized = None
            # Older total-budget plans gate in U. Keep those rules and report the signed
            # shares and visible quantity independently of the fee-inclusive capacity.
            quote['liquidity'].setdefault('quantity', order['execution']['shares'])
            order.update(status="SUBMITTING", prepared=prepared, updatedUs=now,
                         accountIdentity=recovery.identity(prepared.get("maker"), prepared.get("signer")),
                         receiptPolicyVersion=fok_receipt.VERSION, sendLiquidity=deepcopy(quote["liquidity"]),
                         sendRiskProjection=risk.project(state, state["instances"][order["instanceId"]],
                                                         now, order["budget"], order_id=key))
            self._invalidate_wallet(state)
            order["executionTiming"] = self.timings.snapshot(key)
            if order.get("comparisonEvidence"):
                order["comparisonEvidence"].update(
                    submittedUs=now, submissionSnapshot=snapshot_evidence(snap, now, quote=quote),
                    submittedTimeKind="local_durable_dispatch_boundary_not_exchange_receipt")
            if self.license:
                self.license.bind(state, state['instances'][order['instanceId']], order, now)
            self.store.event("ORDER_SUBMITTING", orderId=key, prepared=prepared,
                             metadataReview=order.get('metadataReview'),
                             executionPolicy=order["executionPolicy"], liquidity=order["sendLiquidity"],
                             comparisonEvidence=evidence_copy(order), **link(order))
        # SUBMITTING is durable before POST, including a process death during the request.
        if not order.get('manualTest'):
            self.signal_blocks.record(order['instanceId'], order['market'], now, sent=True)
        self.timings.mark(key, "reviewed")
        call_started_us = self.clock()
        self.timings.mark(key, "transportStarted")
        try:
            result = self.transport.submit(deepcopy(order))
        except Exception as exc:
            self.timings.mark(key, "transportReturned")
            with self.store.transaction() as state:
                self._invalidate_wallet(state)
                state["orders"][key].update(status="UNKNOWN", reason=safe_error(exc), updatedUs=self.clock())
                current = state["orders"][key]
                current["receipt"] = fok_receipt.public(getattr(exc, "receipt", None))
                current["executionTiming"] = self.timings.snapshot(key, "unknown")
                if current.get("comparisonEvidence"):
                    current["comparisonEvidence"].update(transportCallStartedUs=call_started_us,
                                                         transportReturnedUs=current["updatedUs"])
                self.store.event("ORDER_UNKNOWN", orderId=key, reason=safe_error(exc), receipt=current["receipt"],
                                 metadataReview=current.get('metadataReview'),
                                 comparisonEvidence=evidence_copy(current),
                                 executionTiming=deepcopy(current["executionTiming"]), **link(current))
                self._disable_live("unknown_order")
            runtime_errors.capture(self.store, 'submit', exc)
            return
        self.timings.mark(key, "transportReturned")
        depth_change = None
        if result.get('rejected') and result.get('code') == 'fok_not_filled':
            depth_change = liquidity_guard.rejection_depth(self.feed, snap, now, order, self.clock)
        retry_armed = False
        with self.store.transaction() as state:
            self._invalidate_wallet(state)
            order = state["orders"][key]
            if receipt := fok_receipt.public(result.get("receipt")):
                order["receipt"] = receipt
            if result.get("rejected") and (result.get("remoteId") or result.get("tradeIds")
                                            or result.get("code") == "unknown"):
                order.update(status="UNKNOWN", reason="拒单回执包含矛盾或不确定证据，禁止自动重试")
                self._disable_live("unknown_order")
            elif result.get("rejected"):
                code = str(result.get("code", "rejected"))
                reason = ("FOK未能整单成交，平台已拒绝；零成交，不计输赢"
                          if code == "fok_not_filled" else code)
                if code == "market_buy_minimum":
                    reason = "平台明确拒绝：费前买入本金低于最低金额；未成交、不推进档位，请审阅订单金额口径和总支出上限"
                if code == fok_receipt.POST_CODE:
                    seconds = result['rejectionEvidence']['waitSeconds']
                    # Venue-wide, durable across strategy switches and restarts. Only
                    # the deadline persists; live authorization remains session-only.
                    state['postOnlyUntilUs'] = max(state.get('postOnlyUntilUs', 0), self.clock() + seconds * 1000000)
                    self._cancel_retries(state, '平台暂限挂单，原机会不重试')
                    reason = f'{fok_receipt.POST_LABEL}，不推进档位；等待 {seconds} 秒后只检查新机会'
                message = rejection_message(result.get("message"))
                if message and code != fok_receipt.POST_CODE:
                    reason += "；" + message
                order.update(status="REJECTED", reserve="0", reason=reason, rejectionCode=code,
                             venueMessage=message, rejectionEvidence=result.get("rejectionEvidence"))
                if code == 'fok_not_filled' and result.get('rejectionReference'):
                    order['rejectionReference'] = result['rejectionReference']
                if depth_change:
                    order['rejectionDepth'] = depth_change
                self._clear_pending(state, order)
                inst = state["instances"][order["instanceId"]]
                if not order.get('manualTest'):
                    inst["reason"] = reason
                if (code != fok_receipt.POST_CODE and not order.get('manualTest') and self.live_enabled
                        and not self.clock_hold and state['active'] == inst['id']
                        and order['session'] == self.session and order.get('clockGeneration', 0) == (self._clock_generation or 0)):
                    spec = state['bundles'][inst['contentHash']]['strategy']['definition']
                    if spec['mode'] == 't121':
                        retry, stopped = None, 'T121 每场最多发送一次，零成交不升档' if code == 'fok_not_filled' else None
                    else:
                        retry, stopped = execution_retry.schedule(order, inst, self.clock(), self.session)
                    if retry:
                        inst["executionRetry"] = retry
                        retry_armed = True
                        inst["reason"] = "FOK明确零成交，等待配置内有限重试；档位不变"
                        self.store.event("FOK_RETRY_SCHEDULED", instanceId=inst["id"], retry=retry, **link(order))
                    elif stopped:
                        inst["reason"] = reason + "；" + stopped
                        self.store.event("FOK_RETRY_STOPPED", instanceId=inst["id"], orderId=key, reason=stopped)
            elif result.get("remoteId"):
                order.update(
                    status="ACKNOWLEDGED", remoteId=result["remoteId"], tradeIds=result.get("tradeIds", [])
                )
            else:
                order.update(status="UNKNOWN", reason="回执缺少远端ID")
                self._disable_live("unknown_order")
            order["updatedUs"] = self.clock()
            order["executionTiming"] = self.timings.snapshot(key, {
                "ACKNOWLEDGED": "acknowledged", "REJECTED": "rejected", "UNKNOWN": "unknown"}[order["status"]])
            if order.get("comparisonEvidence"):
                order["comparisonEvidence"].update(acknowledgedUs=order["updatedUs"],
                                                   acknowledgedTimeKind="local_submit_response_observed",
                                                   transportCallStartedUs=call_started_us,
                                                   transportReturnedUs=order["updatedUs"])
            self.store.event("ORDER_ACK", orderId=key, status=order["status"], remoteId=order["remoteId"],
                             receipt=order.get("receipt"),
                             rejectionCode=order.get("rejectionCode"), venueMessage=order.get("venueMessage"),
                             rejectionEvidence=order.get("rejectionEvidence"),
                             rejectionDepth=order.get('rejectionDepth'), metadataReview=order.get('metadataReview'),
                             reason=order.get("reason"),
                             comparisonEvidence=evidence_copy(order),
                             executionTiming=deepcopy(order["executionTiming"]), **link(order))
        if retry_armed or order.get('rejectionCode') == fok_receipt.POST_CODE:
            self.enqueue("wallet")  # Fresh read required after every POST, including proven zero.

    def _clear_pending(self, state, order):
        account = state["instances"][order["instanceId"]]["account"]
        if account["pending"] and account["pending"].get("orderId") == order["id"]:
            account["pending"] = None
            inst = state['instances'][order['instanceId']]
            if (account.get('gapPending') and not account['position'] and
                    state['bundles'][inst['contentHash']]['runtime']['family'] == 't121'):
                self._finish(state, inst, account, 'gap', self.clock())
                account.update(gapPending=False, segmentResetPending=False, segmentLossStreak=0)

    def reconcile(self, order_id, remote_id=None):
        current = self.store.read()["orders"].get(order_id)
        if not current:
            raise Rejected("订单不存在")
        try:
            self._require_account(self.store.read())
        except Rejected as exc:
            self._reconcile_note(order_id, "waiting", getattr(exc, "code", "account_mismatch"), str(exc))
            raise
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
            with self.lock:
                self._binding_remote += 1
            try:
                report = self.transport.reconcile(dict(current, remoteId=remote_id))
            finally:
                with self.lock:
                    self._binding_remote -= 1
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
            self._reconcile_note(order_id, "queued", "queued", "已提交只读核对；请查看本订单核对进度")
            self.enqueue("reconcile", order_id)

    def _reconcile_note(self, key, status, code, message, **evidence):
        with self.store.transaction() as state:
            self._record_reconciliation(state['orders'][key], status, code, message, **evidence)

    def _record_reconciliation(self, order, status, code, message, **evidence):
        """Record the outcome in the same transaction as the change it describes."""
        previous = order.get('reconciliation') or {}
        now = self.clock()
        note = dict(version=recovery.VERSION, status=status, code=code, message=message, atUs=now, **evidence)
        changed = previous.get('code') != code or previous.get('message') != message
        event_us = previous.get('lastEventUs', 0)
        emit = status != 'running' and (changed or now - event_us >= 60000000)
        note['lastEventUs'] = now if emit else event_us
        order['reconciliation'] = note
        if emit:
            self.store.event('ORDER_RECONCILE_STATUS', orderId=order['id'], **link(order), **note)

    def _reconcile(self, key):
        order = self.store.read()["orders"][key]
        if order["status"] in {"REJECTED", "CANCELED", "FILLED", "PARTIAL_FILLED"}:
            return
        previous = order.get("reconciliation", {})
        if previous.get("status") in {"waiting", "failed"} and 0 <= self.clock() - previous.get("atUs", 0) < 60000000:
            return  # Manual reconcile first marks queued, bypassing this background cooldown.
        try:
            self._require_account(self.store.read())
            if candidate := recovery.legacy_candidate(self.store.read(), order):
                label = recovery.review_label(candidate)
                raise recovery.RecoveryError("legacy_review_required", f"缺少完整HTTP回执，不能自动解冻。核实平台无成交和扣款后，请用“复核{label}”")
            self._reconcile_note(key, "running", "querying", "正在只读查询平台订单与成交")
            result = self.transport.reconcile(order)
            self.apply_report(key, result)
        except Exception as exc:
            runtime_errors.capture(self.store, 'reconcile', exc)
            message = safe_error(exc)
            self._reconcile_note(key, "waiting" if isinstance(exc, recovery.RecoveryError) else "failed",
                                 getattr(exc, "code", "query_failed"), message)
            return
        current = self.store.read()["orders"][key]
        done = current["status"] not in UNRESOLVED
        self._reconcile_note(key, "complete" if done else "pending", "complete" if done else "pending",
                             "订单及成交核对完成" if done else "平台回执尚未最终确认，继续冻结并自动核对")

    def review_legacy_rejection(self, key, confirmation):
        with self.lock:
            state = self.store.read()
            if self.live_enabled:
                raise Rejected("请先暂停实盘，再复核历史拒单")
            candidate = recovery.legacy_candidate(state, state["orders"].get(key, {}))
            if not candidate:
                raise Rejected("该单不符合历史拒单复核条件；保留UNKNOWN并核验远端ID")
            if self.clock() < candidate.get('afterUs', 0):
                raise Rejected('请等本场结束，再核对原账户成交与扣款记录')
            if confirmation != recovery.review_confirmation(candidate):
                raise Rejected("请先核验平台订单、成交及资金记录，并明确确认无成交或扣款")
            self._require_account(state)
            if not hasattr(type(self.transport), "review_legacy_rejection"):
                raise Rejected("当前通道不支持历史拒单复核，请使用完整安装包")
            self._reconcile_note(key, "queued", "review_queued", f"已提交{recovery.review_label(candidate)}复核，完成前保持冻结")
            self.enqueue("review_rejection", key, review=candidate)

    def _review_rejection(self, key, confirmed):
        try:
            with self.lock:
                state = self.store.read()
                self._require_account(state)
                order = state["orders"][key]
                candidate = recovery.legacy_candidate(state, order)
                if self.live_enabled or not candidate or candidate != confirmed:
                    raise Rejected("复核条件已变化，保持原订单状态")
                identity = self._identity()
                if 'afterUs' in candidate and (not identity or self.clock() < candidate['afterUs']):
                    raise Rejected('原账户身份或场次结束时间未核准，保持冻结')
            self._reconcile_note(key, "running", "reviewing", "正在原账户只读检查同市场订单与成交冲突")
            evidence = self.transport.review_legacy_rejection(deepcopy(order))
            if (evidence.get("scanComplete") is not True or evidence.get("matchingOpenOrders") != 0
                    or evidence.get("matchingTrades") != 0):
                raise Rejected("只读复核证据不足或有冲突，保持冻结")
            with self.lock, self.store.transaction() as state:
                current = state["orders"][key]
                self._require_account(state)
                if (self.live_enabled or identity != self._identity() or self.clock() < candidate.get('afterUs', 0)
                        or recovery.legacy_candidate(state, current) != candidate):
                    raise Rejected("复核期间账户或订单证据变化，保持原订单状态")
                label = recovery.review_label(candidate)
                reviewed_code = {'manual_v1': 'manual_v1_reviewed', 'masked_503': 'legacy_503_reviewed',
                                 'fok_not_filled': 'legacy_fok_reviewed'}.get(
                    candidate.get('kind'), 'legacy_market_buy_minimum_reviewed')
                old_reason = current["reason"]
                current.update(status="REJECTED", reserve="0", updatedUs=self.clock(),
                               rejectionCode=reviewed_code,
                               legacyRejectionReview=dict(candidate, accountConflictCheck=evidence,
                                                          operatorConfirmed=True, originalReason=old_reason),
                               reason=f"{label}已确认无成交和扣款，原账户只读冲突检查通过。不计输赢，不推进档位")
                self._clear_pending(state, current)
                if not current.get("manualTest"):
                    state["instances"][current["instanceId"]]["reason"] = current["reason"]
                self._invalidate_wallet(state)
                self.store.event("ORDER_LEGACY_REJECTION_REVIEWED", orderId=key,
                                 evidence=current["legacyRejectionReview"], rejectionCode=current["rejectionCode"],
                                 reserve="0", operatorConfirmed=True, **link(current))
            self._reconcile_note(key, "complete", "legacy_review_complete", f"{label}复核完成，仅释放原冻结，不重发、不推进档位，仍为观察模式")
        except Exception as exc:
            runtime_errors.capture(self.store, 'review_rejection', exc)
            if getattr(exc, 'code', None) == 'conflicting_activity' and 'afterUs' in confirmed:
                with self.lock, self.store.transaction() as state:
                    state['orders'][key]['reviewConflict'] = True
            code = exc.code if isinstance(exc, recovery.RecoveryError) else 'legacy_review_failed'
            self._reconcile_note(key, 'failed', code, safe_error(exc))

    def _cancel(self, key):
        self._require_account(self.store.read())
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
            waiting = set(order.get("pendingSettlementIds", []))
            for fill in report.get("fills", []):
                if fill["status"] != "CONFIRMED":
                    if order["remoteId"] + ":" + fill["id"] not in state["fills"]:
                        waiting.add(fill["id"])
                    continue
                waiting.discard(fill["id"])
                unique = order["remoteId"] + ":" + fill["id"]
                evidence = dict(fill, orderId=key, **link(order))
                if unique in state["fills"]:
                    old = state["fills"][unique]
                    # A second CONFIRMED can carry a replacement transaction hash.
                    fields = ("price", "quantity", "principal", "fee")
                    if (old.get("orderId") != key or any(dec(old[k]) != dec(evidence[k]) for k in fields)
                            or ("worstPrice" in old and dec(old["worstPrice"]) != dec(fill.get("worstPrice", fill["price"])))):
                        raise Rejected("相同成交ID的回执内容冲突")
                    if fill.get("transactionHash") and fill["transactionHash"] != old.get("transactionHash"):
                        old["transactionHash"] = fill["transactionHash"]
                    continue
                quantity = dec(fill["quantity"], minimum="0.000001")
                price, principal, fee = (
                    dec(fill["price"], minimum="0.000001", maximum=1),
                    dec(fill["principal"], minimum=0),
                    dec(fill["fee"], minimum=0),
                )
                if abs(quantity * price - principal) > D("0.000001"):
                    raise Rejected("成交本金与数量价格不一致")
                if max(price, dec(fill.get("worstPrice", price))) > dec(order["cap"]):
                    state["halted"] = "确认成交价格超过限价，已停止新增交易并保留实际账目"
                    self._disable_live("price_breach")
                cost = principal + fee
                state["fills"][unique] = evidence
                order["confirmedCost"] = str(dec(order["confirmedCost"]) + cost)
                order["confirmedQuantity"] = str(dec(order["confirmedQuantity"]) + quantity)
                if not order.get('manualTest'):
                    account["cash"] = str(dec(account["cash"]) - cost)
                    account["cycleInvested"] = str(dec(account["cycleInvested"]) + cost)
                    account["cycleFees"] = str(dec(account["cycleFees"]) + fee)
                confirmed_us = self.clock()
                position = state["positions"].setdefault(
                    key,
                    dict(
                        id=key,
                        cycleId=order.get('cycleId', account['cycleId']),
                        orderId=key,
                        openedUs=confirmed_us,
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
                if not order.get('manualTest'):
                    account["position"] = key
                self._invalidate_wallet(state)
                if order.get("comparisonEvidence"):
                    order["comparisonEvidence"].setdefault("firstConfirmedObservedUs", confirmed_us)
                    if order["comparisonEvidence"].get("confirmedUs") is None:
                        order["comparisonEvidence"]["confirmedUs"] = confirmed_us
                    order["comparisonEvidence"]["lastConfirmedObservedUs"] = confirmed_us
                self.store.event("FILL_CONFIRMED", at_us=confirmed_us, orderId=key, fill=evidence,
                                 confirmedObservedUs=confirmed_us, exchangeExecutionUs=None, **link(order))
            cost, quantity = dec(order["confirmedCost"]), dec(order["confirmedQuantity"])
            if cost > dec(order["budget"]) + D("0.000001"):
                if not state['halted']:
                    state['halted'] = fee_review.HALT
                self.store.event('ORDER_BUDGET_EXCEEDED', orderId=key, budget=order['budget'],
                                 confirmedCost=str(cost), excess=str(cost-dec(order['budget'])), **link(order))
                self._disable_live("budget_breach")
            order["reserve"] = str(max(D(0), dec(order["budget"]) - cost))
            order["pendingSettlementIds"] = sorted(waiting)
            pending_chain = bool(waiting)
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
                order_type = order.get("execution", {}).get("rules", {}).get("orderType", "FAK")
                if order_type == "FOK" and quantity and (not expected or quantity < expected - D(".000001")):
                    # Several confirmed fills may finish one FOK. A *terminal*
                    # quantity mismatch is anomalous; preserve actual money.
                    reason = "FOK最终确认份额与整单不符，已按实际成交记账并停止新增交易；请核验，不补单"
                    order["integrityIssue"] = reason
                    state["halted"] = reason
                    self._disable_live("fok_mismatch")
                    self.store.event("FOK_QUANTITY_MISMATCH", orderId=key, expected=str(expected),
                                     confirmedQuantity=str(quantity), reason=reason,
                                     stopEvidenceVersion=live_control.VERSION, **link(order))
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
            if not order.get('manualTest'):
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
                if state['bundles'][inst['contentHash']]['runtime']['family'] == 't121':
                    result = self.core.t121.round_result(a['step'], won, a['gapPending'])
                    if result['kind']:
                        self._finish(state, inst, a, result['kind'], now)
                    a['step'] = result['step']
                    cap, clear_window = result['stop'], result['clearWindow']
                else:
                    cap = not won and a["sizing"] == "martin11" and a["step"] == 10
                    clear_window = won or cap or a['gapPending']
                    if clear_window:
                        self._finish(state, inst, a, 'win' if won else 'failure' if cap else 'gap', now)
                    elif a["sizing"] == "martin11":
                        a["step"] += 1
                if cap:
                    a.update(stopped=True, failureStopped=True, stopReason="11档失败，实例停止")
                    self._disable_live("martin_cap", at_us=now)
                if clear_window:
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
            state["payoutReceivable"] = str(dec(state.get("payoutReceivable", "0")) + payout)
            state["pnl"] = str(dec(state["pnl"]) + pnl)
            state["peakEquity"] = str(max(dec(state["peakEquity"]), dec(state["pnl"])))
            day = datetime.fromtimestamp(now / 1000000, timezone.utc).date().isoformat()
            state["daily"][day] = str(dec(state["daily"].get(day, "0")) + pnl)
            self._invalidate_wallet(state)
            state['settlementRefreshEpoch'] = state['walletEpoch']
            self.store.event(
                "OFFICIAL_SETTLEMENT",
                at_us=now,
                instanceId=inst["id"],
                positionId=position["id"],
                winner=label["winner"],
                payout=str(payout),
                pnl=str(pnl),
                nextStep=None if order.get('manualTest') else a["step"],
                account=None if order.get('manualTest') else deepcopy(a),
                orderId=order["id"],
                comparisonEvidence=evidence_copy(order),
                **link(order),
            )

    def _sample_availability(self, now, snap, config, enabled, ready):
        try:
            availability.record(self.store.db, now, snap, config, enabled, ready)
        except Exception as exc:
            runtime_errors.capture(self.store, 'diagnostics', exc)
            # Missing diagnostic seconds are unknown. Never change an execution decision.
            return

    def _motion_at(self, side, now):
        try:
            self.motion.current = self.motion.describe(side, now)
            return self.motion.current
        except Exception as exc:
            runtime_errors.capture(self.store, 'diagnostics', exc)
            return None

    def _record_decision(self, state, inst, snap, now, *, live=None, suspended=False, events=(),
                         retry=False, probe_result=None):
        inst["lastDecision"] = dict(atUs=now, reason=inst["reason"], session=self.session,
                                    mode="live" if (self.live_enabled if live is None else live) else "observe",
                                    marketId=(snap.get("market") or {}).get("marketId"))
        mode = inst["lastDecision"]["mode"]
        available = False
        try:
            bundle = state["bundles"][inst["contentHash"]]
            account = inst["account" if mode == "live" else "observer"]
            budget = dec(capital.build_plan(bundle, inst["config"], account)["nextAmount"])
            checks = self._execution_checks(state, inst, snap, now, budget=budget)
            ready = readiness.summary(checks, state, inst, snap, now, live_enabled=mode == "live")
            view = entry_status.build(self.core, state, inst, snap, now, ready,
                                      live_enabled=mode == "live", session=self.session)
            evidence = entry_audit.evidence(inst, view, budget, mode)
            evidence['dataBlocks'] = incident.blockers(evidence, checks, suspended)
            if incident.eligible(evidence):
                failed = {c['id'] for c in checks if not c['passed']}
                blockers = (suspended or 'clock' in failed, bool({'book_UP', 'book_DOWN'} & failed), 'wallet' in failed)
                if any(blockers):
                    self.scheduling.add('blocked', *blockers)
            if evidence['dataBlocks']:
                self.signal_blocks.record(inst['id'], snap.get('market'), now)
            available = ready['conditionsPassed'] and not ready['waits'] and not suspended
            if view.get('side'):
                available = available and any(c['allowed'] and c['side'] == view['side'] for c in view['candidates'])
        except Exception as exc:
            runtime_errors.capture(self.store, 'diagnostics', exc)
            # Supplemental explanation must not change strategy or dispatch.
            evidence = dict(version=entry_audit.VERSION, code="unavailable",
                            label=entry_audit.LABELS["unavailable"], mode=mode,
                            reason=inst["reason"], preflight=[])
        self._sample_availability(now, snap, inst['config'], mode == 'live', available)
        if suspended:
            evidence['recoveryStage'] = self.clock_hold.stage if self.clock_hold else 'resumed' if self.live_enabled else 'checks'
        trace = None
        if evidence['code'] != 'unavailable':
            try:
                trace = decision_trace.capture(self.core.runtime, state, inst, bundle, snap, now,
                                               evidence, view, events, suspended, retry)
                if probe_result is not None:
                    trace['probeQuotePassed'] = probe_result
                if self.license:
                    for field in ('askMin', 'strategyCap', 'score'):
                        trace.pop(field, None)
                evidence['decisionTrace'] = trace
                feed = snap['feed']
                generation = (feed.get('timeSync', {}).get('generation'),
                              feed.get('publicRecovery', {}).get('generation'), inst.get('configHash'))
                self.follow_samples.record(trace, account, evidence['code'], generation)
            except Exception as exc:
                runtime_errors.capture(self.store, 'diagnostics', exc)
        if not self.motion.current and evidence.get('side'):
            self._motion_at(evidence['side'], now)
        book = (trace or {}).get('book', {})
        # Do not log every price change or WS/REST switch. Keep material changes
        # during an active opportunity and retain exact per-tick detail in observations.
        phase = ((trace or {}).get('stage'), book.get('state'), probe_result) if evidence['code'] in (
            'probe', 'book', 'depth') or probe_result is not None else None
        key = (evidence.get('side'), evidence.get('dataBlocks'), evidence.get('recoveryStage'), phase)
        write, repeat = entry_audit.due(inst, snap, now, mode, self.session, key)
        if not write:
            return trace
        if evidence.get('side') or evidence['code'] in ('book', 'clock', 'fee') or suspended:
            try:
                evidence['networkEvidence'] = incident.capture(snap, now, inst['config'])
            except Exception as exc:
                runtime_errors.capture(self.store, 'diagnostics', exc)
        if self.license:
            evidence.pop('metrics', None)
            evidence.pop('strategyChecks', None)
        self.store.event("ENTRY_CHECK", at_us=now, instanceId=inst["id"],
                         configHash=inst.get("configHash"), **evidence, **repeat)
        return trace

    def stream_stats(self):
        stats = self.feed.stream_stats() if hasattr(type(self.feed), 'stream_stats') else {}
        for window in stats.get('windows', ()):
            window.update(self.signal_blocks.snapshot(window['windowSeconds']))
        return dict(stats, scheduling=self.scheduling.snapshot(), **self.signal_blocks.snapshot())

    def state(self):
        with self.lock:
            return self._state()

    def _state(self):
        state, snap, now = self.store.read(), self.feed.snapshot(), self.clock()
        inst = state["instances"].get(state["active"])
        checks = self._execution_checks(state, inst, snap, now, budget=self._budget(inst) if inst else D(0))
        issues = readiness.failures(checks)
        status = readiness.summary(checks, state, inst, snap, now, live_enabled=self.live_enabled)
        for order in state["orders"].values():
            candidate, issue = fee_review.assessment(state, order)
            if candidate:
                order['feeReview'] = candidate
            elif issue:
                order['feeReviewBlock'] = issue
            order["legacyReview"] = recovery.legacy_candidate(state, order)
            order.pop('rejectionReference', None)
        credentials = self.transport.credential_status() if hasattr(type(self.transport), "credential_status") else {}
        if self.license:
            from .entitlement import summary
        return dict(
            license=self.license.view(state, inst, now) if self.license else None,
            version=__version__,
            network=self.network_settings.snapshot() if self.network_settings else None,
            traffic=self.feed.traffic.snapshot() if getattr(self.feed, 'traffic', None) else None,
            streamHealth=self.stream_stats(),
            bookSavings=state.get('bookSavings', True),
            session=self.session,
            liveEnabled=self.live_enabled,
            liveControl=live_control.snapshot(self.store, self.live_enabled, self.clock_hold),
            liveAllowed=self.allow_live,
            transport="official" if self.transport.real else "disabled",
            core=self.core.status,
            active=state["active"],
            bundles=[summary(b) if self.license else b for b in state['bundles'].values()],
            instances=list(state["instances"].values()),
            orders=list(state["orders"].values()),
            positions=list(state["positions"].values()),
            wallet=state["wallet"],
            config=inst["config"] if inst else state["config"],
            capital=self._capital_report(state, inst, now, snap) if inst else None,
            cycles=list(state["cycles"].values()),
            payoutReceivable=state.get("payoutReceivable", "0"),
            pnl=state["pnl"],
            reserve=str(self.reserves(state)),
            exposure=str(self.exposure(state)),
            halted=state["halted"],
            gates=issues,
            readiness=status,
            entryMotion=(self.motion.current if self.motion.current and self.motion.key and
                         self.motion.key[:2] == (state['active'], (snap.get('market') or {}).get('marketId'))
                         and 0 <= now-self.motion.current['atUs'] <= 2_000_000 else None),
            entryStatus=entry_status.build(self.core, state, inst, snap, now, status,
                                           live_enabled=self.live_enabled, session=self.session,
                                           protected=bool(self.license)),
            market=snap["market"],
            books=snap["books"],
            fee=snap.get("fee"),
            feed=snap["feed"],
            health=snap["health"],
            atUs=now,
            credentialStatus=self.transport.credential_status()
            if hasattr(type(self.transport), "credential_status")
            else {},
            accountSetup=self.account_setup.snapshot(),
            accountMemory=self.account_memory.status() if self.account_memory else dict(available=False),
            accountHealth=self.account_health.snapshot(),
            accountRecovery=recovery.account_view(state, credentials),
            execution=self.execution_status(state, snap.get("market")),
            executionDefaults=liquidity_guard.preset(state['config']),
            executionPolicy=liquidity_guard.policy(inst['config'], state['bundles'][inst['contentHash']])
                if inst else liquidity_guard.policy(state['config']),
            error=self.error,
            executionDiagnostics=(self.execution_diagnostics.observer.status() if self.execution_diagnostics
                                  else dict(status='error', error=self.diagnostic_error, complete=False)),
        )

    def close(self):
        self.pause("进程退出，新增交易停止；重启需重新授权")
        with self.lock:
            self.closing = True
        self.pool.shutdown(wait=True, cancel_futures=True)
        self.read_pool.shutdown(wait=True, cancel_futures=True)
        self.metadata_pool.shutdown(wait=True, cancel_futures=True)
        if self.execution_diagnostics is not None:
            self.execution_diagnostics.close()
        if hasattr(type(self.transport), "close"):
            self.transport.close()
        if self.network_settings:
            self.network_settings.close()
