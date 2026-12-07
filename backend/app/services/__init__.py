"""领域服务注册表：通用资源路由按模块 key 分派到独立业务服务。"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.zone import ZoneService
from app.services.reserve import ReserveService
from app.services.plan import PlanService
from app.services.safety import SafetyService
from app.services.env_review import EnvReviewService
from app.services.equip_audit import EquipAuditService
from app.services.dispatch import DispatchService
from app.services.endpoint import EndpointService
from app.services.route import RouteService
from app.services.retry import RetryService
from app.services.quota import QuotaService
from app.services.lease import LeaseService
from app.services.callback import CallbackService
from app.services.audit import AuditService
from app.services.blacklist import BlacklistService
from app.services.stats import StatsService
from app.services.violation import ViolationService
from app.services.renewal import RenewalService
from app.services.production import ProductionService
from app.services.indicator import IndicatorService
from app.services.materials import (
    EnvMaterialService,
    SupplementSlipService,
    VerificationService,
)

SERVICES: dict[str, BaseModuleService] = {
    "zone": ZoneService(),
    "reserve": ReserveService(),
    "plan": PlanService(),
    "safety": SafetyService(),
    "env_review": EnvReviewService(),
    "equip_audit": EquipAuditService(),
    "dispatch": DispatchService(),
    "endpoint": EndpointService(),
    "route": RouteService(),
    "retry": RetryService(),
    "quota": QuotaService(),
    "lease": LeaseService(),
    "callback": CallbackService(),
    "audit": AuditService(),
    "blacklist": BlacklistService(),
    "stats": StatsService(),
    "violation": ViolationService(),
    "renewal": RenewalService(),
    "production": ProductionService(),
    "indicator": IndicatorService(),
    "supplement_slip": SupplementSlipService(),
    "env_material": EnvMaterialService(),
    "verification": VerificationService(),
}


def service_for(module: str) -> BaseModuleService | None:
    return SERVICES.get(module)
