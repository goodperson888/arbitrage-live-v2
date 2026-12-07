import pytest

from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.marketdata import Feed, normalize_market, official_resolution
from arbitrage_live_v2.pricing import fresh, parse_fee, quote_budget
from conftest import NOW, START, snapshot


def test_slug_boundary_does_not_use_gamma_creation_date():
    raw = dict(
        slug="btc-updown-5m-1800000000",
        id="m",
        active=True,
        closed=False,
        conditionId="0x" + "a" * 64,
        startDate="2020-01-01T00:00:00Z",
        endDate="2027-01-15T08:05:00Z",
        outcomes='["Down","Up"]',
        clobTokenIds='["2","1"]',
    )
    from datetime import datetime, timezone

    raw["endDate"] = datetime.fromtimestamp((START + 300000000) / 1e6, timezone.utc).isoformat()
    m = normalize_market(raw, START)
    assert m["startUs"] == START and m["endUs"] == START + 300000000
    assert m["tokenByOutcome"] == {"UP": "1", "DOWN": "2"}
    raw["outcomes"] = '["Up","Up"]'
    with pytest.raises(Rejected):
        normalize_market(raw, START)


def test_winner_requires_official_closed_token_flag_not_prices():
    market = snapshot()["market"]
    raw = dict(
        condition_id=market["conditionId"],
        closed=False,
        tokens=[dict(outcome="Up", token_id="10001", winner=True)],
    )
    assert official_resolution(raw, market, START + 301000000) is None
    raw["closed"] = True
    assert official_resolution(raw, market, START + 301000000)["winner"] == "UP"
    raw["tokens"][0]["winner"] = False
    raw["outcomePrices"] = [1, 0]
    assert official_resolution(raw, market, START + 301000000) is None


def test_incremental_book_cannot_initialize_or_refresh_asks_from_bids(env):
    feed = Feed(env.core, env.store)
    feed.market = snapshot()["market"]
    delta = dict(
        event_type="price_change",
        timestamp=NOW // 1000,
        price_changes=[dict(asset_id="10001", side="SELL", price=".4", size="1")],
    )
    feed.book_event(delta, NOW)
    assert not feed.books
    feed.book_event(
        dict(event_type="book", asset_id="10001", timestamp=NOW // 1000, asks=[dict(price=".4", size="5")]),
        NOW,
    )
    delta["price_changes"][0]["side"] = "BUY"
    delta["timestamp"] += 1000
    feed.book_event(delta, NOW + 1000000)
    assert feed.books["UP"]["sourceUs"] == NOW
    delta["price_changes"][0]["side"] = "SELL"
    feed.book_event(delta, NOW + 1000000)
    assert feed.books["UP"]["asks"] == [("0.4", "1")]
    delta["timestamp"] -= 2000
    feed.book_event(delta, NOW + 2000000)
    assert feed.books["UP"]["sourceUs"] == NOW + 1000000


def test_dual_timestamp_age_and_future_gate():
    b = dict(sourceUs=NOW, receivedUs=NOW)
    assert fresh(b, NOW)
    assert not fresh(dict(b, sourceUs=NOW - 3000000), NOW)
    assert not fresh(dict(b, receivedUs=NOW + 1), NOW)
    assert not fresh(dict(b, sourceUs=NOW + 600000), NOW)


def test_fee_metadata_is_required_and_depth_is_full_budget():
    with pytest.raises(Rejected):
        parse_fee({}, received_us=NOW)
    fee = parse_fee(dict(fd=dict(r=".072", e="1"), mts=".01"), received_us=NOW)
    assert fee["rate"] == "0.072"
    assert quote_budget([[".4", "1"]], 1, 0.5, rate=".07", exponent=1) is None
    low = quote_budget([[".4", "100"]], 1, 0.5, rate="0", exponent=1)
    high = quote_budget([[".4", "100"]], 1, 0.5, rate=".07", exponent=1)
    assert float(high["quantity"]) < float(low["quantity"])
