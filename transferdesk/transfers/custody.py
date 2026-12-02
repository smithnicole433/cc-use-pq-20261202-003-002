"""发起与确认床旁双边交接，原子变更照护责任并留存接收事实。"""

from ..contract import clash, deny, identifier, missing, obj, patient_handle
from ..credentials import proof, registry
from ..evidence import ledger, receipts
from . import dispatch, orders

CEREMONY_TTL = 180
KINDS = {"pickup": "ready", "arrival": "in_care"}


def load(cx, code):
    result = cx.execute("SELECT * FROM ceremonies WHERE code=?", (identifier(code, "交接编号"),)).fetchone()
    if result is None:
        missing()
    return result


def verify_alias(trip, value):
    if trip["patient_alias"] != patient_handle(value):
        clash("alias_mismatch", "患者代号与交接对象不符")


def configured_stage(kind):
    if not isinstance(kind, str) or kind not in KINDS:
        clash("handoff_kind", "交接阶段无效")
    return KINDS[kind]


def ready(cx, now, trip, kind):
    stage = configured_stage(kind)
    if trip["stage"] != stage:
        clash("incorrect_stage", "转运尚不能完成该阶段交接")
    if trip["suspended"]:
        clash("trip_suspended", "本转运的签认暂缓，请完成资格复核")
    if kind == "pickup" and not trip["window_start"] <= now < trip["window_end"]:
        clash("outside_pickup_window", "交接签认不在约定起运窗口内")
    current = dispatch.current_plan(cx, trip)
    if kind == "pickup" and dispatch.occupied_now(cx, trip, current):
        clash("care_already_assumed", "本组乘务人员或车辆仍在承担上一单照护")
    if dispatch.qualifications(cx, now, current):
        clash("plan_qualification_changed", "当前人员或车辆资格已变化")
    if len(dispatch.stable_acknowledgments(cx, now, current)) != 2:
        clash("crew_confirmation_missing", "需核对两名当前乘务人员的有效到岗确认")
    return current


def counterpart(cx, now, identity, trip, current, kind):
    if kind == "pickup":
        if identity.role != "ward" or identity.employer != trip["sender"]:
            deny("起运交接须由出发机构病区经办人发起")
        return current["escort"]
    if identity.role != "escort" or identity.worker != current["escort"] or identity.employer != trip["carrier"]:
        deny("到达交接须由当前随车照护人发起")
    target = registry.worker_at(cx, trip["receiver"], now)
    if not registry.active_worker(target) or not registry.current_certificate(cx, "worker", target["code"], now):
        clash("receiver_unqualified", "指定接收人没有当前资格")
    return target["code"]


def invalidate(cx, now, ceremony, reason):
    cx.execute(
        "UPDATE ceremonies SET state='void',changed_at=?,reason=? WHERE code=? AND state='open'",
        (now, reason, ceremony["code"]),
    )


def start(cx, now, identity, data):
    obj(data, required=("trip", "version", "ceremony", "kind", "patient_alias"))
    trip = orders.fetch(cx, data["trip"])
    orders.has_version(trip, data["version"])
    kind = data["kind"]
    current = ready(cx, now, trip, kind)
    other = counterpart(cx, now, identity, trip, current, kind)
    verify_alias(trip, data["patient_alias"])
    code = identifier(data["ceremony"], "交接编号")
    if cx.execute("SELECT 1 FROM ceremonies WHERE code=?", (code,)).fetchone():
        clash("ceremony_exists", "此交接编号已使用")
    earlier = cx.execute(
        "SELECT * FROM ceremonies WHERE trip=? AND state='open'",
        (trip["code"],),
    ).fetchone()
    if earlier:
        if earlier["expires_at"] > now:
            clash("ceremony_in_progress", "本转运有进行中的交接")
        invalidate(cx, now, earlier, "expired")
    certificate = registry.held_certificate(cx, "worker", identity.certificate, identity.worker, now)
    badge = proof.credential_state(cx, now, identity.badge)
    expiry = min(now + CEREMONY_TTL, certificate["finish"], badge["valid_until"])
    if kind == "pickup":
        expiry = min(expiry, trip["window_end"])
    cx.execute(
        """INSERT INTO ceremonies(code,trip,plan,stage,trip_version,starter,starter_org,starter_epoch,
                          starter_badge,starter_certificate,counterpart,started_at,expires_at,state,changed_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'open',?)""",
        (code, trip["code"], current["code"], kind, trip["version"], identity.worker, identity.employer,
         identity.credential_epoch, identity.badge, identity.certificate, other, now, expiry, now),
    )
    ledger.append(cx, now, "custody_opened", identity.worker, code, trip=trip["code"],
                  audience=parties(trip, kind), facts={"kind": kind, "counterpart": other, "expires_at": expiry})
    return {"trip": trip["code"], "ceremony": code, "kind": kind, "counterpart": other, "expires_at": expiry}


def parties(trip, kind):
    if kind == "pickup":
        return trip["sender"], trip["carrier"]
    return trip["carrier"], trip["destination"], trip["sender"]


def validate_counterpart(identity, ceremony, trip, current):
    if identity.worker != ceremony["counterpart"] or identity.worker == ceremony["starter"]:
        deny("只能由指定接收角色确认交接")
    if ceremony["stage"] == "pickup":
        if identity.role != "escort" or identity.worker != current["escort"] or identity.employer != trip["carrier"]:
            deny()
    elif identity.role != "receiver" or identity.worker != trip["receiver"] or identity.employer != trip["destination"]:
        deny()


def finish(cx, now, identity, data):
    obj(data, required=("ceremony", "patient_alias"))
    ceremony = load(cx, data["ceremony"])
    trip = orders.fetch(cx, ceremony["trip"])
    if identity.worker != ceremony["counterpart"]:
        deny("只能由指定接收角色确认交接")
    if ceremony["state"] != "open":
        clash("ceremony_ended", "交接已完成或作废")
    if not ceremony["started_at"] <= now < ceremony["expires_at"]:
        clash("ceremony_expired", "交接已超过签认期限")
    orders.has_version(trip, ceremony["trip_version"])
    kind = ceremony["stage"]
    current = ready(cx, now, trip, kind)
    if ceremony["plan"] != current["code"]:
        clash("plan_changed", "派遣版本已改变")
    validate_counterpart(identity, ceremony, trip, current)
    verify_alias(trip, data["patient_alias"])
    live = proof.stamp_live(cx, now, ceremony["starter_badge"], ceremony["starter"],
                            ceremony["starter_epoch"], ceremony["starter_certificate"])
    if not live:
        clash("starter_proof_changed", "发起时使用的身份凭据已经无效")
    stage = "in_care" if kind == "pickup" else "delivered"
    holder = trip["carrier"] if kind == "pickup" else trip["destination"]
    row = receipts.record(cx, now, ceremony, trip, identity, holder)
    cx.execute(
        """UPDATE trips SET stage=?,custody_org=?,custody_worker=?,changed_at=?,version=version+1
           WHERE code=? AND version=?""",
        (stage, holder, identity.worker, now, trip["code"], trip["version"]),
    )
    cx.execute("UPDATE ceremonies SET state='completed',changed_at=? WHERE code=?", (now, ceremony["code"]))
    if kind == "arrival":
        orders.close_assignment(cx, now, trip, "delivered")
    ledger.append(cx, now, "custody_transferred", identity.worker, ceremony["code"], trip=trip["code"],
                  audience=parties(trip, kind), facts={"kind": kind, "receipt": row["seq"], "to": holder})
    return receipts.render(row, identity)


def abort(cx, now, identity, data):
    obj(data, required=("ceremony",))
    ceremony = load(cx, data["ceremony"])
    if ceremony["starter"] != identity.worker:
        deny()
    trip = orders.fetch(cx, ceremony["trip"])
    if ceremony["state"] == "completed":
        clash("ceremony_ended", "不能撤回已完成的交接")
    if ceremony["state"] == "open":
        invalidate(cx, now, ceremony, "aborted")
        ledger.append(cx, now, "custody_aborted", identity.worker, ceremony["code"], trip=trip["code"],
                      audience=parties(trip, ceremony["stage"]))
    return {"ceremony": ceremony["code"], "state": "void"}
