"""验证在途接收改约的三方确认、权限切换、两种操作顺序与终端办理。"""

from concurrent.futures import ThreadPoolExecutor
import contextlib
import io
import json
from threading import Barrier, Thread

from transferdesk import client as terminal
from transferdesk import terminal_queue
from transferdesk.contract import Fault
from transferdesk.credentials import files
from transferdesk.http_gateway import Server
from support import EPOCH, PATIENT, PLAN, TRIP, Scenario

CHANGE = "change-reliever"


class Rebooking(Scenario):
    def depart(self, trip=TRIP, plan=PLAN, **crew):
        created = self.new_trip(trip)
        self.assign(trip, plan, created["version"], **crew)
        self.affirm(crew.get("driver", "carrier-driver"), trip, plan)
        self.affirm(crew.get("escort", "carrier-escort"), trip, plan)
        ready = self.inspect_trip(trip=trip)
        self.open("ward-assister", ready["version"], "pickup", f"pickup-{trip}", trip=trip)
        return self.confirm(crew.get("escort", "carrier-escort"), f"pickup-{trip}")

    def propose(self, who="home-receiver", trip=TRIP, change=CHANGE, candidate="backup-receiver"):
        return self.act(who, "propose-receiver-change",
                        {"trip": trip, "change": change, "candidate": candidate})

    def confirm_change(self, who="ward-planner", trip=TRIP, change=CHANGE, candidate="backup-receiver"):
        return self.act(who, "confirm-receiver-change",
                        {"trip": trip, "change": change, "candidate": candidate})

    def accept(self, who="backup-receiver", trip=TRIP, change=CHANGE, candidate="backup-receiver"):
        return self.act(who, "accept-receiver-change",
                        {"trip": trip, "change": change, "candidate": candidate})

    def view_change(self, who, change=CHANGE):
        return self.act(who, "view-receiver-change", {"change": change})

    def test_rebooking_before_arrival_opening_switches_receiver_and_hides_alias(self):
        pickup = self.depart()
        self.fault("not_found", self.inspect_trip, "backup-receiver")
        proposal = self.propose()
        self.assertEqual(proposal["state"], "proposed")
        self.assertEqual(proposal["destination"], "demo-home")
        self.assertGreater(proposal["expires_at"], self.clock())
        # 候选接收人可核对被邀请的地点与确认期限，但看不到患者代号。
        invitation = self.view_change("backup-receiver")
        self.assertEqual(invitation["destination"], "demo-home")
        self.assertEqual(invitation["expires_at"], proposal["expires_at"])
        self.assertNotIn("patient_alias", invitation)
        self.assertEqual(self.act("backup-receiver", "list-receiver-changes", {})["items"],
                         [invitation])
        self.fault("not_found", self.inspect_trip, "backup-receiver")
        # 生效前原接收人保留办理权限。
        self.assertEqual(self.inspect_trip("home-receiver")["patient_alias"], PATIENT)
        confirmed = self.confirm_change()
        self.assertEqual(confirmed["state"], "confirmed")
        accepted = self.accept()
        self.assertEqual(accepted["receiver"], "backup-receiver")
        self.assertEqual(accepted["version"], pickup["new_version"] + 1)
        # 生效后原接收人无法查询该行程的当前代号或待签认事项。
        self.fault("not_found", self.inspect_trip, "home-receiver")
        self.assertEqual(self.act("home-receiver", "pending-stamps", {})["items"], [])
        self.fault("not_found", self.finder, "home-receiver")
        # 在途责任与派遣不因改约改变。
        during = self.inspect_trip("carrier-desk")
        self.assertEqual(during["custody_org"], "demo-carrier")
        self.assertEqual(during["plan"]["code"], PLAN)
        self.assertEqual(during["plan"]["confirmed_roles"], ["driver", "escort"])
        # 新接收人按新关系取得代号并完成到达。
        self.assertEqual(self.inspect_trip("backup-receiver")["patient_alias"], PATIENT)
        stage = self.open("carrier-escort", accepted["version"], "arrival", "arrival-reliever")
        self.assertEqual(stage["counterpart"], "backup-receiver")
        self.fault("forbidden", self.confirm, "home-receiver", stage["ceremony"])
        final = self.confirm("backup-receiver", stage["ceremony"])
        self.assertEqual(final["second_worker"], "backup-receiver")
        self.assertEqual(self.finder("backup-receiver"), [final])
        self.assertEqual(self.inspect_trip()["custody_org"], "demo-home")
        # 病区仍能找回此前已经认领的交付与改约经过。
        self.assertEqual([row["stage"] for row in self.finder("ward-planner")],
                         ["pickup", "arrival"])
        audit = self.act("facility-auditor", "view-audit", {"limit": 80})
        steps = [event["action"] for event in audit["items"]]
        self.assertIn("receiver_change_proposed", steps)
        self.assertIn("receiver_change_confirmed", steps)
        self.assertIn("receiver_change_applied", steps)
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_issued_arrival_stamp_is_voided_and_reissued_to_new_receiver(self):
        pickup = self.depart()
        stage = self.open("carrier-escort", pickup["new_version"], "arrival", "arrival-original")
        self.assertEqual(stage["counterpart"], "home-receiver")
        self.propose()
        self.confirm_change()
        accepted = self.accept()
        # 已经发出的到达签认不能交给另一个人使用。
        self.fault("ceremony_ended", self.confirm, "home-receiver", "arrival-original")
        self.fault("forbidden", self.confirm, "backup-receiver", "arrival-original")
        self.assertEqual(self.act("home-receiver", "pending-stamps", {})["items"], [])
        # 随车照护员按新接收关系重新发出签认。
        renewed = self.open("carrier-escort", accepted["version"], "arrival", "arrival-reissued")
        self.assertEqual(renewed["counterpart"], "backup-receiver")
        final = self.confirm("backup-receiver", renewed["ceremony"])
        self.assertEqual(final["second_worker"], "backup-receiver")
        self.assertEqual(self.inspect_trip()["stage"], "delivered")
        # 在途责任链未受改约影响，两张回执都落在同一派遣上。
        self.assertEqual([row["plan"] for row in self.finder("carrier-desk")], [PLAN, PLAN])
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_three_confirmations_must_target_same_trip_and_candidate(self):
        self.depart()
        self.new_trip("other-transfer")
        self.fault("forbidden", self.propose, "backup-receiver")
        self.gateway.import_roster({
            "workers": [{"code": "outsider-receiver", "employer": "other-facility",
                         "role": "receiver", "display": "外部接收人"}],
            "worker_certificates": [{"code": "cert-outsider-receiver", "worker": "outsider-receiver",
                                     "start": EPOCH - 3600, "finish": EPOCH + 60_000}],
        })
        self.fault("forbidden", self.propose, candidate="outsider-receiver")
        self.fault("same_receiver", self.propose, candidate="home-receiver")
        self.propose()
        self.fault("change_in_progress", self.propose, change="change-parallel")
        # 预约人确认必须针对同一行程与同一候选。
        self.fault("change_mismatch", self.confirm_change, trip="other-transfer")
        self.fault("change_mismatch", self.confirm_change, candidate="home-reliever")
        self.fault("forbidden", self.confirm_change, "ward-assister")
        self.fault("forbidden", self.confirm_change, "other-dispatcher")
        # 候选接受前预约人必须先确认。
        self.fault("change_state", self.accept)
        self.confirm_change()
        self.fault("change_state", self.confirm_change)
        # 接受必须针对同一行程与同一候选，且只能由候选本人办理。
        self.fault("change_mismatch", self.accept, trip="other-transfer")
        self.fault("change_mismatch", self.accept, candidate="home-reliever")
        self.fault("forbidden", self.accept, "home-receiver")
        self.fault("forbidden", self.accept, "home-reliever")
        accepted = self.accept()
        self.assertEqual(accepted["state"], "accepted")
        self.fault("change_ended", self.accept)
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_proposer_can_withdraw_before_effect_and_original_flow_continues(self):
        pickup = self.depart()
        self.propose()
        self.fault("forbidden", self.act, "ward-planner", "withdraw-receiver-change",
                   {"change": CHANGE})
        withdrawn = self.act("home-receiver", "withdraw-receiver-change", {"change": CHANGE})
        self.assertEqual(withdrawn["state"], "withdrawn")
        self.fault("change_ended", self.confirm_change)
        self.fault("change_ended", self.accept)
        # 撤回后原接收人权限不变，到达签认照常。
        stage = self.open("carrier-escort", pickup["new_version"], "arrival", "arrival-normal")
        self.assertEqual(stage["counterpart"], "home-receiver")
        final = self.confirm("home-receiver", stage["ceremony"])
        self.assertEqual(final["second_worker"], "home-receiver")
        self.assertEqual(self.inspect_trip()["stage"], "delivered")
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_withdraw_after_effect_is_rejected(self):
        self.depart()
        self.propose()
        self.confirm_change()
        self.accept()
        self.fault("change_ended", self.act, "home-receiver", "withdraw-receiver-change",
                   {"change": CHANGE})

    def test_expired_or_unqualified_change_never_touches_original_receiver(self):
        pickup = self.depart()
        proposal = self.propose()
        self.clock.advance(proposal["expires_at"] - self.clock())
        self.fault("change_expired", self.confirm_change)
        self.fault("change_expired", self.accept)
        self.assertEqual(self.view_change("home-receiver")["state"], "expired")
        # 超时后原接收人权限不变，可重新提出改约。
        self.assertEqual(self.inspect_trip("home-receiver")["patient_alias"], PATIENT)
        self.propose(change="change-second")
        self.confirm_change(change="change-second")
        # 候选资格不符时接受失败，原接收人权限同样不变。
        self.gateway.withdraw("worker", "cert-backup-receiver")
        short = self.clock() + 100
        self.gateway.import_roster({"worker_certificates": [
            {"code": "cert-short-reliever", "worker": "backup-receiver",
             "start": EPOCH - 100, "finish": short},
        ]})
        self.assertLess(short, EPOCH + 1200)
        self.fault("worker_unqualified", self.accept, change="change-second")
        stage = self.open("carrier-escort", pickup["new_version"], "arrival", "arrival-after-expiry")
        final = self.confirm("home-receiver", stage["ceremony"])
        self.assertEqual(final["second_worker"], "home-receiver")
        self.assertEqual(self.inspect_trip()["stage"], "delivered")
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_completed_arrival_is_immutable_and_original_retry_returns_same_receipt(self):
        pickup = self.depart()
        stage = self.open("carrier-escort", pickup["new_version"], "arrival", "arrival-final")
        final = self.confirm("home-receiver", stage["ceremony"], "arrival-receipt-request")
        # 原人按原操作编号重试仍取得同一份回执。
        self.assertEqual(self.confirm("home-receiver", stage["ceremony"], "arrival-receipt-request"),
                         final)
        # 已完成的接收不再接受改约。
        self.fault("not_in_transit", self.propose)
        self.assertEqual(self.inspect_trip("home-receiver")["stage"], "delivered")
        self.assertEqual(self.finder("home-receiver"), [final])
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_change_in_flight_when_arrival_completes_cannot_alter_reception(self):
        pickup = self.depart()
        self.propose()
        self.confirm_change()
        stage = self.open("carrier-escort", pickup["new_version"], "arrival", "arrival-race")
        final = self.confirm("home-receiver", stage["ceremony"])
        self.fault("not_in_transit", self.accept)
        self.assertEqual(self.inspect_trip()["receiver"], "home-receiver")
        self.assertEqual(self.finder("home-receiver"), [final])
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_concurrent_accept_and_arrival_confirm_leave_exactly_one_outcome(self):
        pickup = self.depart()
        self.open("carrier-escort", pickup["new_version"], "arrival", "arrival-race-open")
        self.propose()
        self.confirm_change()
        wait = Barrier(2)

        def attempt(action, who, body, request_id):
            signed = self.signed(who, action, body, request_id)
            wait.wait(timeout=3)
            try:
                return self.gateway.command(signed)
            except Fault as exc:
                return exc.code

        change = {"trip": TRIP, "change": CHANGE, "candidate": "backup-receiver"}
        with ThreadPoolExecutor(2) as workers:
            accept_job = workers.submit(attempt, "accept-receiver-change", "backup-receiver",
                                        change, "race-accept")
            confirm_job = workers.submit(attempt, "confirm-custody", "home-receiver",
                                         {"ceremony": "arrival-race-open", "patient_alias": PATIENT},
                                         "race-confirm")
            accepted, confirmed = accept_job.result(), confirm_job.result()
        outcomes = [accepted, confirmed]
        if isinstance(confirmed, dict):
            # 原人先完成确认：改约不得改变已完成的接收。
            self.assertEqual(accepted, "not_in_transit")
            self.assertEqual(self.inspect_trip()["receiver"], "home-receiver")
            self.assertEqual(self.finder("home-receiver"), [confirmed])
        else:
            # 改约先生效：已发出的到达签认作废，原人无法再用。
            self.assertEqual(confirmed, "ceremony_ended")
            self.assertIsInstance(accepted, dict)
            self.assertEqual(self.inspect_trip()["receiver"], "backup-receiver")
            self.fault("not_found", self.inspect_trip, "home-receiver")
        self.assertEqual(sum(isinstance(item, dict) for item in outcomes), 1)
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_sibling_trip_receiver_relation_is_untouched(self):
        self.depart()
        other = "other-transfer"
        created = self.new_trip(other)
        self.assign(other, "plan-other", created["version"], driver="backup-driver",
                    escort="backup-escort", vehicle="alt-van")
        self.affirm("backup-driver", other, "plan-other")
        self.affirm("backup-escort", other, "plan-other")
        ready = self.inspect_trip(trip=other)
        self.open("ward-assister", ready["version"], "pickup", "pickup-other", trip=other)
        self.confirm("backup-escort", "pickup-other")
        # 只改约第一单。
        self.propose()
        self.confirm_change()
        self.accept()
        # 另一行程的接收关系不变。
        self.assertEqual(self.inspect_trip("home-receiver", other)["patient_alias"], PATIENT)
        self.fault("not_found", self.inspect_trip, "backup-receiver", other)
        stage = self.open("backup-escort", self.inspect_trip(trip=other)["version"], "arrival",
                          "arrival-other", trip=other)
        self.assertEqual(stage["counterpart"], "home-receiver")
        final = self.confirm("home-receiver", stage["ceremony"])
        self.assertEqual(final["second_worker"], "home-receiver")
        self.assertEqual(self.inspect_trip(trip=other)["stage"], "delivered")
        self.assertTrue(self.gateway.inspect()["ok"])


class Loopback(Scenario):
    def setUp(self):
        super().setUp()
        self.server = Server(0, self.gateway)
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        self.thread.start()
        self.addCleanup(self.close)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def badge_file(self, who):
        path = self.root / f"{who}.badge"
        if not path.exists():
            badge = self.badges[who]
            files.save_badge(path, {"badge": badge.code, "worker": badge.worker,
                                    "key": badge.key.hex(), "valid_until": badge.valid_until})
        return path

    def cli(self, module, who, *argv):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = module.main(["--badge", str(self.badge_file(who)),
                                "--port", str(self.server.server_port), *argv])
        self.assertEqual(code, 0)
        return json.loads(stdout.getvalue())

    def submit(self, who, action, request_id, body):
        document = self.root / f"doc-{request_id}.json"
        document.write_text(json.dumps(body), encoding="utf-8")
        return self.cli(terminal, who, "submit", action, request_id, str(document))

    def depart_over_wire(self):
        created = self.submit("ward-planner", "request-trip", "wire-create", self.trip_document())
        self.submit("carrier-desk", "assign-crew", "wire-assign", {
            "trip": TRIP, "plan": PLAN, "version": created["version"],
            "driver": "carrier-driver", "escort": "carrier-escort", "vehicle": "demo-van",
        })
        involvement = {"trip": TRIP, "plan": PLAN}
        self.submit("carrier-driver", "acknowledge", "wire-driver", involvement)
        ready = self.submit("carrier-escort", "acknowledge", "wire-escort", involvement)
        self.submit("ward-assister", "open-custody", "wire-open", {
            "trip": TRIP, "version": ready["version"], "ceremony": "pickup-wire",
            "kind": "pickup", "patient_alias": PATIENT,
        })
        return self.submit("carrier-escort", "confirm-custody", "wire-pickup",
                           {"ceremony": "pickup-wire", "patient_alias": PATIENT})

    def test_roles_complete_rebooking_through_terminal_and_loopback(self):
        pickup = self.depart_over_wire()
        change = {"trip": TRIP, "change": CHANGE, "candidate": "backup-receiver"}
        proposal = self.submit("home-receiver", "propose-receiver-change", "wire-propose", change)
        self.assertEqual(proposal["state"], "proposed")
        # 预约人的确认经本机队列暂存后发送。
        document = self.root / "confirm.json"
        document.write_text(json.dumps(change), encoding="utf-8")
        queue_path = self.root / "outbox.sqlite3"
        prepared = self.cli(terminal_queue, "ward-planner", "--queue", str(queue_path),
                            "prepare", "confirm-receiver-change", "wire-confirm", str(document))
        self.assertEqual(prepared["state"], "pending")
        sent = self.cli(terminal_queue, "ward-planner", "--queue", str(queue_path), "send")
        self.assertEqual(sent["items"][0]["state"], "applied")
        self.assertEqual(sent["items"][0]["result"]["state"], "confirmed")
        accepted = self.submit("backup-receiver", "accept-receiver-change", "wire-accept", change)
        self.assertEqual(accepted["receiver"], "backup-receiver")
        self.assertEqual(accepted["version"], pickup["new_version"] + 1)
        # 终端清单反映新旧权限。
        relieved = self.cli(terminal, "backup-receiver", "work")
        self.assertEqual([item["trip"] for item in relieved["items"]], [TRIP])
        self.assertEqual(self.cli(terminal, "home-receiver", "work")["items"], [])
        self.assertEqual(self.cli(terminal, "home-receiver", "pending")["items"], [])
        # 随车照护员重新发出到达签认，新接收人完成交付。
        self.submit("carrier-escort", "open-custody", "wire-arrival", {
            "trip": TRIP, "version": accepted["version"], "ceremony": "arrival-wire",
            "kind": "arrival", "patient_alias": PATIENT,
        })
        final = self.submit("backup-receiver", "confirm-custody", "wire-receive",
                            {"ceremony": "arrival-wire", "patient_alias": PATIENT})
        self.assertEqual(final["second_worker"], "backup-receiver")
        self.assertEqual(self.cli(terminal, "ward-planner", "work")["items"][0]["stage"],
                         "delivered")
        self.assertTrue(self.gateway.inspect()["ok"])
