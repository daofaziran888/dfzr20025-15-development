"""附条件审核流程接口：方案受理、补件单、环保材料、核验工单与最终确认。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query
from app.services import approval
from app.services.approval import WorkflowError

router = APIRouter(prefix="/api", tags=["附条件审核"])


def _call(function, *args, **kwargs) -> dict[str, Any]:
    try:
        return function(*args, **kwargs)
    except WorkflowError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail={"message": error.message, **error.details},
        ) from error


# ---------------------------------------------------------------------------
# 方案
# ---------------------------------------------------------------------------

@router.post("/plans/{plan_id}/accept")
def accept_plan(plan_id: int) -> dict[str, Any]:
    """受理开采方案，进入待审核/可附条件阶段。"""
    return _call(approval.accept_plan, plan_id)


@router.post("/plans/{plan_id}/conditional-decision")
def conditional_decision(plan_id: int, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """登记附条件审核结果并把待补环保材料移交环保审查。

    重发同一决定编号会取回同一份补件单（幂等），不会新建第二份。
    """
    result, replayed = _call(approval.submit_conditional_decision, plan_id, payload)
    result["replayed"] = replayed
    return result


@router.get("/plans/{plan_id}/workflow")
def plan_workflow(plan_id: int) -> dict[str, Any]:
    """方案当前办理状态、补件单、缺失项与核验工单。"""
    return _call(approval.get_plan, plan_id)


@router.post("/plans/{plan_id}/continue")
def continue_plan(plan_id: int, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """审核员只提交原方案与原补件单继续办理。

    不会采用预先指定的材料，也不会指定复核方式：所有材料一视同仁，
    争议项由系统安排核验工单。请求体可以只带 slip_id，也可以显式附带
    方案编号/补件单编号以表明是按原决定继续办理。
    """
    slip_id = payload.get("slip_id") or payload.get("补件单编号")
    if not isinstance(slip_id, int):
        # 也允许按补件单编号（SUP-...）定位当前补件单。
        if isinstance(slip_id, str) and slip_id.strip():
            slip = next(
                (row for row in approval.store.rows(approval.SLIP_MODULE)
                 if row.get("slip_no") == slip_id.strip() and row.get("plan_id") == plan_id),
                None,
            )
            if slip is None:
                raise HTTPException(422, detail={"message": f"方案 {plan_id} 没有补件单 {slip_id}"})
            slip_id = slip["id"]
        else:
            raise HTTPException(422, detail={"message": "缺少补件单 slip_id"})
    return _call(approval.continue_plan, plan_id, slip_id)


@router.post("/plans/{plan_id}/confirm")
def confirm_plan(plan_id: int) -> dict[str, Any]:
    """最终确认；补件未结清（含排水争议无裁定依据）时拒绝。"""
    return _call(approval.final_confirm, plan_id)


@router.get("/plans")
def list_plans_workflow(
    status: str | None = Query(default=None),
    zone_no: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> dict[str, Any]:
    """方案办理队列：按状态/矿区查询，返回附条件流程视角的方案摘要。"""
    plans = [dict(row) for row in approval.store.rows("plan")]
    if status:
        plans = [row for row in plans if row.get("status") == status]
    if zone_no:
        plans = [row for row in plans if row.get("矿区编号") == zone_no]
    total = len(plans)
    start = (page - 1) * size
    items = [approval._serialize_plan(row) for row in plans[start:start + size]]
    return {"ok": True, "items": items, "total": total, "page": page, "size": size}


# ---------------------------------------------------------------------------
# 补件单与环保材料
# ---------------------------------------------------------------------------

@router.get("/supplements")
def list_supplements(
    status: str | None = Query(default=None),
    plan_id: int | None = Query(default=None),
    role: str | None = Query(default=None),
) -> dict[str, Any]:
    items = _call(approval.list_slips, status, plan_id, role)
    return {"ok": True, "items": items, "total": len(items)}


@router.get("/supplements/{slip_id}")
def get_supplement(slip_id: int) -> dict[str, Any]:
    return {"ok": True, "slip": _call(approval.get_slip, slip_id)}


@router.post("/supplements/{slip_id}/materials")
def submit_material(slip_id: int, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """环保经办凭补件单提交证明。

    材料必须声明 covers；只有经审查机构确认、有效且真实完整覆盖的补件项
    才会被结清。只覆盖一部分的材料会保留为部分覆盖，不会结清整个承诺。
    """
    payload = {key: value for key, value in payload.items() if key not in ("slip_id",)}
    payload["slip_id"] = slip_id
    return _call(approval.submit_material, payload)


@router.post("/env/materials")
def submit_material_env(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """环保经办材料接口：按补件单收取已确认的证明文件。"""
    return _call(approval.submit_material, dict(payload))


@router.post("/supplements/{slip_id}/close-item")
def close_item(slip_id: int, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """凭已确认材料办结具体补件事项，使完整补件可以继续申请最终确认。"""
    return _call(approval.close_item, slip_id, payload)


@router.post("/env/reviews/{slip_id}/items/{item_code}/close")
def close_item_env(slip_id: int, item_code: str,
                   payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """环保审查凭方案限期补件单办结具体事项（路径形式）。"""
    values = dict(payload)
    values["item_code"] = item_code
    return _call(approval.close_item, slip_id, values)


@router.get("/supplements/{slip_id}/materials")
def list_materials(slip_id: int, confirmed: bool | None = Query(default=None)) -> dict[str, Any]:
    items = _call(approval.list_materials, slip_id, confirmed)
    return {"ok": True, "items": items, "total": len(items)}


@router.post("/env/materials/{material_id}/confirm")
def confirm_material(material_id: int, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """审查机构确认已有的一份材料；只有真实覆盖的补件项会被结清。"""
    return _call(approval.confirm_material, material_id, payload)


@router.post("/env-materials/{material_id}/confirm")
def confirm_material_flat(material_id: int,
                          payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    return _call(approval.confirm_material, material_id, payload)


@router.post("/env-materials")
def submit_material_flat(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """材料接口（扁平行形式）：与 /supplements/{slip_id}/materials 等价。"""
    return _call(approval.submit_material, payload)


# ---------------------------------------------------------------------------
# 核验工单
# ---------------------------------------------------------------------------

@router.get("/verification-orders")
def list_verification_orders(
    status: str | None = Query(default=None),
    plan_id: int | None = Query(default=None),
    role: str | None = Query(default=None),
) -> dict[str, Any]:
    items = _call(approval.list_work_orders, status, plan_id, role)
    return {"ok": True, "items": items, "total": len(items)}


@router.post("/verification-orders/claim-next")
def claim_next_order(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """下一位有资格人员领取工单；响应包含核验方式与办理指引。"""
    return _call(
        approval.claim_next_work_order,
        payload.get("worker"),
        payload.get("role"),
    )


@router.post("/verification-orders/{order_id}/claim")
def claim_order(order_id: int, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    return _call(
        approval.claim_work_order, order_id, payload.get("worker"), payload.get("role")
    )


@router.post("/verification-orders/{order_id}/complete")
def complete_order(order_id: int, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """办理核验工单并形成裁定依据；通过才结清争议补件项。"""
    return _call(approval.complete_work_order, order_id, payload)


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------

@router.get("/workflow/overview")
def workflow_overview() -> dict[str, Any]:
    return _call(approval.workflow_overview)
