"""开采方案领域服务：常规字段与动作，外加附条件审核流程闸门。"""
from __future__ import annotations

from typing import Any

from app.services import approval
from app.services.base import BaseModuleService
from app.store import store


class PlanService(BaseModuleService):
    MODULE = "plan"
    ENTITY = "开采方案"
    OPERATION_TERM = "提交确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["矿区编号", "方案编号", "开采方式", "设计产能", "设计年限", "编制单位", "审核状态"]
    REQUIRED_FIELDS = ["矿区编号", "方案编号", "开采方式"]
    STATUS_ORDER = ["草稿", "受理", "待确认", "待补件", "可提交确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "受理方案": "受理",
        "提交确认": "待确认",
        "提交开采方案": "已确认",
        "最终确认": "已确认",
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action == "受理方案":
            try:
                result = approval.accept_plan(entry_id)
            except approval.WorkflowError as error:
                return None, error.message
            plan = next(
                (row for row in store.rows(self.MODULE) if row["id"] == entry_id), None
            )
            return plan, result["message"]
        target = self.ACTION_RULES.get(action)
        if target == "已确认":
            return self._run_action(entry_id, action)
        return super().run_action(entry_id, action)

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """受理与最终确认都不能绕过附条件补件流程。"""
        target = self.ACTION_RULES.get(action)
        if target == "已确认":
            try:
                result = approval.final_confirm(entry_id)
            except approval.WorkflowError as error:
                return None, error.message
            plan = next(
                (row for row in store.rows(self.MODULE) if row["id"] == entry_id), None
            )
            return plan, result["message"]
        if action == "提交确认":
            # 进入待确认前也必须保证补件已完整结清。
            entry = store.find(self.MODULE, entry_id)
            if entry is not None and entry.get("status") in approval.WORKFLOW_STATUSES:
                slip = approval.current_slip(entry_id)
                if slip is not None:
                    approval._refresh_slip(slip)
                    if slip.get("status") != approval.SLIP_CLEARED:
                        return None, f"补件未结清，不能提交确认：{slip.get('handling_status')}"
        return super()._run_action(entry_id, action)

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if entry is not None:
            entry["status"] = "草稿"
        return entry, missing
