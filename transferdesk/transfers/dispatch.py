"""派遣资源独占、资格锁定和乘务人员确认。"""

import json

from ..contract import clash, deny, identifier, missing, obj
from ..credentials import proof, registry
from ..evidence import ledger
from . import orders


def plan(cx, code):
    loaded = cx.execute("SELECT * FROM plans WHERE code=?", (code,)).fetchone()
    if loaded is None:
        missing()
    return loaded


def current_plan(cx, trip):
    code = trip["current_plan"]
    if not code:
        clash("no_plan", "当前没有派遣")
    found = plan(cx, code)
    if found["closed_at"] is not None:
        clash("plan_closed", "该派遣已结束")
    return found


def assigned_dispatcher(identity, trip):
    if identity.role != "dispatcher" or identity.employer != trip["carrier"]:
        deny()


def overlaps(cx, trip, worker_driver, worker_escort, vehicle):
    return cx.execute(
        """SELECT t.code FROM plans p JOIN trips t ON t.current_plan=p.code
           WHERE p.closed_at IS NULL AND t.code<>?
             AND (
                 (t.window_start<? AND t.window_end>?)
                 OR t.stage='in_care'
             )
             AND (p.driver=? OR p.escort=? OR p.vehicle=?) LIMIT 1""",
        (trip["code"], trip["window_end"], trip["window_start"], worker_driver, worker_escort, vehicle),
    ).fetchone() is not None


def resources_for(cx, trip, now, driver, escort, vehicle, *, refresh=False):
    expected = trip["carrier"]
    if not now < trip["window_end"] and not refresh:
        clash("trip_window_ended", "计划窗口已经结束")
    at = now if refresh else max(now, trip["window_start"])
    stop = max(at + 1, trip["window_end"])
    first, first_cert = registry.operational_worker(cx, driver, "driver", at, stop)
    second, second_cert = registry.operational_worker(cx, escort, "escort", at, stop)
    if first["employer"] != expected or second["employer"] != expected or driver == escort:
        deny("两名派遣人员须是本机构的不同岗位成员")
    unit, unit_cert = registry.operational_vehicle(
        cx, vehicle, expected, at, stop, json.loads(trip["equipment"]),
    )
    if overlaps(cx, trip, driver, escort, vehicle):
        clash("resource_reserved", "人员或车辆已有重叠派遣或正在照护")
    return first, first_cert, second, second_cert, unit, unit_cert


def create_plan(cx, now, identity, trip, code, names, *, refresh):
    driver, drive_cert, escort, escort_cert, vehicle, vehicle_cert = resources_for(
        cx, trip, now, *names, refresh=refresh,
    )
    if cx.execute("SELECT 1 FROM plans WHERE code=?", (code,)).fetchone():
        clash("plan_exists", "派遣编号已存在")
    orders.close_assignment(cx, now, trip, "qualifications_refreshed" if refresh else "reassigned")
    cx.execute(
        """INSERT INTO plans(code,trip,dispatcher,driver,driver_certificate,driver_epoch,
                             escort,escort_certificate,escort_epoch,vehicle,vehicle_certificate,vehicle_epoch,issued_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (code, trip["code"], identity.worker, driver["code"], drive_cert["code"], driver["epoch"],
         escort["code"], escort_cert["code"], escort["epoch"], vehicle["code"], vehicle_cert["code"],
         vehicle["epoch"], now),
    )
    next_stage = "in_care" if refresh else "assigned"
    cx.execute(
        """UPDATE trips SET current_plan=?,stage=?,version=version+1,changed_at=?,
                  suspended=?,suspend_reason=? WHERE code=?""",
        (code, next_stage, now, int(refresh), "awaiting_crew" if refresh else None, trip["code"]),
    )
    ledger.append(cx, now, "plan_refreshed" if refresh else "plan_assigned", identity.worker, code,
                  trip=trip["code"], audience=orders.participant_orgs(trip),
                  facts={"vehicle": vehicle["code"], "version": trip["version"] + 1})
    return {"trip": trip["code"], "plan": code, "stage": next_stage, "version": trip["version"] + 1}


def assign(cx, now, identity, data):
    obj(data, required=("trip", "version", "plan", "driver", "escort", "vehicle"))
    trip = orders.fetch(cx, data["trip"])
    assigned_dispatcher(identity, trip)
    orders.has_version(trip, data["version"])
    orders.writable_plan(trip)
    names = tuple(identifier(data[key], "派遣资源编号") for key in ("driver", "escort", "vehicle"))
    return create_plan(cx, now, identity, trip, identifier(data["plan"], "派遣编号"), names, refresh=False)


def refresh_in_care(cx, now, identity, data):
    obj(data, required=("trip", "version", "plan"))
    trip = orders.fetch(cx, data["trip"])
    assigned_dispatcher(identity, trip)
    orders.has_version(trip, data["version"])
    if trip["stage"] != "in_care":
        clash("no_custody", "此操作仅适用于已由承运方照护的转运")
    for code in orders.participant_orgs(trip):
        registry.employer(cx, code)
    orders.validate_receiver(cx, trip["destination"], trip["receiver"], now, max(now + 1, trip["window_end"]))
    prior = current_plan(cx, trip)
    names = tuple(prior[key] for key in ("driver", "escort", "vehicle"))
    return create_plan(cx, now, identity, trip, identifier(data["plan"], "派遣编号"), names, refresh=True)


def credential_matches(cx, at, plan_row, key):
    person = registry.worker_at(cx, plan_row[key], at)
    return bool(
        registry.active_worker(person) and person["role"] == key and person["epoch"] == plan_row[f"{key}_epoch"]
        and registry.held_certificate(cx, "worker", plan_row[f"{key}_certificate"], person["code"], at)
    )


def qualifications(cx, now, current):
    for role in ("driver", "escort"):
        if not credential_matches(cx, now, current, role):
            return f"{role}_eligibility_changed"
    vehicle = registry.find(cx, "vehicles", current["vehicle"])
    if not vehicle["enabled"] or vehicle["epoch"] != current["vehicle_epoch"]:
        return "vehicle_eligibility_changed"
    if not registry.held_certificate(cx, "vehicle", current["vehicle_certificate"], current["vehicle"], now):
        return "vehicle_eligibility_changed"
    return None


def stable_acknowledgments(cx, now, current):
    rows = cx.execute(
        "SELECT * FROM acknowledgments WHERE plan=? ORDER BY worker",
        (current["code"],),
    ).fetchall()
    names = {current["driver"]: current["driver_epoch"], current["escort"]: current["escort_epoch"]}
    return [row for row in rows if row["worker"] in names and proof.stamp_live(
        cx, now, row["badge"], row["worker"], names[row["worker"]], row["certificate"],
    )]


def affirm(cx, now, identity, data):
    obj(data, required=("trip", "plan"))
    trip = orders.fetch(cx, data["trip"])
    current = current_plan(cx, trip)
    if current["code"] != identifier(data["plan"], "派遣编号"):
        clash("plan_changed", "派遣编号已变更")
    if identity.role not in {"driver", "escort"} or current[identity.role] != identity.worker:
        deny()
    reason = qualifications(cx, now, current)
    if reason or identity.certificate != current[f"{identity.role}_certificate"]:
        clash("plan_qualification_changed", "派遣资格已变化，请联系调度重新核验")
    if trip["stage"] not in {"assigned", "ready", "in_care"}:
        clash("stage_locked", "当前阶段不能确认到岗")
    already = next(
        (row for row in stable_acknowledgments(cx, now, current) if row["worker"] == identity.worker), None,
    )
    if already is None:
        cx.execute(
            """INSERT INTO acknowledgments(plan,worker,certificate,badge,affirmed_at)
               VALUES(?,?,?,?,?) ON CONFLICT(plan,worker) DO UPDATE
               SET certificate=excluded.certificate,badge=excluded.badge,affirmed_at=excluded.affirmed_at""",
            (current["code"], identity.worker, identity.certificate, identity.badge, now),
        )
        ledger.append(cx, now, "crew_affirmed", identity.worker, current["code"], trip=trip["code"],
                      audience=(trip["sender"], trip["carrier"]), facts={"role": identity.role})
    count = len(stable_acknowledgments(cx, now, current))
    if count == 2 and (trip["stage"] == "assigned" or trip["suspend_reason"] == "awaiting_crew"):
        next_stage = "ready" if trip["stage"] == "assigned" else "in_care"
        cx.execute(
            """UPDATE trips SET stage=?,suspended=0,suspend_reason=NULL,version=version+1,changed_at=?
               WHERE code=?""",
            (next_stage, now, trip["code"]),
        )
        ledger.append(cx, now, "crew_ready", identity.worker, current["code"], trip=trip["code"],
                      audience=orders.participant_orgs(trip), facts={"version": trip["version"] + 1})
    row = orders.fetch(cx, trip["code"])
    return {"trip": row["code"], "plan": current["code"], "stage": row["stage"],
            "version": row["version"], "valid_confirmations": count, "suspended": bool(row["suspended"])}


def occupied_now(cx, trip, current):
    other = cx.execute(
        """SELECT t.code FROM trips t JOIN plans p ON p.code=t.current_plan
           WHERE t.code<>? AND t.stage='in_care'
             AND (p.driver=? OR p.escort=? OR p.vehicle=?)
           ORDER BY t.code LIMIT 1""",
        (trip["code"], current["driver"], current["escort"], current["vehicle"]),
    ).fetchone()
    return other is not None
