"""登记床旁交接所需的转运对象和时间，不存放病历。"""

import json

from ..contract import clash, compact, deny, equipment, identifier, interval, missing, obj, patient_handle, revision, text
from ..credentials import registry
from ..evidence import ledger

MAX_LENGTH = 12 * 3600
MAX_LEAD = 14 * 86_400


def fetch(cx, code):
    row = cx.execute("SELECT * FROM trips WHERE code=?", (identifier(code, "转运编号"),)).fetchone()
    if row is None:
        missing()
    return row


def has_version(row, version):
    if row["version"] != revision(version):
        clash("trip_changed", "转运版本已变化")


def requester(identity, row):
    if identity.role != "planner" or identity.employer != row["sender"]:
        deny()


def participant_orgs(row):
    return row["sender"], row["carrier"], row["destination"]


def writable_plan(row):
    if row["stage"] not in {"requested", "assigned", "ready"}:
        clash("stage_locked", "起运后不得改写原转运请求")


def validate_receiver(cx, destination, name, at, until):
    person, _ = registry.operational_worker(cx, identifier(name, "接收人"), "receiver", at, until)
    if person["employer"] != destination:
        deny("接收人须属于约定的目的机构")
    return person["code"]


def schedule(data, now):
    start, end = interval(data, "window_start", "window_end", maximum=MAX_LENGTH)
    if start < now or start > now + MAX_LEAD:
        clash("invalid_window", "转运须安排在现在起十四天内")
    return start, end


def route_parties(cx, identity, destination, carrier):
    origin = registry.employer(cx, identity.employer, kinds={"facility"})
    goal = registry.employer(cx, identifier(destination, "目的机构"), kinds={"facility", "household"})
    service = registry.employer(cx, identifier(carrier, "承运机构"), kinds={"carrier"})
    if goal["code"] == origin["code"]:
        clash("same_site", "本服务办理机构间转运")
    if {origin["region"], goal["region"], service["region"]} != {origin["region"]}:
        clash("outside_region", "目的地与承运机构须处于同一服务区")
    return goal, service


def create(cx, now, identity, data):
    obj(data, required=("code", "destination", "receiver", "patient_alias", "carrier", "window_start",
                        "window_end", "equipment"))
    if identity.role != "planner":
        deny()
    code = identifier(data["code"], "转运编号")
    patient = patient_handle(data["patient_alias"])
    start, end = schedule(data, now)
    requirements = equipment(data["equipment"])
    goal, carrier = route_parties(cx, identity, data["destination"], data["carrier"])
    receiver = validate_receiver(cx, goal["code"], data["receiver"], start, end)
    if cx.execute("SELECT 1 FROM trips WHERE code=?", (code,)).fetchone():
        clash("trip_exists", "转运编号已存在")
    cx.execute(
        """INSERT INTO trips(code,sender,destination,receiver,patient_alias,carrier,window_start,
                              window_end,equipment,stage,custody_org,created_at,changed_at)
           VALUES(?,?,?,?,?,?,?,?,?,'requested',?,?,?)""",
        (code, identity.employer, goal["code"], receiver, patient, carrier["code"], start, end,
         compact(requirements), identity.employer, now, now),
    )
    ledger.append(cx, now, "trip_requested", identity.worker, code, trip=code, audience=(
        identity.employer, carrier["code"], goal["code"],
    ), facts={"equipment": requirements, "version": 1, "window_start": start, "window_end": end})
    return {"trip": code, "stage": "requested", "version": 1}


def close_assignment(cx, now, row, reason):
    current = row["current_plan"]
    if current:
        cx.execute("UPDATE plans SET closed_at=?,close_reason=? WHERE code=? AND closed_at IS NULL",
                   (now, reason, current))
    cx.execute(
        """UPDATE ceremonies SET state='void',changed_at=?,reason=? WHERE trip=? AND state='open'""",
        (now, reason, row["code"]),
    )


def amend(cx, now, identity, data):
    obj(data, required=("trip", "version", "carrier", "receiver", "window_start", "window_end", "equipment"))
    row = fetch(cx, data["trip"])
    requester(identity, row)
    has_version(row, data["version"])
    writable_plan(row)
    start, end = schedule(data, now)
    requirements = compact(equipment(data["equipment"]))
    goal, carrier = route_parties(cx, identity, row["destination"], data["carrier"])
    receiver = validate_receiver(cx, goal["code"], data["receiver"], start, end)
    current = (row["carrier"], row["receiver"], row["window_start"], row["window_end"], row["equipment"])
    replacement = (carrier["code"], receiver, start, end, requirements)
    if current == replacement:
        return {"trip": row["code"], "stage": row["stage"], "version": row["version"], "unchanged": True}
    close_assignment(cx, now, row, "request_amended")
    cx.execute(
        """UPDATE trips SET carrier=?,receiver=?,window_start=?,window_end=?,equipment=?,
               stage='requested',current_plan=NULL,version=version+1,changed_at=? WHERE code=?""",
        (*replacement, now, row["code"]),
    )
    # 前承运方只能看到原派遣已经撤回。
    if carrier["code"] != row["carrier"]:
        ledger.append(cx, now, "carrier_unassigned", identity.worker, row["code"],
                      trip=row["code"], audience=(row["carrier"],))
    ledger.append(cx, now, "request_amended", identity.worker, row["code"], trip=row["code"],
                  audience=(row["sender"], row["destination"], carrier["code"]),
                  facts={"version": row["version"] + 1})
    return {"trip": row["code"], "stage": "requested", "version": row["version"] + 1}


def cancel(cx, now, identity, data):
    obj(data, required=("trip", "version", "reason"))
    row = fetch(cx, data["trip"])
    requester(identity, row)
    has_version(row, data["version"])
    writable_plan(row)
    reason = text(data["reason"], "取消原因", 120)
    close_assignment(cx, now, row, "request_canceled")
    cx.execute(
        "UPDATE trips SET stage='canceled',version=version+1,changed_at=? WHERE code=?",
        (now, row["code"]),
    )
    ledger.append(cx, now, "trip_canceled", identity.worker, row["code"], trip=row["code"],
                  audience=participant_orgs(row), facts={"reason": reason, "version": row["version"] + 1})
    return {"trip": row["code"], "stage": "canceled", "version": row["version"] + 1}


def summary(row):
    return {
        "trip": row["code"], "sender": row["sender"], "destination": row["destination"],
        "carrier": row["carrier"], "window_start": row["window_start"], "window_end": row["window_end"],
        "equipment": json.loads(row["equipment"]), "stage": row["stage"], "version": row["version"],
        "custody_org": row["custody_org"], "suspended": bool(row["suspended"]),
        "changed_at": row["changed_at"],
    }
