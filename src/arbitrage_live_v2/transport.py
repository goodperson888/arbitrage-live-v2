from __future__ import annotations

import math
import os
import re
import threading
from dataclasses import asdict
from decimal import Decimal as D

from .common import SECRET_KEYS, Rejected, dec, digest, now_us
from .trade_reconciliation import account_trades, settlement
from .account_health import mark_step
from .credential_bootstrap import FIELDS, bootstrap, require_sdk, validate_values
from . import fok_receipt, recovery


def rejection_message(message):
    """Only a bounded venue response message, never a request/exception dump."""
    if not isinstance(message, str) or not message:
        return ""
    if SECRET_KEYS.search(message) or re.search(r"[A-Za-z0-9_+/=-]{40,}|https?://", message):
        return "平台详情含可能敏感内容，未记录"
    return " ".join(message.split())[:240]


def definite_amount_rejection(exc):
    """Only this complete HTTP400 validation response proves a new order rejected."""
    from polymarket.errors import RequestRejectedError

    if (not isinstance(exc, RequestRejectedError) or exc.status != 400
            or exc.code is not None or exc.restriction is not None):
        return None
    match = recovery.minimum_message(str(exc))
    if not match:
        return None
    return dict(rejected=True, code="market_buy_minimum", message=rejection_message(str(exc)),
                rejectionEvidence=dict(source="venue_http_400_amount_validation", httpStatus=400,
                                       **match))


class DisabledTransport:
    real = False
    connected = False

    def __getattr__(self, _):
        raise Rejected("实盘通道未连接")


class VenueTransport:
    """Pinned official SDK boundary; construction performs no requests.

    The SDK's public create()/place_*() helpers may deploy a wallet or approve tokens.
    This host only uses the reviewed _create bootstrap (existing L2 credentials),
    create_market_order (sign), post_order (one send), and read/cancel methods.
    Credential bootstrap is a separate explicit operator action. No automatic
    credential creation, approvals, redemption, or retry of POST /order.
    """

    real = True

    CREDENTIALS = FIELDS

    def __init__(self, environ=None, client=None, *, proxy=None, clock=None, read_client=None, traffic=None):
        self.traffic = traffic
        source = os.environ if environ is None else environ
        self.environ = {"ARB_V2_" + k: source.get("ARB_V2_" + k, "") for k in self.CREDENTIALS}
        self.proxy = proxy
        self.clock, self._clock_injected = clock or now_us, clock is not None
        self.client = client
        # Injected clients are an offline test seam. Production always creates two
        # independent SDK contexts and HTTP pools for sending versus account reads.
        self.read_client = read_client or client
        self._connect_lock = threading.RLock()
        self.connected = client is not None
        self.prepared = {}
        from .sdk_metadata import MetadataWarmup
        self.metadata = MetadataWarmup(self._public_client, clock=self.clock)

    def credential_status(self):
        return {key: bool(self.environ.get("ARB_V2_" + key)) for key in self.CREDENTIALS}

    def account_values(self):
        """For the OS-protected local store only; never return these from a route."""
        return {key: self.environ.get('ARB_V2_' + key, '') for key in self.CREDENTIALS}

    def configure_credentials(self, values):
        updates = {"ARB_V2_" + key: value for key, value in validate_values(values).items()}
        self.close()
        self.environ.update(updates)
        return self.credential_status()

    def account_identity(self, values=None):
        """Derive a non-secret continuity fingerprint locally; performs no request."""
        merged = {key: self.environ.get("ARB_V2_" + key, "") for key in self.CREDENTIALS}
        if values is not None:
            merged.update(validate_values(values))
        if not merged["PRIVATE_KEY"] or not merged["WALLET"]:
            return None
        try:
            from eth_account import Account
            signer = Account.from_key(merged["PRIVATE_KEY"]).address
        except Exception:
            raise Rejected("无法核验签名账户，请使用完整安装包并核对本地私钥") from None
        return recovery.account_proof(merged["WALLET"], signer)

    def bootstrap_values(self, values):
        if not isinstance(values, dict) or set(values) - {"PRIVATE_KEY", "WALLET"}:
            raise Rejected("生成API只接受私钥与交易钱包地址")
        merged = {key: values.get(key) or self.environ.get("ARB_V2_" + key, "")
                  for key in ("PRIVATE_KEY", "WALLET")}
        normalized = validate_values(merged)
        if len(normalized) != 2:
            raise Rejected("请填写签名私钥和官网交易钱包地址")
        return normalized

    def bootstrap_credentials(self, values, *, mode, clock):
        return bootstrap(values, mode=mode, proxy=self.proxy, clock=clock)

    def clear_credentials(self):
        self.close()
        self.environ.clear()

    def _configure_proxy(self, client):
        from .network import BLOCKED
        if self.proxy == BLOCKED:
            raise Rejected('系统代理尚未就绪，请先检查连接设置')
        # Version-pinned SDK has no proxy argument. Replace only HTTP clients, keeping
        # the SDK's header resolvers and request logic, before its first authenticated GET.
        import httpx
        from polymarket.clients._transport import TransportOptions

        ctx = client._ctx
        transports = [
            getattr(ctx, name)
            for name in (
                "gamma",
                "data",
                "rfq",
                "clob",
                "secure_clob",
                "relayer",
                "combos",
                "builder_gateway",
            )
            if hasattr(ctx, name)
        ]
        if hasattr(ctx, "rpc"):
            transports.append(ctx.rpc._transport)
        options = TransportOptions()
        for transport in transports:
            previous = transport._client
            replacement = httpx.Client(
                base_url=transport._base_url,
                proxy=self.proxy,
                trust_env=False,
                timeout=options.timeout,
                limits=options.limits,
                http2=options.http2,
                follow_redirects=False,
            )
            if transport is getattr(ctx, 'secure_clob', None):
                replacement.event_hooks['response'].append(fok_receipt.observe)
            if self.traffic is not None:
                replacement.event_hooks['response'].append(self.traffic.sdk_response)
            transport._client = replacement
            previous.close()
        if self._clock_injected and hasattr(client, "_sign_order"):
            from .sdk_clock import install

            install(client, self.clock)

    def connect(self):
        if self.connected:
            return
        with self._connect_lock:
            if not self.connected:
                self.client = self._new_client()
                self.connected = True

    def _new_client(self):
        if not all(self.credential_status().values()):
            raise Rejected("缺少 V2 本地凭据，请在页面填写或配置 ARB_V2 专用环境变量")
        require_sdk()
        from polymarket import ApiKeyCreds, SecureClient

        # validate_credentials=True can create/derive credentials when validation fails.
        # Disable that fallback, then explicitly validate by read-only GET with our proxy.
        candidate = SecureClient._create(
            private_key=self.environ["ARB_V2_PRIVATE_KEY"],
            wallet=self.environ["ARB_V2_WALLET"],
            credentials=ApiKeyCreds(
                apiKey=self.environ["ARB_V2_API_KEY"],
                secret=self.environ["ARB_V2_API_SECRET"],
                passphrase=self.environ["ARB_V2_API_PASSPHRASE"],
            ),
            validate_credentials=False,
        )
        try:
            self._configure_proxy(candidate)
            if self.environ["ARB_V2_API_KEY"] not in candidate.fetch_api_keys():
                raise Rejected("现有 API 凭据未通过只读核验，请检查本地配置")
        except BaseException:
            candidate.close()
            raise
        return candidate

    def _reader(self):
        self.connect()
        if self.read_client is None:
            with self._connect_lock:
                if self.read_client is None:
                    self.read_client = self._new_client()
        return self.read_client

    def prepare_account_read(self):
        self._reader()

    def reset_account_reader(self):
        # Called on the serial account worker only. Leave the send context, prepared
        # orders, credentials and metadata intact. Next read verifies the new client.
        with self._connect_lock:
            old = self.read_client
            if old is None or old is self.client:
                return False
            self.read_client = None
        try:
            old.close()
        except Exception:
            pass  # The discarded client must never be reused, even if close fails.
        return True

    def _public_client(self):
        require_sdk()
        from polymarket import PublicClient
        client = PublicClient()
        try:
            self._configure_proxy(client)
            return client
        except BaseException:
            client.close()
            raise

    def warm_market(self, market):
        self.metadata.refresh(market)

    def metadata_status(self, market=None):
        return self.metadata.snapshot(market)

    def wallet(self):
        balance = self._reader().get_balance_allowance(asset_type="COLLATERAL")
        # Values are integer base units with six collateral decimals.
        values = list(balance.allowances.values())
        allowance = min(values) if values else 0
        return dict(
            balance=str(D(balance.balance) / 1000000),
            allowance=str(D(allowance) / 1000000),
            atUs=self.clock(),
            status="已核对",
        )

    def open_orders(self):
        client = self._reader()
        return [
            dict(remoteId=str(o.id), tokenId=str(o.asset_id), marketId=str(o.market))
            for o in client.list_open_orders().iter_items()
        ]

    def prepare(self, request):
        from .order_rules import check
        checked = check(request["budget"], request["cap"], request["quote"], request["execution"]["rules"])
        self.connect()
        metadata_warmed = self.metadata.seed(self.client, request)
        if request.get('_requireFreshMetadata') and not metadata_warmed:
            raise Rejected('预热参数冲突后未取得同一市场的有效新参数；不签名发送')
        amount = dec(checked['principal'])
        if amount <= 0:
            raise Rejected("预算精度不足")
        signed = self.client.create_market_order(
            asset_id=request["tokenId"],
            side="BUY",
            amount=amount,
            max_spend=request["budget"],
            max_price=request["cap"],
            order_type="FOK",
        )
        check(request["budget"], request["cap"], request["quote"], request["execution"]["rules"],
              encoded=(signed.maker_amount, signed.taker_amount))
        if signed.side != "BUY":
            raise Rejected("SDK签名方向必须为BUY")
        # Never persist a reusable signed order. Non-secret fields allow operator correlation.
        fields = asdict(signed)
        fields.pop("signature", None)
        if signed.order_type != "FOK" or str(signed.token_id) != request["tokenId"]:
            raise Rejected("SDK 签名结果与意图不符")
        self.prepared[request["id"]] = signed
        return dict(
            fingerprint=digest(fields),
            salt=str(signed.salt),
            maker=str(signed.maker),
            signer=str(signed.signer),
            orderSignerType=int(signed.signature_type),
            makerAmount=str(signed.maker_amount),
            takerAmount=str(signed.taker_amount),
            createdUs=self.clock(),
            metadataWarmed=metadata_warmed,
            orderType="FOK",
        )

    def submit(self, order):
        # The host persists SUBMITTING before entering this method. No retry here.
        signed = self.prepared.pop(order["id"])
        import httpx
        from polymarket.errors import RequestRejectedError

        def uncertain(info):
            if info['reason'] in ('http_400', 'structured', 'fok_with_id', fok_receipt.POST_CODE):
                info = fok_receipt.public(dict(info, reason='mismatch'))
            prefix = 'FOK 未整单成交提示，' if info.get('fokMessage') else ''
            detail = '，SDK 提示 ' + info['sdkMessage'] if info.get('sdkMessage') else ''
            error = Rejected(prefix + info['message'] + '，保持UNKNOWN，禁止自动重试' + detail)
            error.receipt = info
            raise error from None

        with fok_receipt.capture() as seen:
            try:
                result = self.client.post_order(signed)
            except Exception as exc:
                timeout = any(isinstance(cause, (TimeoutError, httpx.TimeoutException))
                              for cause in (exc, exc.__cause__))
                rejected_http = isinstance(exc, RequestRejectedError)
                info = fok_receipt.evidence(seen, fallback='timeout' if timeout else 'missing',
                                            sdk_message=str(exc) if rejected_http else None,
                                            sdk_status=exc.status if rejected_http else None)
                if isinstance(exc, RequestRejectedError):
                    # The SDK also recognizes the code alone; require the full single
                    # HTTP rejection with no identifiers, fills or extra fields.
                    if (info['reason'] == fok_receipt.POST_CODE and exc.status == 503
                            and exc.code == fok_receipt.POST_CODE and exc.restriction == 'post_only'
                            and str(exc) == fok_receipt.POST_ONLY and fok_receipt.eligible(signed, order)
                            and not order.get('pendingSettlementIds')
                            and not dec(order['confirmedCost']) and not dec(order['confirmedQuantity'])):
                        delay = exc.retry_after  # SDK prefers Retry-After over the JSON field.
                        if delay is not None and not 0 <= delay <= 86400:
                            uncertain(info)
                        seconds = max(1, info['body'].get('retry_after_seconds', 0),
                                      math.ceil(delay) if delay is not None else 120)
                        return dict(rejected=True, code=fok_receipt.POST_CODE, receipt=info,
                                    message=fok_receipt.POST_ONLY,
                                    rejectionEvidence=dict(source='venue_http_503_post_only', httpStatus=503,
                                                           waitSeconds=seconds))
                    if (exc.status == 400 and exc.code in (None, *fok_receipt.CODES) and exc.restriction is None
                            and str(exc) == fok_receipt.MESSAGE and info['reason'] in ('http_400', 'fok_with_id')
                            and fok_receipt.eligible(signed, order)):
                        return dict(rejected=True, code='fok_not_filled', message=fok_receipt.MESSAGE,
                                    rejectionReference=seen.rejection_id,
                                    receipt=info, rejectionEvidence=dict(source='venue_http_400_fok', httpStatus=400))
                    definite = definite_amount_rejection(exc)
                    if (definite and info['reason'] == 'other' and info.get('httpStatus') == 400
                            and info.get('body') == {'error': str(exc)} and info.get('otherFields') == 0):
                        definite['receipt'] = fok_receipt.public(dict(info, reason='minimum'))
                        return definite
                uncertain(info)
        if not result.ok:
            info = fok_receipt.evidence(seen, sdk_message=getattr(result, 'message', ''))
            if result.code in ('unknown', fok_receipt.POST_CODE) or getattr(result, 'order_id', None) or getattr(result, 'trade_ids', ()):
                uncertain(info)
            if result.code == 'fok_not_filled':
                if info['reason'] != 'structured' or not fok_receipt.eligible(signed, order):
                    uncertain(info)
                return dict(rejected=True, code=result.code, message=fok_receipt.MESSAGE, receipt=info)
            if info['reason'] != 'other' or info.get('otherFields') != 0:
                uncertain(info)
            rejected = dict(rejected=True, code=result.code,
                            receipt=fok_receipt.public(dict(info, reason='sdk_rejected')))
            if result.code == 'canceled':
                rejected['message'] = 'Order canceled at placement'
            return rejected
        return dict(remoteId=str(result.order_id), status=result.status, tradeIds=list(result.trade_ids))

    def reconcile(self, order):
        mark_step('connect')
        client = self._reader()
        if not order.get("remoteId"):
            # A timeout before acknowledgement has no verifiable remote identity.
            # Empty open-order lists and 404s do not prove that the intent never filled.
            self.open_orders()
            list(account_trades(client, market=order["market"]["conditionId"]))
            raise recovery.RecoveryError("remote_id_required", "缺少远端订单ID；已查询订单和成交，空结果不能证明零成交。请关联平台已核验ID；符合条件的历史拒单可使用专门复核入口，资金继续冻结")
        mark_step('order')
        remote = client.get_order(order_id=order["remoteId"])
        return self._order_report(client, remote, order)

    def lookup_fee_order(self, order):
        """Split the pinned SDK get_order at its null-to-404 conversion, only for fee review."""
        from polymarket._internal.actions import account
        from polymarket.errors import RequestRejectedError

        mark_step('connect')
        client = self._reader()
        mark_step('order')
        key = order['remoteId']
        path, params = account.build_get_order_request(order_id=key)
        try:
            data = client._ctx.secure_clob.get_json(path, params=params)
        except RequestRejectedError as exc:
            if exc.status != 404:
                raise
            return 'http_404', None
        if data is None:
            return 'empty_order', None
        remote = account.parse_open_order(data, order_id=key)
        mark_step('order_check')
        if str(remote.id) != key:
            raise Rejected('平台返回的订单编号与原订单不一致，保持停机')
        return 'original', self._order_report(client, remote, order, maker_address=order['prepared']['maker'])

    def fee_trade_evidence(self, order, ids):
        from .trade_reconciliation import cross_check_fills
        mark_step('connect')
        return cross_check_fills(self._reader(), order, ids)

    @staticmethod
    def _order_report(client, remote, order, *, maker_address=None):
        mark_step('order_check')
        if (
            str(remote.asset_id) != order["tokenId"]
            or str(remote.market) != order["market"]["conditionId"]
            or remote.side != "BUY"
        ):
            raise Rejected("远端订单的市场、方向或Token不匹配")
        prepared = order.get("prepared", {})
        if prepared.get("maker") and str(remote.maker_address).lower() != prepared["maker"].lower():
            raise Rejected("远端订单的钱包与签名意图不符")
        if prepared.get("takerAmount") and abs(
            dec(remote.original_size) - dec(prepared["takerAmount"]) / 1000000
        ) > D("0.000001"):
            raise Rejected("远端订单的原始数量与签名意图不符")
        from .trade_reconciliation import collect

        executions, missing = collect(client, remote, order, maker_address=maker_address)
        mark_step('fills_check')
        trades = [settlement(t, order) for t in executions]
        # NEX FAILED may later become CONFIRMED, including after a restart.
        pending = missing or any(t["status"] != "CONFIRMED" for t in trades)
        settled = sum((dec(t["quantity"]) for t in trades), D(0))
        if dec(remote.size_matched) > settled:
            pending = True
        if remote.status.upper() in {"MATCHED", "FILLED"} and not trades:
            pending = True  # A matched status with no execution evidence cannot prove zero fill.
        terminal = remote.status.upper() in {"MATCHED", "FILLED", "CANCELED", "CANCELLED", "EXPIRED"}
        return dict(
            terminal=terminal and not pending,
            remoteStatus=remote.status,
            fills=trades,
            originalQuantity=str(remote.original_size),
        )

    def review_legacy_rejection(self, order):
        """Negative lookup is only a conflict check, never zero-fill proof alone."""
        client = self._reader()
        from .trade_reconciliation import MAX_SCAN_ROWS
        counts = dict(matchingOpenOrders=0, matchingTrades=0)
        streams = (("matchingOpenOrders", client.list_open_orders().iter_items()),
                   ("matchingTrades", account_trades(client,
                       market=order["market"]["conditionId"], asset_id=order["tokenId"])))
        for key, items in streams:
            for index, row in enumerate(items):
                if index >= MAX_SCAN_ROWS:
                    raise recovery.RecoveryError("scan_incomplete", "只读复核超过安全扫描上限，保持冻结")
                if str(row.market) == order["market"]["conditionId"] and str(row.asset_id) == order["tokenId"]:
                    counts[key] += 1
        if any(counts.values()):
            raise recovery.RecoveryError("conflicting_activity", "同市场Token存在订单或成交，不能判定历史零成交；请核验具体远端ID，保持冻结")
        return dict(version=recovery.VERSION, source="authenticated_account_conflict_scan",
                    scanComplete=True, checkedUs=self.clock(), **counts)

    def cancel(self, order):
        if not order.get("remoteId"):
            raise Rejected("远端ID未知，不能确认撤单")
        self._reader().cancel_order(order_id=order["remoteId"])
        # A cancellation response is not evidence that an earlier fill did not occur.
        return self.reconcile(order)

    def switch_proxy(self, proxy):
        # The host drains all SDK jobs before entering. Keep only the in-memory
        # credentials, never a prepared signature or a client bound to the old route.
        with self._connect_lock:
            self.close()
            self.proxy = proxy

    def close(self):
        self.metadata.close()
        if self.read_client and self.read_client is not self.client:
            self.read_client.close()
        if self.client:
            self.client.close()
        self.client, self.read_client, self.connected = None, None, False
        self.prepared.clear()

    def discard(self, order_id):
        self.prepared.pop(order_id, None)
