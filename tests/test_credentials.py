"""核对设备、资格边界、事务回执和登记权限。"""

import sqlite3

from transferdesk.credentials import proof
from transferdesk.service import Gateway
from support import EPOCH, TRIP, Scenario


class Credentials(Scenario):
    def test_challenge_for_one_body_and_request_cannot_be_used_for_another(self):
        signed = self.signed("ward-planner", "request-trip", self.trip_document(), "test-request")
        changed = signed | {"body": self.trip_document(equipment=["lift"])}
        response = self.fault("authentication_failed", self.gateway.command, changed)
        self.assertEqual(response.status, 401)
        self.fault("authentication_failed", self.gateway.command, signed | {"request": "other-request"})
        created = self.gateway.command(signed)
        self.assertEqual(created["stage"], "requested")
        self.fault("authentication_failed", self.gateway.command, signed)
        self.assertEqual(self.gateway.inspect()["counts"]["trips"], 1)

    def test_fresh_proof_allows_lost_reply_retry_once_and_persists_across_restart(self):
        first = self.act("ward-planner", "request-trip", self.trip_document(), "resend-trip")
        renewed_gateway = Gateway(self.database, self.master, self.clock)
        candidate = self.signed("ward-planner", "request-trip", self.trip_document(), "resend-trip")
        self.assertEqual(renewed_gateway.command(candidate), first)
        self.fault("request_reused", self.act, "ward-planner", "request-trip",
                   self.trip_document(equipment=["lift"]), "resend-trip")
        with self.database.transaction() as cx:
            count = cx.execute("SELECT count(*) FROM actions WHERE worker='ward-planner'").fetchone()[0]
        self.assertEqual(count, 1)
        self.assertTrue(renewed_gateway.inspect()["ok"])

    def test_valid_but_unauthorised_request_consumes_nonce_and_leaves_no_side_effects(self):
        self.new_trip()
        body = {"trip": TRIP, "version": 1, "reason": "合成拒绝"}
        wrong = self.signed("other-dispatcher", "cancel-trip", body, "outside-cancel")
        self.fault("forbidden", self.gateway.command, wrong)
        self.fault("authentication_failed", self.gateway.command, wrong)
        self.assertEqual(self.inspect_trip()["stage"], "requested")
        with self.database.transaction() as cx:
            self.assertIsNone(cx.execute("SELECT 1 FROM actions WHERE identifier='outside-cancel'").fetchone())

    def test_certificates_and_badges_set_strict_expiration_bounds(self):
        new = self.badge("ward-planner", "short-credential", lifetime=20)
        req = self.envelope(new, "list-trips", {})
        stamp = self.gateway.request_challenge(req.preflight())
        self.assertEqual(stamp["expires_at"], self.clock() + 20)
        self.clock.advance(19)
        self.assertEqual(self.gateway.command(req.complete(stamp))["items"], [])
        renewed = self.signed(new, "list-trips", {})
        self.clock.advance(1)
        self.fault("authentication_failed", self.gateway.command, renewed)
        self.fault("authentication_failed", self.gateway.request_challenge, req.preflight())
        self.clock.advance(proof.HISTORY_SECONDS)
        self.assertEqual(self.gateway.expire_challenges()["removed_challenges"], 2)

    def test_disabling_institution_and_reenabling_does_not_revive_old_badge(self):
        req = self.signed("ward-planner", "request-trip", self.trip_document())
        first = self.gateway.enable("employer", "demo-facility", False)
        self.assertTrue(first["changed"])
        self.gateway.enable("employer", "demo-facility", True)
        self.fault("authentication_failed", self.gateway.command, req)
        self.fault("authentication_failed", self.act, "ward-planner", "list-trips", {})
        replacement = self.badge("ward-planner", "new-ward-badge")
        self.assertEqual(self.act(replacement, "request-trip", self.trip_document())["stage"], "requested")
        report = self.gateway.roster_report({"type": "worker", "employer": "demo-facility"})
        planner = next(item for item in report["items"] if item["code"] == "ward-planner")
        self.assertEqual(planner["eligible_badges"], 1)
        self.assertEqual(planner["epoch"], 2)

    def test_limit_is_per_badge_and_expiry_frees_open_challenges(self):
        req = self.envelope("ward-planner", "list-trips", {})
        for _ in range(proof.MAX_OPEN):
            self.gateway.request_challenge(req.preflight())
        error = self.fault("challenge_limit", self.gateway.request_challenge, req.preflight())
        self.assertEqual(error.status, 429)
        other = self.envelope("ward-assister", "list-trips", {})
        self.gateway.request_challenge(other.preflight())
        self.clock.advance(proof.CHALLENGE_TTL)
        new = self.gateway.request_challenge(req.preflight())
        self.assertEqual(new["issued_at"], self.clock())

    def test_roster_import_is_atomic_and_separates_adjacent_qualification_periods(self):
        manifest = {
            "employers": [{"code": "roster-new", "kind": "facility", "label": "测试机构", "region": "demo-region"}],
            "workers": [{"code": "roster-agent", "employer": "roster-new", "role": "driver", "display": "合成员工"}],
        }
        before = self.gateway.inspect()
        self.fault("invalid_choice", self.gateway.import_roster, manifest)
        self.assertEqual(before, self.gateway.inspect())
        data = {"worker_certificates": [
            {"code": "cert-future", "worker": "carrier-driver", "start": EPOCH + 86_400,
             "finish": EPOCH + 172_800},
        ]}
        self.gateway.import_roster(data)
        self.fault("certificate_overlap", self.gateway.import_roster, {"worker_certificates": [
            {"code": "cert-overlap", "worker": "carrier-driver", "start": EPOCH + 100, "finish": EPOCH + 90_000},
        ]})
        history = self.gateway.qualifications_history({"type": "worker", "code": "carrier-driver"})
        self.assertEqual([item["state"] for item in history["items"]], ["current", "scheduled"])
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_audit_events_are_read_isolated_and_immutable(self):
        self.new_trip()
        audit = self.act("facility-auditor", "view-audit", {"limit": 80})
        self.assertIn("trip_requested", [event["action"] for event in audit["items"]])
        outsider = self.act("other-auditor", "view-audit", {"limit": 80})
        self.assertNotIn(TRIP, [event["trip"] for event in outsider["items"]])
        self.fault("forbidden", self.act, "ward-planner", "view-audit", {})
        with self.assertRaises(sqlite3.IntegrityError):
            with self.database.transaction(write=True) as cx:
                cx.execute("UPDATE events SET actor='other-actor'")
        self.assertTrue(self.gateway.inspect()["audit"]["valid"])
