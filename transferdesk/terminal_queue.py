"""暂存本机操作内容并在连接恢复后重试，保留原操作编号。"""

import argparse
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import time

from .client import Client, SignedRequest
from .contract import Fault, clash, compact, fingerprint, identifier, integer, missing, reject
from .credentials import files
from .http_gateway import MAX_BODY
from .service import COMMANDS

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    worker TEXT NOT NULL,
    action TEXT NOT NULL,
    content TEXT NOT NULL,
    digest TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    changed_at INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL CHECK (state IN ('pending', 'applied', 'refused')),
    result TEXT
);
CREATE INDEX IF NOT EXISTS pending_by_worker ON jobs(worker,state,created_at,id);
"""


def ensure_private(path):
    if not path.exists():
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
    mode = path.lstat()
    if not stat.S_ISREG(mode.st_mode) or mode.st_uid != os.getuid() or mode.st_mode & 0o077:
        reject("unsafe_queue", "本机操作队列必须是独占的普通文件")


class Queue:
    """每个编号绑定一次待发操作，服务器确认后才能结束。"""

    def __init__(self, path, clock=time.time):
        self.path = Path(path).absolute()
        self.clock = clock
        ensure_private(self.path)
        with closing(self.connect()) as cx:
            cx.executescript(SCHEMA)

    def connect(self):
        cx = sqlite3.connect(
            f"{self.path.as_uri()}?mode=rw", uri=True, isolation_level=None, timeout=2,
        )
        cx.row_factory = sqlite3.Row
        return cx

    @contextmanager
    def write(self):
        with closing(self.connect()) as cx:
            cx.execute("BEGIN IMMEDIATE")
            yield cx
            cx.commit()

    def now(self):
        return integer(int(self.clock()), "本机时间")

    def prepare(self, badge, action, request_id, document):
        if action not in COMMANDS or not COMMANDS[action].write:
            reject("queue_action", "只有转运变更操作可以加入本机队列")
        envelope = SignedRequest(action, request_id, document, badge)
        raw = compact(envelope.preflight())
        if len(raw.encode("utf-8")) > MAX_BODY - 170:
            reject("queue_input_limit", "待发命令过大")
        digest = fingerprint([badge.worker, action, document])
        stamp = self.now()
        with self.write() as cx:
            prior = cx.execute("SELECT * FROM jobs WHERE id=?", (request_id,)).fetchone()
            if prior:
                if prior["worker"] != badge.worker or prior["digest"] != digest:
                    clash("queue_duplicate", "该队列编号已用于不同的操作")
                return summary(prior)
            cx.execute(
                """INSERT INTO jobs(id,worker,action,content,digest,created_at,changed_at,state)
                   VALUES(?,?,?,?,?,?,?,'pending')""",
                (request_id, badge.worker, action, compact(document), digest, stamp, stamp),
            )
            return summary(cx.execute("SELECT * FROM jobs WHERE id=?", (request_id,)).fetchone())

    def waiting(self, badge, maximum):
        maximum = integer(maximum, "待发送项数", low=1, high=80)
        with closing(self.connect()) as cx:
            return cx.execute(
                """SELECT * FROM jobs WHERE worker=? AND state='pending'
                   ORDER BY created_at,id LIMIT ?""",
                (badge.worker, maximum),
            ).fetchall()

    def decision(self, owner, request_id, state, result):
        with self.write() as cx:
            cx.execute(
                """UPDATE jobs SET state=?,result=?,attempts=attempts+1,changed_at=?
                   WHERE id=? AND worker=? AND state='pending'""",
                (state, compact(result), self.now(), request_id, owner),
            )
            row = cx.execute("SELECT * FROM jobs WHERE id=? AND worker=?", (request_id, owner)).fetchone()
            if row is None:
                missing()
            return summary(row, include_result=True)

    def send(self, client, maximum):
        sent = []
        badge = client.badge
        for row in self.waiting(badge, maximum):
            try:
                result = client.execute(row["action"], row["id"], json.loads(row["content"]))
            except Fault as exc:
                data = {"code": exc.code, "message": exc.message}
                if exc.status >= 500 or exc.status in {401, 429}:
                    sent.append(self.decision(badge.worker, row["id"], "pending", data))
                    break
                sent.append(self.decision(badge.worker, row["id"], "refused", data))
            else:
                sent.append(self.decision(badge.worker, row["id"], "applied", result))
        return {"items": sent}

    def status(self, badge, request_id):
        request_id = identifier(request_id, "请求编号")
        with closing(self.connect()) as cx:
            row = cx.execute("SELECT * FROM jobs WHERE id=? AND worker=?", (request_id, badge.worker)).fetchone()
        if row is None:
            missing()
        return summary(row, include_result=True)

    def list(self, badge, maximum):
        maximum = integer(maximum, "页长", low=1, high=80)
        with closing(self.connect()) as cx:
            rows = cx.execute(
                "SELECT * FROM jobs WHERE worker=? ORDER BY created_at DESC,id LIMIT ?",
                (badge.worker, maximum),
            ).fetchall()
        return {"items": [summary(row) for row in rows]}


def summary(row, include_result=False):
    result = {key: row[key] for key in ("id", "action", "created_at", "changed_at", "attempts", "state")}
    if include_result:
        result["result"] = json.loads(row["result"]) if row["result"] is not None else None
    return result


def parser():
    root = argparse.ArgumentParser(description="保存或重试本机待发送操作")
    root.add_argument("--badge", required=True, type=Path)
    root.add_argument("--queue", required=True, type=Path)
    root.add_argument("--port", type=int, default=8061)
    modes = root.add_subparsers(dest="mode", required=True)
    add = modes.add_parser("prepare", help="保存操作，暂不发送")
    add.add_argument("action")
    add.add_argument("request_id")
    add.add_argument("document", type=Path)
    send = modes.add_parser("send", help="发送当前人员待处理操作")
    send.add_argument("--limit", type=int, default=15)
    listing = modes.add_parser("list", help="列出本机队列的近期记录")
    listing.add_argument("--limit", type=int, default=30)
    status = modes.add_parser("status", help="查看指定操作保存的结果")
    status.add_argument("request_id")
    return root


def execute(args):
    badge = files.read_badge(args.badge)
    queue = Queue(args.queue)
    if args.mode == "send":
        return queue.send(Client(args.port, badge), args.limit)
    if args.mode == "prepare":
        from .contract import parse
        raw = files.read_path(args.document, private=True, maximum=MAX_BODY)
        return queue.prepare(badge, args.action, args.request_id, parse(raw))
    if args.mode == "list":
        return queue.list(badge, args.limit)
    return queue.status(badge, args.request_id)


def main(argv=None):
    args = parser().parse_args(argv)
    os.umask(0o077)
    try:
        print(compact(execute(args)))
        return 0
    except Fault as exc:
        print(compact({"error": {"code": exc.code, "message": exc.message}}), file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error) as exc:
        print(f"本机操作队列异常（{type(exc).__name__}）", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
