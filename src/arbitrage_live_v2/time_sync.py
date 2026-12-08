"""Public clock evidence, with explicit timestamp precision and monotonic RTT."""

from __future__ import annotations

import asyncio
import time
from email.utils import parsedate_to_datetime

from .common import now_us

TOLERANCE_US = 500_000
MAX_RTT_US = 1_000_000
REASONS = {
    "ok": "公开校时通过",
    "skewed": "公开时间与本机不一致；请先同步系统时间，若仍失败请下载诊断文件",
    "cached": "校时响应带有缓存命中或过期迹象，请更换代理节点后重试并下载诊断文件",
    "slow": "校时请求耗时过长，无法可靠确认时钟，请检查网络或代理节点",
    "clock_changed": "采样期间系统时间发生跳变，等待下一次校时",
    "unavailable": "公开校时请求失败，等待重试；持续失败请下载诊断文件",
    "invalid": "公开校时响应格式无效，等待重试",
    "uncertain": "本机时间误差的可确认上界超过500ms；请在Windows时间设置中立即同步，再等待下一次校时",
    "disagree": "两个公开时钟的测量区间不相容，等待重新采样；禁止新增交易",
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
    after = None
    try:
        # Binance rejects unknown query parameters, so use HTTP cache directives,
        # not a cache-busting query string. Neither endpoint needs authentication.
        response = await http.get(url, headers={"Cache-Control": "no-cache, no-store", "Pragma": "no-cache"})
        after = wall()
        elapsed = max(0, (monotonic_ns() - mono) // 1000)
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
            "clock_changed" if abs((after - before) - elapsed) > 50_000 else
            "cached" if evidence.get("ageSeconds", 0) > 0 or evidence.get("cacheStatus") in {"HIT", "STALE", "UPDATING"} else
            "slow" if elapsed > MAX_RTT_US else
            "skewed" if lower > TOLERANCE_US or upper < -TOLERANCE_US else "ok"
        )
        return dict(source=source, status=reason, beforeUs=before, afterUs=after,
                    remoteUs=remote, precisionUs=unit, rttUs=elapsed, offsetUs=offset,
                    offsetLowerUs=lower, offsetUpperUs=upper,
                    uncertaintyUs=max(0, (upper - lower + 1) // 2), cache=evidence)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Exception messages may contain URLs or response bodies; retain only a code.
        value = dict(source=source, status="invalid" if isinstance(exc, (ValueError, KeyError, TypeError)) else "unavailable",
                     beforeUs=before, afterUs=after if after is not None else wall())
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if type(status) is int:
            value["httpStatus"] = status
        return value


def evaluate(samples, *, at_us):
    statuses = {s["status"] for s in samples}
    reason = next((v for v in ("unavailable", "invalid", "clock_changed", "cached", "slow", "skewed") if v in statuses), "ok")
    if len(samples) != 2 or {s["source"] for s in samples} != {"binance", "clob"}:
        reason = "unavailable"
    # Each interval measures remote-minus-local, rather than an error around zero.
    # The RTT half-width alone omits a measured 400ms local clock offset. Use the
    # compatible interval from both independent sources, anchored at local zero.
    bounds = {}
    if len(samples) == 2 and all(s["status"] in {"ok", "skewed"} for s in samples):
        lower = max(s["offsetLowerUs"] for s in samples)
        upper = min(s["offsetUpperUs"] for s in samples)
        bounds = dict(offsetLowerUs=lower, offsetUpperUs=upper, estimatedOffsetUs=(lower+upper)//2,
                      measurementUncertaintyUs=max(0, (upper-lower+1)//2))
        if lower > upper and reason == "ok":
            reason = "disagree"
        elif max(abs(lower), abs(upper)) > TOLERANCE_US and reason == "ok":
            reason = "uncertain"
    error_bound = max(abs(bounds["offsetLowerUs"]), abs(bounds["offsetUpperUs"])) if bounds else 1_000_000
    return dict(status="synced" if reason == "ok" else "skewed" if reason == "skewed" else "unreliable",
                reason=reason, detail=REASONS[reason], atUs=at_us,
                offsetConvention="remote-minus-local", toleranceUs=TOLERANCE_US,
                offsetsUs=[s.get("offsetUs") for s in samples], samples=samples,
                uncertaintyUs=error_bound, **bounds)
