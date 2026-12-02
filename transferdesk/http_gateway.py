"""提供回环地址内的挑战与签名命令入口。"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
import re
import socket
from threading import BoundedSemaphore

from .contract import Fault, compact, parse, reject

MAX_BODY = 32_768
MAX_WORKERS = 16
MAX_TARGET = 160
READ_TIMEOUT = 6
LOG = logging.getLogger(__name__)
DIGITS = re.compile(r"[0-9]{1,12}\Z", re.ASCII)


class Handler(BaseHTTPRequestHandler):
    """在同一接口内限制读取并隔离请求日志。"""

    server_version = "TransferDesk/1.0"
    sys_version = ""

    def setup(self):
        self.request.settimeout(READ_TIMEOUT)
        super().setup()

    def log_message(self, format_string, *arguments):
        return

    def handle(self):
        # HTTP/1.0 单请求连接，结束时不保留解析缓冲。
        self.close_connection = True
        self.handle_one_request()

    def reply(self, code, payload, *, allow=None):
        body = compact(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        if allow is not None:
            self.send_header("Allow", allow)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self.close_connection = True

    def send_error(self, code, message=None, explain=None):
        self.reply(code, {"error": {"code": "invalid_http", "message": "HTTP 请求无法处理"}})

    def route(self):
        if len(self.path) > MAX_TARGET:
            reject("request_target", "请求地址过长", 414)
        target = {"/v1/challenges": self.server.gateway.request_challenge,
                  "/v1/commands": self.server.gateway.command}.get(self.path)
        if target is None:
            reject("route_missing", "该接口不存在", 404)
        if self.command != "POST":
            reject("invalid_method", "仅接受 POST", 405)
        return target

    def body(self):
        if self.headers.get_all("Transfer-Encoding"):
            reject("transfer_encoding", "须提供预先声明长度的 JSON 内容")
        host = self.headers.get_all("Host", [])
        if len(host) != 1:
            reject("invalid_host", "请求需要明确的本机目标地址")
        expected = {"127.0.0.1", f"127.0.0.1:{self.server.server_port}"}
        if host[0] not in expected:
            reject("invalid_host", "只接受回环连接的目标地址")
        length = self.headers.get_all("Content-Length", [])
        if len(length) != 1 or not DIGITS.fullmatch(length[0]):
            reject("invalid_length", "请求大小声明无效", 411)
        size = int(length[0])
        if size > MAX_BODY:
            reject("body_limit", "请求超过最大允许大小", 413)
        content_types = self.headers.get_all("Content-Type", [])
        if len(content_types) != 1 or self.headers.get_content_type() != "application/json":
            reject("invalid_media", "须使用 application/json", 415)
        charset = self.headers.get_content_charset()
        if charset not in (None, "utf-8"):
            reject("invalid_media", "须使用 UTF-8", 415)
        if self.headers.get("Content-Encoding", "identity") != "identity":
            reject("encoding_unsupported", "请求内容不得压缩", 415)
        data = self.rfile.read(size)
        if len(data) != size:
            reject("body_truncated", "请求内容未完整送达")
        return parse(data)

    def handle_api(self):
        try:
            target = self.route()
            result = (200, {"data": target(self.body())}, None)
        except Fault as exc:
            result = (exc.status, {"error": {"code": exc.code, "message": exc.message}},
                      "POST" if exc.status == 405 else None)
        except socket.timeout:
            result = (408, {"error": {"code": "timeout", "message": "读取请求超时"}}, None)
        except Exception as exc:
            LOG.error("请求处理失败，错误类型 %s", type(exc).__name__)
            result = (500, {"error": {"code": "internal_error", "message": "服务暂时不可用"}}, None)
        status, document, allow = result
        self.reply(status, document, allow=allow)

    do_GET = handle_api
    do_POST = handle_api
    do_HEAD = handle_api
    do_DELETE = handle_api
    do_PUT = handle_api
    do_OPTIONS = handle_api
    do_PATCH = handle_api


class Server(ThreadingHTTPServer):
    """限制同时处理的请求数并仅监听 IPv4 回环。"""

    daemon_threads = True

    def __init__(self, port, gateway):
        self.capacity = BoundedSemaphore(MAX_WORKERS)
        self.gateway = gateway
        super().__init__(("127.0.0.1", port), Handler)

    def process_request(self, request, client_address):
        if not self.capacity.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.capacity.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.capacity.release()

    def handle_error(self, request, client_address):
        LOG.warning("本机连接中断")
