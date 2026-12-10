"""Span bookkeeping so parsers never read the same words twice and titles can drop what was parsed."""
from dataclasses import dataclass, field
from typing import List, Tuple


@dataclass
class Spans:
    taken: List[Tuple[int, int, str]] = field(default_factory=list)

    def free(self, start: int, end: int) -> bool:
        return all(end <= s or start >= e for s, e, _ in self.taken)

    def take(self, start: int, end: int, label: str):
        self.taken.append((start, end, label))

    def labels(self):
        return [l for _, _, l in self.taken]
