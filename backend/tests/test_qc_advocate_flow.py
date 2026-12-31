"""End-to-End Integration Tests for Legal QC Advocate Verification Workflow."""

import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

# Use an isolated temporary SQLite database so production users.db is untouched
_TMP_DIR = tempfile.mkdtemp(prefix="wd_qc_test_")
_TMP_DB = os.path.join(_TMP_DIR, "test_users.db")
os.environ["SQLITE_DB_PATH"] = _TMP_DB
os.environ["SMTP_HOST"] = ""  # Force dev console fallback during test

from fastapi import HTTPException

from app.core import config as app_config
from app.core import state as app_state
from app.core.security import hash_password
from app.main import app
from app.routers import qc_advocate as qc


def _fake_request():
    return SimpleNamespace(headers={"x-real-ip": "127.0.0.1"}, client=SimpleNamespace(host="127.0.0.1"))


class TestLegalQcAdvocateWorkflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app_config.SQLITE_DB_PATH = _TMP_DB
        app_state.SQLITE_DB_PATH = _TMP_DB
        app_state._redis_available = False
        app_state.init_sqlite_db()

        conn = app_state.get_sqlite_conn()
        cur = conn.cursor()
        pwd = hash_password("TestPass123!")
        seed_users = [
            ("superadmin@watchdogai.in", pwd, "Super Admin", "super_admin", "watchdog_internal", "Watch Dog AI", 1),
            ("orgadmin@acme.com", pwd, "Acme Org Admin", "org_admin", "ORG-acme", "Acme Corp", 1),
            ("customer@client.com", pwd, "Ravi Customer", "law_professional", None, None, 1),
        ]
        for email, ph, name, role, tid, org, appr in seed_users:
            cur.execute(
                """
                INSERT OR IGNORE INTO users (email, password_hash, full_name, role, tenant_id, organization_name, is_approved, subscription_status)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'purchased');
                """,
                (email, ph, name, role, tid, org, appr),
            )
        conn.commit()
        conn.close()

    def test_00_routes_registered_on_fastapi_app(self):
        route_paths = set(app.openapi().get("paths", {}).keys())
        expected = {
            "/api/qc/own-risk-disclaimer",
            "/api/qc/requests",
            "/api/qc/my-requests",
            "/api/qc/requests/{request_id}/report",
            "/api/qc/advocates",
            "/api/qc/advocates/{user_id}",
            "/api/qc/admin/requests",
            "/api/qc/admin/requests/{request_id}",
            "/api/qc/admin/requests/{request_id}/auto-split",
            "/api/qc/admin/tasks/{task_id}/reassign",
            "/api/qc/admin/tasks/{task_id}/rework",
            "/api/qc/admin/requests/{request_id}/approve-dispatch",
            "/api/qc/workbench/tasks",
            "/api/qc/workbench/tasks/{task_id}/items",
            "/api/qc/workbench/items/{item_id}",
            "/api/qc/workbench/tasks/{task_id}/bulk-verdict",
            "/api/qc/workbench/tasks/{task_id}/submit",
        }
        missing = expected - route_paths
        self.assertFalse(missing, f"Missing routes on FastAPI app: {missing}")

    def test_01_rbac_blocks_external_org_admin(self):
        with self.assertRaises(HTTPException) as ctx1:
            app_state.get_current_qc_admin("orgadmin@acme.com")
        self.assertEqual(ctx1.exception.status_code, 403)

        with self.assertRaises(HTTPException) as ctx2:
            app_state.get_current_super_admin("orgadmin@acme.com")
        self.assertEqual(ctx2.exception.status_code, 403)

        with self.assertRaises(HTTPException) as ctx3:
            app_state.get_current_qc_advocate("customer@client.com")
        self.assertEqual(ctx3.exception.status_code, 403)

    def test_02_super_admin_creates_qc_team(self):
        # Create 1 qc_advocate_admin + 10 qc_advocate_users
        res_adm = qc.create_advocate_account(
            qc.CreateAdvocateRequest(
                email="qc.head@watchdogai.in",
                full_name="Adv. Meera (Head)",
                password="Password123",
                role="qc_advocate_admin",
                max_daily_capacity=500,
            ),
            super_admin_email="superadmin@watchdogai.in",
        )
        self.assertTrue(res_adm["success"])

        for i in range(1, 11):
            res_u = qc.create_advocate_account(
                qc.CreateAdvocateRequest(
                    email=f"advocate{i}@watchdogai.in",
                    full_name=f"Advocate {i}",
                    password="Password123",
                    role="qc_advocate_user",
                    max_daily_capacity=200,
                ),
                super_admin_email="superadmin@watchdogai.in",
            )
            self.assertTrue(res_u["success"])

        # QC Advocate Admin passes role guard and sees all 11 internal legal team members
        self.assertEqual(app_state.get_current_qc_admin("qc.head@watchdogai.in"), "qc.head@watchdogai.in")
        res_list = qc.list_advocates(admin_email="qc.head@watchdogai.in")
        self.assertEqual(len(res_list["advocates"]), 11)

    def test_03_own_risk_disclaimer_logged(self):
        res = qc.log_own_risk_disclaimer(
            qc.OwnRiskDisclaimerRequest(source_type="single_search", search_query="Balasubramaniam", matched_count=7),
            request=_fake_request(),
            current_user="customer@client.com",
        )
        self.assertTrue(res["logged"])

    def test_04_1000_cases_auto_split_across_10_advocates_and_full_lifecycle(self):
        cases_1000 = [
            {
                "subject_name": "Balasubramaniam",
                "party_name": f"Balasubramaniam #{i} vs State of Tamil Nadu",
                "cnr": f"TNCH01{i:06d}2024",
                "court_name": "City Civil Court, Chennai",
                "state_name": "Tamil Nadu",
                "district_name": "Chennai",
                "case_status": "Pending",
                "confidence": 92.5,
            }
            for i in range(1, 1001)
        ]

        data = qc.submit_qc_verification_request(
            qc.CreateQCRequestPayload(
                source_type="single_search",
                search_query="Balasubramaniam",
                state_name="Tamil Nadu",
                district_name="Chennai",
                similarity_threshold=85,
                clues={"father_name": "Subramaniam", "age": "45", "address": "Adyar, Chennai"},
                cases=cases_1000,
            ),
            current_user="customer@client.com",
        )
        self.assertEqual(data["total_cases"], 1000)
        self.assertEqual(data["status"], "assigned")
        self.assertEqual(len(data["assigned_slices"]), 10)
        self.assertEqual([s["assigned_count"] for s in data["assigned_slices"]], [100] * 10)
        req_id = data["request_id"]

        # Customer cannot view verified report before delivery
        with self.assertRaises(HTTPException) as ctx_early:
            qc.get_verified_qc_report(req_id, current_user="customer@client.com")
        self.assertEqual(ctx_early.exception.status_code, 400)

        # Each of the 10 advocates verifies their 100 cases and submits their slice
        first_task_id = None
        for i in range(1, 11):
            adv_email = f"advocate{i}@watchdogai.in"
            tasks_res = qc.get_my_advocate_tasks(caller_email=adv_email)
            my_tasks = [t for t in tasks_res["tasks"] if t["qc_request_id"] == req_id]
            self.assertEqual(len(my_tasks), 1)
            task_id = my_tasks[0]["id"]
            if i == 1:
                first_task_id = task_id

            items_res = qc.get_task_case_items(task_id, caller_email=adv_email)
            item_ids = [it["id"] for it in items_res["items"]]
            self.assertEqual(len(item_ids), 100)

            qc.update_case_item_verdict(
                item_ids[0],
                qc.UpdateCaseVerdictRequest(
                    verdict="confirmed_match",
                    verification_basis="order_pdf_checked",
                    advocate_remarks="Father name and Adyar address matched in order PDF.",
                ),
                caller_email=adv_email,
            )
            bulk_res = qc.bulk_update_task_items(
                task_id,
                qc.BulkVerdictRequest(
                    item_ids=item_ids[1:99],
                    verdict="false_positive",
                    verification_basis="party_address_mismatch",
                    advocate_remarks="Different individual (homonym).",
                ),
                caller_email=adv_email,
            )
            self.assertEqual(bulk_res["updated_count"], 98)

            qc.update_case_item_verdict(
                item_ids[99],
                qc.UpdateCaseVerdictRequest(
                    verdict="inconclusive",
                    verification_basis="manual_court_check",
                    advocate_remarks="Order PDF not uploaded yet by court.",
                ),
                caller_email=adv_email,
            )
            sub_res = qc.submit_advocate_task_slice(task_id, caller_email=adv_email)
            self.assertEqual(sub_res["status"], "submitted")

        # Verify request moved automatically to pending_qa_review with exact totals
        detail = qc.get_qc_request_detail(req_id, caller_email="qc.head@watchdogai.in")
        req_detail = detail["request"]
        self.assertEqual(req_detail["status"], "pending_qa_review")
        self.assertEqual(req_detail["completed_cases"], 1000)
        self.assertEqual(req_detail["confirmed_count"], 10)
        self.assertEqual(req_detail["false_positive_count"], 980)
        self.assertEqual(req_detail["inconclusive_count"], 10)

        # Test rework loop on slice 1 -> advocate re-submits -> back to pending_qa_review
        rw = qc.send_task_for_rework(
            first_task_id,
            qc.ReworkTaskRequest(rework_notes="Please double check case #1 remark"),
            caller_email="qc.head@watchdogai.in",
        )
        self.assertEqual(rw["status"], "rework_requested")
        resub = qc.submit_advocate_task_slice(first_task_id, caller_email="advocate1@watchdogai.in")
        self.assertEqual(resub["request_progress"]["status"], "pending_qa_review")

        # QC Advocate Admin approves & dispatches verified report to customer
        disp = qc.approve_and_dispatch_report(
            req_id,
            qc.ApproveDispatchRequest(admin_qa_notes="All 1,000 records audited by 10 legal advocates. 980 homonyms ruled out."),
            caller_email="qc.head@watchdogai.in",
        )
        self.assertEqual(disp["status"], "delivered")

        # Customer checks My Verification Requests and opens Verified Report
        my_reqs = qc.get_my_qc_requests(current_user="customer@client.com")
        self.assertEqual(my_reqs["requests"][0]["status"], "delivered")

        rep = qc.get_verified_qc_report(req_id, current_user="customer@client.com")["report"]
        self.assertEqual(rep["verificationMode"], "qc_verified")
        self.assertEqual(rep["summary"]["confirmed"], 10)
        self.assertEqual(rep["summary"]["false_positive"], 980)
        self.assertEqual(rep["summary"]["inconclusive"], 10)

    def test_05_candidate_aware_grouping_keeps_same_person_together(self):
        # 20 distinct people x 3 cases each = 60 cases across 10 advocates -> NO person split across advocates
        batch_cases = []
        for p in range(1, 21):
            for c in range(1, 4):
                batch_cases.append(
                    {
                        "subject_name": f"Candidate Person {p}",
                        "party_name": f"Candidate Person {p} vs Respondent {c}",
                        "cnr": f"MHBM01{p:03d}{c:03d}2025",
                        "state_name": "Maharashtra",
                    }
                )

        sub = qc.submit_qc_verification_request(
            qc.CreateQCRequestPayload(source_type="batch_screener", search_query="Batch-20-People.xlsx", cases=batch_cases),
            current_user="customer@client.com",
        )
        req_id = sub["request_id"]
        items = qc.get_qc_request_detail(req_id, caller_email="qc.head@watchdogai.in")["items"]

        subject_to_advocates = {}
        for it in items:
            subject_to_advocates.setdefault(it["subject_name"], set()).add(it["advocate_email"])

        for subj, advs in subject_to_advocates.items():
            self.assertEqual(len(advs), 1, f"Subject {subj} was split across {advs}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
