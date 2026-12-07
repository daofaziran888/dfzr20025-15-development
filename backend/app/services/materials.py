"""环保材料领域服务：材料收取与确认走附条件审核流程，确保按补件单逐项结清。

注意：这些服务不能在基类的单模块事务里再调用流程函数，否则会嵌套开启
另一个写事务；因此直接覆盖 create_entry / run_action。
这些服务只在写操作时调用流程函数；读操作仍走基类的查询骨架。
"""
from __future__ import annotations

from typing import Any

from app.services import approval
from app.services.base import BaseModuleService


class EnvMaterialService(BaseModuleService):
    MODULE = "env_material"
    ENTITY = "环保材料"
    OPERATION_TERM = "确认材料"
    ACTION_HOLD = None
    LIST_FIELDS = ["材料编号", "补件单编号", "覆盖项", "来源", "结论", "状态"]
    REQUIRED_FIELDS = ["材料编号", "补件单编号"]
    STATUS_ORDER = ["待确认", "已确认", "已失效"]
    ACTION_RULES = {"确认材料": "已确认", "撤销确认": "待确认", "标记失效": "已失效"}
    NEGATIVE_ACTIONS = ["标记失效"]

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        slip_ref = values.get("补件单编号") or values.get("slip_id")
        slip = next(
            (
                row for row in approval.store.rows(approval.SLIP_MODULE)
                if row.get("id") == slip_ref or str(row.get("slip_no")) == str(slip_ref)
            ),
            None,
        )
        if slip is None:
            return None, [f"补件单 {slip_ref} 不存在"]
        covers = values.get("覆盖项") or values.get("covers") or []
        if isinstance(covers, str):
            covers = [code.strip() for code in covers.replace("，", ",").split(",") if code.strip()]
        try:
            approval.submit_material({
                "slip_id": slip["id"],
                "material_no": values.get("材料编号") or values.get("material_no"),
                "covers": covers,
                "source": values.get("来源") or values.get("source"),
                "conclusion": values.get("结论") or values.get("conclusion"),
                "timepoint": values.get("时点") or values.get("timepoint"),
                "document": values.get("文件") or values.get("document"),
                "submitted_by": values.get("经办人") or values.get("submitted_by"),
                "confirmed": bool(values.get("已确认", values.get("confirmed", True))),
            })
        except approval.WorkflowError as error:
            return None, [error.message]
        material = max(approval.store.rows(self.MODULE), key=lambda row: row["id"])
        return material, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        material = approval.store.find(self.MODULE, entry_id)
        if material is None:
            return None, f"环保材料 {entry_id} 不存在"
        try:
            if action == "确认材料":
                approval.confirm_material(entry_id, {"confirmed": True})
                return approval.store.find(self.MODULE, entry_id), "环保材料已确认"
            if action == "撤销确认":
                approval.confirm_material(entry_id, {"confirmed": False})
                return approval.store.find(self.MODULE, entry_id), "环保材料确认已撤销"
            if action == "标记失效":
                approval.invalidate_material(entry_id)
                return approval.store.find(self.MODULE, entry_id), "环保材料已标记失效"
        except approval.WorkflowError as error:
            return None, error.message
        return None, f"动作「{action}」不属于环保材料可执行范围"


class SupplementSlipService(BaseModuleService):
    MODULE = "supplement_slip"
    ENTITY = "补件单"
    OPERATION_TERM = "继续办理"
    ACTION_HOLD = None
    LIST_FIELDS = ["补件单编号", "方案编号", "决定编号", "补件期限", "办理状态"]
    REQUIRED_FIELDS = ["补件单编号"]
    STATUS_ORDER = [approval.SLIP_PENDING, approval.SLIP_PARTIAL, approval.SLIP_CLEARED]
    ACTION_RULES = {}
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        return None, ["补件单必须由附条件审核决定生成，不能直接登记"]


class VerificationService(BaseModuleService):
    MODULE = "verification"
    ENTITY = "核验工单"
    OPERATION_TERM = "办理"
    ACTION_HOLD = None
    LIST_FIELDS = ["工单编号", "补件单编号", "补件项", "核验方式", "领取人"]
    REQUIRED_FIELDS = ["工单编号"]
    STATUS_ORDER = [approval.ORDER_PENDING, approval.ORDER_ACTIVE, approval.ORDER_DONE]
    ACTION_RULES = {}
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        return None, ["核验工单由争议补件项自动生成，不能直接登记"]
