"""签发设备凭据并验证绑定操作的短时挑战。"""

import hashlib
import hmac
import secrets

from ..contract import (
    Identity, clash, hex_digest, identifier, integer, obj, reject, unauthenticated,
)
from ..evidence import ledger
from . import registry

MAX_BADGE_TIME = 120 * 86_400
CHALLENGE_TTL = 90
MAX_OPEN = 12
HISTORY_SECONDS = 3600


def secret_for(master, badge, person, epoch):
    return hmac.digest(master, f"transferdesk/badge/v1/{badge}/{person}/{epoch}".encode("ascii"), "sha256")


def provision(cx, now, master, data):
    obj(data, required=("code", "worker", "valid_until"))
    code = identifier(data["code"], "设备编号")
    worker = registry.worker_at(cx, identifier(data["worker"], "人员编号"), now)
    if not registry.active_worker(worker):
        unauthenticated()
    end = integer(data["valid_until"], "设备截止时间", low=now + 1, high=now + MAX_BADGE_TIME)
    registry.unique(cx, "badges", code)
    cx.execute(
        """INSERT INTO badges(code,worker,issued_at,valid_until,person_epoch) VALUES(?,?,?,?,?)""",
        (code, worker["code"], now, end, worker["epoch"]),
    )
    ledger.append(cx, now, "badge_provisioned", "registry", code, audience=(worker["employer"],),
                  facts={"worker": worker["code"], "valid_until": end})
    key = secret_for(master, code, worker["code"], worker["epoch"])
    return {"badge": code, "worker": worker["code"], "key": key.hex(), "valid_until": end}


def retire(cx, now, code):
    badge = registry.find(cx, "badges", identifier(code, "设备编号"))
    person = registry.find(cx, "workers", badge["worker"])
    if badge["withdrawn"] is None:
        cx.execute("UPDATE badges SET withdrawn=? WHERE code=?", (now, code))
        cx.execute("UPDATE challenges SET state='invalid' WHERE badge=? AND state='open'", (code,))
        ledger.append(cx, now, "badge_retired", "registry", code, audience=(person["employer"],),
                      facts={"worker": person["code"]})
    return {"badge": code, "worker": person["code"], "changed": badge["withdrawn"] is None}


def credential_state(cx, now, badge_code):
    row = cx.execute(
        """SELECT b.*,w.epoch,w.employer,w.role,w.enabled,e.active
           FROM badges b JOIN workers w ON w.code=b.worker
           JOIN employers e ON e.code=w.employer WHERE b.code=?""",
        (badge_code,),
    ).fetchone()
    if not row or not row["enabled"] or not row["active"] or row["withdrawn"] is not None:
        return None
    if not row["issued_at"] <= now < row["valid_until"] or row["person_epoch"] != row["epoch"]:
        return None
    return row


def stamp_live(cx, now, badge, worker, epoch, certificate):
    row = credential_state(cx, now, badge)
    return bool(
        row and row["worker"] == worker and row["epoch"] == epoch
        and registry.held_certificate(cx, "worker", certificate, worker, now)
    )


def request(cx, now, badge_code, purpose, command_digest):
    badge = credential_state(cx, now, identifier(badge_code, "设备编号"))
    if badge is None:
        unauthenticated()
    certificate = registry.current_certificate(cx, "worker", badge["worker"], now)
    if certificate is None:
        unauthenticated()
    outstanding = cx.execute(
        """SELECT count(*) FROM challenges WHERE badge=? AND state='open' AND expires_at>?""",
        (badge_code, now),
    ).fetchone()[0]
    if outstanding >= MAX_OPEN:
        reject("challenge_limit", "待完成的挑战已达上限", 429)
    nonce = secrets.token_hex(32)
    expiry = min(now + CHALLENGE_TTL, badge["valid_until"], certificate["finish"])
    cx.execute(
        """INSERT INTO challenges(nonce,badge,certificate,person_epoch,issued_at,expires_at,state,purpose,command_digest)
           VALUES(?,?,?,?,?,?,'open',?,?)""",
        (nonce, badge_code, certificate["code"], badge["epoch"], now, expiry, purpose, command_digest),
    )
    return {"challenge": nonce, "issued_at": now, "expires_at": expiry, "purpose": purpose,
            "digest": command_digest, "badge": badge_code}


def obtain_response(key, nonce, purpose, command_digest):
    hex_digest(nonce)
    hex_digest(command_digest)
    domain = f"transferdesk/challenge/v1/{nonce}/{purpose}/{command_digest}".encode("ascii")
    return hmac.new(key, domain, hashlib.sha256).hexdigest()


def finish(cx, now, master, badge_code, nonce, response, purpose, command_digest):
    badge_code = identifier(badge_code, "设备")
    nonce = hex_digest(nonce)
    response = hex_digest(response)
    challenge = cx.execute("SELECT * FROM challenges WHERE nonce=?", (nonce,)).fetchone()
    if challenge is None or challenge["badge"] != badge_code or challenge["state"] != "open":
        return None
    if not challenge["issued_at"] <= now < challenge["expires_at"]:
        cx.execute("UPDATE challenges SET state='invalid' WHERE nonce=?", (nonce,))
        return None
    if challenge["purpose"] != purpose or challenge["command_digest"] != command_digest:
        return None
    badge = credential_state(cx, now, badge_code)
    if not badge or challenge["person_epoch"] != badge["epoch"]:
        return None
    certificate = registry.held_certificate(cx, "worker", challenge["certificate"], badge["worker"], now)
    if certificate is None:
        return None
    key = secret_for(master, badge_code, badge["worker"], badge["epoch"])
    expected = obtain_response(key, nonce, purpose, command_digest)
    if not hmac.compare_digest(expected, response):
        return None
    used = cx.execute("UPDATE challenges SET state='used' WHERE nonce=? AND state='open'", (nonce,))
    if used.rowcount != 1:
        clash("challenge_spent", "挑战已完成")
    return Identity(badge["worker"], badge["employer"], badge["role"], badge_code, badge["epoch"], certificate["code"])


def expire(cx, now):
    removed = cx.execute("DELETE FROM challenges WHERE expires_at<=?", (now - HISTORY_SECONDS,)).rowcount
    return {"removed_challenges": removed}
