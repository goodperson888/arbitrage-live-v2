import asyncio
import json
from copy import deepcopy
from datetime import datetime, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import httpx
import pytest

from arbitrage_live_v2.application_clock import ApplicationClock
from arbitrage_live_v2.book_freshness import snapshot_proof
from arbitrage_live_v2.diagnostics import report
from arbitrage_live_v2.marketdata import Feed
from arbitrage_live_v2.pricing import fresh
from arbitrage_live_v2.time_sync import evaluate
from conftest import NOW, activate, drain, snapshot


class Time:
    def __init__(self, offset=629_000):
        self.wall = NOW-offset
        self.mono = 1_000_000_000
        self.clock = ApplicationClock(wall=lambda: self.wall, monotonic_ns=lambda: self.mono)

    def advance(self, us):
        self.wall += us
        self.mono += us*1000

    def measure(self, offset=629_000, radius=102_000):
        samples = [dict(source=source, status="ok", offsetLowerUs=offset-r,
                        offsetUpperUs=offset+r) for source,r in (("binance",radius),("clob",500_000))]
        return evaluate(samples, at_us=self.wall)


@pytest.mark.parametrize("offset", [629_000, -629_000, 3_000_000, -3_000_000, 299_000_000])
def test_stable_skew_compensates_without_changing_system_time(offset):
    time = Time(offset)
    local = time.wall
    result = time.clock.calibrate(time.measure(offset))
    assert result["status"] == "synced" and result["applied"]
    assert result["compensationUs"] == offset
    assert result["uncertaintyUs"] == 102_000
    assert time.clock.now_us() == NOW and time.wall == local
    time.advance(2_000_000)
    assert time.clock.now_us() == NOW+2_000_000


@pytest.mark.parametrize("offset", [301_000_000, -301_000_000])
def test_gross_clock_errors_require_operator_correction(offset):
    time = Time(offset)
    value = time.clock.calibrate(time.measure(offset))
    assert value["reason"] == "offset_limit" and not value["applied"]


def test_user_527_to_731ms_interval_passes_after_629ms_compensation():
    time = Time()
    value = time.clock.calibrate(time.measure())
    assert value["estimatedOffsetUs"] == 629_000
    assert (value["offsetLowerUs"],value["offsetUpperUs"]) == (527_000,731_000)
    assert value["localErrorBoundUs"] == 731_000
    assert time.clock.view(value)["uncertaintyUs"] == 102_000
    assert value["toleranceUs"] == 500_000


def test_wall_clock_jumps_do_not_jump_application_time_or_extend_evidence():
    time = Time()
    value = time.clock.calibrate(time.measure())
    time.wall -= 60_000_000
    time.advance(2_000_001)
    assert time.clock.now_us() == NOW+2_000_001
    assert not fresh(dict(sourceUs=NOW,receivedUs=NOW,clockUncertaintyUs=102000),time.clock.now_us())
    time.advance(43_000_000)
    assert time.clock.view(value)["status"] == "expired"


def test_repeated_calibration_keeps_anchor_stable_and_includes_drift():
    time = Time()
    value = time.clock.calibrate(time.measure())
    time.advance(15_000_000)
    assert time.clock.view(value)["uncertaintyUs"] == 103_500
    new = time.clock.calibrate(time.measure(offset=649_000))
    assert new["generation"] == 1 and time.clock.now_us() == NOW+15_000_000
    assert new["uncertaintyUs"] == 122_000


def test_os_sync_after_calibration_does_not_require_manual_reanchor():
    time = Time()
    time.clock.calibrate(time.measure())
    time.wall += 629_000
    value = time.clock.calibrate(time.measure(offset=0))
    assert value["generation"] == 1 and value["status"] == "synced"
    assert value["compensationUs"] == 0 and time.clock.now_us() == NOW


def test_bad_samples_disagreement_and_excess_residual_stay_blocked():
    time = Time()
    for reason in ("unavailable","cached","slow","clock_changed","invalid"):
        samples = [dict(source=s,status=reason) for s in ("binance","clob")]
        value = time.clock.calibrate(evaluate(samples,at_us=time.wall))
        assert value["status"] == "unreliable" and not value["applied"]
    samples = [dict(source=s,status="ok",offsetLowerUs=a,offsetUpperUs=b)
               for s,a,b in (("binance",0,100000),("clob",200000,300000))]
    assert time.clock.calibrate(evaluate(samples,at_us=time.wall))["reason"] == "disagree"
    for item in samples:
        item.update(offsetLowerUs=0,offsetUpperUs=1_000_002)
    assert time.clock.calibrate(evaluate(samples,at_us=time.wall))["reason"] == "uncertain"


def test_failed_recalibration_revokes_readiness_without_jumping_time():
    time = Time()
    time.clock.calibrate(time.measure())
    time.advance(15_000_000)
    bad = evaluate([dict(source=s,status="unavailable") for s in ("binance","clob")],at_us=time.wall)
    value = time.clock.calibrate(bad)
    assert value["applied"] and value["status"] == "unreliable"
    assert time.clock.now_us() == NOW+15_000_000


def test_wall_jump_between_response_and_apply_is_rejected():
    time = Time()
    measured = time.measure()
    for sample in measured["samples"]:
        sample.update(_afterMonoNs=time.mono,afterUs=time.wall)
    time.wall += 1_000_000
    assert time.clock.calibrate(measured)["reason"] == "clock_changed"


def test_monotonic_reversal_revokes_ready_state():
    time = Time()
    value = time.clock.calibrate(time.measure())
    time.mono -= 1000
    assert time.clock.view(value)["status"] == "unreliable"


@pytest.mark.parametrize("sources", [("binance","binance"),("clob","clob"),("binance","other")])
def test_two_distinct_supported_clock_sources_are_required(sources):
    time = Time()
    value = time.measure()
    for sample,source in zip(value["samples"],sources):
        sample["source"] = source
    result = evaluate(value["samples"],at_us=time.wall)
    assert result["status"] == "unreliable" and result["reason"] == "unavailable"


def test_suspend_without_monotonic_progress_blocks_old_evidence_until_auto_calibration():
    time = Time()
    value = time.clock.calibrate(time.measure())
    time.wall += 20_000_000
    assert time.clock.view(value)["reason"] == "clock_changed"
    assert time.clock.view(value)["status"] == "unreliable"
    renewed = time.clock.calibrate(time.measure())
    assert renewed["status"] == "synced" and renewed["generation"] == 2
    assert time.clock.now_us() == NOW+20_000_000


def calibrated_feed(env, time):
    feed = Feed(env.core,env.store,time_basis=time.clock)
    feed.running = True  # Simulated public feed; no sockets or account calls.
    feed.clock = time.clock.calibrate(time.measure(NOW-time.wall))
    data = snapshot()
    feed.market,feed.books,feed.fee = (deepcopy(data[k]) for k in ("market","books","fee"))
    feed.spot,feed.opens = data["feed"]["spot"],data["feed"]["opens"]
    feed.features = SimpleNamespace(snapshot=lambda: deepcopy(data["data"]))
    env.engine.feed,env.engine.clock,env.transport.clock = feed,feed.now_us,feed.now_us
    return feed


def test_629ms_skew_entire_shared_probe_mock_send_and_report_use_same_time(env):
    time = Time()
    feed = calibrated_feed(env,time)
    activate(env,live=True)
    env.engine.tick()
    drain(env.engine)
    assert env.transport.posts == 1
    order = next(iter(env.store.read()["orders"].values()))
    assert order["createdUs"] == NOW and order["clockGeneration"] == 1
    value = report(env.engine)
    assert value["clock"]["applied"] and value["clock"]["compensationUs"] == 629_000
    assert value["generatedUs"] == NOW and value["clock"]["localAtUs"] == time.wall
    assert value["clock"]["policyVersion"] == 2
    assert feed.snapshot()["books"]["UP"]["sourceUs"] == NOW
    assert env.store.events()[0]["atUs"] == NOW


def test_calibration_change_during_signing_rejects_before_mock_post(env):
    time = Time()
    feed = calibrated_feed(env,time)
    activate(env,live=True)
    original = env.transport.prepare

    def prepare(order):
        value = original(order)
        feed.clock = time.clock.calibrate(time.measure(offset=2_000_000))
        feed.books = snapshot()["books"]
        return value

    env.transport.prepare = prepare
    env.engine.tick()
    drain(env.engine)
    assert env.transport.posts == 0
    order = next(iter(env.store.read()["orders"].values()))
    assert order["status"] == "REJECTED" and "时间基准" in order["reason"]


@pytest.mark.parametrize("new_offset", [2_000_000,20_629_000,-19_371_000])
def test_reanchor_pauses_and_preserves_step_unfinished_cycle_and_attempted(env,new_offset):
    time = Time()
    feed = calibrated_feed(env,time)
    key = activate(env)
    env.engine.tick()
    with env.store.transaction() as state:
        a = state["instances"][key]["account"]
        a.update(step=4,cyclePnl="-15",cycleTrades=4,attempted=["previous"])
        before = deepcopy(a)
    env.engine.live_enabled = True
    feed.clock = time.clock.calibrate(time.measure(offset=new_offset))
    env.engine.tick()
    assert not env.engine.live_enabled
    after = env.store.read()["instances"][key]["account"]
    for field in ("step","cyclePnl","cycleTrades","attempted","cycleId"):
        assert after[field] == before[field]


def test_quiet_http_book_uses_corrected_time_and_still_rejects_stale_response(env):
    from test_book_freshness import response_book
    time = Time()
    feed = calibrated_feed(env,time)
    value = feed.clock
    meta = httpx.Headers({"Date":format_datetime(datetime.fromtimestamp(NOW/1e6,timezone.utc),usegmt=True)})
    options = dict(market=feed.market,token="10001",before_us=feed.now_us()-100000,
                   after_us=feed.now_us(),elapsed_us=100000,clock=value)
    proof = snapshot_proof(response_book(),meta,**options)
    assert proof["rawSourceUs"] == NOW-5000000 and proof["receivedUs"] == NOW
    from arbitrage_live_v2.common import Rejected
    meta["Date"] = format_datetime(datetime.fromtimestamp((NOW-5_000_000)/1e6,timezone.utc),usegmt=True)
    with pytest.raises(Rejected):
        snapshot_proof(response_book(),meta,**options)


def test_fee_wallet_and_book_expiry_are_not_extended_by_compensation(env):
    time = Time()
    calibrated_feed(env,time)
    key = activate(env,live=True)
    time.advance(31_000_000)
    state = env.engine.state()
    assert any("费率" in r for r in state["gates"])
    assert any("余额" in r for r in state["gates"])
    assert any("完整盘口" in r for r in state["gates"])
    assert state["active"] == key and env.transport.posts == 0


def test_market_selection_uses_corrected_time_at_five_minute_boundary(env,monkeypatch):
    from conftest import START
    time = Time()
    time.wall = START+100000-629000
    feed = Feed(env.core,env.store,time_basis=time.clock)
    feed.clock = time.clock.calibrate(time.measure())
    feed.stop_event = asyncio.Event()
    calls = []

    async def get(url):
        calls.append(url)
        if '/slug/' in url:
            return dict(slug=f"btc-updown-5m-{START//1000000}",id="synthetic",active=True,closed=False,
                conditionId="0x"+"a"*64,outcomes=["UP","DOWN"],clobTokenIds=["10001","10002"],
                endDate=datetime.fromtimestamp((START+300000000)/1e6,timezone.utc).isoformat())
        return dict(fd=dict(r=".05",e="1"),mts=".01")

    class Socket:
        async def __aenter__(self):
            feed.stop_event.set()
            return self
        async def __aexit__(self,*args):
            pass
        async def send(self,*args):
            pass

    feed.get = get
    monkeypatch.setattr("websockets.asyncio.client.connect",lambda *a,**k: Socket())
    asyncio.run(feed._polymarket())
    assert calls[0].endswith(f"btc-updown-5m-{START//1000000}")
    assert feed.market["startUs"] == START
    assert time.wall//300000000 != feed.now_us()//300000000


def test_closed_candle_waits_for_actual_calibrated_close_without_faking_receipt(env,monkeypatch):
    from conftest import START
    time = Time()
    end = START+60_000_000
    time.wall = end-50_000-629_000
    feed = Feed(env.core,env.store,time_basis=time.clock)
    feed.clock = time.clock.calibrate(time.measure())
    feed.stop_event = asyncio.Event()
    seen = []

    async def bootstrap():
        pass

    async def sleep(seconds):
        time.advance(round(seconds*1_000_000))

    def minute(bar,received):
        seen.append((bar,received))
        feed.stop_event.set()
        assert received == feed.now_us() and bar["endUs"] <= received

    class Socket:
        async def __aenter__(self):
            return self
        async def __aexit__(self,*args):
            pass
        async def recv(self):
            return json.dumps(dict(data=dict(e="kline",k=dict(t=START//1000,T=end//1000-1,
                x=True,o="100",h="102",l="99",c="101"))))

    feed._bootstrap = bootstrap
    feed.features = SimpleNamespace(minute=minute)
    feed.checkpoint = lambda: None
    monkeypatch.setattr(asyncio,"sleep",sleep)
    monkeypatch.setattr("websockets.asyncio.client.connect",lambda *a,**k: Socket())
    asyncio.run(feed._binance())
    assert len(seen) == 1 and seen[0][1] == end+1000
