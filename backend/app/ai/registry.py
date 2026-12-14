"""AI foundation: capability descriptions, a context builder and an output validator contract.

Nothing here calls a model. The deterministic engine (app.intelligence) is the default for every task;
a model may later be routed to a task only when the user enabled a provider (CAHANGIR_AI_PROVIDERS) and the
model's capabilities match. Scheduling, notifications and database writes never depend on a model:
a model's output is a *proposal* that goes through the same validation and confirmation as typed text.
"""
import os
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Protocol

from app.ai.providers import DEFAULT_PROVIDERS

CAPABILITIES = ("text", "json", "vision", "audio", "long_context", "azerbaijani")
TASKS = {
    # task: (capabilities needed, deterministic fallback that always exists)
    "parse": (("text", "json"), "app.intelligence.interpret"),
    "chat": (("text",), None),
    "ocr_cleanup": (("text", "json"), "app.intelligence.ocr.table"),
    "transcribe": (("audio",), "phone speech recognition"),
    "summarize": (("text", "long_context"), None),
}


@dataclass
class ModelInfo:
    provider: str
    model: str
    capabilities: List[str]
    context_tokens: int = 0
    free_tier: bool = True
    enabled: bool = False      # listed in CAHANGIR_AI_PROVIDERS and has a key
    has_key: bool = False      # never the key itself


class ContextBuilder(Protocol):
    """Builds the minimal context a task needs. Must never include tokens, device credentials or
    unrelated personal data; callers pass only the rows the task is about."""

    def build(self, task: str, text: str, rows: Dict[str, List[dict]]) -> List[Dict[str, str]]: ...


class OutputValidator(Protocol):
    """Turns raw model output into a validated proposal or raises ValueError. The proposal is then
    confirmed by the user like any deterministic extraction."""

    def validate(self, task: str, raw: str) -> Dict[str, Any]: ...


_KNOWN_CAPS = {"gemini": ["text", "json", "vision", "long_context", "azerbaijani"]}


def registry(env=os.environ) -> List[dict]:
    enabled = {n.strip() for n in env.get("CAHANGIR_AI_PROVIDERS", "").split(",") if n.strip()}
    out = []
    for name, cfg in DEFAULT_PROVIDERS.items():
        has_key = bool(env.get(cfg.key_env))
        out.append(asdict(ModelInfo(name, env.get(f"CAHANGIR_AI_{name.upper()}_MODEL", cfg.model),
                                    _KNOWN_CAPS.get(name, ["text", "json"]), free_tier=True,
                                    enabled=name in enabled and has_key, has_key=has_key)))
    return out


def route(task: str, env=os.environ) -> Dict[str, Any]:
    """Which engine would handle `task`: an enabled model with the needed capabilities, otherwise the
    deterministic fallback (or none, said plainly)."""
    need, fallback = TASKS.get(task, ((), None))
    for m in registry(env):
        if m["enabled"] and all(c in m["capabilities"] for c in need):
            return {"task": task, "engine": "model", "provider": m["provider"], "model": m["model"], "fallback": fallback}
    return {"task": task, "engine": "deterministic" if fallback else "none", "fallback": fallback}
