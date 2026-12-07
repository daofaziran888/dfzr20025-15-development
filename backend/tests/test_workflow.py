"""附条件审核 / 环保补件 / 排水争议核验流程的契约测试。"""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.services import approval
from app.services.approval import WorkflowError
from app.store import store


CONDITIONS = [
    {"code": "DRAIN", "name": "排水验收", "requirement": "提交排水验收报告"},
    {"code": "SLOPE", "name": "边坡复绿", "requirement": "提交边坡复绿验收材料"},
]


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(os.environ, {"WORKBENCH_DB": str(Path(temp) / "workbench.db")})
        )
        # 单例 store 指向隔离数据库并重新装载示例数据。
        store.__init__()

        # id=4 的 PLAN-JX-202604 是种子数据里的草稿方案。
        self.plan_id = 4
        approval.accept_plan(self.plan_id)

    # -- helpers ---------------------------------------------------------

    def conditional(self, decision_no="DEC-ENV-001", conditions=None):
        result, replayed = approval.submit_conditional_decision(
            self.plan_id,
            {
                "decision_no": decision_no,
                "decision_title": "附条件同意",
                "deadline": "2026-12-31",
                "conditions": conditions or CONDITIONS,
            },
        )
        return result, replayed

    def submit(self, material_no, covers, conclusion, *, source="审查机构",
               timepoint="2026-12-01", confirmed=True, valid=True):
        slip = approval.current_slip(self.plan_id)
        return approval.submit_material({
            "slip_id": slip["id"],
            "material_no": material_no,
            "covers": covers,
            "conclusion": conclusion,
            "source": source,
            "timepoint": timepoint,
            "confirmed": confirmed,
            "valid": valid,
            "submitted_by": f"{material_no}-提交人",
        })

    def item(self, code):
        slip = approval.current_slip(self.plan_id)
        return next(item for item in slip["items"] if item["code"] == code)

    # -- 流程 -----------------------------------------------------------

    def test_accept_then_conditional_hands_off_to_env(self):
        result, replayed = self.conditional()
        slip = result["slip"]
        self.assertFalse(replayed)
        self.assertEqual(result["plan"]["status"], approval.PLAN_SUPPLEMENT)
        self.assertEqual(slip["status"], approval.SLIP_PENDING)
        self.assertEqual(slip["handoff"]["to"], "env_review")
        self.assertIn("排水验收", result["plan"]["handling_status"])

    def test_resending_same_decision_returns_same_slip(self):
        first, _ = self.conditional("DEC-ENV-001")
        second, replayed = self.conditional("DEC-ENV-001")
        self.assertTrue(replayed)
        self.assertEqual(first["slip"]["id"], second["slip"]["id"])
        self.assertEqual(len([s for s in store.rows("supplement_slip")
                              if s["plan_id"] == self.plan_id]), 1)

    def test_different_decision_with_existing_slip_is_rejected(self):
        self.conditional("DEC-ENV-001")
        with self.assertRaises(WorkflowError) as error:
            self.conditional("DEC-ENV-002")
        self.assertEqual(error.exception.status_code, 409)

    def test_sync_status_names_missing_item(self):
        self.conditional()
        self.submit("MAT-1", [{"code": "DRAIN", "complete": False}], "通过",
                    source="审查机构A")
        plan = approval.get_plan(self.plan_id)
        self.assertEqual(plan["status"], approval.PLAN_SUPPLEMENT)
        self.assertIn("排水验收", plan["handling_status"])
        self.assertEqual(self.item("DRAIN")["status"], approval.ITEM_PARTIAL)

    def test_partial_material_from_two_sources_does_not_clear(self):
        self.conditional()
        self.submit("MAT-A", [{"code": "DRAIN", "complete": False}], "通过",
                    source="审查机构A", timepoint="2026-12-01")
        self.submit("MAT-B", [{"code": "DRAIN", "complete": False}], "通过",
                    source="审查机构B", timepoint="2026-12-01")
        self.assertEqual(self.item("DRAIN")["status"], approval.ITEM_PARTIAL)
        approval.continue_plan(self.plan_id, approval.current_slip(self.plan_id)["id"])
        with self.assertRaises(WorkflowError):
            approval.final_confirm(self.plan_id)

    def test_conflicting_reports_at_same_timepoint_form_dispute(self):
        self.conditional()
        # 另一项独立承诺先完整结清，便于验证已结清项不派工单。
        self.submit("MAT-SLOPE", [{"code": "SLOPE", "complete": True}], "通过",
                    source="审查机构A", timepoint="2026-12-01")
        self.assertEqual(self.item("SLOPE")["status"], approval.ITEM_CLEARED)

        # 申请人按原决定补交两份有效报告，都涵盖排水验收，却同一时点相反结论。
        self.submit("MAT-DRAIN-PASS", [{"code": "DRAIN", "complete": True}], "通过",
                    source="申请人报告一", timepoint="2026-11-20")
        self.submit("MAT-DRAIN-FAIL", [{"code": "DRAIN", "complete": True}], "不通过",
                    source="申请人报告二", timepoint="2026-11-20")

        item = self.item("DRAIN")
        self.assertEqual(item["status"], approval.ITEM_DISPUTE)
        plan = approval.get_plan(self.plan_id)
        self.assertEqual(plan["status"], approval.PLAN_SUPPLEMENT)

        # 审核员只提交原方案 + 原补件单继续办理。
        slip_id = approval.current_slip(self.plan_id)["id"]
        result = approval.continue_plan(self.plan_id, slip_id)
        self.assertEqual(result["plan"]["status"], approval.PLAN_SUPPLEMENT)
        self.assertIn("核验工单", result["message"])

        # 争议必须有可实际办理的核验工单；只针对排水，不针对已结清的边坡。
        orders = approval.list_work_orders(plan_id=self.plan_id)
        self.assertEqual({order["item_code"] for order in orders}, {"DRAIN"})
        self.assertEqual({order["status"] for order in orders}, {approval.ORDER_PENDING})

        # 无有效裁定依据不能最终确认。
        with self.assertRaises(WorkflowError) as error:
            approval.final_confirm(self.plan_id)
        self.assertEqual(error.exception.status_code, 409)
        self.assertIn("DRAIN", error.exception.details["disputed_items"])
        self.assertTrue(error.exception.details["work_orders"])

    def test_next_qualified_claimant_sees_evidence_or_site_guidance(self):
        self.conditional()
        row = [
            {"code": "DRAIN", "complete": True},
        ]
        self.submit("MAT-1", row, "通过", source="申请人报告一", timepoint="2026-11-20")
        self.submit("MAT-2", [{"code": "DRAIN", "complete": True}], "不通过",
                    source="申请人报告二", timepoint="2026-11-20")
        approval.continue_plan(self.plan_id, approval.current_slip(self.plan_id)["id"])

        claimed = approval.claim_next_work_order("核验员甲", "环保核验员")
        order = claimed["work_order"]
        self.assertEqual(order["status"], approval.ORDER_ACTIVE)
        self.assertIn(order["method"], (approval.METHOD_EVIDENCE, approval.METHOD_SITE))
        self.assertIn("MAT-1", order["guidance"])
        self.assertIn("MAT-2", order["guidance"])

    def test_evidence_review_outcome_clears_dispute(self):
        self.conditional()
        self.submit("MAT-1", [{"code": "DRAIN", "complete": True}], "通过",
                    source="申请人报告一", timepoint="2026-11-20")
        self.submit("MAT-2", [{"code": "DRAIN", "complete": True}], "不通过",
                    source="申请人报告二", timepoint="2026-11-20")
        self.submit("MAT-SLOPE", [{"code": "SLOPE", "complete": True}], "通过",
                    source="审查机构", timepoint="2026-12-01")
        approval.continue_plan(self.plan_id, approval.current_slip(self.plan_id)["id"])
        claimed = approval.claim_next_work_order("核验员甲", "环保核验员")

        # 原材料提交人不能自证。
        with self.assertRaises(WorkflowError) as error:
            approval.complete_work_order(
                claimed["work_order"]["id"],
                {"worker": "核验员乙", "conclusion": "通过"},
            )
        self.assertEqual(error.exception.status_code, 409)

        approval.complete_work_order(
            claimed["work_order"]["id"],
            {"worker": "核验员甲", "conclusion": "经现场复核，排水验收通过",
             "basis": "现场核查记录 VS-1"},
        )
        self.assertEqual(self.item("DRAIN")["status"], approval.ITEM_CLEARED)
        plan = approval.get_plan(self.plan_id)
        self.assertEqual(plan["status"], approval.PLAN_READY)
        self.assertIn("可提交最终确认", plan["handling_status"])

        result = approval.final_confirm(self.plan_id)
        self.assertEqual(result["plan"]["status"], approval.PLAN_CONFIRMED)

    def test_failed_review_does_not_finalize(self):
        self.conditional()
        self.submit("MAT-1", [{"code": "DRAIN", "complete": True}], "通过",
                    source="申请人报告一", timepoint="2026-11-20")
        self.submit("MAT-2", [{"code": "DRAIN", "complete": True}], "不通过",
                    source="申请人报告二", timepoint="2026-11-20")
        approval.continue_plan(self.plan_id, approval.current_slip(self.plan_id)["id"])
        claimed = approval.claim_next_work_order("核验员甲", "环保核验员")
        approval.complete_work_order(
            claimed["work_order"]["id"],
            {"worker": "核验员甲", "conclusion": "现场核验确认未通过", "basis": "现场记录"},
        )
        self.assertEqual(self.item("DRAIN")["status"], approval.ITEM_NONCONFORMING)
        with self.assertRaises(WorkflowError):
            approval.final_confirm(self.plan_id)

    def test_unconfirmed_material_does_not_clear_item(self):
        self.conditional()
        self.submit("MAT-1", [{"code": "DRAIN", "complete": True}], "通过",
                    confirmed=False)
        self.assertEqual(self.item("DRAIN")["status"], approval.ITEM_SUBMITTED)
        with self.assertRaises(WorkflowError) as error:
            approval.close_item(approval.current_slip(self.plan_id)["id"],
                                {"item_code": "DRAIN", "material_no": "MAT-1"})
        self.assertEqual(error.exception.status_code, 409)

    def test_material_only_closes_items_it_truly_covers(self):
        self.conditional()
        self.submit("MAT-1", [{"code": "DRAIN", "complete": True}], "通过")
        self.assertEqual(self.item("DRAIN")["status"], approval.ITEM_CLEARED)
        self.assertEqual(self.item("SLOPE")["status"], approval.ITEM_PENDING)

        # 未覆盖其他补件项的材料不能用于办结该项。
        with self.assertRaises(WorkflowError) as error:
            approval.close_item(approval.current_slip(self.plan_id)["id"],
                                {"item_code": "SLOPE", "material_no": "MAT-1"})
        self.assertEqual(error.exception.status_code, 409)
        with self.assertRaises(WorkflowError):
            approval.final_confirm(self.plan_id)

    def test_duplicate_material_number_is_rejected(self):
        self.conditional()
        self.submit("MAT-1", [{"code": "DRAIN", "complete": True}], "通过")
        with self.assertRaises(WorkflowError) as error:
            self.submit("MAT-1", [{"code": "DRAIN", "complete": True}], "通过")
        self.assertEqual(error.exception.status_code, 409)

    def test_confirming_partial_material_does_not_close_commitment(self):
        self.conditional()
        slip_id = approval.current_slip(self.plan_id)["id"]
        approval.submit_material({
            "slip_id": slip_id,
            "material_no": "MAT-P",
            "covers": [{"code": "DRAIN", "complete": False}],
            "conclusion": "部分通过",
            "confirmed": False,
        })
        self.assertEqual(self.item("DRAIN")["status"], approval.ITEM_SUBMITTED)
        material_id = approval.list_materials(slip_id)[0]["id"]
        result = approval.confirm_material(material_id, {"confirmed": True})
        self.assertEqual(self.item("DRAIN")["status"], approval.ITEM_PARTIAL)
        self.assertIn("排水验收", result["plan"]["handling_status"])

    def test_adjudication_failure_stays_unfinalizable(self):
        self.conditional()
        self.submit("MAT-1", [{"code": "DRAIN", "complete": True}], "通过",
                    source="申请人报告一", timepoint="2026-11-20")
        self.submit("MAT-2", [{"code": "DRAIN", "complete": True}], "不通过",
                    source="申请人报告二", timepoint="2026-11-20")
        approval.continue_plan(self.plan_id, approval.current_slip(self.plan_id)["id"])
        claimed = approval.claim_next_work_order("核验员甲", "环保核验员")
        approval.complete_work_order(
            claimed["work_order"]["id"],
            {"worker": "核验员甲", "conclusion": "现场核验不通过", "basis": "现场记录"},
        )
        self.assertEqual(self.item("DRAIN")["status"], approval.ITEM_NONCONFORMING)
        with self.assertRaises(WorkflowError):
            approval.final_confirm(self.plan_id)

    def test_confirmed_partial_material_then_full_material_clears(self):
        self.conditional()
        self.submit("MAT-P", [{"code": "DRAIN", "complete": False}], "部分通过")
        self.submit("MAT-F", [{"code": "DRAIN", "complete": True}], "通过",
                    timepoint="2026-12-02")
        self.assertEqual(self.item("DRAIN")["status"], approval.ITEM_CLEARED)

    def test_slips_listing_for_env_handler(self):
        self.conditional()
        listed = approval.list_slips(role="环保经办")
        self.assertEqual(len(listed), 1)
        self.assertTrue(listed[0]["handling_status"].startswith("仍缺："))

    def test_close_item_makes_complete_supplement_confirmable(self):
        self.conditional()
        self.submit("MAT-DRAIN", [{"code": "DRAIN", "complete": True}], "通过")
        self.submit("MAT-SLOPE", [{"code": "SLOPE", "complete": True}], "通过")
        slip_id = approval.current_slip(self.plan_id)["id"]
        approval.close_item(slip_id, {"item_code": "DRAIN", "material_no": "MAT-DRAIN"})
        approval.close_item(slip_id, {"item_code": "SLOPE", "material_no": "MAT-SLOPE"})
        self.assertEqual(approval.get_plan(self.plan_id)["status"], approval.PLAN_READY)
        result = approval.final_confirm(self.plan_id)
        self.assertEqual(result["plan"]["status"], approval.PLAN_CONFIRMED)

    def test_plan_action_blocks_unfinished_conditional(self):
        from app.services.plan import PlanService

        service = PlanService()
        self.conditional()
        entry, message = service.run_action(self.plan_id, "最终确认")
        self.assertIsNone(entry)
        self.assertIn("补件未结清", message)

    def test_invalidating_material_reopens_cleared_items(self):
        self.conditional()
        slip_id = approval.current_slip(self.plan_id)["id"]
        result = approval.submit_material({
            "slip_id": slip_id,
            "material_no": "MAT-ALL",
            "covers": ["DRAIN", "SLOPE"],
            "conclusion": "全部通过",
            "timepoint": "2026-12-01",
            "confirmed": True,
        })
        self.assertEqual(result["plan"]["status"], approval.PLAN_READY)
        material_id = result["slip"]["materials"][0]["id"]
        reopened = approval.invalidate_material(material_id)
        self.assertEqual(reopened["plan"]["status"], approval.PLAN_SUPPLEMENT)
        self.assertIn("排水验收", reopened["plan"]["handling_status"])

    def test_env_material_service_routes_to_workflow(self):
        from app.services import service_for

        self.conditional()
        slip = approval.current_slip(self.plan_id)
        service = service_for("env_material")
        entry, missing = service.create_entry({
            "材料编号": "MAT-SVC",
            "补件单编号": slip["slip_no"],
            "覆盖项": "SLOPE",
            "结论": "通过",
            "已确认": True,
        })
        self.assertEqual(missing, [])
        self.assertEqual(entry["status"], "已确认")
        self.assertEqual(self.item("SLOPE")["status"], approval.ITEM_CLEARED)
        self.assertEqual(self.item("DRAIN")["status"], approval.ITEM_PENDING)

    def test_supplement_slip_cannot_be_created_directly(self):
        from app.services import service_for

        entry, missing = service_for("supplement_slip").create_entry(
            {"补件单编号": "SUP-MANUAL"}
        )
        self.assertIsNone(entry)
        self.assertTrue(missing)

    def test_work_order_lease_and_requeue(self):
        self.conditional()
        self.submit("MAT-1", [{"code": "DRAIN", "complete": True}], "通过",
                    source="申请人报告一", timepoint="2026-11-20")
        self.submit("MAT-2", [{"code": "DRAIN", "complete": True}], "不通过",
                    source="申请人报告二", timepoint="2026-11-20")
        approval.continue_plan(self.plan_id, approval.current_slip(self.plan_id)["id"])
        first = approval.claim_next_work_order("核验员甲", "环保核验员")
        with self.assertRaises(WorkflowError) as error:
            approval.claim_next_work_order("核验员乙", "环保核验员")
        self.assertEqual(error.exception.status_code, 409)
        # 租约到期后可由下一位领取。
        order = first["work_order"]
        with store.transaction("verification"):
            stored = next(row for row in store.rows("verification") if row["id"] == order["id"])
            stored["lease_until"] = 0
            stored["claimed_at"] = None
        second = approval.claim_work_order(order["id"], "核验员乙", "环保核验员")
        self.assertEqual(second["work_order"]["worker"], "核验员乙")

    def test_material_submitter_cannot_claim_order(self):
        self.conditional()
        self.submit("MAT-1", [{"code": "DRAIN", "complete": True}], "通过",
                    source="申请人报告一", timepoint="2026-11-20")
        self.submit("MAT-2", [{"code": "DRAIN", "complete": True}], "不通过",
                    source="申请人报告二", timepoint="2026-11-20")
        approval.continue_plan(self.plan_id, approval.current_slip(self.plan_id)["id"])
        # 工单排除材料提交人 “MAT-1-提交人”。
        with self.assertRaises(WorkflowError) as error:
            approval.claim_next_work_order("MAT-1-提交人", "环保核验员")
        self.assertEqual(error.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
