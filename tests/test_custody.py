"""验证床旁双边签认、资格停用、恢复和并发。"""

from concurrent.futures import ThreadPoolExecutor
import sqlite3
from threading import Barrier

from transferdesk.contract import Fault
from support import EPOCH, OTHER, PATIENT, TRIP, Scenario


class Custody(Scenario):
    def test_two_sided_handoffs_freeze_proofs_and_scope_patient_alias(self):
        ready = self.ready()
        self.assertNotIn("patient_alias", self.inspect_trip("carrier-driver"))
        self.assertNotIn("patient_alias", self.inspect_trip("home-receiver"))
        self.assertEqual(self.inspect_trip("carrier-escort")["patient_alias"], PATIENT)
        self.fault("forbidden", self.open, "carrier-driver", ready["version"], "pickup", "bad-start")
        self.fault("alias_mismatch", self.open, "ward-assister", ready["version"], "pickup", "bad-alias", alias=OTHER)
        started = self.open("ward-assister", ready["version"], "pickup", "pickup-good")
        inbox = self.act("carrier-escort", "pending-stamps", {})
        self.assertEqual(inbox["items"][0]["code"], started["ceremony"])
        self.assertEqual(self.act("carrier-driver", "pending-stamps", {})["items"], [])
        self.fault("forbidden", self.confirm, "backup-escort", started["ceremony"])
        self.fault("alias_mismatch", self.confirm, "carrier-escort", started["ceremony"], alias=OTHER)
        self.assertEqual(self.inspect_trip()["custody_org"], "demo-facility")
        pickup = self.confirm("carrier-escort", started["ceremony"], "echo-pickup")
        self.assertEqual(self.confirm("carrier-escort", started["ceremony"], "echo-pickup"), pickup)
        self.assertEqual(pickup["to_employer"], "demo-carrier")
        self.assertEqual(self.finder("home-receiver"), [])
        self.assertEqual(self.inspect_trip("home-receiver")["patient_alias"], PATIENT)
        stage = self.open("carrier-escort", pickup["new_version"], "arrival", "arrival-good")
        self.fault("forbidden", self.confirm, "backup-receiver", stage["ceremony"])
        final = self.confirm("home-receiver", stage["ceremony"])
        self.assertEqual(final["to_employer"], "demo-home")
        self.assertEqual(self.finder("home-receiver"), [final])
        self.assertEqual(self.inspect_trip()["stage"], "delivered")
        self.assertEqual([row["stage"] for row in self.finder("facility-auditor")], ["pickup", "arrival"])
        self.fault("not_found", self.inspect_trip, "other-auditor")
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_retirement_of_starter_badge_requires_new_handoff_without_moving_custody(self):
        ready = self.ready()
        first = self.open("ward-assister", ready["version"], "pickup", "first-no-longer")
        retired = self.gateway.retire_badge("badge-ward-assister")
        self.assertEqual(retired["interrupted_stamps"], 1)
        self.fault("ceremony_ended", self.confirm, "carrier-escort", first["ceremony"])
        self.assertEqual(self.inspect_trip()["custody_org"], "demo-facility")
        self.assertEqual(self.finder("facility-auditor"), [])
        fresh = self.badge("ward-assister", "replacement-ward-badge")
        new = self.open(fresh, ready["version"], "pickup", "same-role-new-badge")
        self.assertEqual(self.confirm("carrier-escort", new["ceremony"])["to_employer"], "demo-carrier")

    def test_two_current_qualifications_are_required_at_renewed_custody(self):
        pickup = self.pickup()
        arrival = self.open("carrier-escort", pickup["new_version"], "arrival", "arrival-before-hold")
        paused = self.gateway.enable("vehicle", "demo-van", False)
        self.assertEqual(paused["affected_trips"], [TRIP])
        self.fault("ceremony_ended", self.confirm, "home-receiver", arrival["ceremony"])
        self.gateway.enable("vehicle", "demo-van", True)
        state = self.inspect_trip("carrier-desk")
        self.assertTrue(state["suspended"])
        self.assertEqual(state["custody_org"], "demo-carrier")
        self.assertEqual([row["seq"] for row in self.finder("carrier-desk")], [pickup["seq"]])
        self.new_trip("separate-transfer", window_start=EPOCH + 1500, window_end=EPOCH + 1900)
        self.fault("resource_reserved", self.assign, "separate-transfer", "plan-disjoint")
        plan = self.act("carrier-desk", "refresh-crew", {
            "trip": TRIP, "version": state["version"], "plan": "plan-refresh",
        })
        first = self.affirm("carrier-driver", plan=plan["plan"])
        self.assertTrue(first["suspended"])
        self.fault("trip_suspended", self.open, "carrier-escort", first["version"], "arrival", "arrival-too-soon")
        second = self.affirm("carrier-escort", plan=plan["plan"])
        self.assertFalse(second["suspended"])
        renewed = self.open("carrier-escort", second["version"], "arrival", "arrival-after-review")
        delivered = self.confirm("home-receiver", renewed["ceremony"])
        self.assertEqual(delivered["plan"], "plan-refresh")
        self.assertEqual([r["plan"] for r in self.finder("carrier-desk")], ["plan-primary", "plan-refresh"])
        self.assertEqual(self.assign("separate-transfer", "plan-released-now")["stage"], "assigned")

    def test_concurrent_confirmation_leaves_exactly_one_custody_transfer(self):
        ready = self.ready()
        self.open("ward-assister", ready["version"], "pickup", "race-pickup")
        wait = Barrier(2)

        def attempt(index):
            signed = self.signed("carrier-escort", "confirm-custody", {
                "ceremony": "race-pickup", "patient_alias": PATIENT,
            }, f"claim-race-{index}")
            wait.wait(timeout=3)
            try:
                return self.gateway.command(signed)
            except Fault as exc:
                return exc.code

        with ThreadPoolExecutor(2) as workers:
            results = list(workers.map(attempt, (0, 1)))
        self.assertEqual(results.count("ceremony_ended"), 1)
        self.assertEqual(len(self.finder("facility-auditor")), 1)
        self.assertEqual(self.inspect_trip()["stage"], "in_care")

    def test_audit_error_leaves_custody_and_receipt_uncommitted(self):
        ready = self.ready()
        self.open("ward-assister", ready["version"], "pickup", "audit-failure")
        with self.database.transaction(write=True) as cx:
            cx.execute("""CREATE TRIGGER simulate_error BEFORE INSERT ON events
                          WHEN NEW.action='custody_transferred'
                          BEGIN SELECT RAISE(ABORT,'temporary harness failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.confirm("carrier-escort", "audit-failure")
        self.assertEqual(self.finder("carrier-desk"), [])
        self.assertEqual(self.inspect_trip()["stage"], "ready")
        with self.database.transaction(write=True) as cx:
            cx.execute("DROP TRIGGER simulate_error")
        one = self.confirm("carrier-escort", "audit-failure", "after-repair")
        self.assertEqual(one, self.confirm("carrier-escort", "audit-failure", "after-repair"))
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_prior_in_care_overrun_blocks_even_preassigned_next_trip(self):
        ready = self.ready()
        next_trip = "scheduled-later"
        self.new_trip(next_trip, window_start=EPOCH + 1200, window_end=EPOCH + 1800)
        self.assign(next_trip, "later-plan")
        self.affirm("carrier-driver", next_trip, "later-plan")
        next_version = self.affirm("carrier-escort", next_trip, "later-plan")["version"]
        self.open("ward-assister", ready["version"], "pickup", "earlier-pickup")
        pick = self.confirm("carrier-escort", "earlier-pickup")
        self.clock.advance(1200)
        self.fault("care_already_assumed", self.open, "ward-assister", next_version,
                   "pickup", "next-pickup", trip=next_trip)
        end = self.open("carrier-escort", pick["new_version"], "arrival", "earlier-arrival")
        self.confirm("home-receiver", end["ceremony"])
        self.assertEqual(self.open("ward-assister", next_version, "pickup", "next-pickup",
                                   trip=next_trip)["kind"], "pickup")

    def test_expired_opening_is_replaced_and_receipt_integrity_can_identify_bad_stage(self):
        ready = self.ready()
        draft = self.open("ward-assister", ready["version"], "pickup", "first-open")
        self.fault("ceremony_in_progress", self.open, "backup-ward", ready["version"], "pickup", "duplicate-open")
        self.clock.advance(draft["expires_at"] - self.clock())
        self.fault("ceremony_expired", self.confirm, "carrier-escort", "first-open")
        latest = self.open("backup-ward", ready["version"], "pickup", "later-valid")
        proof = self.confirm("carrier-escort", latest["ceremony"])
        with self.database.transaction(write=True) as cx:
            cx.execute("UPDATE trips SET custody_org=sender WHERE code=?", (TRIP,))
        self.assertEqual(proof["to_employer"], "demo-carrier")
        report = self.gateway.inspect()
        self.assertTrue(report["audit"]["valid"])
        self.assertFalse(report["ok"])
        self.assertIn({"kind": "custody_owner", "trip": TRIP}, report["problems"])
