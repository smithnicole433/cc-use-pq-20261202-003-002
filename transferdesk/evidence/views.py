"""按岗位呈现转运工作清单、床旁代号与接收事实。"""

from ..contract import STAGES, deny, identifier, integer, missing, obj, selection
from ..transfers import dispatch, orders
from . import receipts


def can_oversee(who, trip):
    return (
        who.role in {"planner", "ward"} and who.employer == trip["sender"]
        or who.role == "dispatcher" and who.employer == trip["carrier"]
        or who.role == "auditor" and who.employer in orders.participant_orgs(trip)
    )


def allocated(cx, who, trip):
    if trip["current_plan"] is None:
        return None
    current = dispatch.plan(cx, trip["current_plan"])
    if who.role not in {"driver", "escort"} or who.worker != current[who.role] or who.employer != trip["carrier"]:
        return None
    return current


def can_receive(who, trip):
    return who.role == "receiver" and who.employer == trip["destination"] and who.worker == trip["receiver"]


def plan_visible(who, trip, plan):
    if plan is None:
        return False
    return ((who.role in {"ward", "planner"} and who.employer == trip["sender"])
            or (who.role in {"dispatcher", "auditor", "driver", "escort"} and who.employer == trip["carrier"]))


def trip_projection(cx, now, who, trip):
    crew = allocated(cx, who, trip)
    if not (can_oversee(who, trip) or crew or can_receive(who, trip)):
        missing()
    result = orders.summary(trip)
    if can_receive(who, trip) and not can_oversee(who, trip):
        result.pop("sender")
        result.pop("equipment")
    alias_allowed = (
        (who.role in {"planner", "ward"} and who.employer == trip["sender"])
        or (crew and who.role == "escort" and trip["stage"] in {"ready", "in_care", "delivered"})
        or (can_receive(who, trip) and trip["stage"] in {"in_care", "delivered"})
    )
    if alias_allowed:
        result["patient_alias"] = trip["patient_alias"]
    if can_oversee(who, trip) or can_receive(who, trip):
        result["receiver"] = trip["receiver"]
    if trip["suspended"] and not can_receive(who, trip):
        result["hold_reason"] = trip["suspend_reason"]
    current = dispatch.plan(cx, trip["current_plan"]) if trip["current_plan"] else None
    if plan_visible(who, trip, current):
        result["plan"] = {
            key: current[key] for key in ("code", "driver", "escort", "vehicle", "closed_at", "close_reason")
        }
        if current["closed_at"] is None:
            result["plan"]["confirmed_roles"] = sorted(
                "driver" if item["worker"] == current["driver"] else "escort"
                for item in dispatch.stable_acknowledgments(cx, now, current)
            )
    return result


def inspect_trip(cx, now, who, data):
    obj(data, required=("trip",))
    return trip_projection(cx, now, who, orders.fetch(cx, data["trip"]))


def work_conditions(who):
    key = who.employer
    if who.role in {"planner", "ward"}:
        return "t.sender=?", (key,)
    if who.role == "dispatcher":
        return "t.carrier=?", (key,)
    if who.role == "auditor":
        return "(t.sender=? OR t.carrier=? OR t.destination=?)", (key, key, key)
    if who.role == "receiver":
        return "t.destination=? AND t.receiver=?", (key, who.worker)
    if who.role in {"driver", "escort"}:
        return f"t.carrier=? AND p.{who.role}=?", (key, who.worker)
    deny()


def list_trips(cx, now, who, data):
    obj(data, optional=("stage", "after", "limit"))
    limit = integer(data.get("limit", 30), "页长", low=1, high=80)
    after = identifier(data["after"], "游标") if "after" in data else ""
    clause, args = work_conditions(who)
    fields = [*args, after]
    extra = ""
    if "stage" in data:
        extra = "AND t.stage=?"
        fields.append(selection(data["stage"], STAGES, "办理状态"))
    rows = cx.execute(
        f"""SELECT t.* FROM trips t LEFT JOIN plans p ON t.current_plan=p.code
            WHERE ({clause}) AND t.code>? {extra} ORDER BY t.code LIMIT ?""",
        (*fields, limit + 1),
    ).fetchall()
    items = [trip_projection(cx, now, who, row) for row in rows[:limit]]
    return {"items": items, "next_after": items[-1]["trip"] if len(rows) > limit else None}


def list_receipts(cx, now, who, data):
    obj(data, required=("trip",), optional=("after", "limit"))
    trip = orders.fetch(cx, data["trip"])
    result = receipts.visible(cx, who, trip, data.get("after", 0), data.get("limit", 30))
    if not (result["items"] or can_oversee(who, trip) or allocated(cx, who, trip) or can_receive(who, trip)):
        missing()
    return result


def pending(cx, now, who, data):
    obj(data, optional=("after", "limit"))
    limit = integer(data.get("limit", 30), "页长", low=1, high=80)
    after = identifier(data["after"], "游标") if "after" in data else ""
    rows = cx.execute(
        """SELECT code,trip,plan,stage,starter,counterpart,started_at,expires_at
           FROM ceremonies WHERE code>? AND state='open' AND expires_at>?
             AND (starter=? OR counterpart=?) ORDER BY code LIMIT ?""",
        (after, now, who.worker, who.worker, limit + 1),
    ).fetchall()
    result = [dict(row) for row in rows[:limit]]
    return {"items": result, "next_after": result[-1]["code"] if len(rows) > limit else None}


def view_audit(cx, now, who, data):
    from .ledger import scoped_events
    return scoped_events(cx, who, data)
