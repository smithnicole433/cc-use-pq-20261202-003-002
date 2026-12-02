"""在资格和名册变化后判定可继续办理的责任范围。"""

from ..contract import clash, deny, identifier, obj, revision
from ..credentials import proof, registry
from ..evidence import ledger
from . import custody, dispatch, orders


def mark(cx, now, trip, first_reason, actor):
    reason = first_reason
    if trip["stage"] == "in_care":
        if trip["suspended"] and trip["suspend_reason"] == reason:
            return False
        stage = "in_care"
        suspended = 1
        # 照护未转交时，保留资源预留，禁止其他转运领取。
    elif trip["stage"] in {"ready", "assigned"}:
        stage = "requested"
        suspended = 0
        orders.close_assignment(cx, now, trip, reason)
    else:
        return False
    cx.execute(
        """UPDATE trips SET stage=?,suspended=?,suspend_reason=?,changed_at=?,version=version+1,
                  current_plan=CASE WHEN ?='requested' THEN NULL ELSE current_plan END
           WHERE code=?""",
        (stage, suspended, reason, now, stage, trip["code"]),
    )
    cx.execute(
        """UPDATE ceremonies SET state='void',changed_at=?,reason=?
           WHERE trip=? AND state='open'""",
        (now, reason, trip["code"]),
    )
    ledger.append(cx, now, "qualification_hold" if suspended else "plan_released", actor, trip["code"],
                  trip=trip["code"], audience=orders.participant_orgs(trip),
                  facts={"reason": reason, "stage": stage, "version": trip["version"] + 1})
    return True


def affected_rows(cx, kind, code):
    conditions = {
        "worker": "(p.driver=? OR p.escort=? OR t.receiver=?)",
        "vehicle": "(p.vehicle=?)",
        "employer": "(t.sender=? OR t.carrier=? OR t.destination=?)",
    }
    placeholders = {"worker": 3, "vehicle": 1, "employer": 3}
    if kind not in conditions:
        raise ValueError("未定义资格影响对象")
    return cx.execute(
        f"""SELECT t.* FROM trips t JOIN plans p ON t.current_plan=p.code
            WHERE t.stage IN ('assigned','ready','in_care') AND {conditions[kind]}
            ORDER BY t.code""",
        (code,) * placeholders[kind],
    ).fetchall()


def revoke_impact(cx, now, kind, code, reason):
    changed = []
    for trip in affected_rows(cx, kind, code):
        if mark(cx, now, trip, reason, "registry"):
            changed.append(trip["code"])
    if kind == "worker":
        cx.execute(
            """UPDATE ceremonies SET state='void',changed_at=?,reason=?
               WHERE state='open' AND (starter=? OR counterpart=?)""",
            (now, reason, code, code),
        )
    return changed


def retire_badge(cx, now, badge):
    outcome = proof.retire(cx, now, badge)
    if not outcome["changed"]:
        return outcome | {"interrupted_stamps": 0, "affected_trips": []}
    closed = cx.execute(
        """UPDATE ceremonies SET state='void',changed_at=?,reason='badge_retired'
           WHERE starter_badge=? AND state='open'""",
        (now, badge),
    ).rowcount
    affected = cx.execute(
        """SELECT t.* FROM trips t JOIN acknowledgments a ON t.current_plan=a.plan
           WHERE a.badge=? AND t.stage IN ('assigned','ready','in_care') ORDER BY t.code""",
        (badge,),
    ).fetchall()
    changed = []
    for trip in affected:
        if mark(cx, now, trip, "crew_badge_retired", "registry"):
            changed.append(trip["code"])
    return outcome | {"interrupted_stamps": closed, "affected_trips": changed}


def current_problem(cx, now, trip):
    current = dispatch.current_plan(cx, trip)
    for org in orders.participant_orgs(trip):
        if not registry.employer(cx, org, active=False)["active"]:
            return "employer_inactive"
    if trip["stage"] != "in_care" and now >= trip["window_end"]:
        return "pickup_window_ended"
    requested_receiver = registry.worker_at(cx, trip["receiver"], now)
    if not registry.active_worker(requested_receiver):
        return "receiver_unqualified"
    if now >= trip["window_start"] and not registry.current_certificate(cx, "worker", trip["receiver"], now):
        return "receiver_unqualified"
    if now < trip["window_start"]:
        # 已签发证书可能在计划开始时才正式有效。
        return None
    reason = dispatch.qualifications(cx, now, current)
    if reason:
        return reason
    if trip["stage"] != "assigned" and len(dispatch.stable_acknowledgments(cx, now, current)) != 2:
        return "crew_confirmation_stale"
    return None


def inspect_trip(cx, now, identity, data):
    obj(data, required=("trip", "version"))
    row = orders.fetch(cx, data["trip"])
    if not ((identity.employer == row["carrier"] and identity.role == "dispatcher")
            or (identity.employer == row["sender"] and identity.role == "planner")):
        deny()
    orders.has_version(row, data["version"])
    if row["stage"] not in {"assigned", "ready", "in_care"}:
        clash("no_active_plan", "当前阶段没有可复核的派遣")
    reason = current_problem(cx, now, row)
    if reason and row["suspend_reason"] != "awaiting_crew":
        mark(cx, now, row, reason, identity.worker)
    row = orders.fetch(cx, row["code"])
    return orders.summary(row) | {"detected_problem": reason, "suspend_reason": row["suspend_reason"]}


def withdraw_qualification(cx, now, kind, revoked):
    reason = f"{kind}_certificate_withdrawn"
    holder = revoked["holder"]
    certificate = revoked["certificate"]
    changed = []
    for trip in affected_rows(cx, kind, holder):
        current = dispatch.current_plan(cx, trip)
        references = {"vehicle": ("vehicle_certificate",), "worker": ("driver_certificate", "escort_certificate")}
        bound = any(current[field] == certificate for field in references[kind])
        if kind == "worker" and trip["receiver"] == holder and not bound:
            row = registry.find(cx, "worker_certificates", certificate)
            at = now if trip["stage"] == "in_care" else max(now, trip["window_start"])
            bound = row["start"] <= at < row["finish"] and not registry.current_certificate(cx, "worker", holder, at)
        if bound and mark(cx, now, trip, reason, "registry"):
            changed.append(trip["code"])
    if kind == "worker":
        cx.execute(
            """UPDATE ceremonies SET state='void',changed_at=?,reason=?
               WHERE state='open' AND starter_certificate=?""",
            (now, reason, certificate),
        )
    return changed


def release(cx, now, identity, data):
    obj(data, required=("trip", "plan", "version", "reason"))
    trip = orders.fetch(cx, data["trip"])
    dispatch.assigned_dispatcher(identity, trip)
    orders.has_version(trip, data["version"])
    current = dispatch.current_plan(cx, trip)
    if current["code"] != identifier(data["plan"], "派遣编号"):
        clash("plan_changed", "只能撤回当前派遣")
    if trip["stage"] not in {"assigned", "ready"}:
        clash("custody_retained", "已承接照护的转运不能通过撤回派遣释放资源")
    from ..contract import selection
    code = selection(data["reason"], {"crew_unavailable", "vehicle_not_present", "schedule_conflict"}, "撤回类型")
    mark(cx, now, trip, code, identity.worker)
    return orders.summary(orders.fetch(cx, trip["code"]))


def sweep(cx, now, data):
    from ..contract import integer
    obj(data, optional=("after", "limit"))
    after = identifier(data["after"], "游标") if "after" in data else ""
    count = integer(data.get("limit", 40), "每次复核量", low=1, high=80)
    active = cx.execute(
        """SELECT * FROM trips WHERE code>? AND stage IN ('assigned', 'ready', 'in_care')
           ORDER BY code LIMIT ?""",
        (after, count + 1),
    ).fetchall()
    actions = []
    for trip in active[:count]:
        reason = current_problem(cx, now, trip)
        if not reason:
            continue
        if trip["suspend_reason"] == "awaiting_crew" and reason == "crew_confirmation_stale":
            continue
        changed = mark(cx, now, trip, reason, "registry")
        changed_row = orders.fetch(cx, trip["code"])
        actions.append({
            "trip": trip["code"], "reason": reason, "changed": changed,
            "stage": changed_row["stage"], "custody_org": changed_row["custody_org"],
        })
    return {"checked": min(count, len(active)), "actions": actions,
            "next_after": active[count - 1]["code"] if len(active) > count else None}
