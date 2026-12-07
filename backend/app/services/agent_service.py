from __future__ import annotations

import time
from dataclasses import dataclass
from typing import List, Optional

from sqlalchemy.orm import Session

from app.config import get_settings
from app.nlu import HybridNLU, create_nlu
from app.repositories import ExecutionLogRepository
from app.safety import SafetyGuard
from app.schemas import (
    AgentRunRequest,
    AgentRunResponse,
    AgentStep,
    NLUResult,
    SafetyDecision,
    VehicleState,
)
from app.services.capability_service import Capability, CapabilityService, get_capability_service
from app.services.response_builder import (
    build_clarification_response,
    build_fallback_response,
    build_final_response,
    build_safety_block_response,
    build_slot_clarification_response,
)
from app.services.vehicle_service import vehicle_state_store
from app.tools import ToolRegistry

NO_ACTION_RESPONSE = "알겠습니다. {target} 하지 않을게요."


def _with_topic_particle(word: str) -> str:
    """Attach 은/는 according to whether the last syllable has a final consonant."""
    stripped = word.rstrip("'\"’” ")
    last = stripped[-1] if stripped else ""
    if "가" <= last <= "힣":
        has_final = (ord(last) - 0xAC00) % 28 != 0
        return f"{word}{'은' if has_final else '는'}"
    return f"{word}은(는)"


@dataclass
class _StepRun:
    step: AgentStep
    safety: Optional[SafetyDecision]
    confidence: float
    nlu_source: str


class AgentService:
    """Orchestrates NLU → safety → tool execution → response → persistence.

    An utterance may contain several commands ("히터 켜고 창문 닫아줘"). Each one
    goes through slot clarification, the Safety Guard and execution on its own,
    against the vehicle state left by the previous command, so one blocked
    command never lets another slip through and never cancels a safe one.
    """

    def __init__(
        self,
        db: Session,
        nlu: HybridNLU | None = None,
        safety_guard: SafetyGuard | None = None,
        tool_registry: ToolRegistry | None = None,
        capability_service: CapabilityService | None = None,
    ) -> None:
        self.db = db
        self.tool_registry = tool_registry or ToolRegistry()
        self.nlu = nlu or create_nlu(tool_registry=self.tool_registry, settings=get_settings())
        self.safety_guard = safety_guard or SafetyGuard()
        self.capability_service = capability_service or get_capability_service()
        self.log_repo = ExecutionLogRepository(db)

    # ------------------------------------------------------------------ run

    def run(self, request: AgentRunRequest) -> AgentRunResponse:
        started = time.perf_counter()
        user_input = request.user_input.strip()

        stored = vehicle_state_store.get()
        vehicle_state = stored.merge(request.vehicle_state)
        snapshot = vehicle_state.to_snapshot()

        nlu_results = self._parse(user_input, vehicle_state)
        single = len(nlu_results) == 1

        runs: List[_StepRun] = []
        state = vehicle_state
        for nlu_result in nlu_results:
            text = user_input if single else (nlu_result.clause or user_input)
            run, state = self._run_step(nlu_result, text, state)
            runs.append(run)

        response = self._assemble(runs, started)
        self._persist(user_input, snapshot, response)
        return response

    def _parse(self, user_input: str, vehicle_state: VehicleState) -> List[NLUResult]:
        if hasattr(self.nlu, "parse_many"):
            results = self.nlu.parse_many(user_input, vehicle_state)
            if results:
                return results
        return [self.nlu.parse(user_input, vehicle_state)]

    # ----------------------------------------------------------- one command

    def _run_step(
        self, nlu_result: NLUResult, text: str, state: VehicleState
    ) -> tuple[_StepRun, VehicleState]:
        catalog_capability = self.capability_service.get(nlu_result.capability_id)
        # LLM tool calls carry no capability_id: map them back to the catalog so
        # the same driving policy applies whichever NLU produced the call.
        policy_capability = catalog_capability
        if policy_capability is None and nlu_result.tool_call is not None:
            policy_capability = self.capability_service.resolve_tool_call(
                nlu_result.tool_call.name, nlu_result.tool_call.arguments
            )

        def finish(outcome, message, *, reason=None, safety=None, tool_call=None, tool_result=None, intent=None):
            step = AgentStep(
                clause=nlu_result.clause or text,
                intent=intent or nlu_result.intent,
                capability_id=(policy_capability.capability_id if policy_capability else None),
                slots=nlu_result.slots,
                outcome=outcome,
                tool_call=tool_call,
                tool_result=tool_result,
                message=message,
                reason=reason,
            )
            return _StepRun(step, safety, nlu_result.confidence, nlu_result.source)

        if nlu_result.negated:
            target = (
                _with_topic_particle(f"'{policy_capability.display_name}'")
                if policy_capability
                else "말씀하신 동작은"
            )
            return finish("NO_ACTION", NO_ACTION_RESPONSE.format(target=target),
                          reason="Negated request: no action taken"), state

        if nlu_result.unsupported_reason:
            return finish(
                "FALLBACK",
                f"{nlu_result.unsupported_reason} 다른 요청을 도와드릴까요?",
                reason="Unsupported action for matched capability",
                intent="UNKNOWN",
            ), state

        if nlu_result.intent != "UNKNOWN" and not nlu_result.off:
            question = self._check_slot_clarification(nlu_result, catalog_capability)
            if question:
                return finish("CLARIFY", question,
                              reason="Clarification required: missing required tool arguments"), state

        safety = self.safety_guard.evaluate(
            text, nlu_result.intent, state, nlu_result.slots, capability=policy_capability
        )
        if safety.blocked:
            return finish("BLOCK", build_safety_block_response(safety), reason=safety.reason, safety=safety), state
        if safety.requires_clarification:
            return finish("CLARIFY", build_clarification_response(safety), reason=safety.reason, safety=safety), state
        if not safety.allowed:
            return finish("FALLBACK", safety.fallback_response or build_fallback_response(),
                          reason=safety.reason, safety=safety), state

        tool_call = nlu_result.tool_call
        if tool_call is None and catalog_capability is not None:
            tool_call = self.tool_registry.build_tool_call_by_name(
                catalog_capability.tool_name, nlu_result.slots, text
            )
        if tool_call is None:
            tool_call = self.tool_registry.build_tool_call(nlu_result.intent, nlu_result.slots, text)

        tool_result = None
        if tool_call:
            tool_result = self.tool_registry.execute(tool_call, state)
            if tool_result.updated_vehicle_state:
                vehicle_state_store.apply_tool_updates(tool_result.updated_vehicle_state)
                state = state.model_copy(update=tool_result.updated_vehicle_state)

        message = self._render_message(nlu_result, catalog_capability, tool_result, state, text)
        ok = tool_result is None or tool_result.success
        return finish(
            "EXECUTE" if ok else "TOOL_FAIL",
            message,
            reason=None if ok else tool_result.message,
            safety=safety,
            tool_call=tool_call,
            tool_result=tool_result,
        ), state

    def _render_message(self, nlu_result, capability: Optional[Capability], tool_result, state, text) -> str:
        # An "off" request reuses an "on" capability, whose template would describe
        # the wrong action; the Tool's own message is accurate in that case.
        if capability is not None and not nlu_result.off:
            return self.capability_service.render_success(capability, nlu_result.slots, tool_result, state)
        if tool_result is not None and tool_result.message:
            return tool_result.message
        return build_final_response(nlu_result.intent, text, tool_result, state)

    def _check_slot_clarification(self, nlu_result, capability=None) -> str | None:
        if capability is not None:
            missing = self.capability_service.missing_required(capability, nlu_result.slots)
            if not missing:
                return None
            if capability.clarification_question:
                return capability.clarification_question
            return build_slot_clarification_response(capability.tool_name, missing)

        tool_call = nlu_result.tool_call
        if tool_call is None:
            tool_call = self.tool_registry.build_tool_call(nlu_result.intent, nlu_result.slots, "")
        if tool_call is None:
            return None

        missing = self.tool_registry.missing_clarification_fields(tool_call)
        if not missing:
            return None
        return build_slot_clarification_response(tool_call.name, missing)

    # ------------------------------------------------------------- assemble

    def _assemble(self, runs: List[_StepRun], started: float) -> AgentRunResponse:
        latency_ms = max(1, int((time.perf_counter() - started) * 1000))
        steps = [run.step for run in runs]
        ran = [run for run in runs if run.step.tool_call is not None and run.step.outcome in ("EXECUTE", "TOOL_FAIL")]
        lead = ran[0] if ran else runs[0]
        outcomes = {step.outcome for step in steps}

        tool_calls = [run.step.tool_call for run in ran]
        tool_results = [run.step.tool_result for run in ran if run.step.tool_result is not None]

        safety_blocked = fallback = requires_clarification = False
        if not ran:
            if outcomes == {"BLOCK"}:
                safety_blocked = True
            elif "CLARIFY" in outcomes:
                requires_clarification = True
            elif outcomes != {"NO_ACTION"} and outcomes != {"EXECUTE"}:
                fallback = True

        if ran:
            success = all(r.success for r in tool_results) if tool_results else True
        else:
            success = outcomes <= {"NO_ACTION", "EXECUTE"}

        failure_reasons = [step.reason for step in steps if step.reason and step.outcome != "NO_ACTION"]
        safety_decision = next(
            (run.safety for run in runs if run.safety is not None and not run.safety.allowed),
            lead.safety,
        )

        return AgentRunResponse(
            intent=lead.step.intent,
            slots=lead.step.slots,
            confidence=min(run.confidence for run in runs),
            tool_call=tool_calls[0] if tool_calls else None,
            tool_result=tool_results[0] if tool_results else None,
            tool_calls=tool_calls,
            tool_results=tool_results,
            final_response=" ".join(step.message for step in steps),
            latency_ms=latency_ms,
            success=success,
            failure_reason="; ".join(failure_reasons) or None,
            safety_blocked=safety_blocked,
            fallback=fallback,
            requires_clarification=requires_clarification,
            safety_decision=safety_decision,
            nlu_source=lead.nlu_source,
            steps=steps,
            negated=outcomes == {"NO_ACTION"},
        )

    def _persist(self, user_input: str, snapshot: dict, response: AgentRunResponse) -> None:
        self.log_repo.create_from_agent_run(user_input, snapshot, response)
