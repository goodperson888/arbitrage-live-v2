"""Read-only FOK/legacy FAK taker-trade lookup independent of deprecated associate_trades.

Neither a missing list nor a terminal order status proves a zero fill. Receipt
trade ids and matched quantity remain obligations until independently resolved.
"""

from decimal import Decimal as D, ROUND_HALF_UP

from .common import Rejected, dec
from .account_health import mark_step
from .pricing import fee_per_share
from .review_diagnostics import ReviewConflict

MAX_SCAN_ROWS = 5000


def account_trades(client, **filters):
    # SDK 0.22 requires a decimal string even for the obsolete empty fee flag.
    # Normalize only this field before SDK validation. Never use it to price a fill.
    if not hasattr(client, '_ctx'):
        return client.list_account_trades(**filters).iter_items()
    from polymarket._internal.actions import account
    from polymarket.pagination import Paginator

    def fetch(cursor):
        path, params = account.build_list_account_trades_request(cursor=cursor, **filters)
        page = client._ctx.secure_clob.get_json(path, params=params)
        if isinstance(page, dict) and isinstance(page.get('data'), list):
            for row in page['data']:
                if isinstance(row, dict) and row.get('fee_rate_bps') in ('', None):
                    row['fee_rate_bps'] = '0'
        return account.parse_account_trades_page(page)

    return Paginator(fetch=fetch).iter_items()


def levels(trade, order):
    # NEX may group different maker prices under one settlement ID. A BUY
    # against a BUY of the complementary token mints a binary pair for 1.
    makers = getattr(trade, 'maker_orders', ())
    quantity = dec(trade.size, minimum='0.000001')
    if not makers:
        return [(dec(trade.price, minimum='0.000001', maximum=1), quantity)]
    result = []
    tokens = set(order['market']['tokenByOutcome'].values())
    for maker in makers:
        token = str(maker.asset_id)
        price = dec(maker.price, minimum='0.000001', maximum='0.999999')
        if token != order['tokenId'] and token in tokens and maker.side == 'BUY':
            price = 1 - price
        elif token != order['tokenId'] or maker.side != 'SELL':
            raise Rejected('结算组内做市方代币或方向不匹配，继续冻结')
        result.append((price, dec(maker.matched_amount, minimum='0.000001')))
    if sum(q for _, q in result) != quantity:
        raise Rejected('结算组明细数量与总份额冲突，继续冻结')
    return sorted(result)


def settlement(trade, order):
    schedule = order['fee']
    rate = dec(schedule.get('rate', order.get('execution', {}).get('rules', {}).get('rate')), minimum=0, maximum=1)
    exponent = dec(schedule['exponent'], minimum=0, maximum=10)
    parts = levels(trade, order)
    principal = sum(q * p for p, q in parts)
    fee = sum((q * fee_per_share(p, rate, exponent)).quantize(D('0.00001'), rounding=ROUND_HALF_UP)
              for p, q in parts)
    return dict(id=str(trade.id), status=trade.status, quantity=str(trade.size),
                price=str(principal / dec(trade.size)), principal=str(principal), fee=str(fee),
                transactionHash=trade.transaction_hash, worstPrice=str(max(p for p, _ in parts)))


def cross_check_fills(client, order, ids):
    """Two authenticated projections of a previously confirmed, settled FOK BUY only."""
    if not ids or len(ids) > 200 or not set(order.get('tradeIds', ())).issubset(ids):
        raise ReviewConflict('receipt')
    condition = order['market']['conditionId']

    def read(trade_id=None):
        filters = dict(id=trade_id) if trade_id else dict(market=condition, asset_id=order['tokenId'])
        found = {}
        for index, trade in enumerate(account_trades(client, maker_address=order['prepared']['maker'], **filters)):
            if index >= MAX_SCAN_ROWS:
                raise ReviewConflict('scan_limit')
            key = str(trade.id)
            if not trade_id and trade.taker_order_id != order['remoteId'] and key not in ids:
                continue  # Unrelated activity in the same market.
            if trade.taker_order_id != order['remoteId']:
                raise ReviewConflict('order_id')
            if key not in ids or (trade_id and key != trade_id):
                raise ReviewConflict('unexpected')
            if trade.maker_address.lower() != order['prepared']['maker'].lower():
                raise ReviewConflict('wallet')
            if (str(trade.market) != condition or str(trade.asset_id) != order['tokenId']
                    or trade.side != 'BUY' or trade.trader_side != 'TAKER'):
                raise ReviewConflict('market')
            if key in found:
                raise ReviewConflict('duplicate')
            if trade.status != 'CONFIRMED':
                raise ReviewConflict('unconfirmed')
            found[key] = settlement(trade, order)
        if found.keys() != ({trade_id} if trade_id else ids):
            raise ReviewConflict('incomplete')
        return found

    mark_step('trade_id')
    individual = {key: read(key)[key] for key in sorted(ids)}
    mark_step('trade_market')
    market = read()
    fields = ('quantity', 'price', 'principal', 'fee', 'worstPrice')
    if any(individual[k]['transactionHash'] != market[k]['transactionHash'] or
           any(dec(individual[k][f]) != dec(market[k][f]) for f in fields) for k in ids):
        raise ReviewConflict('mismatch')
    return list(market.values())


def collect(client, remote, order, *, maker_address=None):
    account_filter = dict(maker_address=maker_address) if maker_address else {}
    associated = tuple(getattr(remote, "associate_trades", ()) or ())
    required = set(associated) | set(order.get("tradeIds", [])) | set(order.get("pendingSettlementIds", []))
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
                   ("taker_order_id", "asset_id", "market", "side", "trader_side", "price", "size")) or levels(previous, order) != levels(trade, order):
                raise Rejected("重复成交ID的数量、价格或关联冲突，资金继续冻结")
            # A second query may see confirmation advance, but never downgrade it.
            if previous.status == "CONFIRMED":
                return
        found[key] = trade

    for trade_id in sorted(required):
        mark_step('trade_id')
        for trade in account_trades(client, id=trade_id, **account_filter):
            if str(trade.id) != trade_id:
                raise Rejected("按成交ID查询返回了其他成交，资金继续冻结")
            accept(trade, linked=True)
    known = sum((dec(t.size) for t in found.values()), D(0))
    if not associated or known < dec(remote.size_matched):
        # Official GET /data/trades is authenticated and paginated. Filter by
        # market/token, then match the exact taker order id before any accounting.
        mark_step('trade_market')
        for index, trade in enumerate(account_trades(client,
            market=order["market"]["conditionId"], asset_id=order["tokenId"], **account_filter
        )):
            if index >= MAX_SCAN_ROWS:
                raise Rejected("账户成交核对超过单次安全扫描上限，结果未确认，资金继续冻结")
            accept(trade)
    missing = required - set(found)
    return list(found.values()), bool(missing)
