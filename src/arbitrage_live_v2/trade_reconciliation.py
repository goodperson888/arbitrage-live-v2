"""Read-only FOK/legacy FAK taker-trade lookup independent of deprecated associate_trades.

Neither a missing list nor a terminal order status proves a zero fill. Receipt
trade ids and matched quantity remain obligations until independently resolved.
"""

from decimal import Decimal as D

from .common import Rejected, dec

MAX_SCAN_ROWS = 5000


def collect(client, remote, order):
    associated = tuple(getattr(remote, "associate_trades", ()) or ())
    required = set(associated) | set(order.get("tradeIds", []))
    if len(required) > 200:
        raise Rejected("订单关联成交数量异常，结果未确认，资金继续冻结")
    found = {}

    def accept(trade, *, linked=False):
        if str(trade.taker_order_id) != order["remoteId"]:
            if linked:
                raise Rejected("成交关联的订单ID不一致，资金继续冻结")
            return
        if (str(trade.asset_id) != order["tokenId"]
                or str(trade.market) != order["market"]["conditionId"]
                or trade.side != "BUY" or trade.trader_side != "TAKER"):
            raise Rejected("成交关联的市场、方向、角色或Token不一致，资金继续冻结")
        key = str(trade.id)
        if key in found:
            previous = found[key]
            if any(getattr(previous, k) != getattr(trade, k) for k in
                   ("taker_order_id", "asset_id", "market", "side", "trader_side", "price", "size", "fee_rate_bps")):
                raise Rejected("重复成交ID的数量、价格或关联冲突，资金继续冻结")
            # A second query may see confirmation advance, but never downgrade it.
            if previous.status == "CONFIRMED":
                return
        found[key] = trade

    for trade_id in sorted(required):
        for trade in client.list_account_trades(id=trade_id).iter_items():
            if str(trade.id) != trade_id:
                raise Rejected("按成交ID查询返回了其他成交，资金继续冻结")
            accept(trade, linked=True)
    known = sum((dec(t.size) for t in found.values()), D(0))
    if not associated or known < dec(remote.size_matched):
        # Official GET /data/trades is authenticated and paginated. Filter by
        # market/token, then match the exact taker order id before any accounting.
        for index, trade in enumerate(client.list_account_trades(
            market=order["market"]["conditionId"], asset_id=order["tokenId"]
        ).iter_items()):
            if index >= MAX_SCAN_ROWS:
                raise Rejected("账户成交核对超过单次安全扫描上限，结果未确认，资金继续冻结")
            accept(trade)
    missing = required - set(found)
    return list(found.values()), bool(missing)
