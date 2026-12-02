"""使用合成转运对象演示交接、告警后的核验和留证。"""

from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from threading import Thread
import time

from .client import Client
from .contract import Fault
from .credentials.files import decode_badge
from .database import Database
from .http_gateway import Server
from .service import Gateway


class DemoClock:
    def __init__(self):
        self.value = int(time.time())

    def __call__(self):
        return self.value


def roster(now):
    entities = [
        ("demo-facility", "演示医院", "facility"),
        ("demo-carrier", "演示承运中心", "carrier"),
        ("demo-home", "演示照护点", "household"),
    ]
    people = [
        ("ward-planner", "demo-facility", "planner"),
        ("ward-assister", "demo-facility", "ward"),
        ("facility-auditor", "demo-facility", "auditor"),
        ("carrier-desk", "demo-carrier", "dispatcher"),
        ("carrier-driver", "demo-carrier", "driver"),
        ("carrier-escort", "demo-carrier", "escort"),
        ("home-receiver", "demo-home", "receiver"),
        ("home-reliever", "demo-home", "receiver"),
    ]
    return {
        "employers": [
            {"code": code, "label": label, "kind": kind, "region": "demo-region"}
            for code, label, kind in entities
        ],
        "workers": [
            {"code": code, "employer": employer, "role": role, "display": f"合成人员 {code}"}
            for code, employer, role in people
        ],
        "vehicles": [{"code": "demo-van", "carrier": "demo-carrier", "label": "演示照护车",
                      "capabilities": ["stretcher", "lift"]}],
        "worker_certificates": [
            {"code": "cert-" + code, "worker": code, "start": now - 3600, "finish": now + 86_400}
            for code, _, _ in people
        ],
        "vehicle_certificates": [
            {"code": "cert-demo-van", "vehicle": "demo-van", "start": now - 3600, "finish": now + 86_400},
        ],
    }


def ensure(condition, problem):
    if not condition:
        raise RuntimeError(problem)


def play(gateway, client, now):
    request = {
        "code": "demo-trip", "destination": "demo-home", "receiver": "home-receiver",
        "patient_alias": "samplea097", "carrier": "demo-carrier",
        "window_start": now, "window_end": now + 1200, "equipment": ["stretcher"],
    }
    trip = client["ward-planner"].execute("request-trip", "create-order", request)
    assign = {"trip": "demo-trip", "version": trip["version"], "plan": "plan-first",
              "driver": "carrier-driver", "escort": "carrier-escort", "vehicle": "demo-van"}
    plan = client["carrier-desk"].execute("assign-crew", "assign-order", assign)
    involvement = {"trip": "demo-trip", "plan": plan["plan"]}
    client["carrier-driver"].execute("acknowledge", "arrived-driver", involvement)
    ready = client["carrier-escort"].execute("acknowledge", "arrived-escort", involvement)
    ensure(ready["stage"] == "ready", "两名乘务人员均已签名后案件仍未就绪")
    begin = {"trip": "demo-trip", "version": ready["version"], "ceremony": "bedside-release",
             "kind": "pickup", "patient_alias": "samplea097"}
    client["ward-assister"].execute("open-custody", "start-release", begin)
    payload = {"ceremony": "bedside-release", "patient_alias": "samplea097"}
    pickup = client["carrier-escort"].execute("confirm-custody", "receive-release", payload)
    ensure(client["carrier-escort"].execute("confirm-custody", "receive-release", payload) == pickup,
           "原起运确认无法安全重试")
    in_care = client["carrier-desk"].execute("view-trip", "look-before-hold", {"trip": "demo-trip"})
    gate = gateway.enable("vehicle", "demo-van", False)
    ensure(gate["affected_trips"] == ["demo-trip"], "在途资格停止未通知照护链")
    gateway.enable("vehicle", "demo-van", True)
    held = client["carrier-desk"].execute("view-trip", "look-after-hold", {"trip": "demo-trip"})
    ensure(held["suspended"] and held["custody_org"] == "demo-carrier"
           and in_care["version"] < held["version"], "暂缓期间承运照护责任错误")
    try:
        client["carrier-escort"].execute("open-custody", "refused-arrival", {
            **begin, "version": held["version"], "ceremony": "rejected-ceremony", "kind": "arrival",
        })
    except Fault as exc:
        ensure(exc.code == "trip_suspended", "暂缓拒绝的业务原因不符")
    else:
        raise RuntimeError("暂缓期间错误允许交接")
    refresh = client["carrier-desk"].execute("refresh-crew", "refresh-resources", {
        "trip": "demo-trip", "version": held["version"], "plan": "plan-refreshed",
    })
    involvement["plan"] = refresh["plan"]
    client["carrier-driver"].execute("acknowledge", "rejoin-driver", involvement)
    ready_again = client["carrier-escort"].execute("acknowledge", "rejoin-escort", involvement)
    change = {"trip": "demo-trip", "change": "change-reliever", "candidate": "home-reliever"}
    proposal = client["home-receiver"].execute("propose-receiver-change", "propose-reliever", change)
    client["ward-planner"].execute("confirm-receiver-change", "confirm-reliever", change)
    invitation = client["home-reliever"].execute("view-receiver-change", "review-invitation",
                                                 {"change": "change-reliever"})
    ensure(invitation["destination"] == "demo-home" and invitation["state"] == "confirmed"
           and invitation["expires_at"] == proposal["expires_at"], "候选接收人无法核对改约邀请")
    accepted = client["home-reliever"].execute("accept-receiver-change", "accept-reliever", change)
    try:
        client["home-receiver"].execute("view-trip", "retired-lookup", {"trip": "demo-trip"})
    except Fault as exc:
        ensure(exc.code == "not_found", "改约生效后原接收人仍能查阅行程")
    else:
        raise RuntimeError("改约生效后原接收人仍保有行程查阅")
    arrive = {**begin, "version": accepted["version"], "ceremony": "bedside-arrival", "kind": "arrival"}
    client["carrier-escort"].execute("open-custody", "start-arrival", arrive)
    arrival = client["home-reliever"].execute("confirm-custody", "receive-arrival", {
        "ceremony": "bedside-arrival", "patient_alias": "samplea097",
    })
    view = client["home-reliever"].execute("view-trip", "lookup-at-home", {"trip": "demo-trip"})
    proof = gateway.inspect()
    ensure(proof["ok"] and view["stage"] == "delivered" and view["custody_org"] == "demo-home",
           "到达阶段或离线核验有误")
    return {"final": view, "pickup": pickup, "arrival": arrival, "receiver_change": accepted,
            "interruption": {"holder": held["custody_org"], "reason": held["hold_reason"]},
            "audit": proof}


def run():
    """通过真实回环接口走通派遣、交接、停用与恢复。"""
    with TemporaryDirectory(prefix="transferdesk-demo-") as location:
        db = Database(Path(location) / "demo.sqlite3")
        db.initialize()
        clock = DemoClock()
        service = Gateway(db, secrets.token_bytes(32), clock)
        manifest = roster(clock())
        service.import_roster(manifest)
        with Server(0, service) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            try:
                clients = {}
                for row in manifest["workers"]:
                    code = row["code"]
                    bundle = service.issue_badge({"code": "badge-" + code, "worker": code,
                                                  "valid_until": clock() + 7200})
                    clients[code] = Client(server.server_port, decode_badge(bundle))
                return play(service, clients, clock())
            finally:
                server.shutdown()
                thread.join(timeout=3)
