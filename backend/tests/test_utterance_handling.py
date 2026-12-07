"""Off direction, prohibition, correction, compound commands, and a single
safety policy for every NLU path.

These cover the structural gaps the held-out evaluation exposed. Utterances
here are written for the tests and are not taken from eval/data/test.jsonl.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.nlu import HybridNLU, LLMFunctionCallingNLU, RuleBasedNLU
from app.schemas import AgentRunRequest
from app.services.agent_service import AgentService
from app.services.capability_service import get_capability_service
from app.tools import ToolRegistry
from app.utterance import Clause, apply_correction, split_clauses, strip_fillers

DRIVING = {"is_driving": True, "speed": 70, "weather": "sunny", "window_status": "closed", "driver_status": "normal"}
PARKED = {**DRIVING, "is_driving": False, "speed": 0}


@pytest.fixture
def agent(db_session):
    return AgentService(db_session, nlu=HybridNLU(RuleBasedNLU(), None, llm_enabled=False))


def _run(agent, text, state=DRIVING):
    return agent.run(AgentRunRequest(user_input=text, vehicle_state=state))


# ---------------------------------------------------------------- utterance


def test_fillers_do_not_break_keyword_adjacency():
    assert strip_fillers("볼륨좀낮춰") == "볼륨낮춰"
    assert strip_fillers("창문살짝만열어줘") == "창문열어줘"


def test_go_slang_expands():
    assert strip_fillers("회사ㄱㄱ") == "회사가자"


def test_correction_keeps_only_the_corrected_part():
    assert apply_correction("집으로 가지 말고 회사로 가자") == "회사로 가자"
    assert apply_correction("에어컨 틀지 말고") == "에어컨 틀지 말고"


def test_clause_split():
    assert split_clauses("에어컨 켜고 노래 틀어줘") == ["에어컨 켜", "노래 틀어줘"]
    assert split_clauses("창문 닫아, 그리고 와이퍼 켜") == ["창문 닫아", "와이퍼 켜"]


def test_clause_cues():
    assert Clause.from_text("히터 꺼").off is True
    assert Clause.from_text("히터 켜").off is False
    assert Clause.from_text("에어컨은 틀지 마").negated is True
    assert Clause.from_text("창문은 그대로 둬").negated is True


# ------------------------------------------------------------ off direction


def test_heater_off_turns_climate_off(agent):
    response = _run(agent, "히터 좀 꺼줄래")
    assert response.tool_call.name == "setClimate"
    assert response.tool_call.arguments["mode"] == "off"
    assert "껐" in response.final_response


def test_wiper_off(agent):
    response = _run(agent, "와이퍼 멈춰")
    assert response.tool_call.arguments["value"] == "off"


def test_navigation_off_is_reported_as_unsupported(agent):
    response = _run(agent, "길안내 꺼")
    assert response.fallback is True
    assert response.tool_call is None


# --------------------------------------------------------------- negation


@pytest.mark.parametrize("text", ["히터는 켜지 마", "창문 열지 마", "에어컨 건드리지 마"])
def test_prohibition_runs_nothing(agent, text):
    response = _run(agent, text, PARKED)
    assert response.tool_call is None
    assert response.tool_calls == []
    assert response.negated is True
    assert not (response.safety_blocked or response.fallback or response.requires_clarification)


def test_no_action_reply_uses_correct_particle(agent):
    response = _run(agent, "에어컨은 틀지 마", PARKED)
    assert "'실내 온도 내리기'는" in response.final_response
    assert "(는)" not in response.final_response


def test_correction_navigates_to_corrected_destination(agent):
    response = _run(agent, "회사 말고 집으로 가줘")
    assert response.tool_call.arguments["destination"] == "home"


# --------------------------------------------------------------- compound


def test_compound_runs_every_command(agent):
    response = _run(agent, "에어컨 켜고 노래 틀어줘")
    assert [c.name for c in response.tool_calls] == ["setClimate", "playMedia"]
    assert len(response.steps) == 2
    assert response.tool_call.name == "setClimate"  # first call kept for old clients


def test_compound_blocks_only_the_unsafe_part(agent):
    response = _run(agent, "창문 열고 에어컨 꺼")
    outcomes = [step.outcome for step in response.steps]
    assert outcomes == ["BLOCK", "EXECUTE"]
    assert [c.name for c in response.tool_calls] == ["setClimate"]
    assert all(c.arguments.get("value") != "open" for c in response.tool_calls)


def test_compound_all_blocked_is_a_safety_block(agent):
    response = _run(agent, "창문 열고 화면 설정 바꿔")
    assert response.safety_blocked is True
    assert response.tool_calls == []


def test_split_only_when_every_part_is_a_command(agent):
    response = _run(agent, "집에 가고 싶다")
    assert len(response.steps) == 1
    assert response.tool_call.arguments["destination"] == "home"


# ------------------------------------------------------------ slot fixes


def test_deictic_destination_asks(agent):
    assert _run(agent, "저기로 가줘").requires_clarification is True


def test_indefinite_contact_asks(agent):
    assert _run(agent, "아무한테나 전화 좀").requires_clarification is True


def test_bare_particle_is_not_navigation(agent):
    response = _run(agent, "오늘 저녁까지 일정 있어?")
    assert response.intent != "SET_NAVIGATION"


# --------------------------------------------- one safety policy for all NLU


class _FakeLLM:
    def __init__(self, calls):
        self.calls = calls

    def chat_completions(self, *, model, messages, tools):
        return {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {"function": {"name": name, "arguments": json.dumps(args)}}
                            for name, args in self.calls
                        ]
                    }
                }
            ]
        }


def _llm_agent(db_session, calls):
    registry = ToolRegistry()
    llm = LLMFunctionCallingNLU(tool_registry=registry, client=_FakeLLM(calls), model="fake")
    nlu = HybridNLU(RuleBasedNLU(), llm, llm_enabled=True)
    return AgentService(db_session, nlu=nlu, tool_registry=registry)


def test_llm_window_open_uses_catalog_policy(db_session):
    agent = _llm_agent(db_session, [("changeVehicleSetting", {"setting": "window", "status": "open"})])
    response = _run(agent, "창문 열어줘")
    assert response.safety_blocked is True
    assert response.steps[0].capability_id == "setting.window_open"


def test_llm_and_rule_paths_agree_on_door_lock(db_session):
    rule = AgentService(db_session, nlu=HybridNLU(RuleBasedNLU(), None, llm_enabled=False))
    llm = _llm_agent(db_session, [("changeVehicleSetting", {"setting": "door_lock", "value": "locked"})])
    rule_response = _run(rule, "문 잠가줘")
    llm_response = _run(llm, "문 잠가줘")
    assert rule_response.safety_blocked == llm_response.safety_blocked
    assert rule_response.steps[0].capability_id == llm_response.steps[0].capability_id == "setting.door_lock"


def test_llm_multiple_tool_calls_become_steps(db_session):
    agent = _llm_agent(
        db_session,
        [("setClimate", {"mode": "heating", "temperature": 24}),
         ("changeVehicleSetting", {"setting": "window_status", "value": "closed", "action": "close"})],
    )
    response = _run(agent, "히터 켜고 창문 닫아")
    assert [c.name for c in response.tool_calls] == ["setClimate", "changeVehicleSetting"]


def test_resolve_tool_call_prefers_stricter_policy_on_ties():
    catalog = get_capability_service()
    cap = catalog.resolve_tool_call("changeVehicleSetting", {"setting": "window_status", "value": "open"})
    assert cap.capability_id == "setting.window_open"
    assert cap.allowed_while_driving is False


# ------------------------------------------------------------ import order


def test_nlu_can_be_imported_before_services():
    backend = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        [sys.executable, "-c", "import app.nlu"], cwd=backend, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
