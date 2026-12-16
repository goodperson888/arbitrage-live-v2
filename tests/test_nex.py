"""NEX regressions with synthetic book frames, SDK pages and a temporary ledger."""
from decimal import Decimal as D
from types import SimpleNamespace as Obj

import pytest

from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.marketdata import Feed
from arbitrage_live_v2.trade_reconciliation import account_trades, settlement
from arbitrage_live_v2.transport import VenueTransport
from conftest import NOW, fill, placed, snapshot
from test_trade_reconciliation import WithoutAssociations, trade
from test_transport import request


def test_failed_is_provisional_even_when_next_lookup_is_empty(env):
    instance, key = placed(env, 'martin11')
    sdk = WithoutAssociations()
    sdk.trades = [trade(status='FAILED')]
    result = VenueTransport(client=sdk).reconcile(request())
    assert not result['terminal']
    env.engine.apply_report(key, dict(result, terminal=True))
    env.engine.apply_report(key, dict(terminal=True, fills=[]))
    state = env.store.read()
    assert state['orders'][key]['pendingSettlementIds'] == ['trade1']
    assert D(state['orders'][key]['reserve']) > 0 and not state['positions']
    assert state['instances'][instance]['account']['step'] == 0
    env.engine.apply_report(key, dict(terminal=False, fills=[fill()]))
    env.engine.apply_report(key, dict(terminal=True, originalQuantity='2', fills=[dict(fill(), transactionHash='new')]))
    state = env.store.read()
    assert state['orders'][key]['status'] == 'FILLED'
    assert not state['orders'][key]['pendingSettlementIds']
    assert len(state['fills']) == 1 and D(state['positions'][key]['cost']) == D('.8336')
    assert next(iter(state['fills'].values()))['transactionHash'] == 'new'


def test_grouped_makers_charge_market_schedule_per_price():
    makers = [Obj(asset_id='10001', side='SELL', price='.3', matched_amount='1'),
              Obj(asset_id='10002', side='BUY', price='.5', matched_amount='1')]
    order = dict(request(), fee=dict(rate='.07', exponent=1))
    t = trade(fee_rate_bps=0, maker_orders=makers)
    result = settlement(t, order)
    assert D(result['principal']) == D('.8') and D(result['fee']) == D('.0322')
    assert D(result['worstPrice']) == D('.5')
    makers[0].matched_amount = '1.1'
    with pytest.raises(Rejected, match='份额冲突'):
        settlement(t, order)


def test_real_sdk_empty_legacy_fee_and_short_page():
    seen = []

    def get(path, params):
        seen.append((path, params))
        if len(seen) == 1:
            return dict(data=[], next_cursor='MQ==')
        row = dict(id='group', market='0x'+'b'*64, asset_id='10001', maker_address='0x'+'a'*40,
                   taker_order_id='order', side='BUY', trader_side='TAKER', price='0.40', size='2',
                   outcome='Up', status='CONFIRMED', owner='test', fee_rate_bps='', bucket_index=0,
                   transaction_hash='', maker_orders=[], match_time='1797250001', last_update='1797250002')
        return dict(data=[row], next_cursor='LTE=')

    client = Obj(_ctx=Obj(secure_clob=Obj(get_json=get)))
    rows = list(account_trades(client, market='condition', asset_id='10001'))
    assert len(rows) == 1 and seen[1][1]['next_cursor'] == 'MQ=='
    assert D(settlement(rows[0], request())['fee']) == D('.0336')


@pytest.mark.parametrize('bad', [dict(epoch='e', seq=45), dict(epoch='restart', seq=1), {}, dict(epoch='e', seq=True)])
def test_per_token_sequence_duplicates_and_resubscription(env, bad):
    feed = Feed(env.core, env.store)
    feed.market = snapshot()['market']
    tokens = ['10001', '10002']
    feed.book_event([dict(event_type='book', asset_id=t, timestamp=NOW//1000, hash='', asks=[]) for t in tokens], NOW)

    def change(parts, size='2.005123', side='SELL'):
        feed.book_event(dict(event_type='price_change', timestamp=NOW//1000, price_changes=[
            dict(asset_id=t, side=side, price='.4', size=size, hash='', **parts) for t in tokens]), NOW)

    change(dict(epoch='e', seq=42))
    change(dict(epoch='e', seq=42), size='0')
    change(dict(epoch='e', seq=43), side='BUY')
    assert all(feed.books[s]['asks'] == [('0.4', '2.005123')] for s in ('UP', 'DOWN'))
    with pytest.raises(Rejected, match='序号'):
        change(bad)
    assert not feed.books and not feed.book_cursors
    change(dict(epoch='e', seq=46))
    assert not feed.books
