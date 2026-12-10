"""Per-field confidence and validation states. Nothing uncertain is ever presented as fact."""
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, List, Optional


class State(str, Enum):
    CONFIRMED = "confirmed"          # the user stated it unambiguously (or confirmed it)
    HIGH = "high_confidence"         # one clear reading, inferred by a documented rule
    UNCERTAIN = "uncertain"          # more than one reading; must be asked
    CONFLICTING = "conflicting"      # two statements disagree
    MISSING = "missing"              # required but not stated
    REJECTED = "rejected"            # stated but invalid (e.g. 31 February)

    @property
    def usable(self) -> bool:
        return self in (State.CONFIRMED, State.HIGH)


@dataclass
class Field:
    value: Any = None
    state: State = State.MISSING
    evidence: str = ""                       # the words it came from (auditing)
    note: str = ""                           # why this state (rule name, reason)
    options: List[Any] = field(default_factory=list)  # readings to choose from when UNCERTAIN

    def to_dict(self):
        return {"value": self.value, "state": self.state.value, "evidence": self.evidence, "note": self.note,
                "options": self.options}

    @staticmethod
    def of(value, state: State = State.CONFIRMED, evidence: str = "", note: str = "") -> "Field":
        return Field(value=value, state=state, evidence=evidence, note=note)


def missing(note: str = "") -> Field:
    return Field(None, State.MISSING, note=note)


def worst(states: List[State]) -> Optional[State]:
    order = [State.REJECTED, State.CONFLICTING, State.MISSING, State.UNCERTAIN, State.HIGH, State.CONFIRMED]
    for s in order:
        if s in states:
            return s
    return None
