"""Service layer.

Exports are resolved lazily (PEP 562) so that importing a leaf module such as
``app.services.capability_service`` does not pull in ``agent_service`` (which
imports ``app.nlu``). Without this, ``import app.nlu`` before ``app.services``
raised a circular import: rule_based_nlu -> app.services -> agent_service -> app.nlu.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

_EXPORTS = {
    "AgentService": "app.services.agent_service",
    "EvaluationService": "app.services.evaluation_service",
    "LogService": "app.services.evaluation_service",
    "ScenarioService": "app.services.scenario_service",
    "VehicleStateStore": "app.services.vehicle_service",
    "vehicle_state_store": "app.services.vehicle_service",
}

__all__ = list(_EXPORTS)


def __getattr__(name: str) -> Any:
    module_path = _EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module 'app.services' has no attribute {name!r}")
    value = getattr(import_module(module_path), name)
    globals()[name] = value
    return value


if TYPE_CHECKING:  # pragma: no cover
    from app.services.agent_service import AgentService
    from app.services.evaluation_service import EvaluationService, LogService
    from app.services.scenario_service import ScenarioService
    from app.services.vehicle_service import VehicleStateStore, vehicle_state_store
