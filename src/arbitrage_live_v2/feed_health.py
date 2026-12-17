"""Allowlisted public-feed failures and connection guidance, with no account I/O."""

from __future__ import annotations

from .common import Rejected

POLICY_VERSION = 1
PHASES = {
    'filled': '本场已成交，保留完整盘口核验', 'window_closed': '本场入场结束，保留完整盘口核验',
    "clock_request": "公开校时请求", "seed_candles": "加载已收盘K线",
    "market_lookup": "查询当前五分钟市场", "fee_metadata": "查询当前市场费用",
    "stream_connect": "建立行情流连接", "stream_receive": "接收行情流",
    "settlement_query": "核验官方结算", "waiting": "等待下一次检查",
}
FAILURES = {
    "timeout": "连接或响应超时", "proxy": "代理隧道建立失败",
    "connect": "无法建立网络连接", "http": "公开接口返回HTTP错误",
    "format": "公开接口响应格式无效", "protocol": "行情连接或协议中断",
    "validation": "公开数据未通过校验", "unknown": "未分类公开连接错误",
}
STATUSES = {"ready", "blocked", "connecting", "connected", "reconnecting", "idle", "pending", "standby"}
INTEGER_FIELDS = ("atUs", "lastMessageUs", "lastPongUs", "attempts", "consecutiveFailures",
                  "lastAttemptUs", "lastFailureUs", "lastSuccessUs", "nextRetryUs", "httpStatus")


def failure_info(exc):
    """Never return arbitrary exception text, URLs, request headers or bodies."""
    name = type(exc).__name__
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if type(status) is int and 100 <= status <= 599:
        return dict(failureCode="http", httpStatus=status)
    if name == "ProxyError":
        code = "proxy"
    elif isinstance(exc, TimeoutError) or name in {
        "ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout", "TimeoutException",
    }:
        code = "timeout"
    elif name in {"ConnectionClosed", "ConnectionClosedError", "ConnectionClosedOK", "InvalidHandshake", "InvalidStatus"}:
        code = "protocol"
    elif isinstance(exc, (ConnectionError, OSError)) or name in {"ConnectError", "InvalidProxy"}:
        code = "connect"
    elif isinstance(exc, Rejected):
        code = "validation"
    elif isinstance(exc, (ValueError, KeyError, TypeError)):
        code = "format"
    else:
        code = "unknown"
    return dict(failureCode=code)


def public_channel(value):
    result = {k: value[k] for k in INTEGER_FIELDS
              if type(value.get(k)) is int and 0 <= value[k] < 2**63}
    result["status"] = value.get("status") if value.get("status") in STATUSES else "pending"
    if value.get("phase") in PHASES:
        result.update(phase=value["phase"], phaseLabel=PHASES[value["phase"]])
    if value.get("failureCode") in FAILURES:
        code = value["failureCode"]
        result.update(failureCode=code, failure=FAILURES[code])
    return result


def connectivity(health, clock, *, online):
    if not online:
        code, message = "offline", "公共行情未启动；当前为离线观察"
    elif len([s for s in clock.get("samples", [])
              if s.get("source") in {"binance", "clob"} and s.get("failureCode") == "timeout"]) == 2:
        code, message = "public_timeouts", "两路公开校时请求同时超时，市场、盘口与现货也可能受同一连接故障影响"
    elif any(health.get(k, {}).get("status") == "reconnecting" for k in ("binance", "polymarket_book")):
        code, message = "reconnecting", "公共行情连接失败，后台正在按退避间隔重试"
    elif clock.get("status") != "synced":
        code, message = "clock_unready", "公开校时尚未通过；查看具体失败类别，不能仅据此认定系统时间错误"
    else:
        code, message = "checking", "公共连接仍按市场、盘口、费用与现货逐项核验；以实盘准备检查为准"
    return dict(policyVersion=POLICY_VERSION, code=code, message=message,
                action="在设置中测试所填连接；代理模式核对HTTP／混合端口与节点，直连模式核对网络",
                needsAttention=code != "checking")
