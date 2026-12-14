"""Where a local language model can be added later. Today the assistant is rule-only.

A Reasoner gets a question the rules could not answer plus a small, explicit context (today's
agenda, goals, learned durations) and may return a sentence. RuleReasoner returns None, so the
assistant says it did not understand and offers to be taught. A future LocalReasoner (for example a
model served on the home server) must stay opt-in via CAHANGIR_LOCAL_REASONER and must never call a
paid or remote API on its own (see CLAUDE.md: explicit opt-in, no paid fallback).
"""
import os
from typing import Optional, Protocol


class Reasoner(Protocol):
    name: str

    def answer(self, question: str, context: dict) -> Optional[str]:
        ...


class RuleReasoner:
    name = "rules"

    def answer(self, question: str, context: dict) -> Optional[str]:
        return None


def get_reasoner() -> Reasoner:
    choice = os.getenv("CAHANGIR_LOCAL_REASONER", "").strip().lower()
    # Only "rules" exists today; an unknown value falls back to rules instead of guessing.
    return RuleReasoner() if choice in ("", "rules") else RuleReasoner()
