"""Public clock evidence, with explicit timestamp precision and monotonic RTT."""

from __future__ import annotations

import asyncio
import time
from email.utils import parsedate_to_datetime

from .common import now_us

TOLERANCE_US = 500_000
MAX_RTT_US = 1_000_000
POLICY_VERSION = 2
MAX_OFFSET_US = 300_000_000
REASONS = {
    "ok": "应用自动校时通过；已在应用内补偿偏差，无需手动同步Windows",
    "skewed": "公开时间与本机不一致；请先同步系统时间，若仍失败请下载诊断文件",
    "cached": "校时响应带有缓存命中或过期迹象，请更换代理节点后重试并下载诊断文件",
    "slow": "校时请求耗时过长，无法可靠确认时钟，请检查网络或代理节点",
    "clock_changed": "本机时间基准发生跳变，等待下一次自动校时；禁止新增交易",
    "unavailable": "公开校时请求失败，等待重试；持续失败请下载诊断文件",
    "invalid": "公开校时响应格式无效，等待重试",
    "uncertain": "补偿后时间误差超过500ms，等待更可靠的公开校时；请检查网络或代理连接",
    "disagree": "两个公开时钟的测量区间不相容，等待重新采样；禁止新增交易",
    "offset_limit": "本机偏差超过自动补偿的5分钟范围；请先在Windows时间设置中同步一次",
}


def cache_evidence(headers):
    """Only parsed public timing headers are retained, never arbitrary header text."""
    value = {}
    try:
        value["dateUs"] = int(parsedate_to_datetime(headers["date"]).timestamp() * 1_000_000)
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    age = headers.get("age", "")
    if str(age).isdigit():
        value["ageSeconds"] = min(int(age), 10**9)
    status = headers.get("cf-cache-status", "").upper()
    if status in {"HIT", "MISS", "DYNAMIC", "BYPASS", "EXPIRED", "REVALIDATED", "STALE", "UPDATING"}:
        value["cacheStatus"] = status
    directives = headers.get("cache-control", "").lower().split(",")
    value["noStore"] = "no-store" in {d.strip() for d in directives}
    return value


async def sample(http, source, url, *, wall=now_us, monotonic_ns=time.monotonic_ns):
    before, mono = wall(), monotonic_ns()
    after = elapsed = None
    try:
        # Binance rejects unknown query parameters, so use HTTP cache directives,
        # not a cache-busting query string. Neither endpoint needs authentication.
        # Bound total wait, including pool acquisition and a stalled response body.
        async with asyncio.timeout(1.25):
            response = await http.get(url, headers={"Cache-Control": "no-cache, no-store", "Pragma": "no-cache"})
        after = wall()
        after_mono = monotonic_ns()
        elapsed = max(0, (after_mono - mono) // 1000)
        response.raise_for_status()
        raw = response.json()
        remote = raw["serverTime"] if source == "binance" else raw
        if isinstance(remote, str) and remote.isascii() and remote.isdigit():
            remote = int(remote)
        if type(remote) is not int or not 0 < remote < 10**16:
            raise ValueError("Invalid public timestamp")
        unit = 1000 if source == "binance" else 1_000_000
        remote *= unit
        # Integer seconds describe [s, s+1), not a precise instant at s.
        lower, upper = remote - after, remote + unit - before
        offset = (lower + upper) // 2
        evidence = cache_evidence(response.headers)
        reason = (
            "clock_changed" if after_mono < mono or abs((after - before) - elapsed) > 50_000 else
            "cached" if evidence.get("ageSeconds", 0) > 0 or evidence.get("cacheStatus") in {"HIT", "STALE", "UPDATING"} else
            "slow" if elapsed > MAX_RTT_US else
            "skewed" if lower > TOLERANCE_US or upper < -TOLERANCE_US else "ok"
        )
        return dict(source=source, status=reason, beforeUs=before, afterUs=after,
                    remoteUs=remote, precisionUs=unit, rttUs=elapsed, offsetUs=offset,
                    offsetLowerUs=lower, offsetUpperUs=upper,
                    uncertaintyUs=max(0, (upper - lower + 1) // 2), cache=evidence,
                    _afterMonoNs=after_mono)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Exception messages may contain URLs or response bodies; retain only a code.
        value = dict(source=source, status="invalid" if isinstance(exc, (ValueError, KeyError, TypeError)) else "unavailable",
                     beforeUs=before, afterUs=after if after is not None else wall(),
                     rttUs=max(0, (monotonic_ns() - mono) // 1000) if elapsed is None else elapsed)
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if type(status) is int:
            value["httpStatus"] = status
        name = type(exc).__name__
        value["failureCode"] = ("http" if type(status) is int else "timeout" if isinstance(exc, TimeoutError) or "Timeout" in name
                                else "proxy" if name == "ProxyError" else "connect" if name == "ConnectError" or isinstance(exc, OSError)
                                else "format" if value["status"] == "invalid" else "unknown")
        return value


def transient_delay(previous, samples, now):
    """Allow one immediate second measurement, never certify a bad sample."""
    if (previous.get('status') != 'synced' or not previous.get('generation')
            or previous.get('nextSampleSeconds') != 15
            or not 0 <= now - previous['atUs'] <= 20_000_000
            or not 0 <= previous['uncertaintyUs'] <= TOLERANCE_US
            or len(samples) != 2 or {v['source'] for v in samples} != {'binance', 'clob'}):
        return None
    failed = [v for v in samples if v['status'] != 'ok']
    if len(failed) != 1:
        return None
    bad = failed[0]
    if bad['status'] != 'slow' and not (bad['status'] == 'unavailable' and bad.get('failureCode') == 'timeout'):
        return None
    # Do not mask conflicting offsets, a clock jump, or a stale/cached answer.
    offset, error = previous['compensationUs'], previous['uncertaintyUs']
    low, high = offset - error, offset + error
    for v in samples:
        if v['status'] != 'unavailable':
            low = max(low, v['offsetLowerUs'])
            high = min(high, v['offsetUpperUs'])
    return bad['source'] if low <= high else None


def evaluate(samples, *, at_us):
    statuses = {s["status"] for s in samples}
    reason = next((v for v in ("unavailable", "invalid", "clock_changed", "cached", "slow", "skewed") if v in statuses), "ok")
    if len(samples) != 2 or {s["source"] for s in samples} != {"binance", "clob"}:
        reason = "unavailable"
    # Keep raw local skew separate from residual uncertainty after compensation.
    # Neither a lone public clock nor disagreeing/cached/slow samples qualify.
    bounds = {}
    if (len(samples) == 2 and {s["source"] for s in samples} == {"binance", "clob"}
            and all(s["status"] in {"ok", "skewed"} for s in samples)):
        lower = max(s["offsetLowerUs"] for s in samples)
        upper = min(s["offsetUpperUs"] for s in samples)
        bounds = dict(offsetLowerUs=lower, offsetUpperUs=upper, estimatedOffsetUs=(lower+upper)//2,
                      measurementUncertaintyUs=max(0, (upper-lower+1)//2))
        if lower > upper:
            reason = "disagree"
        elif max(abs(lower), abs(upper)) > MAX_OFFSET_US:
            reason = "offset_limit"
        elif bounds["measurementUncertaintyUs"] > TOLERANCE_US:
            reason = "uncertain"
        else:
            reason = "ok"
    local_bound = max(abs(bounds["offsetLowerUs"]), abs(bounds["offsetUpperUs"])) if bounds else 1_000_000
    error_bound = bounds["measurementUncertaintyUs"] if bounds and reason == "ok" else 1_000_000
    return dict(status="synced" if reason == "ok" else "unreliable",
                reason=reason, detail=REASONS[reason], atUs=at_us,
                policyVersion=POLICY_VERSION, offsetConvention="remote-minus-local", toleranceUs=TOLERANCE_US,
                offsetsUs=[s.get("offsetUs") for s in samples], samples=samples,
                localErrorBoundUs=local_bound, uncertaintyUs=error_bound, **bounds)
