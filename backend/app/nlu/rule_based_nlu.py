"""Rule-based NLU driven by the Vehicle Capability Catalog.

Matching itself lives in :class:`~app.services.capability_service.CapabilityService`.
This layer adds utterance-level handling on top of it (see ``app.utterance``):

1. correction  "집으로 가지 말고 회사로 가자"  -> keep "회사로 가자"
2. clause split "히터 켜고 창문 닫아줘"        -> two commands
3. per clause: prohibition ("틀지 마") and off direction ("꺼줘")

``parse`` keeps the single-result contract used by older callers and tests;
``parse_many`` returns one result per command.
"""

from __future__ import annotations

from typing import List, Optional

from app.schemas import NLUResult, VehicleState
from app.services.capability_service import (
    CapabilityService,
    extract_temperature,
    get_capability_service,
    normalize_text,
)
from app.utterance import Clause, apply_correction, normalize, split_clauses

__all__ = ["RuleBasedNLU", "normalize_text", "extract_temperature"]


class RuleBasedNLU:
    """Capability-catalog backed intent classifier with vehicle context."""

    def __init__(self, capability_service: Optional[CapabilityService] = None) -> None:
        self.capability_service = capability_service or get_capability_service()

    def parse(self, user_input: str, vehicle_state: Optional[VehicleState] = None) -> NLUResult:
        return self.parse_many(user_input, vehicle_state)[0]

    def parse_many(
        self, user_input: str, vehicle_state: Optional[VehicleState] = None
    ) -> List[NLUResult]:
        text = normalize(user_input)
        if not text:
            return [NLUResult(intent="UNKNOWN", slots={}, confidence=0.0)]

        corrected = apply_correction(text)
        whole = Clause.from_text(corrected)

        clauses = [Clause.from_text(part) for part in split_clauses(corrected)]
        if len(clauses) > 1:
            results = [self._parse_clause(clause, vehicle_state) for clause in clauses]
            # Split only when every piece is a command on its own. Otherwise
            # "가고 싶어"-style connectives would cut a single request in half.
            if all(r.intent != "UNKNOWN" or r.negated for r in results):
                return self._dedupe(results)

        return [self._parse_clause(whole, vehicle_state)]

    def _parse_clause(self, clause: Clause, vehicle_state: Optional[VehicleState]) -> NLUResult:
        if not clause.compact:
            return NLUResult(intent="UNKNOWN", slots={}, confidence=0.0, clause=clause.text)

        match = self.capability_service.match_clause(clause, vehicle_state)

        if clause.negated:
            return NLUResult(
                intent=match.intent if match else "UNKNOWN",
                slots={},
                confidence=match.confidence if match else 0.5,
                capability_id=match.capability_id if match else None,
                clause=clause.text,
                negated=True,
            )

        if match is None:
            return NLUResult(intent="UNKNOWN", slots={}, confidence=0.35, clause=clause.text)

        return NLUResult(
            intent=match.intent,
            slots=match.slots,
            confidence=match.confidence,
            capability_id=match.capability_id,
            clause=clause.text,
            off=match.off,
            unsupported_reason=match.unsupported_reason,
        )

    @staticmethod
    def _dedupe(results: List[NLUResult]) -> List[NLUResult]:
        seen = set()
        unique: List[NLUResult] = []
        for result in results:
            key = (result.capability_id, result.negated, repr(sorted(result.slots.items())))
            if key in seen:
                continue
            seen.add(key)
            unique.append(result)
        return unique
