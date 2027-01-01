from __future__ import annotations

import hmac
import errno
import secrets
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import entry_motion, order_ledger, runtime_errors
from .common import Rejected, canonical, safe_error, strict_json
from .diagnostics import DIAGNOSTIC_FILENAME, DiagnosticDownloads
from .diagnostic_files import ComparisonFile, DiagnosticFile


class LocalHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = not hasattr(socket, "SO_EXCLUSIVEADDRUSE")

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def make_server(engine, *, host="127.0.0.1", port=8782):
    if host not in {"127.0.0.1", "localhost"}:
        raise Rejected("本地交易控制台只允许绑定127.0.0.1")
    if not isinstance(port, int) or not 0 <= port <= 65535:
        raise Rejected("本地端口无效")
    csrf = secrets.token_urlsafe(32)
    diagnostic_downloads = DiagnosticDownloads()
    diagnostic_file = DiagnosticFile(engine.store.directory)
    history_file = DiagnosticFile(engine.store.directory, history=True)
    comparison_file = ComparisonFile(engine.store.directory)
    static = Path(__file__).with_name("static")

    class Handler(BaseHTTPRequestHandler):
        server_version = "ArbitrageLiveV2"

        def log_message(self, *_):
            pass  # URLs and provider payloads are not sent to an unbounded terminal log.

        def send(self, code, value, content_type="application/json; charset=utf-8", *, attachment=False):
            body = value if isinstance(value, bytes) else canonical(value)
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if attachment:
                self.send_header("Content-Disposition", f'attachment; filename="{DIAGNOSTIC_FILENAME}"')
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'self'; script-src 'self'; "
                "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'",
            )
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def local(self):
            host_header = self.headers.get("Host", "")
            allowed = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
            if host_header not in allowed:
                raise Rejected("Host校验失败")
            origin = self.headers.get("Origin")
            if origin and origin not in {"http://" + h for h in allowed}:
                raise Rejected("拒绝跨站交易操作")

        def do_GET(self):
            try:
                self.local()
                path = urlparse(self.path).path
                if path == "/favicon.ico":
                    return self.send(204, b"", "image/x-icon")
                if path == "/api/state":
                    return self.send(200, dict(engine.state(), csrf=csrf))
                if path == '/api/entry-motion':
                    ids = parse_qs(urlparse(self.path).query, keep_blank_values=True).get('instance', [])
                    if len(ids) != 1 or not 1 <= len(ids[0]) <= 128:
                        raise Rejected('请选择一个策略实例')
                    return self.send(200, entry_motion.report(engine.store.path, ids[0]))
                if path == '/api/order-ledger':
                    values = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                    if any(len(v) != 1 for v in values.values()):
                        raise Rejected('订单查询条件重复')
                    return self.send(200, order_ledger.query(engine.store.path, {k: v[0] for k, v in values.items()}))
                if path.startswith("/api/diagnostics/download/"):
                    body = diagnostic_downloads.get(path.removeprefix("/api/diagnostics/download/"))
                    if body is None:
                        return self.send(404, dict(error="诊断下载链接已失效，请重新生成报告"))
                    return self.send(200, body, attachment=True)
                if path == "/api/events":
                    values = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                    if "afterSeq" in values:
                        try:
                            after_seq = int(values["afterSeq"][0])
                            limit = int(values.get("limit", ["100"])[0])
                        except (TypeError, ValueError):
                            raise Rejected("afterSeq和limit必须为整数") from None
                        return self.send(200, engine.store.events_after(after_seq, limit))
                    try:
                        limit = int(values.get("limit", ["100"])[0])
                        before = int(values["beforeSeq"][0]) if "beforeSeq" in values else None
                    except (TypeError, ValueError):
                        raise Rejected("beforeSeq和limit必须为整数") from None
                    return self.send(200, engine.store.events(limit, view=values.get("view", [None])[0], before_seq=before))
                if path.startswith("/api/history/"):
                    values = parse_qs(urlparse(self.path).query)
                    cursor = int(values["cursor"][0]) if values.get("cursor") else None
                    return self.send(200, engine.store.history(path.rsplit("/", 1)[-1], cursor))
                files = {
                    "/": ("index.html", "text/html; charset=utf-8"),
                    "/history.js": ("history.js", "text/javascript; charset=utf-8"),
                    "/motion.js": ("motion.js", "text/javascript; charset=utf-8"),
                    "/ledger.js": ("ledger.js", "text/javascript; charset=utf-8"),
                    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                    "/style.css": ("style.css", "text/css; charset=utf-8"),
                }
                if path in files:
                    name, mime = files[path]
                    return self.send(200, (static / name).read_bytes(), mime)
                self.send(404, {"error": "不存在的页面"})
            except Exception as exc:
                runtime_errors.capture(engine.store, 'state', exc)
                self.send(400 if isinstance(exc, Rejected) else 500, dict(error=safe_error(exc)))

        def do_POST(self):
            try:
                self.local()
                if not hmac.compare_digest(self.headers.get("X-CSRF-Token", ""), csrf):
                    # Windows can reset a socket closed with unread POST data,
                    # hiding the 400 response. Discard only a small bounded body,
                    # without parsing it or invoking any application handler.
                    length = self.headers.get("Content-Length", "")
                    if (not self.headers.get("Transfer-Encoding") and len(length) <= 6
                            and length.isascii() and length.isdigit() and 0 < int(length) <= 262144):
                        self.connection.settimeout(1)
                        try:
                            self.rfile.read(int(length))
                        except OSError:
                            pass
                    raise Rejected("操作会话已失效，请刷新页面")
                if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                    raise Rejected("只接受application/json")
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 262144:
                    raise Rejected("请求体为空或超过256KiB")
                raw = self.rfile.read(size)
                if len(raw) != size:
                    raise Rejected("请求体不完整")
                path = urlparse(self.path).path
                data = {} if path == '/api/import' and raw.startswith(b'AV2E1.') else strict_json(raw)
                if not isinstance(data, dict):
                    raise Rejected("请求必须是JSON对象")
                if path == "/api/import":
                    result = engine.import_bundle(raw)
                elif path == '/api/license':
                    result = engine.install_license(data.get('code'))
                elif path == "/api/comparison/export":
                    from .client_comparison import report

                    result = report(engine.store, data)
                    body = canonical(result)
                    try:
                        saved = comparison_file.save(body)
                    except (OSError, Rejected):
                        saved = dict(saved=False, error="无法写入本机目录，请使用下方下载链接")
                    return self.send(200, dict(ok=True, content=body.decode("utf-8"), localFile=saved))
                elif path in ("/api/audit/query", "/api/audit/export"):
                    from .audit_history import report
                    from .diagnostics import encode_report

                    result = report(engine.store, data)
                    if path == "/api/audit/export":
                        try:
                            saved = history_file.save(result)
                        except OSError:
                            saved = dict(saved=False, error="写入失败，请复制脱敏报告")
                        return self.send(200, dict(ok=True, result=result, localFile=saved))
                    return self.send(200, encode_report(result, history=True))
                elif path == "/api/diagnostics/export":
                    from .diagnostics import report

                    result = report(engine)
                    download = diagnostic_downloads.prepare(result)
                    try:
                        local_file = diagnostic_file.save(result)
                    except (OSError, Rejected, ValueError):
                        local_file = dict(saved=False, error="无法写入V2数据目录；可复制报告文本或尝试浏览器下载")
                    return self.send(200, dict(ok=True, result=result, download=download, localFile=local_file))
                elif path in ("/api/diagnostics/open", "/api/audit/open"):
                    try:
                        result = (history_file if path == "/api/audit/open" else diagnostic_file).open()
                    except OSError:
                        raise Rejected("未能启动文本编辑器，请按页面显示的路径手动打开报告") from None
                elif path == "/api/activate":
                    if type(data.get("newInstance", False)) is not bool:
                        raise Rejected("newInstance必须为布尔值")
                    result = dict(instanceId=engine.activate(data.get("contentHash"),
                                  new_instance=data.get("newInstance", False), instance_id=data.get("instanceId")))
                elif path == "/api/config/preview":
                    result = engine.preview_config(data)
                elif path == "/api/config":
                    result = engine.configure(data)
                elif path == "/api/credentials":
                    result = engine.configure_credentials(data)
                elif path == '/api/credentials/memory':
                    if not engine.account_memory:
                        raise Rejected('请使用支持本机加密的联网入口')
                    result = engine.account_memory.manage(data)
                elif path == "/api/credentials/bootstrap":
                    result = engine.account_setup.start(data)
                elif path == '/api/network/book-savings':
                    result = engine.set_book_savings(data.get('enabled'))
                elif path == "/api/network/reconnect":
                    if data:
                        raise Rejected("重连公共行情不接收配置或账户参数")
                    result = engine.reconnect_public()
                elif path == '/api/network/detect':
                    if data:
                        raise Rejected('检测系统代理无需参数')
                    result = engine.refresh_system_proxy(preview=True)
                elif path in {"/api/network", "/api/network/test"}:
                    from .network import normalize

                    value = normalize(data)
                    if not engine.network_settings:
                        raise Rejected("当前宿主未配置网络设置接口")
                    if path == "/api/network/test":
                        result = engine.network_settings.test(value)
                    else:
                        result = engine.save_network(value)
                elif path == "/api/live/enable":
                    engine.enable(data.get('confirmation'), consent=data.get('consent') is True)
                    result = dict(enabled=True)
                elif path == "/api/live/pause":
                    engine.pause()
                    result = dict(enabled=False)
                elif path == "/api/wallet/sync":
                    engine.enqueue("wallet")
                    result = dict(queued=True)
                elif path in ('/api/orders/test-depth', '/api/orders/test-preview', '/api/orders/test-submit'):
                    if engine.license:
                        engine.license.require(engine.clock())
                    from . import manual_test
                    handler = {'test-depth': manual_test.depth, 'test-preview': manual_test.preview,
                               'test-submit': manual_test.submit}[path.rsplit('/', 1)[1]]
                    result = handler(engine, data)
                elif path == "/api/orders/reconcile":
                    engine.reconcile(data.get("orderId"), data.get("remoteId"))
                    result = dict(queued=True)
                elif path == '/api/orders/review-fee':
                    from . import fee_review
                    result = fee_review.request(engine, data)
                elif path == "/api/orders/review-legacy-rejection":
                    engine.review_legacy_rejection(data.get("orderId"), data.get("confirmation"))
                    result = dict(queued=True)
                elif path == "/api/orders/cancel":
                    if data.get("orderId") not in engine.store.read()["orders"]:
                        raise Rejected("订单不存在")
                    engine.enqueue("cancel", data["orderId"])
                    result = dict(queued=True)
                else:
                    return self.send(404, dict(error="不存在的操作"))
                self.send(200, dict(ok=True, result=result))
            except Exception as exc:
                runtime_errors.capture(engine.store, 'action', exc)
                self.send(
                    400 if isinstance(exc, (Rejected, ValueError)) else 500, dict(error=safe_error(exc))
                )

    try:
        server = LocalHTTPServer((host, port), Handler)
    except OSError as exc:
        # Windows reports an exclusive address conflict as 10048 or 10013.
        address_conflict = exc.errno in {errno.EADDRINUSE, 10048, 10013} or getattr(
            exc, "winerror", None
        ) in {10048, 10013}
        if not address_conflict or port == 0:
            raise
        server = LocalHTTPServer((host, 0), Handler)
    server.daemon_threads = True
    return server
