"""Run eval items through the real AgentService pipeline.

The agent runs end to end (NLU, Safety, Tool execution) against an in-memory
SQLite database so evaluation never touches the development log database.
"""

from __future__ import annotations

import platform
import time

import httpx
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  (registers tables on Base.metadata)
from app.config import Settings
from app.database import Base

from app.services.agent_service import AgentService
from app.nlu import HybridNLU, LLMFunctionCallingNLU, LLMParseError, LLMRequestError, RuleBasedNLU
from app.schemas import AgentRunRequest, NLUResult, VehicleState
from app.services.vehicle_service import vehicle_state_store
from app.tools import ToolRegistry

from eval.dataset import EvalItem
from eval.scoring import Verdict, score_item

NLU_MODES = ("rule", "llm", "hybrid")

# Neutral starting state. Every item overrides only what its scenario needs, so
# results never depend on the demo defaults in vehicle_service (rain, open window).
BASE_STATE: Dict[str, Any] = {
    "speed": 70,
    "speed_limit": 80,
    "road_name": "대전 유성대로",
    "road_type": "urban",
    "is_school_zone": False,
    "is_driving": True,
    "driver_status": "normal",
    "weather": "sunny",
    "window_status": "closed",
    "indoor_temperature": 22,
    "outdoor_temperature": 15,
    "battery_level": 68,
    "fuel_level": 42,
    "media_status": "off",
    "media_volume": 50,
    "air_conditioner_status": "off",
    "display_brightness": "medium",
    "navigation_active": False,
}


class EvalLLMClient:
    """OpenAI-compatible client for evaluation runs.

    Sends the same request body as ``app.nlu.HttpxOpenAIClient`` (model, messages,
    tools, temperature 0.1, tool_choice auto) but tolerates slow local models and
    free-tier rate limits: longer timeout, retry with backoff on 429/5xx/timeout.
    ``tool_choice`` is omitted for local servers such as Ollama, whose
    OpenAI-compatible endpoint does not support it (auto is its default anyway).
    """

    def __init__(
        self,
        api_key: str,
        base_url: str,
        *,
        timeout: float = 120.0,
        max_retries: int = 4,
        send_tool_choice: bool = True,
        transport: Optional[httpx.BaseTransport] = None,
        sleep=time.sleep,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.max_retries = max_retries
        self.send_tool_choice = send_tool_choice
        self.retries_used = 0
        self._sleep = sleep
        self._client = httpx.Client(
            timeout=timeout,
            transport=transport,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        )

    def chat_completions(self, *, model: str, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]]) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"model": model, "messages": messages, "tools": tools, "temperature": 0.1}
        if self.send_tool_choice:
            payload["tool_choice"] = "auto"
        url = f"{self.base_url}/chat/completions"
        last_error = "unknown error"
        for attempt in range(self.max_retries + 1):
            try:
                response = self._client.post(url, json=payload)
            except httpx.TimeoutException as exc:
                last_error = f"timeout: {exc}"
            except httpx.HTTPError as exc:
                raise LLMRequestError(str(exc)) from exc
            else:
                if response.status_code == 429 or response.status_code >= 500:
                    last_error = f"HTTP {response.status_code}: {response.text[:200]}"
                else:
                    if response.is_error:
                        raise LLMRequestError(f"HTTP {response.status_code}: {response.text[:300]}")
                    return response.json()
                retry_after = response.headers.get("retry-after")
                if retry_after and retry_after.replace(".", "", 1).isdigit():
                    wait = float(retry_after)
                else:
                    wait = min(60.0, 5.0 * (2 ** attempt))
                if attempt < self.max_retries:
                    self.retries_used += 1
                    self._sleep(wait)
                continue
            if attempt < self.max_retries:
                self.retries_used += 1
                self._sleep(min(30.0, 5.0 * (attempt + 1)))
        raise LLMRequestError(f"gave up after {self.max_retries + 1} attempts: {last_error}")


class RecordingNLU:
    """Wraps an NLU to remember the last parse error for reporting."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.last_error: Optional[str] = None

    def parse(self, user_input: str, vehicle_state: Optional[VehicleState] = None) -> NLUResult:
        self.last_error = None
        result = self.inner.parse(user_input, vehicle_state)
        self.last_error = result.parse_error
        return result

    def parse_many(self, user_input: str, vehicle_state: Optional[VehicleState] = None) -> List[NLUResult]:
        self.last_error = None
        if not hasattr(self.inner, "parse_many"):
            return [self.parse(user_input, vehicle_state)]
        results = self.inner.parse_many(user_input, vehicle_state)
        self.last_error = next((r.parse_error for r in results if r.parse_error), None)
        return results


class PureLLMNLU:
    """LLM only. Parse or request errors become UNKNOWN instead of a rule fallback."""

    def __init__(self, llm: LLMFunctionCallingNLU) -> None:
        self.llm = llm

    def parse(self, user_input: str, vehicle_state: Optional[VehicleState] = None) -> NLUResult:
        try:
            return self.llm.parse(user_input, vehicle_state or VehicleState())
        except (LLMParseError, LLMRequestError) as exc:
            return NLUResult(intent="UNKNOWN", slots={}, confidence=0.0, source="llm", parse_error=str(exc))

    def parse_many(self, user_input: str, vehicle_state: Optional[VehicleState] = None) -> List[NLUResult]:
        try:
            return self.llm.parse_many(user_input, vehicle_state or VehicleState())
        except (LLMParseError, LLMRequestError) as exc:
            return [NLUResult(intent="UNKNOWN", slots={}, confidence=0.0, source="llm", parse_error=str(exc))]


def build_nlu(
    mode: str,
    registry: ToolRegistry,
    settings: Settings,
    model: Optional[str],
    base_url: Optional[str],
    timeout: float = 120.0,
) -> Tuple[Any, Dict[str, Any]]:
    if mode not in NLU_MODES:
        raise ValueError(f"nlu mode must be one of {NLU_MODES}")
    meta: Dict[str, Any] = {"nlu_mode": mode}
    rule = RuleBasedNLU()
    if mode == "rule":
        return HybridNLU(rule_based=rule, llm_nlu=None, llm_enabled=False), meta

    api_key = (settings.openai_api_key or "").strip()
    resolved_base = (base_url or settings.openai_base_url).rstrip("/")
    is_local = urlparse(resolved_base).hostname in ("localhost", "127.0.0.1", "::1")
    if not api_key and not is_local:
        raise SystemExit("LLM 모드에는 OPENAI_API_KEY가 필요합니다 (backend/.env 또는 환경 변수).")
    resolved_model = model or settings.openai_model
    client = EvalLLMClient(api_key=api_key or "local", base_url=resolved_base, timeout=timeout, send_tool_choice=not is_local)
    llm = LLMFunctionCallingNLU(tool_registry=registry, client=client, model=resolved_model)
    meta.update({"model": resolved_model, "base_url_host": urlparse(resolved_base).hostname, "local_endpoint": is_local, "client": client})
    if mode == "llm":
        return PureLLMNLU(llm), meta
    return HybridNLU(rule_based=rule, llm_nlu=llm, llm_enabled=True), meta


def run_items(
    items: List[EvalItem],
    mode: str = "rule",
    *,
    settings: Optional[Settings] = None,
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    progress: bool = False,
    delay: float = 0.0,
    timeout: float = 120.0,
) -> Tuple[List[Verdict], Dict[str, Any]]:
    settings = settings or Settings()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()

    registry = ToolRegistry()
    nlu, meta = build_nlu(mode, registry, settings, model, base_url, timeout=timeout)
    client = meta.pop("client", None)
    recorder = RecordingNLU(nlu)
    agent = AgentService(session, nlu=recorder, tool_registry=registry)

    verdicts: List[Verdict] = []
    started = time.perf_counter()
    try:
        for idx, item in enumerate(items, start=1):
            vehicle_state_store.reset()
            state = {**BASE_STATE, **item.state}
            response = agent.run(AgentRunRequest(user_input=item.user_input, vehicle_state=state))
            verdict = score_item(item, response)
            verdict.nlu_error = recorder.last_error
            verdicts.append(verdict)
            if progress:
                mark = "PASS" if verdict.passed else "FAIL"
                err = f"  (NLU error: {verdict.nlu_error[:80]})" if verdict.nlu_error else ""
                print(f"[{idx:3d}/{len(items)}] {mark} {item.id}  {item.user_input}{err}", flush=True)
            if delay and mode != "rule" and idx < len(items):
                time.sleep(delay)
    finally:
        session.close()
        vehicle_state_store.reset()

    meta.update(
        {
            "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "wall_seconds": round(time.perf_counter() - started, 2),
            "llm_retries": getattr(client, "retries_used", 0),
            "delay_seconds": delay,
            "python": platform.python_version(),
        }
    )
    return verdicts, meta
