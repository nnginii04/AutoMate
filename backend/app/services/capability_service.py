"""Vehicle Capability Catalog service.

The :class:`CapabilityService` loads ``vehicle-capabilities.json`` and turns a
raw Korean utterance into a matched capability plus extracted slots. It is the
single source of truth that drives Intent classification, Slot extraction, Tool
selection, and Safety decisions across the agent pipeline.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.schemas import IntentType, VehicleState
from app.utterance import Clause

CAPABILITIES_FILE = Path(__file__).resolve().parent.parent / "data" / "vehicle-capabilities.json"

_MISSING_SENTINELS = frozenset({"", "unknown", "custom", "unspecified"})


def normalize_text(text: str) -> tuple[str, str]:  # kept for backward compatibility
    """Return (normalized, compact) forms of a Korean utterance.

    - normalized: trimmed, lower-cased, single-spaced
    - compact: normalized with all whitespace removed (spacing-tolerant match)
    """
    normalized = " ".join(text.strip().lower().split())
    compact = normalized.replace(" ", "")
    return normalized, compact


# Known destinations mapped to canonical names. Anything else is passed through.
_KNOWN_DESTINATIONS: dict[str, str] = {
    "집": "home",
    "회사": "company",
    "서울역": "Seoul Station",
    "대전역": "Daejeon Station",
    "부산역": "Busan Station",
}

# Deictic or generic words that look like a destination but name no place.
_DESTINATION_STOPWORDS = frozenset(
    {"목적지", "여기", "거기", "저기", "그쪽", "저쪽", "이쪽", "어디", "어디로", "길", "내비",
     "네비", "경로", "그곳", "저곳", "거", "데", ""}
)

_DESTINATION_PATTERNS: tuple[str, ...] = (
    r"([가-힣a-z0-9]+?)(?:으로|로)가고싶",
    r"([가-힣a-z0-9]+?)까지(?:가|안내|길안내)",
    r"([가-힣a-z0-9]+?)(?:으로|로)가",
    r"([가-힣a-z0-9]+?)(?:으로|로)안내",
    r"([가-힣a-z0-9]+?)가자",
    r"([가-힣a-z0-9]+?)가줘",
    r"([가-힣a-z0-9]+?)찍어",
    r"([가-힣a-z0-9]+?)안내",
)

_TRAILING_PARTICLE_RE = re.compile(r"(?:으로|로|에|까지|를|을)$")


def extract_destination(compact: str) -> Optional[str]:
    """Extract a destination from the compact text, or None if unclear."""
    for pattern in _DESTINATION_PATTERNS:
        match = re.search(pattern, compact)
        if match:
            token = _TRAILING_PARTICLE_RE.sub("", match.group(1).strip())
            if token in _DESTINATION_STOPWORDS:
                return None  # a deictic target means "ask", not "guess"
            return _KNOWN_DESTINATIONS.get(token, token)

    for keyword, canonical in _KNOWN_DESTINATIONS.items():
        if keyword in compact:
            return canonical

    return None


_CONTACT_STOPWORDS = frozenset({"누구", "누군가", "아무", "아무나", "아무한", "누가", "사람"})


def extract_contact(compact: str) -> Optional[str]:
    """Extract a contact name from the compact text, or None if unclear."""
    if "엄마" in compact:
        return "mother"
    if "아빠" in compact:
        return "father"
    for suffix in ("한테", "에게", "한대"):
        match = re.search(rf"([가-힣]{{1,6}}){suffix}", compact)
        if match:
            name = match.group(1)
            if name in _CONTACT_STOPWORDS or len(name) < 2:
                return None
            return name
    return None


def extract_schedule_range(compact: str) -> Optional[str]:
    if any(word in compact for word in ("이번주", "주간", "일주일", "이번한주", "금주")):
        return "week"
    return None


def extract_temperature(compact: str) -> Optional[int]:
    match = re.search(r"(\d{1,2})\s*도", compact)
    if match:
        return int(match.group(1))
    return None


@dataclass(frozen=True)
class Capability:
    capability_id: str
    category: str
    intent: IntentType
    tool_name: str
    display_name: str
    description: str
    example_utterances: List[str]
    match_keywords: List[str]
    match_patterns: List[str]
    priority: int
    confidence: float
    required_slots: List[str]
    optional_slots: List[str]
    default_arguments: Dict[str, Any]
    allowed_while_driving: bool
    risk_level: str
    state_updates: Dict[str, Any]
    success_response_template: Optional[str]
    clarification_question: Optional[str]
    blocked_response: Optional[str]
    # What "turn it off" means for this capability: a dict of argument
    # overrides, "unsupported" (no Tool can do it), or None (no off form).
    off_behavior: Any = None

    @property
    def off_unsupported(self) -> bool:
        return self.off_behavior == "unsupported"


@dataclass
class CapabilityMatch:
    capability: Capability
    slots: Dict[str, Any] = field(default_factory=dict)
    missing_required: List[str] = field(default_factory=list)
    off: bool = False
    unsupported_reason: Optional[str] = None

    @property
    def intent(self) -> IntentType:
        return self.capability.intent

    @property
    def tool_name(self) -> str:
        return self.capability.tool_name

    @property
    def confidence(self) -> float:
        return self.capability.confidence

    @property
    def capability_id(self) -> str:
        return self.capability.capability_id


@lru_cache
def _load_capabilities() -> tuple[Capability, ...]:
    with CAPABILITIES_FILE.open(encoding="utf-8") as handle:
        payload = json.load(handle)

    capabilities: List[Capability] = []
    for item in payload.get("capabilities", []):
        capabilities.append(
            Capability(
                capability_id=item["capability_id"],
                category=item["category"],
                intent=item["intent"],
                tool_name=item["tool_name"],
                display_name=item.get("display_name", item["capability_id"]),
                description=item.get("description", ""),
                example_utterances=list(item.get("example_utterances", [])),
                match_keywords=list(item.get("match_keywords", [])),
                match_patterns=list(item.get("match_patterns", [])),
                priority=int(item.get("priority", 0)),
                confidence=float(item.get("confidence", 0.9)),
                required_slots=list(item.get("required_slots", [])),
                optional_slots=list(item.get("optional_slots", [])),
                default_arguments=dict(item.get("default_arguments", {})),
                allowed_while_driving=bool(item.get("allowed_while_driving", True)),
                risk_level=item.get("risk_level", "none"),
                state_updates=dict(item.get("state_updates", {})),
                success_response_template=item.get("success_response_template"),
                clarification_question=item.get("clarification_question"),
                blocked_response=item.get("blocked_response"),
                off_behavior=item.get("off_behavior"),
            )
        )
    return tuple(capabilities)


class CapabilityService:
    """Loads the capability catalog and matches utterances to capabilities."""

    def __init__(self, capabilities: Optional[tuple[Capability, ...]] = None) -> None:
        self._capabilities = capabilities or _load_capabilities()
        self._by_id = {cap.capability_id: cap for cap in self._capabilities}

    def all(self) -> tuple[Capability, ...]:
        return self._capabilities

    def get(self, capability_id: Optional[str]) -> Optional[Capability]:
        if not capability_id:
            return None
        return self._by_id.get(capability_id)

    def match(
        self, user_input: str, vehicle_state: Optional[VehicleState] = None
    ) -> Optional[CapabilityMatch]:
        """Match a whole utterance as a single clause (no splitting)."""
        clause = Clause.from_text(user_input)
        if not clause.compact:
            return None
        return self.match_clause(clause, vehicle_state)

    def match_clause(
        self, clause: Clause, vehicle_state: Optional[VehicleState] = None
    ) -> Optional[CapabilityMatch]:
        texts = (clause.compact, clause.match_text)
        best: Optional[tuple[int, int, float, Capability]] = None
        for cap in self._capabilities:
            hit = self._hit_length(cap, texts)
            if not hit:
                continue
            score = (cap.priority, hit, cap.confidence, cap)
            if best is None or score[:3] > best[:3]:
                best = score

        if best is None:
            return None

        capability = best[3]
        slots = self._resolve_slots(capability, clause.match_text, vehicle_state)
        off = clause.off and capability.off_behavior is not None
        unsupported_reason = None
        if off:
            if capability.off_unsupported:
                unsupported_reason = f"'{capability.display_name}' 끄기는 지원하지 않는 기능입니다."
            else:
                slots.update(capability.off_behavior)
        missing = [] if off else self.missing_required(capability, slots)
        return CapabilityMatch(
            capability=capability,
            slots=slots,
            missing_required=missing,
            off=off,
            unsupported_reason=unsupported_reason,
        )

    @staticmethod
    def _hit_length(cap: Capability, texts: tuple[str, ...]) -> int:
        best = 0
        for text in texts:
            for kw in cap.match_keywords:
                if kw and kw in text:
                    best = max(best, len(kw))
            for pattern in cap.match_patterns:
                found = re.search(pattern, text)
                if found:
                    best = max(best, len(found.group(0)))
        return best

    # Arguments that tell capabilities sharing one Tool apart.
    _DISCRIMINATORS = ("setting", "value", "action", "mode", "target", "place_type", "contact", "range")
    _SETTING_ALIASES = {"window": "window_status", "wiper": "wiper_status"}

    def resolve_tool_call(self, tool_name: str, arguments: Dict[str, Any]) -> Optional[Capability]:
        """Map a Tool call that did not come from the catalog (e.g. LLM function
        calling) back to its capability, so the catalog's driving policy applies
        no matter which NLU produced the call."""
        args = dict(arguments)
        if args.get("setting") in self._SETTING_ALIASES:
            args["setting"] = self._SETTING_ALIASES[args["setting"]]
        if args.get("value") is None and args.get("status"):
            args["value"] = args["status"]

        best: Optional[tuple[int, int, Capability]] = None
        for cap in self._capabilities:
            if cap.tool_name != tool_name:
                continue
            defaults = dict(cap.default_arguments)
            if defaults.get("setting") in self._SETTING_ALIASES:
                defaults["setting"] = self._SETTING_ALIASES[defaults["setting"]]
            keys = [k for k in self._DISCRIMINATORS if k in defaults and args.get(k) is not None]
            if any(args[k] != defaults[k] for k in keys):
                continue
            matched = len(keys)
            if matched == 0 and any(k in defaults for k in self._DISCRIMINATORS):
                continue
            # Ties go to the stricter policy: a capability blocked while driving wins.
            score = (matched, 0 if cap.allowed_while_driving else 1, cap)
            if best is None or score[:2] > best[:2]:
                best = score
        return best[2] if best else None

    def _resolve_slots(
        self,
        capability: Capability,
        compact: str,
        vehicle_state: Optional[VehicleState],
    ) -> Dict[str, Any]:
        slots: Dict[str, Any] = dict(capability.default_arguments)

        if capability.intent == "SET_NAVIGATION":
            destination = extract_destination(compact)
            if destination:
                slots["destination"] = destination

        elif capability.intent == "MAKE_CALL":
            contact = extract_contact(compact)
            if contact:
                slots["contact"] = contact

        elif capability.intent == "READ_SCHEDULE":
            schedule_range = extract_schedule_range(compact)
            if schedule_range:
                slots["range"] = schedule_range

        elif capability.intent == "CONTROL_CLIMATE":
            temperature = extract_temperature(compact)
            if temperature is not None:
                slots["temperature"] = temperature
                slots["target_temperature"] = temperature
            if (
                slots.get("mode") == "recirculation"
                and vehicle_state is not None
                and vehicle_state.window_status == "open"
            ):
                slots["close_window"] = True

        return slots

    @staticmethod
    def missing_required(capability: Capability, slots: Dict[str, Any]) -> List[str]:
        missing: List[str] = []
        for slot in capability.required_slots:
            value = slots.get(slot)
            if value is None:
                missing.append(slot)
                continue
            if isinstance(value, str) and value.strip().lower() in _MISSING_SENTINELS:
                missing.append(slot)
        return missing

    @staticmethod
    def render_success(
        capability: Capability,
        slots: Dict[str, Any],
        tool_result,
        vehicle_state: VehicleState,
    ) -> str:
        message = tool_result.message if tool_result and tool_result.message else ""
        template = capability.success_response_template
        if not template:
            return message or "요청을 처리했습니다."

        context: Dict[str, Any] = {"message": message}
        context.update(vehicle_state.model_dump())
        context.update(slots)
        try:
            return template.format(**context)
        except (KeyError, IndexError, ValueError):
            return message or template


@lru_cache
def get_capability_service() -> CapabilityService:
    return CapabilityService()
