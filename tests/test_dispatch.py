"""验证派遣资格、预约独占和重派对续办的影响。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from transferdesk.contract import Fault
from support import EPOCH, PLAN, TRIP, Scenario


class Dispatch(Scenario):
    def test_dispatch_requires_own_current_roles_vehicle_and_equipment(self):
        self.new_trip()
        data = {"trip": TRIP, "version": 1, "plan": PLAN, "driver": "carrier-driver",
                "escort": "carrier-escort", "vehicle": "demo-van"}
        self.fault("forbidden", self.act, "other-dispatcher", "assign-crew", data)
        self.fault("forbidden", self.assign, driver="carrier-escort")
        self.fault("equipment_missing", self.assign, vehicle="small-van")
        self.assertEqual(self.inspect_trip()["stage"], "requested")
        result = self.assign()
        self.assertEqual(result["version"], 2)
        self.fault("forbidden", self.affirm, "backup-driver")
        self.assertEqual(self.inspect_trip()["plan"]["confirmed_roles"], [])
        first = self.affirm("carrier-driver")
        self.assertEqual(first["stage"], "assigned")
        self.assertEqual(first, self.affirm("carrier-driver"))
        self.assertEqual(self.affirm("carrier-escort")["stage"], "ready")
        self.assertEqual(self.inspect_trip()["plan"]["confirmed_roles"], ["driver", "escort"])

    def test_assignment_checks_future_duration_not_merely_present_validity(self):
        self.gateway.withdraw("vehicle", "cert-demo-van")
        self.gateway.import_roster({"vehicle_certificates": [
            {"code": "cert-short-van", "vehicle": "demo-van", "start": EPOCH - 100, "finish": EPOCH + 1199},
        ]})
        self.new_trip()
        self.fault("vehicle_unqualified", self.assign)
        good = self.assign(vehicle="alt-van")
        self.assertEqual(good["stage"], "assigned")
        info = self.gateway.roster_report({"type": "vehicle", "employer": "demo-carrier", "limit": 1})
        self.assertEqual(info["items"][0]["open_assignments"], 1)
        self.assertEqual(info["next_after"], "alt-van")

    def test_two_overlapping_assignments_compete_for_single_resource_pool(self):
        self.new_trip()
        self.new_trip("other-transfer", patient_alias="sampleb178")
        lock = Barrier(2)

        def run(name, plan):
            lock.wait(timeout=3)
            try:
                return self.assign(name, plan)
            except Fault as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=2) as workers:
            futures = [workers.submit(run, TRIP, PLAN), workers.submit(run, "other-transfer", "plan-other")]
            result = [job.result() for job in futures]
        self.assertEqual(result.count("resource_reserved"), 1)
        self.assertEqual(self.gateway.inspect()["counts"]["plans"], 1)

    def test_disjoint_windows_can_schedule_and_revoked_future_certificate_is_narrow(self):
        self.new_trip()
        self.assign()
        self.new_trip("future-transfer", window_start=EPOCH + 1200, window_end=EPOCH + 1800)
        second = self.assign("future-transfer", "plan-future")
        self.assertEqual(second["stage"], "assigned")
        self.gateway.import_roster({"worker_certificates": [
            {"code": "cert-later", "worker": "carrier-driver", "start": EPOCH + 86_400, "finish": EPOCH + 187_400},
        ]})
        withdrawn = self.gateway.withdraw("worker", "cert-later")
        self.assertEqual(withdrawn["affected_trips"], [])
        self.assertEqual(self.inspect_trip(trip="future-transfer")["stage"], "assigned")
        invalidated = self.gateway.withdraw("worker", "cert-carrier-driver")
        self.assertEqual(set(invalidated["affected_trips"]), {TRIP, "future-transfer"})
        self.assertEqual(self.inspect_trip()["stage"], "requested")

    def test_amend_closes_pending_handoff_and_releases_resources_for_new_carrier(self):
        status = self.ready()
        opened = self.open("ward-assister", status["version"], "pickup", "pickup-before-amend")
        result = self.act("ward-planner", "amend-trip", {
            "trip": TRIP, "version": status["version"], "carrier": "other-carrier",
            "receiver": "backup-receiver", "window_start": EPOCH, "window_end": EPOCH + 1000,
            "equipment": ["lift"],
        })
        self.assertEqual(result["stage"], "requested")
        self.fault("ceremony_ended", self.confirm, "carrier-escort", opened["ceremony"])
        self.fault("not_found", self.inspect_trip, "carrier-desk")
        self.assertEqual(self.inspect_trip("other-dispatcher")["stage"], "requested")
        self.new_trip("reuse-resources")
        self.assertEqual(self.assign("reuse-resources", "plan-reuse")["stage"], "assigned")

    def test_release_before_departure_and_manual_expiry_sweep(self):
        status = self.ready()
        result = self.act("carrier-desk", "release-crew", {
            "trip": TRIP, "plan": PLAN, "version": status["version"], "reason": "crew_unavailable",
        })
        self.assertEqual(result["stage"], "requested")
        self.assertEqual(result["custody_org"], "demo-facility")
        self.assign(plan="plan-new", version=result["version"])
        self.clock.advance(1200)
        sweep = self.gateway.sweep({"limit": 5})
        self.assertEqual(sweep["checked"], 1)
        self.assertEqual(sweep["actions"][0]["reason"], "pickup_window_ended")
        self.assertEqual(self.inspect_trip()["stage"], "requested")
        self.assertEqual(self.gateway.sweep({})["checked"], 0)
