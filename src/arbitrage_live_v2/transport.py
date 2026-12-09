from __future__ import annotations

import importlib.metadata
import os
import re
from dataclasses import asdict
from decimal import Decimal as D, ROUND_FLOOR, ROUND_HALF_UP

from .common import Rejected, dec, digest, now_us
from .pricing import fee_per_share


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
    No automatic credential creation, approvals, redemption, or retry of POST /order.
    """

    real = True

    CREDENTIALS = ("PRIVATE_KEY", "API_KEY", "API_SECRET", "API_PASSPHRASE", "WALLET")

    def __init__(self, environ=None, client=None, *, proxy=None, clock=None):
        source = os.environ if environ is None else environ
        self.environ = {"ARB_V2_" + k: source.get("ARB_V2_" + k, "") for k in self.CREDENTIALS}
        self.proxy = proxy
        self.clock, self._clock_injected = clock or now_us, clock is not None
        self.client = client
        self.connected = client is not None
        self.prepared = {}

    def credential_status(self):
        return {key: bool(self.environ.get("ARB_V2_" + key)) for key in self.CREDENTIALS}

    def configure_credentials(self, values):
        if not isinstance(values, dict) or not values or set(values) - set(self.CREDENTIALS):
            raise Rejected("凭据字段无效")
        updates = {}
        for key, value in values.items():
            if not isinstance(value, str) or len(value) > 4096:
                raise Rejected("凭据格式无效")
            value = value.strip()
            if not value:
                continue  # Empty form fields preserve configured values without returning them.
            if not value.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in value):
                raise Rejected("凭据格式无效")
            if key == "PRIVATE_KEY" and not re.fullmatch(r"(?:0x)?[0-9a-fA-F]{64}", value):
                raise Rejected("签名私钥格式无效")
            if key == "WALLET" and not re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
                raise Rejected("交易钱包地址格式无效")
            updates["ARB_V2_" + key] = value
        if not updates:
            raise Rejected("请填写至少一项凭据")
        self.close()
        self.environ.update(updates)
        return self.credential_status()

    def clear_credentials(self):
        self.close()
        self.environ.clear()

    def _configure_proxy(self, client):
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
        ]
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
            transport._client = replacement
            previous.close()
        if self._clock_injected:
            from .sdk_clock import install

            install(client, self.clock)

    def connect(self):
        if self.connected:
            return
        if not all(self.credential_status().values()):
            raise Rejected("缺少 V2 本地凭据，请在页面填写或配置 ARB_V2 专用环境变量")
        if importlib.metadata.version("polymarket-client") != "0.21.0":
            raise Rejected("真实通道需要 polymarket-client==0.21.0")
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
        self.client = candidate
        self.connected = True

    def wallet(self):
        self.connect()
        balance = self.client.get_balance_allowance(asset_type="COLLATERAL")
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
        self.connect()
        return [
            dict(remoteId=str(o.id), tokenId=str(o.asset_id), marketId=str(o.market))
            for o in self.client.list_open_orders().iter_items()
        ]

    def prepare(self, request):
        from .order_rules import check
        check(request["budget"], request["cap"], request["quote"], request["execution"]["rules"])
        self.connect()
        amount = dec(request["quote"]["principal"]).quantize(D("0.01"), rounding=ROUND_FLOOR)
        if amount <= 0:
            raise Rejected("预算精度不足")
        signed = self.client.create_market_order(
            asset_id=request["tokenId"],
            side="BUY",
            amount=amount,
            max_spend=request["budget"],
            max_price=request["cap"],
            order_type="FAK",
        )
        check(request["budget"], request["cap"], request["quote"], request["execution"]["rules"],
              encoded=(signed.maker_amount, signed.taker_amount))
        if signed.side != "BUY":
            raise Rejected("SDK签名方向必须为BUY")
        # Never persist a reusable signed order. Non-secret fields allow operator correlation.
        fields = asdict(signed)
        fields.pop("signature", None)
        if signed.order_type != "FAK" or str(signed.token_id) != request["tokenId"]:
            raise Rejected("SDK 签名结果与意图不符")
        self.prepared[request["id"]] = signed
        return dict(
            fingerprint=digest(fields),
            salt=str(signed.salt),
            maker=str(signed.maker),
            signer=str(signed.signer),
            makerAmount=str(signed.maker_amount),
            takerAmount=str(signed.taker_amount),
            createdUs=self.clock(),
        )

    def submit(self, order):
        # The host persists SUBMITTING before entering this method. No retry here.
        signed = self.prepared.pop(order["id"])
        result = self.client.post_order(signed)
        if not result.ok:
            if result.code == "unknown":
                raise Rejected("平台返回无法确定是否接受的回执；必须按UNKNOWN核对")
            return dict(rejected=True, code=result.code)
        return dict(remoteId=str(result.order_id), status=result.status, tradeIds=list(result.trade_ids))

    def reconcile(self, order):
        self.connect()
        if not order.get("remoteId"):
            # A timeout before acknowledgement has no verifiable remote identity.
            # Empty open-order lists and 404s do not prove that the intent never filled.
            self.open_orders()
            list(self.client.list_account_trades(market=order["market"]["conditionId"]).iter_items())
            raise Rejected("UNKNOWN 缺少远端订单ID；已查询订单和成交，需人工核验ID后关联；资金继续冻结")
        remote = self.client.get_order(order_id=order["remoteId"])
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
        trades = []
        for trade_id in remote.associate_trades:
            for t in self.client.list_account_trades(id=trade_id).iter_items():
                if t.taker_order_id != order["remoteId"] or str(t.asset_id) != order["tokenId"]:
                    raise Rejected("成交关联不一致")
                rate = dec(t.fee_rate_bps, minimum=0, maximum=10000) / 10000
                price, quantity = dec(t.price), dec(t.size)
                fee = (quantity * fee_per_share(price, rate, dec(order["fee"]["exponent"]))).quantize(
                    D("0.00001"), rounding=ROUND_HALF_UP
                )
                trades.append(
                    dict(
                        id=str(t.id),
                        status=t.status,
                        quantity=str(quantity),
                        price=str(price),
                        fee=str(fee),
                        principal=str(quantity * price),
                        transactionHash=t.transaction_hash,
                    )
                )
        # Even a terminal matching-engine status waits for all associated chain executions.
        pending = any(t["status"] not in {"CONFIRMED", "FAILED"} for t in trades)
        settled = sum((dec(t["quantity"]) for t in trades), D(0))
        if dec(remote.size_matched) > settled:
            pending = True
        terminal = remote.status.upper() in {"MATCHED", "FILLED", "CANCELED", "CANCELLED", "EXPIRED"}
        return dict(
            terminal=terminal and not pending,
            remoteStatus=remote.status,
            fills=trades,
            originalQuantity=str(remote.original_size),
        )

    def cancel(self, order):
        if not order.get("remoteId"):
            raise Rejected("远端ID未知，不能确认撤单")
        self.connect()
        self.client.cancel_order(order_id=order["remoteId"])
        # A cancellation response is not evidence that an earlier fill did not occur.
        return self.reconcile(order)

    def close(self):
        if self.client:
            self.client.close()
        self.client, self.connected = None, False
        self.prepared.clear()

    def discard(self, order_id):
        self.prepared.pop(order_id, None)
