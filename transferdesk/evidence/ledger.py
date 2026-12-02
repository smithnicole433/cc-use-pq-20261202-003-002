"""按参与机构附加转运事件，并校验记录链的完整性。"""

import json

from ..contract import compact, deny, fingerprint, integer, obj

ROOT_HASH = "0" * 64


def payload(seq, now, action, actor, trip, subject, facts, audience):
    return {
        "seq": seq, "at": now, "action": action, "actor": actor, "trip": trip,
        "subject": subject, "facts": facts, "audiences": sorted(set(audience)),
    }


def append(cx, now, action, actor, subject, *, trip=None, facts=None, audience=()):
    previous = cx.execute("SELECT seq,checksum FROM events ORDER BY seq DESC LIMIT 1").fetchone()
    seq = previous["seq"] + 1 if previous else 1
    prior = previous["checksum"] if previous else ROOT_HASH
    event = payload(seq, now, action, actor, trip, subject, facts or {}, audience)
    checksum = fingerprint({"previous": prior, "event": event})
    cx.execute(
        """INSERT INTO events(seq,at,action,actor,trip,subject,facts,audiences,prev,checksum)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (seq, now, action, actor, trip, subject, compact(event["facts"]), compact(event["audiences"]), prior, checksum),
    )
    cx.executemany(
        "INSERT INTO event_access(employer,seq) VALUES(?,?)",
        ((employer, seq) for employer in event["audiences"]),
    )
    return seq


def scoped_events(cx, identity, request):
    obj(request, optional=("after", "limit"))
    if identity.role != "auditor":
        deny("此入口需要本机构的审计员身份")
    after = integer(request.get("after", 0), "游标", high=2**63 - 1)
    limit = integer(request.get("limit", 30), "页长", low=1, high=80)
    rows = cx.execute(
        """SELECT e.seq,e.at,e.action,e.actor,e.trip,e.subject,e.facts FROM event_access a
           JOIN events e ON e.seq=a.seq
           WHERE a.employer=? AND a.seq>? ORDER BY a.seq LIMIT ?""",
        (identity.employer, after, limit + 1),
    ).fetchall()
    items = [dict(row) | {"facts": json.loads(row["facts"])} for row in rows[:limit]]
    return {"items": items, "next_after": items[-1]["seq"] if len(rows) > limit else None}


def inspect(cx):
    prior, index = ROOT_HASH, 1
    for row in cx.execute("SELECT * FROM events ORDER BY seq"):
        if row["seq"] != index or row["prev"] != prior:
            return {"valid": False, "first_error": index, "kind": "chain"}
        audience = [item[0] for item in cx.execute(
            "SELECT employer FROM event_access WHERE seq=? ORDER BY employer", (index,),
        )]
        try:
            facts = json.loads(row["facts"])
            embedded = json.loads(row["audiences"])
        except (ValueError, TypeError):
            return {"valid": False, "first_error": index, "kind": "format"}
        if not isinstance(facts, dict) or audience != embedded:
            return {"valid": False, "first_error": index, "kind": "audience"}
        event = payload(
            index, row["at"], row["action"], row["actor"], row["trip"], row["subject"], facts, audience,
        )
        if fingerprint({"previous": prior, "event": event}) != row["checksum"]:
            return {"valid": False, "first_error": index, "kind": "digest"}
        prior = row["checksum"]
        index += 1
    if cx.execute(
        """SELECT 1 FROM event_access a LEFT JOIN events e ON e.seq=a.seq
           WHERE e.seq IS NULL LIMIT 1""",
    ).fetchone():
        return {"valid": False, "kind": "unbound_audience"}
    return {"valid": True, "count": index - 1, "head": prior}
