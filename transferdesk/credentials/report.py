"""显示登记员需要复核的资格空档，不导出设备密钥。"""

from ..contract import identifier, integer, obj, selection
from . import registry


def report(cx, now, data):
    obj(data, required=("employer", "type"), optional=("after", "limit", "at"))
    employer_code = identifier(data["employer"], "机构")
    org = registry.employer(cx, employer_code, active=False)
    kind = selection(data["type"], {"worker", "vehicle"}, "主体种类")
    after = identifier(data["after"], "游标") if "after" in data else ""
    limit = integer(data.get("limit", 40), "页长", low=1, high=80)
    at = integer(data.get("at", now), "复核时刻")
    scope = "employer" if kind == "worker" else "carrier"
    table = "workers" if kind == "worker" else "vehicles"
    rows = cx.execute(
        f"""SELECT * FROM {table} WHERE {scope}=? AND code>? ORDER BY code LIMIT ?""",
        (employer_code, after, limit + 1),
    ).fetchall()
    entries = [entry(cx, at, kind, row) for row in rows[:limit]]
    return {
        "employer": employer_code, "type": kind, "at": at, "organisation_active": bool(org["active"]),
        "items": entries, "next_after": entries[-1]["code"] if len(rows) > limit else None,
    }


def entry(cx, at, kind, row):
    cert = registry.current_certificate(cx, kind, row["code"], at)
    table, key, _, _ = registry.certificate_table(kind)
    scheduled = cx.execute(
        f"""SELECT code,start,finish FROM {table}
            WHERE {key}=? AND revoked IS NULL AND start>? ORDER BY start LIMIT 1""",
        (row["code"], at),
    ).fetchone()
    result = {
        "code": row["code"], "enabled": bool(row["enabled"]), "epoch": row["epoch"],
        "current_certificate": {"code": cert["code"], "start": cert["start"], "finish": cert["finish"]} if cert else None,
        "next_certificate": dict(scheduled) if scheduled else None,
    }
    if kind == "worker":
        result["role"] = row["role"]
        result["eligible_badges"] = cx.execute(
            """SELECT count(*) FROM badges WHERE worker=? AND person_epoch=?
               AND withdrawn IS NULL AND issued_at<=? AND valid_until>?""",
            (row["code"], row["epoch"], at, at),
        ).fetchone()[0]
    else:
        result["open_assignments"] = cx.execute(
            """SELECT count(*) FROM plans p JOIN trips t ON t.current_plan=p.code
               WHERE p.vehicle=? AND p.closed_at IS NULL AND (t.stage='in_care' OR t.window_end>?)""",
            (row["code"], at),
        ).fetchone()[0]
    return result


def history(cx, now, data):
    obj(data, required=("type", "code"), optional=("after", "limit"))
    kind = selection(data["type"], {"worker", "vehicle"}, "主体种类")
    code = identifier(data["code"], "主体编号")
    after = identifier(data["after"], "游标") if "after" in data else ""
    limit = integer(data.get("limit", 40), "页长", low=1, high=80)
    table, key, subjects, _ = registry.certificate_table(kind)
    registry.find(cx, subjects, code)
    rows = cx.execute(
        f"""SELECT code,start,finish,revoked,issued_at FROM {table}
            WHERE {key}=? AND code>? ORDER BY code LIMIT ?""",
        (code, after, limit + 1),
    ).fetchall()
    result = []
    for row in rows[:limit]:
        if row["revoked"] is not None:
            state = "withdrawn"
        elif now < row["start"]:
            state = "scheduled"
        elif now >= row["finish"]:
            state = "expired"
        else:
            state = "current"
        result.append(dict(row) | {"state": state})
    return {"items": result, "next_after": result[-1]["code"] if len(rows) > limit else None}
