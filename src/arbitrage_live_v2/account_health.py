"""Per-process account read health. Only numeric evidence and fixed codes cross the boundary."""
from copy import deepcopy
from contextvars import ContextVar
from threading import Lock
import time

from .common import Rejected
from .feed_health import failure_info

THRESHOLD = 3
COOLDOWN = 60
STAGES = {'identity': '账户身份核验', 'connect': '账户连接与只读认证', 'balance': '余额与授权查询',
          'orders': '外部挂单查询', 'commit': '核对结果校验'}
FAILURES = {'timeout': '请求超时', 'proxy': '代理连接失败', 'connect': '无法连接', 'protocol': '连接中断',
            'transport': '网络传输失败', 'auth': '认证或访问被拒绝', 'limit': '请求受限', 'http': '接口返回错误',
            'validation': '本地校验未通过', 'format': '返回格式异常', 'unknown': '查询异常'}
NETWORK = {'timeout', 'proxy', 'connect', 'protocol', 'transport'}
EVENTS = {'ACCOUNT_READ_FAILED': '账户核对失败', 'ACCOUNT_READER_RESET': '已释放异常查询连接，下次查询重新连接',
          'ACCOUNT_READ_RECOVERED': '账户核对已恢复'}

# Only active inside a fee review on the serial reader. Never infer the step
# from last_error: that may describe a different background wallet sample.
review_step = ContextVar('review_step', default=None)


def mark_step(stage):
    if review_step.get() is not None:
        review_step.set(stage)


def failure(exc):
    # The pinned SDK wraps HTTPX failures with `raise TransportError(...) from error`.
    # Never inspect exception text, URLs, response content, headers or credentials.
    transport = False
    for _ in range(5):
        name = type(exc).__name__
        status = getattr(exc, 'status', None) or getattr(getattr(exc, 'response', None), 'status_code', None)
        if type(status) is int and 100 <= status <= 599:
            code = 'auth' if status in (401, 403) else 'limit' if status == 429 else 'http'
            return dict(failureCode=code, httpStatus=status)
        if isinstance(exc, Rejected):
            return dict(failureCode='validation')
        if name == 'RateLimitError':  # SDK 0.22.0 maps 429 to a separate type without .status
            return dict(failureCode='limit', httpStatus=429)
        if name == 'UnexpectedResponseError':
            return dict(failureCode='format')
        if name == 'TransportError':
            transport = True
        elif name in ('ReadError', 'WriteError', 'RemoteProtocolError', 'CloseError'):
            return dict(failureCode='protocol')
        else:
            code = failure_info(exc)['failureCode']
            if code != 'unknown':
                return dict(failureCode=code)
        if exc.__cause__ is None:
            break
        exc = exc.__cause__
    return dict(failureCode='transport' if transport else 'unknown')


def public(raw):
    raw = raw if isinstance(raw, dict) else {}
    result = {k: raw[k] for k in ('atUs', 'startedUs', 'durationUs', 'consecutiveFailures', 'httpStatus',
                                 'networkFailures', 'resetCount', 'outageUs')
              if type(raw.get(k)) is int and 0 <= raw[k] < 2**63}
    for key, labels in [('stage', STAGES), ('failureCode', FAILURES)]:
        if isinstance(raw.get(key), str) and raw[key] in labels:
            result[key] = raw[key]
    times = raw.get('timingsUs')
    if isinstance(times, dict):
        result['timingsUs'] = {k: v for k, v in times.items() if k in STAGES and type(v) is int and 0 <= v < 2**63}
    if 'failureCode' in result:
        result['message'] = STAGES.get(result.get('stage'), '账户核对') + ' · ' + FAILURES[result['failureCode']]
        if 'httpStatus' in result:
            result['message'] += f"（HTTP {result['httpStatus']}）"
    return result


class AccountHealth:
    """One writer on the serial account worker. UI snapshots never wait for network I/O."""
    def __init__(self, monotonic_ns=time.monotonic_ns):
        self._mono = monotonic_ns
        self._lock = Lock()
        self.current = self.latest = self.last_error = None
        self.failed_since = self.last_reset = self.last_log = None
        self.failures = self.network = self.resets = self.last_ok = self.reset_at = 0
        self.pending_reset = False

    def retry_initial_connection(self):
        # Only after an explicit first read. Do not start a session from saved credentials.
        with self._lock:
            return bool(self.network and self.last_error['stage'] == 'connect')

    def begin(self, now):
        with self._lock:
            self.started = self._mono()
            self.current = dict(startedUs=now, timingsUs={})

    def measure(self, stage, fn):
        mark_step(stage)
        with self._lock:
            self.current['stage'] = stage
            start = self._mono()
        try:
            return fn()
        finally:
            with self._lock:
                self.current['timingsUs'][stage] = (self._mono()-start)//1000

    def finish(self, now, *, error=None, discarded=False):
        with self._lock:
            end = self._mono()
            data, self.current = self.current, None
            data.update(atUs=now, durationUs=(end-self.started)//1000)
            log = reset = recovered = False
            if error is not None:
                info = failure(error)
                data.update(info)
                self.failures += 1
                network = data['stage'] in ('connect', 'balance', 'orders') and info['failureCode'] in NETWORK
                self.network = self.network+1 if network else 0
                if self.failed_since is None:
                    self.failed_since = self.started
                reset = self.network >= THRESHOLD and (self.last_reset is None or end-self.last_reset >= COOLDOWN*10**9)
                log = (self.last_log is None or end-self.last_log >= 60*10**9 or self.network == THRESHOLD or
                       any(data.get(k) != self.last_error.get(k) for k in ('stage','failureCode','httpStatus')))
                if log:
                    self.last_log = end
                data.update(consecutiveFailures=self.failures, networkFailures=self.network)
                self.last_error = data
            elif discarded:
                self.network = 0
            else:
                recovered = bool(self.failures)
                if recovered:
                    data.update(outageUs=(end-self.failed_since)//1000, consecutiveFailures=self.failures)
                self.last_ok = now
                self.failures = self.network = 0
                self.failed_since = self.last_log = None
                self.pending_reset = False
            self.latest = data
            self.status = 'failed' if error is not None else 'discarded' if discarded else 'ok'
            return public(data), log, reset, recovered

    def reset_done(self, now):
        with self._lock:
            self.last_reset = self._mono()
            self.reset_at = now
            self.resets += 1
            self.network = 0
            self.pending_reset = True
            return self.resets

    def snapshot(self):
        with self._lock:
            current = deepcopy(self.current)
            if current:
                current['durationUs'] = (self._mono()-self.started)//1000
            return dict(version=1, status='checking' if current else getattr(self, 'status', 'idle'),
                        current=public(current), latest=public(self.latest), lastError=public(self.last_error),
                        consecutiveFailures=self.failures, networkFailures=self.network,
                        lastSuccessUs=self.last_ok, lastResetUs=self.reset_at, resetCount=self.resets,
                        awaitingVerification=self.pending_reset, threshold=THRESHOLD, cooldownSeconds=COOLDOWN)
