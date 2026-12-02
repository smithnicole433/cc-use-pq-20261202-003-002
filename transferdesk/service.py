"""将设备证明、命令幂等与岗位业务写入同一事务。"""

from dataclasses import dataclass
import json
import time

from .contract import Fault, clash, fingerprint, identifier, integer, obj, reject, unauthenticated
from .credentials import proof, registry, report
from .evidence import integrity, views
from .transfers import custody, dispatch, orders, oversight, rebooking


@dataclass(frozen=True)
class Command:
    operation: object
    write: bool = True


COMMANDS = {
    "request-trip": Command(orders.create),
    "amend-trip": Command(orders.amend),
    "cancel-trip": Command(orders.cancel),
    "assign-crew": Command(dispatch.assign),
    "release-crew": Command(oversight.release),
    "acknowledge": Command(dispatch.affirm),
    "refresh-crew": Command(dispatch.refresh_in_care),
    "open-custody": Command(custody.start),
    "confirm-custody": Command(custody.finish),
    "abort-custody": Command(custody.abort),
    "propose-receiver-change": Command(rebooking.propose),
    "confirm-receiver-change": Command(rebooking.confirm),
    "accept-receiver-change": Command(rebooking.accept),
    "withdraw-receiver-change": Command(rebooking.withdraw),
    "review-trip": Command(oversight.inspect_trip),
    "view-trip": Command(views.inspect_trip, write=False),
    "list-trips": Command(views.list_trips, write=False),
    "list-receipts": Command(views.list_receipts, write=False),
    "pending-stamps": Command(views.pending, write=False),
    "view-receiver-change": Command(rebooking.view, write=False),
    "list-receiver-changes": Command(rebooking.listing, write=False),
    "view-audit": Command(views.view_audit, write=False),
}


def command_parts(request, extras):
    obj(request, required=("action", "request", "body", "badge", *extras))
    purpose = identifier(request["action"], "操作")
    command = COMMANDS.get(purpose)
    if command is None:
        reject("unsupported_action", "未知转运操作")
    request_id = identifier(request["request"], "请求编号")
    body = request["body"]
    if not isinstance(body, dict):
        reject("invalid_fields", "操作正文须为对象")
    digest = fingerprint({"action": purpose, "request": request_id, "body": body})
    return purpose, request_id, digest, body, command


class Gateway:
    """业务失败保留认证一致性，不留下部分交接。"""

    def __init__(self, database, master, clock=time.time):
        if not isinstance(master, bytes) or len(master) != 32:
            raise ValueError("服务主密钥必须为 32 字节")
        self.database, self.master, self.clock = database, master, clock

    def now(self):
        return integer(int(self.clock()), "服务时间")

    def request_challenge(self, request):
        purpose, _, digest, _, _ = command_parts(request, ())
        with self.database.transaction(write=True) as cx:
            return proof.request(cx, self.now(), request["badge"], purpose, digest)

    def command(self, request):
        purpose, request_id, digest, body, operation = command_parts(request, ("challenge", "response"))
        issue = None
        with self.database.transaction(write=True) as cx:
            now = self.now()
            actor = proof.finish(
                cx, now, self.master, request["badge"], request["challenge"], request["response"], purpose, digest,
            )
            if actor is not None:
                cx.execute("SAVEPOINT business")
                try:
                    result = self.apply(cx, now, actor, operation, request_id, digest, body)
                except Fault as exc:
                    cx.execute("ROLLBACK TO business")
                    issue = exc
                finally:
                    cx.execute("RELEASE business")
        if actor is None:
            unauthenticated()
        if issue is not None:
            raise issue
        return result

    @staticmethod
    def apply(cx, now, actor, command, request_id, digest, body):
        if not command.write:
            return command.operation(cx, now, actor, body)
        previous = cx.execute(
            "SELECT digest,result FROM actions WHERE worker=? AND identifier=?", (actor.worker, request_id),
        ).fetchone()
        if previous is not None:
            if previous["digest"] != digest:
                clash("request_reused", "请求编号已用于其他内容")
            return json.loads(previous["result"])
        result = command.operation(cx, now, actor, body)
        cx.execute(
            "INSERT INTO actions(worker,identifier,digest,result,decided_at) VALUES(?,?,?,?,?)",
            (actor.worker, request_id, digest, json.dumps(result, ensure_ascii=False, allow_nan=False), now),
        )
        return result

    def import_roster(self, manifest):
        with self.database.transaction(write=True) as cx:
            return registry.import_roster(cx, self.now(), manifest)

    def issue_badge(self, request, *, save=None):
        with self.database.transaction(write=True) as cx:
            bundle = proof.provision(cx, self.now(), self.master, request)
            if save is not None:
                save(bundle)
            return bundle

    def retire_badge(self, badge):
        with self.database.transaction(write=True) as cx:
            return oversight.retire_badge(cx, self.now(), badge)

    def enable(self, kind, code, enabled):
        with self.database.transaction(write=True) as cx:
            now = self.now()
            decision = registry.set_enabled(cx, now, kind, code, enabled)
            affected = []
            if decision["changed"] and not enabled:
                affected = oversight.revoke_impact(cx, now, kind, code, f"{kind}_inactive")
            return decision | {"affected_trips": affected}

    def withdraw(self, kind, code):
        with self.database.transaction(write=True) as cx:
            now = self.now()
            result = registry.withdraw_certificate(cx, now, kind, code)
            if not result["changed"]:
                return result | {"affected_trips": []}
            return result | {"affected_trips": oversight.withdraw_qualification(cx, now, kind, result)}

    def inspect(self):
        with self.database.transaction() as cx:
            return integrity.inspect(cx)

    def expire_challenges(self):
        with self.database.transaction(write=True) as cx:
            return proof.expire(cx, self.now())

    def roster_report(self, request):
        with self.database.transaction() as cx:
            return report.report(cx, self.now(), request)

    def qualifications_history(self, request):
        with self.database.transaction() as cx:
            return report.history(cx, self.now(), request)

    def sweep(self, request):
        with self.database.transaction(write=True) as cx:
            return oversight.sweep(cx, self.now(), request)
