"""Run-wide hard budget cap (USD and tokens), persisted so it survives restarts."""

from __future__ import annotations

import threading
from pathlib import Path

from brepair.store import read_json, write_json


class BudgetExceeded(RuntimeError):
    pass


class BudgetTracker:
    def __init__(self, path: Path, max_usd: float, max_tokens: int):
        self.path = path
        self.max_usd = max_usd
        self.max_tokens = max_tokens
        self._lock = threading.Lock()
        d = read_json(path, {}) or {}
        self.usd = float(d.get("usd", 0.0))
        self.input_tokens = int(d.get("input_tokens", 0))
        self.output_tokens = int(d.get("output_tokens", 0))
        self.calls = int(d.get("calls", 0))

    @property
    def tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def check(self, est_usd: float, est_tokens: int) -> None:
        """Raise before a call if its upper-bound estimate would cross the cap."""
        with self._lock:
            if self.usd + est_usd > self.max_usd:
                raise BudgetExceeded(
                    f"USD cap: spent {self.usd:.4f} + estimate {est_usd:.4f} > max {self.max_usd:.2f}"
                )
            if self.tokens + est_tokens > self.max_tokens:
                raise BudgetExceeded(f"token cap: used {self.tokens} + estimate {est_tokens} > max {self.max_tokens}")

    def add(self, usd: float, input_tokens: int, output_tokens: int) -> None:
        with self._lock:
            self.usd += usd
            self.input_tokens += input_tokens
            self.output_tokens += output_tokens
            self.calls += 1
            self._save()

    def _save(self) -> None:
        write_json(self.path, {
            "usd": round(self.usd, 6), "input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
            "calls": self.calls, "max_usd": self.max_usd, "max_tokens": self.max_tokens,
        })
