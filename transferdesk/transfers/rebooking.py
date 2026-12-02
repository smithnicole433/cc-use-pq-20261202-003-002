"""在途接收改约：现任接收人、预约人与候选接收人三方确认后换绑接收关系。"""

from ..contract import clash, deny, identifier, integer, missing, obj
from ..credentials import registry
from ..evidence import ledger
from . import orders

CHANGE_TTL = 900
OPEN_STATES = ("proposed", "confirmed")


def load(cx, code):
    row = cx.execute(
        "SELECT * FROM receiver_changes WHERE code=?", (identifier(code, "改约编号"),),
    ).fetchone()
    if row is None:
        missing()
    return row


def ongoing(cx, trip_code):
    return cx.execute(
        "SELECT * FROM receiver_changes WHERE trip=? AND state IN ('proposed','confirmed')",
        (trip_code,),
    ).fetchone()


def in_transit(trip):
    if trip["stage"] != "in_care":
        clash("not_in_transit", "仅在承运方照护途中可以改约接收人")


def retire_stale(cx, now, change):
    cx.execute(
        """UPDATE receiver_changes SET state='expired',decided_at=?
           WHERE code=? AND state IN ('proposed','confirmed')""",
        (now, change["code"]),
    )


def active(cx, now, change):
    if change["state"] not in OPEN_STATES:
        clash("change_ended", "改约已生效、撤回或过期")
    if change["expires_at"] <= now:
        retire_stale(cx, now, change)
        clash("change_expired", "改约已超过确认期限")


def target(change, trip, data):
    if change["trip"] != trip["code"]:
        clash("change_mismatch", "改约编号不属于该行程")
    if change["candidate"] != identifier(data["candidate"], "候选接收人"):
        clash("change_mismatch", "操作针对的候选接收人与改约不符")


def candidate_at_destination(cx, now, trip, name):
    person = registry.worker_at(cx, identifier(name, "候选接收人"), now)
    if not registry.active_worker(person) or person["role"] != "receiver":
        deny("候选接收人岗位或登记状态无法承担接收")
    if person["employer"] != trip["destination"]:
        deny("候选接收人须属于同一目的机构")
    return person


def propose(cx, now, identity, data):
    obj(data, required=("trip", "change", "candidate"))
    trip = orders.fetch(cx, data["trip"])
    if (identity.role != "receiver" or identity.worker != trip["receiver"]
            or identity.employer != trip["destination"]):
        deny("只能由本行程当前指定接收人提出改约")
    in_transit(trip)
    candidate = candidate_at_destination(cx, now, trip, data["candidate"])
    if candidate["code"] == identity.worker:
        clash("same_receiver", "候选接收人须不同于当前接收人")
    code = identifier(data["change"], "改约编号")
    if cx.execute("SELECT 1 FROM receiver_changes WHERE code=?", (code,)).fetchone():
        clash("change_exists", "改约编号已使用")
    prior = ongoing(cx, trip["code"])
    if prior is not None:
        if prior["expires_at"] > now:
            clash("change_in_progress", "本转运已有进行中的接收改约")
        retire_stale(cx, now, prior)
    expiry = now + CHANGE_TTL
    cx.execute(
        """INSERT INTO receiver_changes(code,trip,proposer,candidate,state,proposed_at,expires_at)
           VALUES(?,?,?,?,'proposed',?,?)""",
        (code, trip["code"], identity.worker, candidate["code"], now, expiry),
    )
    ledger.append(cx, now, "receiver_change_proposed", identity.worker, code, trip=trip["code"],
                  audience=orders.participant_orgs(trip),
                  facts={"candidate": candidate["code"], "expires_at": expiry,
                         "version": trip["version"]})
    return {"trip": trip["code"], "change": code, "candidate": candidate["code"],
            "destination": trip["destination"], "state": "proposed", "expires_at": expiry}


def confirm(cx, now, identity, data):
    obj(data, required=("trip", "change", "candidate"))
    trip = orders.fetch(cx, data["trip"])
    change = load(cx, data["change"])
    target(change, trip, data)
    if identity.role != "planner" or identity.employer != trip["sender"]:
        deny("只能由出发机构预约人确认改约")
    active(cx, now, change)
    if change["state"] != "proposed":
        clash("change_state", "改约已确认，等待候选接收人接受")
    in_transit(trip)
    cx.execute(
        """UPDATE receiver_changes SET state='confirmed',planner=?,confirmed_at=?
           WHERE code=? AND state='proposed'""",
        (identity.worker, now, change["code"]),
    )
    ledger.append(cx, now, "receiver_change_confirmed", identity.worker, change["code"],
                  trip=trip["code"], audience=orders.participant_orgs(trip),
                  facts={"candidate": change["candidate"], "version": trip["version"]})
    return {"trip": trip["code"], "change": change["code"], "candidate": change["candidate"],
            "state": "confirmed", "confirmed_at": now, "expires_at": change["expires_at"]}


def accept(cx, now, identity, data):
    obj(data, required=("trip", "change", "candidate"))
    trip = orders.fetch(cx, data["trip"])
    change = load(cx, data["change"])
    target(change, trip, data)
    if (identity.role != "receiver" or identity.worker != change["candidate"]
            or identity.employer != trip["destination"]):
        deny("只能由候选接收人本人接受改约")
    active(cx, now, change)
    if change["state"] != "confirmed":
        clash("change_state", "改约尚未经预约人确认")
    in_transit(trip)
    # 候选资格在接受当下仍须有效并覆盖剩余计划区间。
    registry.operational_worker(cx, change["candidate"], "receiver", now,
                                max(now + 1, trip["window_end"]))
    # 已发出的到达签认不转交他人，随车照护员须按新接收关系重新发出。
    cx.execute(
        """UPDATE ceremonies SET state='void',changed_at=?,reason='receiver_changed'
           WHERE trip=? AND state='open'""",
        (now, trip["code"]),
    )
    cx.execute(
        "UPDATE trips SET receiver=?,version=version+1,changed_at=? WHERE code=?",
        (change["candidate"], now, trip["code"]),
    )
    cx.execute(
        "UPDATE receiver_changes SET state='accepted',decided_at=? WHERE code=? AND state='confirmed'",
        (now, change["code"]),
    )
    ledger.append(cx, now, "receiver_change_applied", identity.worker, change["code"],
                  trip=trip["code"], audience=orders.participant_orgs(trip),
                  facts={"previous": change["proposer"], "receiver": change["candidate"],
                         "version": trip["version"] + 1})
    return {"trip": trip["code"], "change": change["code"], "receiver": change["candidate"],
            "state": "accepted", "version": trip["version"] + 1}


def withdraw(cx, now, identity, data):
    obj(data, required=("change",))
    change = load(cx, data["change"])
    if identity.worker != change["proposer"]:
        deny("只能由改约发起人撤回")
    if change["state"] == "accepted":
        clash("change_ended", "改约已生效，不能撤回")
    if change["state"] in OPEN_STATES:
        cx.execute(
            "UPDATE receiver_changes SET state='withdrawn',decided_at=? WHERE code=?",
            (now, change["code"]),
        )
        trip = orders.fetch(cx, change["trip"])
        ledger.append(cx, now, "receiver_change_withdrawn", identity.worker, change["code"],
                      trip=change["trip"], audience=orders.participant_orgs(trip),
                      facts={"candidate": change["candidate"]})
        return {"change": change["code"], "state": "withdrawn"}
    return {"change": change["code"], "state": change["state"]}


def projection(now, change, destination):
    state = change["state"]
    if state in OPEN_STATES and change["expires_at"] <= now:
        state = "expired"
    return {
        "change": change["code"], "trip": change["trip"], "destination": destination,
        "proposer": change["proposer"], "candidate": change["candidate"],
        "planner": change["planner"], "state": state, "proposed_at": change["proposed_at"],
        "expires_at": change["expires_at"], "confirmed_at": change["confirmed_at"],
        "decided_at": change["decided_at"],
    }


def oversee(identity, trip):
    return (
        identity.role in {"planner", "ward"} and identity.employer == trip["sender"]
        or identity.role == "dispatcher" and identity.employer == trip["carrier"]
        or identity.role == "auditor" and identity.employer in orders.participant_orgs(trip)
    )


def view(cx, now, identity, data):
    obj(data, required=("change",))
    change = load(cx, data["change"])
    trip = orders.fetch(cx, change["trip"])
    if identity.worker not in (change["proposer"], change["candidate"]) and not oversee(identity, trip):
        missing()
    return projection(now, change, trip["destination"])


def listing(cx, now, identity, data):
    obj(data, optional=("trip", "after", "limit"))
    limit = integer(data.get("limit", 30), "页长", low=1, high=80)
    after = identifier(data["after"], "游标") if "after" in data else ""
    if identity.role == "receiver":
        clause, args = "(c.proposer=? OR c.candidate=?)", (identity.worker, identity.worker)
    elif identity.role in {"planner", "ward"}:
        clause, args = "t.sender=?", (identity.employer,)
    elif identity.role == "dispatcher":
        clause, args = "t.carrier=?", (identity.employer,)
    elif identity.role == "auditor":
        clause, args = "(t.sender=? OR t.carrier=? OR t.destination=?)", (identity.employer,) * 3
    else:
        deny()
    fields = [*args, after]
    extra = ""
    if "trip" in data:
        extra = "AND c.trip=?"
        fields.append(identifier(data["trip"], "转运编号"))
    rows = cx.execute(
        f"""SELECT c.*,t.destination FROM receiver_changes c JOIN trips t ON t.code=c.trip
            WHERE ({clause}) AND c.code>? {extra} ORDER BY c.code LIMIT ?""",
        (*fields, limit + 1),
    ).fetchall()
    items = [projection(now, row, row["destination"]) for row in rows[:limit]]
    return {"items": items, "next_after": items[-1]["change"] if len(rows) > limit else None}
