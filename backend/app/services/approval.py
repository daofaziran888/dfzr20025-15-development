"""附条件审核与环保补件办理流程。

流程主干：

    受理 --(附条件决定)--> 待补件 --(材料真实覆盖全部补件项)--> 可提交确认
      |                                                            |
      +-------------------(无附条件，直接最终确认)-------------------+
                                                                   |
                                                              已确认

关键约束都在这里集中实现，资源路由只做参数校验和调用：

* 同一方案重发同一份附条件决定时取回同一张补件单（幂等）；
* 每份环保材料只能结清它真实、完整覆盖的补件项；
* 同一补件项在同一时点出现相反结论时形成争议，未形成裁定依据前不能最终确认；
* 争议会生成可领取、可办理的核验工单，工单明确采用证据复核还是现场核验；
* 已结清的独立补件项不再进入核验工单；
* 材料提交、工单办理结果都会回写方案办理状态，并说明仍缺哪项。
"""
from __future__ import annotations

from datetime import date, datetime, timezone
import time
from typing import Any

from app.store import store

# 方案状态
PLAN_ACCEPTED = "受理"
PLAN_SUPPLEMENT = "待补件"
PLAN_READY = "可提交确认"
PLAN_CONFIRMED = "已确认"

# 补件单状态
SLIP_PENDING = "待补件"
SLIP_PARTIAL = "部分结清"
SLIP_CLEARED = "已结清"

# 补件项状态
ITEM_PENDING = "待补"
ITEM_SUBMITTED = "待确认"
ITEM_PARTIAL = "部分覆盖"
ITEM_DISPUTE = "争议"
ITEM_NONCONFORMING = "不符合"
ITEM_CLEARED = "已结清"

# 核验工单状态
ORDER_PENDING = "待领取"
ORDER_ACTIVE = "办理中"
ORDER_DONE = "已完成"

# 核验方式
METHOD_EVIDENCE = "证据复核"
METHOD_SITE = "现场核验"

PLAN_MODULE = "plan"
SLIP_MODULE = "supplement_slip"
MATERIAL_MODULE = "env_material"
ORDER_MODULE = "verification"

WORKFLOW_STATUSES = (PLAN_ACCEPTED, PLAN_SUPPLEMENT, PLAN_READY)

LEASE_SECONDS = 60


class WorkflowError(Exception):
    """业务拒绝；路由层转换为 HTTP 状态码。"""

    def __init__(self, status_code: int, message: str, **details: Any):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.details = details


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).astimezone().replace(microsecond=0).isoformat()


def _next_id(rows: list[dict[str, Any]]) -> int:
    return max((int(row.get("id", 0)) for row in rows), default=0) + 1


def _plan_or_404(plan_id: int) -> dict[str, Any]:
    plan = store.find(PLAN_MODULE, plan_id)
    if plan is None:
        raise WorkflowError(404, f"开采方案 {plan_id} 不存在或已归档")
    return plan


def _slip_or_404(slip_id: int) -> dict[str, Any]:
    slip = next((row for row in store.rows(SLIP_MODULE) if row.get("id") == slip_id), None)
    if slip is None:
        raise WorkflowError(404, f"补件单 {slip_id} 不存在")
    return slip


def current_slip(plan_id: int) -> dict[str, Any] | None:
    """方案当前有效（未撤回）的补件单。"""
    for row in store.rows(SLIP_MODULE):
        if row.get("plan_id") == plan_id and row.get("status") != "已撤回":
            return row
    return None


def is_workflow_plan(plan_id: int) -> bool:
    plan = store.find(PLAN_MODULE, plan_id)
    return bool(plan) and plan.get("status") in WORKFLOW_STATUSES


def _same_decision(slip: dict[str, Any], decision_no: str, plan_id: int) -> bool:
    return slip.get("plan_id") == plan_id and slip.get("decision_no") == decision_no

def _find_material(slip_id: int, material_no: str) -> dict[str, Any] | None:
    return next(
        (
            row for row in store.rows(MATERIAL_MODULE)
            if row.get("slip_id") == slip_id and row.get("material_no") == material_no
        ),
        None,
    )


def _polarity(conclusion: str) -> str:
    """把常见结论归并为通过/不通过；无法判断时视为待裁定。"""
    text = str(conclusion or "").strip().casefold()
    if not text:
        return "待裁定"
    negative_markers = ("不通过", "不合格", "不符合", "未通过", "未合格", "拒绝", "否决",
                        "fail", "failed", "reject", "rejected", "negative", "否")
    if any(marker in text for marker in negative_markers):
        return "不通过"
    positive_markers = ("通过", "合格", "符合", "同意", "达标", "验收完成", "pass", "passed",
                        "accept", "accepted", "positive", "是")
    if any(marker in text for marker in positive_markers):
        return "通过"
    return "待裁定"


def _coverage_of(material: dict[str, Any], item_code: str) -> dict[str, Any] | None:
    for entry in material.get("coverage", []):
        if entry.get("code") == item_code:
            return entry
    if item_code in (material.get("item_codes") or []):
        return {"code": item_code, "complete": bool(material.get("coverage_complete", True))}
    return None


def _full_coverage(material: dict[str, Any], item_code: str) -> bool:
    coverage = _coverage_of(material, item_code)
    return bool(
        coverage
        and coverage.get("complete", material.get("coverage_complete", True))
        and material.get("confirmed")
        and material.get("valid", True)
    )


def _item_by_code(slip: dict[str, Any], code: str) -> dict[str, Any] | None:
    return next((item for item in slip.get("items", []) if item.get("code") == code), None)


# ---------------------------------------------------------------------------
# 补件项判定与方案回写
# ---------------------------------------------------------------------------

def _refresh_item(slip: dict[str, Any], item: dict[str, Any],
                  materials: list[dict[str, Any]]) -> dict[str, Any]:
    """根据材料重新判定单个补件项；材料只能结清真实完整覆盖的项。

    判定顺序：
    1. 已有通过裁定 -> 结清；已有不通过裁定且无新证据 -> 不符合；
    2. 同一时点出现相反结论 -> 争议（不论材料是否已确认，先不擅自采用）；
    3. 有已确认且真实完整覆盖的最新材料 -> 结清；
    4. 只有已确认材料但只覆盖一部分 -> 部分覆盖；
    5. 只有已提交、尚未确认的材料 -> 待确认（已改变待办，但还不能结清）；
    6. 没有任何有效材料 -> 待补。
    """
    code = item["code"]
    adjudication = item.get("adjudication")
    since_seq = 0
    if adjudication and adjudication.get("outcome") == "通过":
        item["status"] = ITEM_CLEARED
        item["note"] = "已按核验工单裁定结清"
        item["missing"] = ""
        return item
    if adjudication and adjudication.get("outcome") == "不通过":
        since_seq = int(adjudication.get("material_seq") or 0)

    def valid_for_item(material: dict[str, Any]) -> bool:
        return (
            material.get("slip_id") == slip["id"]
            and material.get("valid", True)
            and int(material.get("id", 0)) > since_seq
            and _coverage_of(material, code) is not None
        )

    declared = [m for m in materials if valid_for_item(m)]
    relevant = [m for m in declared if m.get("confirmed")]
    complete = [m for m in relevant if _full_coverage(m, code)]

    item["covered_by"] = [m["material_no"] for m in declared]
    item["conflict"] = None
    item["settled_by"] = []

    if adjudication and adjudication.get("outcome") == "不通过" and not relevant:
        item["status"] = ITEM_NONCONFORMING
        item["note"] = f"裁定不通过：{adjudication.get('basis') or '需重新补件'}"
        item["missing"] = item["note"]
        return item

    # 同一时点出现相反结论 —— 争议，不能擅自采用某一份材料。
    conflict = None
    for left_index, left in enumerate(declared):
        for right in declared[left_index + 1:]:
            if left.get("timepoint") == right.get("timepoint") and (
                left.get("polarity") != right.get("polarity")
            ):
                conflict = {
                    "timepoint": left.get("timepoint"),
                    "conclusions": [
                        {"material_no": left["material_no"], "source": left.get("source"),
                         "conclusion": left.get("conclusion")},
                        {"material_no": right["material_no"], "source": right.get("source"),
                         "conclusion": right.get("conclusion")},
                    ],
                }
                break
        if conflict:
            break

    if conflict:
        item["status"] = ITEM_DISPUTE
        item["conflict"] = conflict
        item["note"] = (
            f"排水争议：材料 {conflict['conclusions'][0]['material_no']} 与 "
            f"{conflict['conclusions'][1]['material_no']} 在同一时点 "
            f"{conflict['timepoint'] or '—'} 给出相反结论，尚无裁定依据"
        )
        item["missing"] = item["note"]
        return item

    if complete:
        # 无同点冲突时，以时点最新的完整材料作为当前结论。
        controlling = sorted(
            complete,
            key=lambda m: (str(m.get("timepoint") or ""), int(m.get("id", 0))),
        )[-1]
        if controlling.get("polarity") == "不通过":
            item["status"] = ITEM_NONCONFORMING
            item["settled_by"] = [controlling["material_no"]]
            item["note"] = f"材料 {controlling['material_no']} 结论为不通过，需重新补正"
            item["missing"] = item["note"]
            return item
        if controlling.get("polarity") == "待裁定":
            item["status"] = ITEM_PENDING
            item["settled_by"] = [controlling["material_no"]]
            item["note"] = f"材料 {controlling['material_no']} 结论无法判定，需补充明确结论"
            item["missing"] = item["note"]
            return item
        item["status"] = ITEM_CLEARED
        item["settled_by"] = [controlling["material_no"]]
        item["note"] = f"已由材料 {controlling['material_no']} 完整覆盖并结清"
        item["missing"] = ""
        return item

    if relevant:
        # 有已确认材料，但只覆盖承诺的一部分：不能结清整个补件项。
        item["status"] = ITEM_PARTIAL
        item["note"] = "材料仅覆盖该承诺的一部分，尚不能结清"
        item["missing"] = item.get("requirement") or item.get("name")
        return item

    if declared:
        # 材料已提交：待办状态改变，但未经审查机构确认前不能结清。
        item["status"] = ITEM_SUBMITTED
        item["note"] = "材料已提交，待审查机构确认后结清"
        item["missing"] = item.get("requirement") or item.get("name")
        return item

    item["status"] = ITEM_PENDING
    item["note"] = "尚未收到已确认的环保材料"
    item["missing"] = item.get("requirement") or item.get("name")
    return item


def _refresh_slip(slip: dict[str, Any]) -> dict[str, Any]:
    materials = store.rows(MATERIAL_MODULE)
    for item in slip.get("items", []):
        _refresh_item(slip, item, materials)

    items = slip.get("items", [])
    cleared = [item for item in items if item.get("status") == ITEM_CLEARED]
    if items and len(cleared) == len(items):
        slip["status"] = SLIP_CLEARED
    elif cleared:
        slip["status"] = SLIP_PARTIAL
    else:
        slip["status"] = SLIP_PENDING

    missing = [item for item in items if item.get("status") != ITEM_CLEARED]
    disputes = [item for item in items if item.get("status") == ITEM_DISPUTE]
    slip["missing_items"] = [
        {"code": item["code"], "name": item.get("name"), "reason": item.get("note")}
        for item in missing
    ]
    slip["disputed_items"] = [item["code"] for item in disputes]
    if missing:
        reasons = []
        for item in missing:
            reason = item.get("note") or ""
            reasons.append(f"{item.get('name') or item['code']}（{reason}）" if reason
                           else str(item.get("name") or item["code"]))
        slip["handling_status"] = "仍缺：" + "；".join(reasons)
    else:
        slip["handling_status"] = "补件已完整结清，可提交最终确认"
    slip["overdue"] = bool(
        slip.get("deadline")
        and str(slip["deadline"])[:10] < date.today().isoformat()
        and slip.get("status") != SLIP_CLEARED
    )
    slip["状态"] = slip["status"]
    slip["办理状态"] = slip["handling_status"]
    slip["updated_at"] = _now()
    return slip


def _sync_plan(plan: dict[str, Any], slip: dict[str, Any] | None) -> dict[str, Any]:
    if slip is None:
        return plan
    plan["supplement_slip_no"] = slip.get("slip_no")
    plan["supplement_status"] = slip.get("status")
    plan["handling_status"] = slip.get("handling_status")
    plan["missing_items"] = [item.get("name") for item in slip.get("missing_items", [])]
    if slip.get("status") == SLIP_CLEARED:
        if plan.get("status") in (PLAN_ACCEPTED, PLAN_SUPPLEMENT, PLAN_READY):
            plan["status"] = PLAN_READY
        plan["pending"] = plan.get("status") != PLAN_CONFIRMED
    else:
        if plan.get("status") in (PLAN_ACCEPTED, PLAN_READY):
            plan["status"] = PLAN_SUPPLEMENT
        plan["pending"] = True
    return plan


def _item_guidance(item: dict[str, Any], materials: list[dict[str, Any]]) -> tuple[str, str]:
    """决定核验方式：原材料之间证据冲突走证据复核，非材料冲突才先安排现场核验。"""
    if item.get("status") == ITEM_DISPUTE:
        conflict = item.get("conflict") or {}
        numbers = [entry["material_no"] for entry in conflict.get("conclusions", [])]
        has_material_basis = bool(numbers)
        if not has_material_basis:
            method = METHOD_SITE
            guidance = (
                f"先安排现场核验：事项「{item.get('name')}」与已有承诺冲突且无原材料可复核，"
                "需现场核实后形成裁定依据。"
            )
        else:
            method = METHOD_EVIDENCE
            guidance = (
                f"按原材料做证据复核：调取报告 {('、'.join(numbers))}，核对同一时点 "
                f"{conflict.get('timepoint') or '—'} 的相反结论并形成裁定依据；"
                "不得预先指定采用哪一份材料，也不指定复核方式。"
            )
        return method, guidance
    return METHOD_SITE, (
        f"先安排现场核验：事项「{item.get('name')}」缺少有效裁定依据，"
        "需现场核实后补正材料或形成裁定依据。"
    )


def _refresh_order_basis(order: dict[str, Any], slip: dict[str, Any],
                         item: dict[str, Any]) -> None:
    materials = store.rows(MATERIAL_MODULE)
    order["basis"] = {
        "material_nos": [
            m["material_no"] for m in materials
            if m.get("slip_id") == slip["id"]
            and m.get("confirmed") and m.get("valid", True)
            and _coverage_of(m, item["code"]) is not None
        ],
        "conflict": item.get("conflict"),
    }
    order["updated_at"] = _now()


def _ensure_order(slip: dict[str, Any], item: dict[str, Any]) -> dict[str, Any] | None:
    """为未结清的争议项安排可实际办理的核验工单（已结清项不再派单）。"""
    if item.get("status") == ITEM_CLEARED:
        return None
    existing = next(
        (
            order for order in store.rows(ORDER_MODULE)
            if order.get("slip_id") == slip["id"]
            and order.get("item_code") == item["code"]
            and order.get("status") != ORDER_DONE
        ),
        None,
    )
    if existing:
        # 材料补交后冲突情况可能变化，刷新核验指引但不打断领取租约。
        method, guidance = _item_guidance(item, store.rows(MATERIAL_MODULE))
        existing["method"] = method
        existing["核验方式"] = method
        existing["guidance"] = guidance
        _refresh_order_basis(existing, slip, item)
        return existing

    materials = store.rows(MATERIAL_MODULE)
    method, guidance = _item_guidance(item, materials)
    rows = store.rows(ORDER_MODULE)
    order_id = _next_id(rows)
    order = {
        "id": order_id,
        "work_no": f"VER-{date.today().strftime('%Y%m%d')}-{order_id:04d}",
        "工单编号": f"VER-{date.today().strftime('%Y%m%d')}-{order_id:04d}",
        "slip_id": slip["id"],
        "slip_no": slip.get("slip_no"),
        "补件单编号": slip.get("slip_no"),
        "plan_id": slip["plan_id"],
        "plan_no": slip.get("plan_no"),
        "方案编号": slip.get("plan_no"),
        "item_code": item["code"],
        "item_name": item.get("name"),
        "补件项": item.get("name"),
        "method": method,
        "核验方式": method,
        "guidance": guidance,
        "status": ORDER_PENDING,
        "状态": ORDER_PENDING,
        "required_role": "环保核验员",
        "worker": None,
        "领取人": None,
        "claimed_at": None,
        "lease_until": None,
        "result": None,
        "closed_at": None,
        "created_at": _now(),
        "updated_at": _now(),
        "excluded_workers": sorted({
            m.get("submitted_by") for m in materials
            if m.get("slip_id") == slip["id"] and m.get("submitted_by")
        }),
        "basis": {
            "material_nos": [m["material_no"] for m in materials
                             if m.get("slip_id") == slip["id"]
                             and m.get("confirmed") and m.get("valid", True)
                             and _coverage_of(m, item["code"]) is not None],
            "conflict": item.get("conflict"),
        },
    }
    rows.append(order)
    item.setdefault("work_order_nos", [])
    if order["work_no"] not in item["work_order_nos"]:
        item["work_order_nos"].append(order["work_no"])
    return order


def _arrange_orders(slip: dict[str, Any]) -> list[dict[str, Any]]:
    """只为仍未结清的争议项派单；独立的已结清项自动跳过、旧工单自动关闭。"""
    arranged = []
    for item in slip.get("items", []):
        if item.get("status") != ITEM_DISPUTE:
            # 补件项已被后续材料或裁定结清：未办结的核验工单不再需要派发。
            if item.get("status") == ITEM_CLEARED:
                _close_stale_orders(slip, item)
            continue
        order = _ensure_order(slip, item)
        if order:
            arranged.append(order)
    return arranged


def _close_stale_orders(slip: dict[str, Any], item: dict[str, Any]) -> None:
    for order in store.rows(ORDER_MODULE):
        if (
            order.get("slip_id") == slip["id"]
            and order.get("item_code") == item["code"]
            and order.get("status") != ORDER_DONE
        ):
            order["status"] = ORDER_DONE
            order["outcome"] = item.get("status")
            order["result"] = "补件项已由新材料结清，核验工单自动关闭"
            order["closed_at"] = _now()
            order["updated_at"] = _now()


def _serialize_slip(slip: dict[str, Any], include: bool = True) -> dict[str, Any]:
    result = dict(slip)
    if include:
        result["materials"] = [
            dict(row) for row in store.rows(MATERIAL_MODULE) if row.get("slip_id") == slip["id"]
        ]
        result["work_orders"] = [
            dict(row) for row in store.rows(ORDER_MODULE) if row.get("slip_id") == slip["id"]
        ]
    return result


def _serialize_plan(plan: dict[str, Any]) -> dict[str, Any]:
    result = dict(plan)
    slip = current_slip(plan["id"])
    if slip:
        result["supplement_slip"] = _serialize_slip(slip)
    return result


def _result(message: str, plan: dict[str, Any] | None = None,
            slip: dict[str, Any] | None = None,
            work_order: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "ok": True,
        "message": message,
        "plan": _serialize_plan(plan) if plan else None,
        "slip": _serialize_slip(slip) if slip else None,
        "work_order": dict(work_order) if work_order else None,
    }


def _claimable_result(order: dict[str, Any]) -> dict[str, Any]:
    """工单领取响应：下一位领取人要能直接知道按证据复核还是先现场核验。"""
    return {
        "ok": True,
        "message": f"核验工单 {order.get('work_no')} 已领取，请按指引{order.get('method')}",
        "work_order": dict(order),
        "method": order.get("method"),
        "guidance": order.get("guidance"),
        "item_name": order.get("item_name"),
        "plan_no": order.get("plan_no"),
        "slip_no": order.get("slip_no"),
        "required_role": order.get("required_role"),
        "worker": order.get("worker"),
        "next_step": (
            "按原材料做证据复核" if order.get("method") == METHOD_EVIDENCE
            else "先安排现场核验"
        ),
    }


# ---------------------------------------------------------------------------
# 方案受理与附条件决定
# ---------------------------------------------------------------------------

def accept_plan(plan_id: int) -> dict[str, Any]:
    with store.transaction(PLAN_MODULE, SLIP_MODULE):
        plan = _plan_or_404(plan_id)
        if plan.get("status") == PLAN_CONFIRMED:
            raise WorkflowError(409, "方案已最终确认，不能重新受理")
        slip = current_slip(plan_id)
        if slip is not None:
            raise WorkflowError(409, "方案已有附条件补件单，请在补件流程中继续办理")
        plan["status"] = PLAN_ACCEPTED
        plan["pending"] = True
        plan["abnormal"] = False
        plan["accepted_at"] = _now()
        plan.pop("handling_status", None)
        plan.pop("missing_items", None)
    return _result("开采方案已受理", plan)


def submit_conditional_decision(plan_id: int, values: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """提交附条件审核结果，生成（或取回）同一张补件单。

    返回 (结果, 是否为重发取回)。
    """
    decision_no = str(values.get("decision_no") or "").strip()
    if not decision_no:
        raise WorkflowError(422, "缺少决定编号 decision_no")
    conditions = values.get("conditions") or []
    if not isinstance(conditions, list) or not conditions:
        raise WorkflowError(422, "附条件决定至少需要一个补件承诺 conditions")

    with store.transaction(PLAN_MODULE, SLIP_MODULE, ORDER_MODULE):
        plan = _plan_or_404(plan_id)
        existing = current_slip(plan_id)

        # 审核员重发原附条件决定：必须取回同一份补件单，不新建、不改写。
        if existing is not None and _same_decision(existing, decision_no, plan_id):
            _refresh_slip(existing)
            _arrange_orders(existing)
            _sync_plan(plan, existing)
            return _result("已取回原附条件决定的同一份补件单", plan, existing), True
        if existing is not None:
            raise WorkflowError(
                409,
                "方案已存在另一份附条件补件单，不能替换；请重发原决定或先办结原补件单",
                slip_id=existing["id"],
                decision_no=existing.get("decision_no"),
            )
        if plan.get("status") == PLAN_CONFIRMED:
            raise WorkflowError(409, "方案已最终确认，不能再附加条件")
        if plan.get("status") not in (PLAN_ACCEPTED, "草稿", "待确认"):
            raise WorkflowError(409, f"方案当前状态「{plan.get('status')}」不能提交附条件决定")
        if plan.get("status") in ("草稿", "待确认"):
            plan["status"] = PLAN_ACCEPTED

        rows = store.rows(SLIP_MODULE)
        slip_id = _next_id(rows)
        items = []
        seen_codes = set()
        for index, raw in enumerate(conditions, start=1):
            if not isinstance(raw, dict):
                raise WorkflowError(422, "conditions 每项必须是对象")
            code = str(raw.get("code") or raw.get("item_code") or "").strip()
            name = str(raw.get("name") or raw.get("item") or "").strip()
            if not code or not name:
                raise WorkflowError(422, "每个补件承诺需要 code 与 name")
            if code in seen_codes:
                raise WorkflowError(422, f"补件承诺 code 重复：{code}")
            seen_codes.add(code)
            items.append({
                "item_id": index,
                "code": code,
                "name": name,
                "requirement": str(raw.get("requirement") or name),
                "status": ITEM_PENDING,
                "note": "尚未收到已确认的环保材料",
                "missing": str(raw.get("requirement") or name),
                "covered_by": [],
                "settled_by": [],
                "conflict": None,
                "work_order_nos": [],
            })

        slip_no = str(values.get("slip_no") or f"SUP-{date.today().strftime('%Y%m%d')}-{slip_id:04d}")
        slip = {
            "id": slip_id,
            "slip_no": slip_no,
            "补件单编号": slip_no,
            "plan_id": plan_id,
            "plan_no": plan.get("方案编号"),
            "方案编号": plan.get("方案编号"),
            "zone_no": plan.get("矿区编号"),
            "矿区编号": plan.get("矿区编号"),
            "decision_no": decision_no,
            "决定编号": decision_no,
            "decision_title": values.get("decision_title"),
            "deadline": values.get("deadline"),
            "补件期限": values.get("deadline"),
            "status": SLIP_PENDING,
            "items": items,
            "handoff": {
                "to": "env_review",
                "role": "环保经办",
                "state": "待办理",
                "assigned_at": _now(),
            },
            "materials": [],
            "work_orders": [],
            "created_at": _now(),
            "updated_at": _now(),
        }
        rows.append(slip)
        plan["status"] = PLAN_SUPPLEMENT
        plan["pending"] = True
        plan["abnormal"] = False
        plan["conditional_decision_no"] = decision_no
        _refresh_slip(slip)
        _sync_plan(plan, slip)
    return _result("附条件决定已登记，补件单已移交环保审查办理", plan, slip), False


# ---------------------------------------------------------------------------
# 环保材料与补件项结清
# ---------------------------------------------------------------------------

def confirm_material(material_id: int, values: dict[str, Any]) -> dict[str, Any]:
    """审查机构确认已有的一份材料，并同步回写补件与方案办理状态。

    确认只改变这份材料自身的资格；它覆盖多少补件项就最多结清多少，
    不会因为“被确认”而结清未覆盖的承诺。
    """
    with store.transaction(PLAN_MODULE, SLIP_MODULE, MATERIAL_MODULE, ORDER_MODULE):
        material = next(
            (row for row in store.rows(MATERIAL_MODULE) if row.get("id") == material_id),
            None,
        )
        if material is None:
            raise WorkflowError(404, f"环保材料 {material_id} 不存在")
        slip = _slip_or_404(material["slip_id"])
        plan = _plan_or_404(slip["plan_id"])

        confirmed = values.get("confirmed", True)
        if not isinstance(confirmed, bool):
            raise WorkflowError(422, "confirmed 必须是布尔值")
        material["confirmed"] = confirmed
        material["status"] = "已确认" if confirmed else "待确认"
        material["状态"] = material["status"]
        material["confirmed_by"] = values.get("confirmed_by") or values.get("reviewer")
        material["confirmed_at"] = _now() if confirmed else None
        if values.get("source"):
            material["source"] = values["source"]
        if values.get("conclusion"):
            material["conclusion"] = values["conclusion"]
            material["polarity"] = _polarity(values["conclusion"])
        if values.get("timepoint"):
            material["timepoint"] = values["timepoint"]

        _refresh_slip(slip)
        _arrange_orders(slip)
        _sync_plan(plan, slip)

    state = "已确认" if confirmed else "已撤销确认"
    return _result(
        f"材料 {material.get('material_no')} {state}；{slip.get('handling_status')}",
        plan, slip,
    )


def invalidate_material(material_id: int, values: dict[str, Any] | None = None) -> dict[str, Any]:
    """将材料标记失效；其原先结清的补件项重新回到未结清。"""
    values = values or {}
    with store.transaction(PLAN_MODULE, SLIP_MODULE, MATERIAL_MODULE, ORDER_MODULE):
        material = next(
            (row for row in store.rows(MATERIAL_MODULE) if row.get("id") == material_id),
            None,
        )
        if material is None:
            raise WorkflowError(404, f"环保材料 {material_id} 不存在")
        slip = _slip_or_404(material["slip_id"])
        plan = _plan_or_404(slip["plan_id"])
        material["valid"] = False
        material["confirmed"] = False
        material["status"] = "已失效"
        material["状态"] = material["status"]
        material["invalidated_by"] = values.get("invalidated_by") or values.get("reviewer")
        material["invalidated_at"] = _now()
        _refresh_slip(slip)
        _arrange_orders(slip)
        _sync_plan(plan, slip)
    return _result(f"材料 {material.get('material_no')} 已标记失效；{slip.get('handling_status')}",
                   plan, slip)


def submit_material(values: dict[str, Any]) -> dict[str, Any]:
    slip_id = values.get("slip_id")
    if not isinstance(slip_id, int):
        raise WorkflowError(422, "缺少补件单 slip_id")
    material_no = str(values.get("material_no") or "").strip()
    covers = values.get("covers") or []
    if not covers:
        raise WorkflowError(422, "材料必须声明真实覆盖的补件项 covers")

    with store.transaction(PLAN_MODULE, SLIP_MODULE, MATERIAL_MODULE, ORDER_MODULE):
        slip = _slip_or_404(slip_id)
        plan = _plan_or_404(slip["plan_id"])
        if slip.get("status") == "已撤回":
            raise WorkflowError(409, "补件单已撤回，不能收取材料")

        normalized = []
        item_codes = []
        for raw in covers:
            if isinstance(raw, dict):
                code = str(raw.get("code") or raw.get("item_code") or "").strip()
                complete = bool(raw.get("complete", True))
            else:
                code = str(raw).strip()
                complete = True
            if not code:
                raise WorkflowError(422, "covers 中的补件项 code 不能为空")
            item = _item_by_code(slip, code)
            if item is None:
                raise WorkflowError(422, f"补件单 {slip_id} 中没有补件项「{code}」")
            normalized.append({"code": code, "complete": complete})
            item_codes.append(code)

        confirmed = bool(
            values.get("confirmed", values.get("reviewed", True))
        )
        rows = store.rows(MATERIAL_MODULE)
        existing = _find_material(slip_id, material_no) if material_no else None
        if existing is not None:
            # 同一业务编号重复提交：保留原记录，避免同一份材料重复结清。
            raise WorkflowError(
                409,
                f"材料编号 {material_no} 已用于补件单 {slip_id}，不能重复提交",
                material_id=existing["id"],
            )

        material_id = _next_id(rows)
        if not material_no:
            material_no = f"MAT-{date.today().strftime('%Y%m%d')}-{material_id:04d}"
        material = {
            "id": material_id,
            "material_no": material_no,
            "材料编号": material_no,
            "slip_id": slip_id,
            "补件单编号": slip.get("slip_no"),
            "plan_id": slip["plan_id"],
            "方案编号": slip.get("plan_no"),
            "item_codes": item_codes,
            "覆盖项": "、".join(item_codes),
            "coverage": normalized,
            "coverage_complete": bool(values.get("coverage_complete", True)),
            "source": values.get("source"),
            "来源": values.get("source"),
            "submitted_by": values.get("submitted_by") or values.get("handler"),
            "document": values.get("document"),
            "conclusion": values.get("conclusion"),
            "结论": values.get("conclusion"),
            "polarity": _polarity(values.get("conclusion") or ""),
            "timepoint": values.get("timepoint"),
            "valid": bool(values.get("valid", True)),
            "confirmed": confirmed,
            "confirmed_by": values.get("confirmed_by") or values.get("reviewer"),
            "confirmed_at": _now() if confirmed else None,
            "status": "已确认" if confirmed else "待确认",
            "状态": "已确认" if confirmed else "待确认",
            "created_at": _now(),
        }
        rows.append(material)
        slip.setdefault("handoff", {})
        slip["handoff"]["state"] = "办理中"
        slip["handoff"]["last_handler"] = material.get("submitted_by")
        _refresh_slip(slip)
        _arrange_orders(slip)
        _sync_plan(plan, slip)

    message = "环保材料已收取"
    if confirmed:
        message += "并结清其真实完整覆盖的补件项"
    else:
        message += "，待审查机构确认后才影响结清状态"
    return _result(message, plan, slip)


def close_item(slip_id: int, values: dict[str, Any]) -> dict[str, Any]:
    """环保审查凭补件单收取已确认材料并办结具体事项。"""
    code = str(values.get("item_code") or values.get("code") or "").strip()
    material_no = str(values.get("material_no") or "").strip()
    if not code:
        raise WorkflowError(422, "缺少补件项 item_code")
    if not material_no:
        raise WorkflowError(422, "缺少已确认材料 material_no")

    with store.transaction(PLAN_MODULE, SLIP_MODULE, MATERIAL_MODULE, ORDER_MODULE):
        slip = _slip_or_404(slip_id)
        plan = _plan_or_404(slip["plan_id"])
        item = _item_by_code(slip, code)
        if item is None:
            raise WorkflowError(422, f"补件单 {slip_id} 中没有补件项「{code}」")
        material = _find_material(slip_id, material_no)
        if material is None:
            raise WorkflowError(404, f"补件单 {slip_id} 未收取材料 {material_no}")
        if not material.get("confirmed"):
            raise WorkflowError(409, f"材料 {material_no} 尚未经审查机构确认，不能办结事项")
        if not material.get("valid", True):
            raise WorkflowError(409, f"材料 {material_no} 已失效，不能办结事项")
        if not _full_coverage(material, code):
            raise WorkflowError(
                409,
                f"材料 {material_no} 只覆盖「{code}」的一部分或未声明覆盖，不能结清该补件项",
                item_code=code,
                material_no=material_no,
            )
        if item.get("status") == ITEM_DISPUTE:
            raise WorkflowError(
                409,
                "该补件项存在相反结论争议，没有有效裁定依据不能办结；请先办理核验工单",
                work_order_nos=item.get("work_order_nos", []),
            )
        _refresh_slip(slip)
        item = _item_by_code(slip, code)
        if item.get("status") != ITEM_CLEARED:
            raise WorkflowError(409, f"补件项「{code}」仍不能结清：{item.get('note')}")
        _sync_plan(plan, slip)
    return _result(f"补件项「{code}」已凭材料 {material_no} 办结", plan, slip)


# ---------------------------------------------------------------------------
# 继续办理、最终确认
# ---------------------------------------------------------------------------

def continue_plan(plan_id: int, slip_id: int) -> dict[str, Any]:
    """审核员只提交原方案与原补件单继续办理，不预先指定材料或复核方式。"""
    with store.transaction(PLAN_MODULE, SLIP_MODULE, ORDER_MODULE):
        plan = _plan_or_404(plan_id)
        slip = current_slip(plan_id)
        if slip is None:
            raise WorkflowError(409, "方案没有附条件补件单，无需继续补件")
        if slip["id"] != slip_id:
            raise WorkflowError(409, "提交的补件单不是该方案当前生效的补件单",
                                expected_slip_id=slip["id"])
        _refresh_slip(slip)
        orders = _arrange_orders(slip)
        _sync_plan(plan, slip)
        if orders:
            message = "排水争议尚无有效裁定依据，已安排核验工单，待有资格人员领取"
        elif slip.get("status") == SLIP_CLEARED:
            message = "补件已完整结清，可提交最终确认"
        else:
            message = f"补件尚未完整：{slip.get('handling_status')}"
    return _result(message, plan, slip, orders[0] if orders else None)


def final_confirm(plan_id: int) -> dict[str, Any]:
    """未结清的附条件方案不能进入最终确认。"""
    incomplete = None
    with store.transaction(PLAN_MODULE, SLIP_MODULE, ORDER_MODULE):
        plan = _plan_or_404(plan_id)
        if plan.get("status") == PLAN_CONFIRMED:
            return _result("方案已最终确认，无需重复确认", plan, current_slip(plan_id))
        slip = current_slip(plan_id)
        if slip is None:
            if plan.get("status") == "已撤回":
                raise WorkflowError(409, "已撤回的方案不能最终确认")
            plan["status"] = PLAN_CONFIRMED
            plan["pending"] = False
            plan["abnormal"] = False
            plan["confirmed_at"] = _now()
            return _result("开采方案已最终确认", plan)

        _refresh_slip(slip)
        if slip.get("status") != SLIP_CLEARED:
            # 先落库安排核验工单，再拒绝确认；事务不能因拒绝而回滚工单。
            orders = _arrange_orders(slip)
            _sync_plan(plan, slip)
            web_no = ""
            disputed = slip.get("disputed_items") or []
            item = next((row for row in slip.get("items", [])
                         if row.get("status") == ITEM_DISPUTE), None)
            if item is not None:
                guide = _item_guidance(item, store.rows(MATERIAL_MODULE))[1]
                web_no = guide
            incomplete = {
                "message": f"补件未结清，不能最终确认：{slip.get('handling_status')}",
                "missing_items": slip.get("missing_items"),
                "disputed_items": disputed,
                "work_orders": [order["work_no"] for order in orders],
                "verification_guidance": web_no,
            }
        else:
            plan["status"] = PLAN_CONFIRMED
            plan["pending"] = False
            plan["abnormal"] = False
            plan["confirmed_at"] = _now()
            _sync_plan(plan, slip)

    if incomplete is not None:
        message = incomplete.pop("message")
        raise WorkflowError(409, message, **incomplete)
    return _result("补件完整结清，开采方案已最终确认", plan, slip)


# ---------------------------------------------------------------------------
# 核验工单：领取、办理、裁定
# ---------------------------------------------------------------------------

def list_work_orders(status: str | None = None, plan_id: int | None = None,
                     role: str | None = None) -> list[dict[str, Any]]:
    rows = [dict(row) for row in store.rows(ORDER_MODULE)]
    if status:
        rows = [row for row in rows if row.get("status") == status]
    if plan_id:
        rows = [row for row in rows if row.get("plan_id") == plan_id]
    if role:
        rows = [row for row in rows if row.get("required_role") == role]
    return rows


def _claimable(order: dict[str, Any]) -> bool:
    if order.get("status") == ORDER_PENDING:
        return True
    return bool(
        order.get("status") == ORDER_ACTIVE
        and (order.get("lease_until") or 0) <= time.time()
    )


def _claim(order: dict[str, Any], worker: str, role: str | None) -> dict[str, Any]:
    if order.get("status") == ORDER_DONE:
        raise WorkflowError(409, "核验工单已办结")
    if not _claimable(order):
        raise WorkflowError(409, "核验工单已被他人领取且租约未到期")
    if role and role != order.get("required_role"):
        raise WorkflowError(403, f"该工单需要 {order.get('required_role')} 领取")
    if worker in (order.get("excluded_workers") or []):
        raise WorkflowError(409, "原材料提交人不能核验自己提交的材料，请由其他有资格人员领取")
    order["status"] = ORDER_ACTIVE
    order["状态"] = order["status"]
    order["worker"] = worker
    order["领取人"] = worker
    order["claimed_at"] = _now()
    order["lease_until"] = time.time() + LEASE_SECONDS
    order["updated_at"] = _now()
    return order


def claim_work_order(order_id: int, worker: str, role: str | None = None) -> dict[str, Any]:
    if not str(worker or "").strip():
        raise WorkflowError(422, "缺少领取人 worker")
    with store.transaction(ORDER_MODULE):
        order = next((row for row in store.rows(ORDER_MODULE) if row.get("id") == order_id), None)
        if order is None:
            raise WorkflowError(404, f"核验工单 {order_id} 不存在")
        _claim(order, worker, role)
    return _claimable_result(order)


def claim_next_work_order(worker: str, role: str | None = None) -> dict[str, Any]:
    """下一位有资格的人领取；返回工单方式与办理指引。"""
    if not str(worker or "").strip():
        raise WorkflowError(422, "缺少领取人 worker")
    with store.transaction(ORDER_MODULE):
        rows = store.rows(ORDER_MODULE)
        candidate = next((row for row in rows if row.get("status") != ORDER_DONE
                          and _claimable(row)), None)
        if candidate is None:
            raise WorkflowError(409, "暂时没有可领取的核验工单")
        _claim(candidate, worker, role)
    return _claimable_result(candidate)


def complete_work_order(order_id: int, values: dict[str, Any]) -> dict[str, Any]:
    worker = str(values.get("worker") or "").strip()
    conclusion = str(values.get("conclusion") or values.get("result") or "").strip()
    if not worker:
        raise WorkflowError(422, "缺少办理人 worker")
    if not conclusion:
        raise WorkflowError(422, "缺少核验结论 conclusion")

    with store.transaction(PLAN_MODULE, SLIP_MODULE, ORDER_MODULE):
        order = next((row for row in store.rows(ORDER_MODULE) if row.get("id") == order_id), None)
        if order is None:
            raise WorkflowError(404, f"核验工单 {order_id} 不存在")
        if order.get("status") == ORDER_DONE:
            raise WorkflowError(409, "核验工单已办结")
        if order.get("status") != ORDER_ACTIVE:
            raise WorkflowError(409, "核验工单尚未领取")
        if order.get("worker") != worker:
            raise WorkflowError(409, "只能由当前领取人办理")
        if (order.get("lease_until") or 0) <= time.time():
            raise WorkflowError(409, "租约已失效，请重新领取后再办理")
        outcome = _polarity(conclusion)
        if outcome == "待裁定":
            raise WorkflowError(422, "核验结论必须明确为通过或不通过，才能形成裁定依据")

        slip = _slip_or_404(order["slip_id"])
        plan = _plan_or_404(slip["plan_id"])
        item = _item_by_code(slip, order.get("item_code"))
        if item is None:
            raise WorkflowError(409, "工单对应的补件项不存在")

        order["status"] = ORDER_DONE
        order["状态"] = order["status"]
        order["result"] = conclusion
        order["outcome"] = outcome
        order["basis_note"] = values.get("basis") or values.get("note") or conclusion
        order["closed_at"] = _now()
        order["updated_at"] = _now()

        item["adjudication"] = {
            "work_no": order["work_no"],
            "outcome": outcome,
            "basis": order["basis_note"],
            "worker": worker,
            "concluded_at": order["closed_at"],
            "material_seq": max(
                (int(row.get("id", 0)) for row in store.rows(MATERIAL_MODULE)
                 if row.get("slip_id") == slip["id"]),
                default=0,
            ),
        }
        _refresh_slip(slip)
        _sync_plan(plan, slip)
    message = (
        f"核验工单 {order['work_no']} 已办结，补件项「{item.get('name')}」"
        + ("已凭裁定依据结清" if outcome == "通过" else "裁定不通过，需重新补件")
    )
    return _result(message, plan, slip, order)


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def get_slip(slip_id: int, role: str | None = None) -> dict[str, Any]:
    slip = _slip_or_404(slip_id)
    _refresh_slip(slip)
    # 查询不落库：仅在响应中反映当前材料与工单。
    return _serialize_slip(slip)


def list_slips(status: str | None = None, plan_id: int | None = None,
               role: str | None = None) -> list[dict[str, Any]]:
    slips = [dict(row) for row in store.rows(SLIP_MODULE)]
    if plan_id:
        slips = [row for row in slips if row.get("plan_id") == plan_id]
    for slip in slips:
        _refresh_slip(slip)
    if status:
        slips = [row for row in slips if row.get("status") == status]
    if role and role == "环保经办":
        slips = [row for row in slips if row.get("status") != SLIP_CLEARED]
    return [_serialize_slip(slip) for slip in slips]


def list_materials(slip_id: int | None = None,
                   confirmed: bool | None = None) -> list[dict[str, Any]]:
    rows = [dict(row) for row in store.rows(MATERIAL_MODULE)]
    if slip_id:
        rows = [row for row in rows if row.get("slip_id") == slip_id]
    if confirmed is not None:
        rows = [row for row in rows if bool(row.get("confirmed")) == confirmed]
    return rows


def get_plan(plan_id: int) -> dict[str, Any]:
    plan = _plan_or_404(plan_id)
    return _serialize_plan(plan)


def workflow_overview() -> dict[str, Any]:
    plans = list(store.rows(PLAN_MODULE))
    slips = [dict(row) for row in store.rows(SLIP_MODULE)]
    for slip in slips:
        _refresh_slip(slip)
    orders = [dict(row) for row in store.rows(ORDER_MODULE)]
    return {
        "ok": True,
        "plans": {
            "accepted": sum(1 for plan in plans if plan.get("status") == PLAN_ACCEPTED),
            "supplement_pending": sum(1 for plan in plans if plan.get("status") == PLAN_SUPPLEMENT),
            "ready_to_confirm": sum(1 for plan in plans if plan.get("status") == PLAN_READY),
            "confirmed": sum(1 for plan in plans if plan.get("status") == PLAN_CONFIRMED),
        },
        "slips": {
            "pending": sum(1 for slip in slips if slip.get("status") == SLIP_PENDING),
            "partial": sum(1 for slip in slips if slip.get("status") == SLIP_PARTIAL),
            "cleared": sum(1 for slip in slips if slip.get("status") == SLIP_CLEARED),
        },
        "work_orders": {
            "pending": sum(1 for order in orders if order.get("status") == ORDER_PENDING),
            "active": sum(1 for order in orders if order.get("status") == ORDER_ACTIVE),
            "done": sum(1 for order in orders if order.get("status") == ORDER_DONE),
        },
    }
