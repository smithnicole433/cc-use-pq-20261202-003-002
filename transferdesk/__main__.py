"""登记与运行本地转运身份服务。"""

import argparse
import logging
import os
from pathlib import Path
import sqlite3
import sys

from . import demonstration
from .contract import Fault, compact, integer, parse, reject
from .credentials import files
from .database import Database
from .http_gateway import Server
from .service import Gateway


def arguments():
    parser = argparse.ArgumentParser(description="非急救转运身份交接")
    parser.add_argument("--db", type=Path, default=Path("transferdesk.sqlite3"))
    parser.add_argument("--master", type=Path, default=Path("transferdesk.master"))
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("initialize", help="初始化本机数据库")
    modes.add_parser("create-master", help="生成仅登记服务可读的主密钥")
    registry = modes.add_parser("import-roster", help="导入机构、人员和证书数据")
    registry.add_argument("manifest", type=Path)
    issue = modes.add_parser("issue-badge", help="给实名岗位签发设备文件")
    issue.add_argument("worker")
    issue.add_argument("badge")
    issue.add_argument("valid_until", type=int)
    issue.add_argument("output", type=Path)
    retire = modes.add_parser("retire-badge", help="停止使用丢失或注销的设备文件")
    retire.add_argument("badge")
    status = modes.add_parser("status", help="启用或停用名册对象")
    status.add_argument("kind", choices=("employer", "worker", "vehicle"))
    status.add_argument("code")
    status.add_argument("value", choices=("enable", "disable"))
    withdraw = modes.add_parser("withdraw-cert", help="撤销已登记的资格")
    withdraw.add_argument("kind", choices=("worker", "vehicle"))
    withdraw.add_argument("code")
    serve = modes.add_parser("serve", help="监听本机回环接口")
    serve.add_argument("--port", default=8061, type=int)
    for name, usage in (
        ("roster-report", "显示机构在指定时间的资格和预约占用"),
        ("qualification-history", "显示人员或车辆的资格历史"),
        ("review-active", "分页复核当前派遣资格和照护状态"),
    ):
        view = modes.add_parser(name, help=usage)
        view.add_argument("document", type=Path)
    modes.add_parser("inspect", help="对账业务记录与审计链")
    modes.add_parser("clear-challenges", help="清理保留期已过的临时挑战")
    modes.add_parser("demo", help="运行合成转运及资格暂停恢复演示")
    return parser


def issue_to_file(service, args):
    stored = None

    def save(bundle):
        nonlocal stored
        stored = files.save_badge(args.output, bundle)

    request = {"code": args.badge, "worker": args.worker, "valid_until": args.valid_until}
    try:
        service.issue_badge(request, save=save)
    except BaseException:
        if stored is not None:
            stored.unlink(missing_ok=True)
        raise
    return {"badge": args.badge, "worker": args.worker, "output": str(stored)}


def serve(service, port):
    integer(port, "端口", high=65_535)
    if not service.inspect()["ok"]:
        reject("integrity_failed", "数据库与审计记录需要离线复核")
    with Server(port, service) as listener:
        print(f"转运服务监听 http://127.0.0.1:{listener.server_port}", file=sys.stderr, flush=True)
        listener.serve_forever()


def run(args):
    if args.mode == "create-master":
        return {"path": str(files.create_master(args.master))}
    if args.mode == "demo":
        return demonstration.run()
    database = Database(args.db)
    if args.mode == "initialize":
        database.initialize()
        return {"database": str(database.path)}
    service = Gateway(database, files.load_master(args.master))
    if args.mode == "import-roster":
        return service.import_roster(parse(files.read_path(args.manifest, private=True)))
    if args.mode == "issue-badge":
        return issue_to_file(service, args)
    if args.mode == "retire-badge":
        return service.retire_badge(args.badge)
    if args.mode == "status":
        return service.enable(args.kind, args.code, args.value == "enable")
    if args.mode == "withdraw-cert":
        return service.withdraw(args.kind, args.code)
    if args.mode == "serve":
        return serve(service, args.port)
    if args.mode in {"roster-report", "qualification-history", "review-active"}:
        operation = {
            "roster-report": service.roster_report,
            "qualification-history": service.qualifications_history,
            "review-active": service.sweep,
        }[args.mode]
        return operation(parse(files.read_path(args.document, private=True)))
    if args.mode == "inspect":
        return service.inspect()
    if args.mode == "clear-challenges":
        return service.expire_challenges()
    raise RuntimeError("未知本机指令")


def main(argv=None):
    args = arguments().parse_args(argv)
    os.umask(0o077)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    try:
        result = run(args)
        if result is not None:
            print(compact(result))
        return 3 if args.mode == "inspect" and not result["ok"] else 0
    except Fault as exc:
        print(compact({"error": {"code": exc.code, "message": exc.message}}), file=sys.stderr)
        return 2
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        print(f"服务操作失败（{type(exc).__name__}）", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
