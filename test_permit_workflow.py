import json
from http.client import HTTPConnection
from threading import Thread
import unittest

from evidence_desk import EvidenceDesk
from permit_core import DATA, PermitError, PermitStore, read_json
from permit_desk import PermitDesk


def fixture_store(now=125):
    return PermitStore(read_json(DATA / "register.json"), data_folder=DATA, now=now)


class PermitDomainWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.store = fixture_store()
        self.messages = read_json(DATA / "messages.json")

    def test_schedule_change_separates_unstarted_and_active_work(self):
        self.store.ingest_messages(self.messages[:3])
        impact = self.store.schedule_impact(at=126)
        by_ref_segment = {(i["ref"], i["segment"]): i for i in impact["items"]}

        active = by_ref_segment[("p-7", "R11")]
        self.assertEqual(active["classification"], "active_must_clear_path")
        self.assertIn("腾出通路", active["classification_zh"])

        r12 = by_ref_segment[("p-7", "R12")]
        self.assertEqual(r12["classification"], "can_reschedule_before_start")
        p8 = by_ref_segment[("p-8", "R12")]
        self.assertEqual(p8["classification"], "can_reschedule_before_start")
        self.assertEqual(self.store.village_windows["V8"], [[138, 158]])

    def test_segment_return_keeps_shared_site_until_dependency_and_check(self):
        self.store.ingest_messages(self.messages[:4])
        applied = self.store.apply_partner_fact(
            "checkpoint-4",
            {"permit": "p-7", "segment": "R11", "physical_state": "cleared", "seen_at": 136},
        )
        self.assertEqual(applied["status"], "applied")
        r11 = self.store.permits["p-7"]["segment_states"]["R11"]
        self.assertEqual(r11["state"], "cleared")
        self.assertEqual(r11["clearance_verified_by"], "checkpoint-4")

        result = self.store.return_segments("p-7", {"segments": ["R11"], "at": 137, "crew": "crew-w"})
        self.assertFalse(result["sites"]["bay-4"]["released"])
        self.assertEqual(result["sites"]["bay-4"]["reason"], "site_still_dependent")
        self.assertEqual(result["sites"]["bay-4"]["dependent_segments"], ["R12"])
        self.assertEqual(self.store.permits["p-7"]["site_claims"]["bay-4"]["state"], "in_use")

        # R12 尚未开工；本次预留先逐段交还/改排，依赖消失后仍须实地核对。
        result = self.store.return_segments("p-7", {"segments": ["R12"], "at": 159, "crew": "crew-w"})
        self.assertFalse(result["sites"]["bay-4"]["released"])
        self.assertEqual(result["sites"]["bay-4"]["reason"], "field_verification_required")
        check = self.store.verify_site({"site": "bay-4", "permit": "p-7", "state": "clear", "at": 160, "by": "cp4"})
        self.assertTrue(any(x["permit"] == "p-7" for x in check["released"]))
        self.assertEqual(self.store.permits["p-7"]["status"], "completed")

    def test_p8_waiting_has_specific_bay_and_approval_conditions(self):
        self.store.ingest_messages(self.messages)
        report = self.store.waiting_for("p-8", at=141)
        codes = {c["code"] for c in report["conditions"]}
        self.assertIn("county_approval_required", codes)
        self.assertIn("shared_site_conflict", codes)
        self.assertIn("segment_conflict", codes)
        self.assertIn("village_passage_conflict", codes)
        site_condition = next(c for c in report["conditions"] if c["code"] == "shared_site_conflict")
        self.assertEqual(site_condition["site"], "bay-4")
        self.assertEqual(site_condition["held_by"][0]["permit"], "p-7")
        self.assertTrue(site_condition["held_by"][0]["active_segments"])

    def test_conflicting_approval_is_not_recorded(self):
        before = len(self.store.proposals["p-8"]["approvals"])
        with self.assertRaises(PermitError) as ctx:
            self.store.grant_approval(
                "p-8", {"county": "east", "segments": ["R12"], "sites": ["bay-4"], "at": 120}
            )
        self.assertEqual(ctx.exception.code, "approval_conflict")
        self.assertEqual(len(self.store.proposals["p-8"]["approvals"]), before)
        self.assertNotIn("p-8", self.store.permits)

    def test_independent_bay5_work_continues_while_bay4_blocks_p8(self):
        self.store.ingest_messages(self.messages[:3])
        approval = self.store.grant_approval("p-9", {"county": "east", "at": 105})
        self.assertEqual(approval["permit"]["id"], "p-9")
        self.store.confirm_readiness("p-9", {"ready": True, "at": 130, "by": "checkpoint-5"})
        entry = self.store.enter("p-9", {"segment": "R13", "at": 132})
        self.assertEqual(entry["segment"], "R13")

        board = self.store.board(at=141)
        self.assertTrue(any(x["permit"] == "p-9" for x in board["continuable"]))
        self.assertTrue(any(w["ref"] == "p-8" for w in board["waiting"]))

    def test_old_credential_after_handover_cannot_activate_new_pass(self):
        self.store.grant_approval("p-9", {"county": "east", "at": 105})
        old_token = self.store.permits["p-9"]["admission"]["token"]
        handover = self.store.handover({"at": 128, "by": "officer-li"})
        self.assertEqual(handover["current_shift"]["number"], 2)
        self.assertEqual(self.store.permits["p-9"]["admission"]["epoch"], 2)

        self.store.confirm_readiness("p-9", {"ready": True, "at": 130, "by": "checkpoint-5"})
        with self.assertRaises(PermitError) as ctx:
            self.store.enter("p-9", {"segment": "R13", "at": 131, "credential": old_token})
        self.assertEqual(ctx.exception.code, "stale_credential")
        self.assertNotEqual(self.store.permits["p-9"]["segment_states"]["R13"]["state"], "entered")
        self.assertEqual(self.store.permits["p-9"]["segment_states"]["R13"]["state"], "ready")

        # 合作方旧回执只能证明实际状态，不能替代新凭证/新查验。
        fact_result = self.store.apply_partner_fact(
            "checkpoint-5",
            {"permit": "p-9", "segment": "R13", "physical_state": "entered", "seen_at": 132},
        )
        self.assertFalse(fact_result["activation_performed"])
        self.assertEqual(self.store.permits["p-9"]["admission"]["epoch"], 2)

        new_token = self.store.permits["p-9"]["admission"]["token"]
        result = self.store.enter("p-9", {"segment": "R13", "at": 133, "credential": new_token})
        self.assertEqual(result["entered_at"], 133)

    def test_old_receipt_alone_cannot_activate_after_handover(self):
        self.store.grant_approval("p-9", {"county": "east", "at": 105})
        self.store.handover({"at": 128})
        with self.assertRaises(PermitError) as ctx:
            self.store.activate_admission(
                "p-9", {"receipt": {"desk": "checkpoint-5", "seen_at": 132}, "at": 133}
            )
        self.assertEqual(ctx.exception.code, "receipt_cannot_activate_credential")
        self.assertEqual(self.store.permits["p-9"]["admission"]["status"], "issued")

    def test_report_is_idempotent_and_unknown_permit_is_retained(self):
        body = {"event_id": "up-1", "kind": "entry", "permit": "ghost", "segment": "R13", "at": 132}
        first = self.store.receive_report(body)
        second = self.store.receive_report(body)
        self.assertFalse(first["applied"])
        self.assertTrue(second["idempotent_replay"])
        self.assertEqual(len(self.store.inbox), 1)
        self.assertTrue(any(d["code"] == "permit_not_found" for d in self.store.discrepancies))

    def test_local_evidence_fallback_supports_retry_without_external_desk(self):
        synced = self.store.sync_messages(after=0)
        self.assertEqual(synced["cursor"], 4)
        first = self.store.sync_partner()
        self.assertTrue(any(r["status"] == "temporarily_unavailable" for r in first["results"]))
        second = self.store.sync_partner()
        self.assertTrue(
            any(r.get("result", {}).get("physical_state") == "cleared" for r in second["results"])
        )

    def test_next_crew_cannot_enter_until_shared_site_actually_released(self):
        self.store.ingest_messages(self.messages)
        self.store.return_segments("p-7", {"segments": ["R11", "R12"], "at": 159, "crew": "crew-w"})
        self.store.reschedule(
            "p-8", {"window": [160, 205], "county": "east", "at": 142}
        )
        self.store.confirm_readiness("p-8", {"ready": True, "at": 159})

        with self.assertRaises(PermitError) as ctx:
            self.store.enter("p-8", {"at": 160})
        self.assertIn(
            "shared_site_conflict", [b["code"] for b in ctx.exception.details["blockers"]]
        )

        self.store.verify_site(
            {"site": "bay-4", "permit": "p-7", "state": "clear", "at": 159, "by": "cp4"}
        )
        entry = self.store.enter("p-8", {"at": 160})
        self.assertEqual(entry["segment"], "R12")

    def test_handover_report_lists_commitments_pending_and_returners(self):
        self.store.ingest_messages(self.messages)
        before_verification = self.store.shift_report()
        self.assertTrue(
            any(x["type"] == "verify_segment_clearance" for x in before_verification["pending_field_actions"])
        )

        self.store.apply_partner_fact(
            "checkpoint-4",
            {"permit": "p-7", "segment": "R11", "physical_state": "cleared", "seen_at": 136},
        )
        report = self.store.shift_report()
        self.assertTrue(any(c.get("permit") == "p-7" for c in report["shift"]["commitments"]))
        self.assertTrue(any(x["permit"] == "p-7" and x["crew"] == "crew-w" for x in report["returnable_by"]))
        self.assertFalse(
            any(x["type"] == "verify_segment_clearance" for x in report["pending_field_actions"])
        )

        closed = self.store.handover({"at": 145})
        self.assertIn("open_commitments", closed["completed_shift"])
        self.assertEqual(self.store.shift_number, 2)
        # 交班后同一流程仍可受理新申请。
        created = self.store.submit_proposal(
            {"id": "p-20", "crew": "crew-n", "segments": ["R13"], "sites": ["bay-5"], "window": [210, 240]}
        )
        self.assertEqual(created["proposal"]["id"], "p-20")


class PermitHttpIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.evidence = EvidenceDesk(0)
        self.addCleanup(self.evidence.server_close)
        evidence_thread = Thread(target=self.evidence.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        evidence_thread.start()
        self.addCleanup(evidence_thread.join, 2)
        self.addCleanup(self.evidence.shutdown)

        self.server = PermitDesk(0, evidence_url=f"http://127.0.0.1:{self.evidence.server_port}")
        self.addCleanup(self.server.server_close)
        permit_thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        permit_thread.start()
        self.addCleanup(permit_thread.join, 2)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, parse_json=True):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            payload = json.dumps(body).encode() if body is not None else None
            headers = {"Content-Type": "application/json"} if payload else {}
            connection.request(method, path, payload, headers)
            response = connection.getresponse()
            raw = response.read()
            if not parse_json:
                return response.status, raw.decode("utf-8")
            return response.status, json.loads(raw)
        finally:
            connection.close()

    def test_http_board_static_and_evidence_retry_flow(self):
        status, html = self.request("GET", "/", parse_json=False)
        self.assertEqual(status, 200)
        self.assertIn("作业许可", html)

        status, board = self.request("GET", "/api/board")
        self.assertEqual(status, 200)
        self.assertIn("p-7", [p["id"] for p in board["permits"]])

        status, synced = self.request("POST", "/api/sync/messages", {})
        self.assertEqual(status, 200)
        self.assertEqual(synced["cursor"], 4)

        status, partner = self.request("POST", "/api/sync/partner", {})
        self.assertEqual(status, 200)
        self.assertTrue(any(r["status"] == "temporarily_unavailable" for r in partner["results"]))

        status, partner = self.request("POST", "/api/sync/partner", {})
        self.assertEqual(status, 200)
        self.assertTrue(any(r.get("result", {}).get("physical_state") == "cleared" for r in partner["results"]))

        status, waiting = self.request("GET", "/api/waiting?permit=p-8&at=141")
        self.assertEqual(status, 200)
        self.assertFalse(waiting["can_enter"])
        self.assertIn("shared_site_conflict", {c["code"] for c in waiting["conditions"]})

    def test_http_blocked_entry_returns_409_with_conditions(self):
        status, result = self.request("POST", "/api/permits/p-8/enter", {"at": 141})
        self.assertEqual(status, 404)
        self.assertEqual(result["status"], "permit_not_found")

        self.request("POST", "/api/sync/messages", {})
        status, approval = self.request(
            "POST", "/api/proposals/p-9/approvals", {"county": "east", "at": 105}
        )
        self.assertEqual(status, 200, approval)
        status, blocked = self.request("POST", "/api/permits/p-9/enter", {"at": 132})
        self.assertEqual(status, 409)
        self.assertEqual(blocked["status"], "entry_blocked")
        self.assertIn("field_readiness_required", {c["code"] for c in blocked["waiting"]["conditions"]})


if __name__ == "__main__":
    unittest.main()
