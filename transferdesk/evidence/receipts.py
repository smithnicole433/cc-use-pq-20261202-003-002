"""冻结双边实名签认及其当时的责任边界。"""

from ..contract import integer


def record(cx, now, ceremony, trip, identity, to_employer):
    row = cx.execute(
        """INSERT INTO custody_receipts(ceremony,trip,plan,stage,first_worker,first_badge,first_certificate,
                  second_worker,second_badge,second_certificate,sender,destination,carrier,
                  from_employer,to_employer,old_version,new_version,transferred_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING *""",
        (ceremony["code"], trip["code"], ceremony["plan"], ceremony["stage"], ceremony["starter"],
         ceremony["starter_badge"], ceremony["starter_certificate"], identity.worker, identity.badge,
         identity.certificate, trip["sender"], trip["destination"], trip["carrier"], trip["custody_org"],
         to_employer, trip["version"], trip["version"] + 1, now),
    ).fetchone()
    return row


def render(row, identity):
    base = {key: row[key] for key in (
        "seq", "ceremony", "trip", "plan", "stage", "first_worker", "second_worker",
        "from_employer", "to_employer", "old_version", "new_version", "transferred_at",
    )}
    if identity.role == "auditor":
        for key in ("first_certificate", "second_certificate"):
            base[key] = row[key]
    return base


def visible(cx, identity, trip, marker, count):
    marker = integer(marker, "游标", high=2**63 - 1)
    count = integer(count, "页长", low=1, high=80)
    if identity.role in {"planner", "dispatcher", "auditor"}:
        clause = "(sender=? OR carrier=? OR (destination=? AND stage='arrival'))"
        key = identity.employer
        visibility = (key, key, key)
    elif identity.role == "ward":
        clause = "sender=? AND stage='pickup'"
        visibility = (identity.employer,)
    elif identity.role == "receiver":
        clause = "second_worker=? AND stage='arrival'"
        visibility = (identity.worker,)
    else:
        clause = "(first_worker=? OR second_worker=? OR plan IN (SELECT code FROM plans WHERE driver=?))"
        visibility = (identity.worker, identity.worker, identity.worker)
    rows = cx.execute(
        f"""SELECT * FROM custody_receipts WHERE trip=? AND seq>? AND {clause}
            ORDER BY seq LIMIT ?""",
        (trip["code"], marker, *visibility, count + 1),
    ).fetchall()
    result = [render(row, identity) for row in rows[:count]]
    return {"items": result, "next_after": result[-1]["seq"] if len(rows) > count else None}
