"""终端操作者用本机设备文件签发一份绑定业务内容的证明。"""

import argparse
from dataclasses import dataclass
import http.client
import os
from pathlib import Path
import secrets
import sys

from .contract import Fault, compact, fingerprint, hex_digest, identifier, integer, obj, parse, reject
from .credentials import files, proof
from .http_gateway import MAX_BODY

REPLY_LIMIT = 512_000


@dataclass(frozen=True)
class SignedRequest:
    """确保重试和签名采用同一个业务正文。"""

    action: str
    request_id: str
    body: dict
    badge: files.Badge

    def preflight(self):
        identifier(self.action, "操作")
        identifier(self.request_id, "请求编号")
        if not isinstance(self.body, dict):
            reject("invalid_fields", "操作正文须为对象")
        return {"action": self.action, "request": self.request_id, "body": self.body, "badge": self.badge.code}

    def complete(self, challenge):
        obj(challenge, required=("challenge", "issued_at", "expires_at", "purpose", "digest", "badge"))
        digest = fingerprint({"action": self.action, "request": self.request_id, "body": self.body})
        if challenge["purpose"] != self.action or challenge["digest"] != digest or challenge["badge"] != self.badge.code:
            reject("challenge_mismatch", "服务挑战与本次操作不符")
        start = integer(challenge["issued_at"], "签发时刻")
        end = integer(challenge["expires_at"], "挑战到期时刻")
        if not start < end <= min(start + proof.CHALLENGE_TTL, self.badge.valid_until):
            reject("challenge_time", "服务挑战期限不合法")
        nonce = hex_digest(challenge["challenge"])
        response = proof.obtain_response(self.badge.key, nonce, self.action, digest)
        return self.preflight() | {"challenge": nonce, "response": response}


class Client:
    """不向回环地址之外的服务器传送设备证明。"""

    def __init__(self, port, badge):
        self.port = integer(port, "端口", low=1, high=65_535)
        self.badge = badge

    def post(self, path, data):
        result = None
        raw = compact(data).encode("utf-8")
        if len(raw) > MAX_BODY:
            reject("client_body_limit", "操作超过请求大小上限")
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            connection.request("POST", path, body=raw, headers={
                "Accept": "application/json", "Content-Type": "application/json",
            })
            reply = connection.getresponse()
            if reply.headers.get_content_type() != "application/json":
                reject("invalid_server_response", "本机服务返回的响应不是 JSON")
            result = parse(files.limited(reply, REPLY_LIMIT))
            status = reply.status
        except (OSError, http.client.HTTPException) as exc:
            raise Fault("unreachable", "与本机网关通信失败，请使用原请求编号重试", 503) from exc
        finally:
            connection.close()
        if status == 200 and isinstance(result, dict) and set(result) == {"data"}:
            return result["data"]
        if isinstance(result, dict) and isinstance(result.get("error"), dict):
            error = result["error"]
            if isinstance(error.get("code"), str) and isinstance(error.get("message"), str):
                raise Fault(error["code"], error["message"], status)
        reject("invalid_server_response", "无法理解本机服务响应")

    def execute(self, action, request_id, body):
        request = SignedRequest(action, request_id, body, self.badge)
        challenge = self.post("/v1/challenges", request.preflight())
        return self.post("/v1/commands", request.complete(challenge))


def options():
    parser = argparse.ArgumentParser(description="转运交接的设备凭据客户端")
    parser.add_argument("--badge", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8061)
    sub = parser.add_subparsers(dest="mode", required=True)
    send = sub.add_parser("submit", help="使用设备凭据办理一项 JSON 请求")
    send.add_argument("action")
    send.add_argument("request_id")
    send.add_argument("input", help="JSON 文件路径，或 - 表示读取标准输入")
    listing = sub.add_parser("work", help="列出当前身份能够查看的转运")
    listing.add_argument("--stage")
    listing.add_argument("--limit", type=int)
    listing.add_argument("--after")
    pending = sub.add_parser("pending", help="查看当前身份待签认的交接")
    pending.add_argument("--after")
    pending.add_argument("--limit", type=int)
    return parser


def dispatch_cli(args):
    identity = files.read_badge(args.badge)
    client = Client(args.port, identity)
    if args.mode == "submit":
        if args.input == "-":
            raw = files.limited(sys.stdin.buffer, MAX_BODY)
        else:
            raw = files.read_path(args.input, private=False, maximum=MAX_BODY)
        return client.execute(args.action, args.request_id, parse(raw))
    if args.mode == "work":
        fields = ("stage", "after", "limit")
        action = "list-trips"
    else:
        fields = ("after", "limit")
        action = "pending-stamps"
    body = {key: getattr(args, key) for key in fields if getattr(args, key) is not None}
    return client.execute(action, "query-" + secrets.token_hex(12), body)


def main(argv=None):
    args = options().parse_args(argv)
    os.umask(0o077)
    try:
        print(compact(dispatch_cli(args)))
        return 0
    except Fault as exc:
        print(compact({"error": {"code": exc.code, "message": exc.message}}), file=sys.stderr)
        return 2
    except (OSError, UnicodeError) as exc:
        print(f"无法读取本机办理文件（{type(exc).__name__}）", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
