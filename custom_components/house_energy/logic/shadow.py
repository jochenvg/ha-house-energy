"""Shadow comparison of a controller's decisions with the running pyscript version.

Each check compares named fields (ours, pyscript, tolerance for numbers). A difference that lasts over several checks is one
EPISODE (field, values, first and last seen), so a threshold crossing seen a few seconds apart reads as one short episode,
and a real disagreement as a long one.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

KEEP_EPISODES = 12


def same(a: Any, b: Any, tol: float = 0.0) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= tol
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(same(x, y, tol) for x, y in zip(a, b, strict=True))
    return a == b


@dataclass
class Comparison:
    checks: int = 0
    agreeing: int = 0
    status: str = "waiting"
    differences: dict[str, dict] = field(default_factory=dict)  # field -> {ours, pyscript, since}
    episodes: list[dict] = field(default_factory=list)  # closed differences, newest last
    last_check: float | None = None

    def compare(self, now: float, fields: Mapping[str, tuple[Any, Any, float]]) -> str:
        """fields: name -> (ours, pyscript, tolerance). Returns agree | differ."""
        diff = {k: (a, b) for k, (a, b, tol) in fields.items() if not same(a, b, tol)}
        for k in list(self.differences):
            if k not in diff:
                d = self.differences.pop(k)
                self.episodes.append({"field": k, "ours": d["ours"], "pyscript": d["pyscript"], "from": d["since"],
                                      "to": now, "seconds": round(now - d["since"])})
        for k, (a, b) in diff.items():
            prev = self.differences.get(k)
            self.differences[k] = {"ours": a, "pyscript": b, "since": prev["since"] if prev else now}
        self.episodes = self.episodes[-KEEP_EPISODES:]
        self.checks += 1
        self.agreeing += 0 if diff else 1
        self.status = "differ" if diff else "agree"
        self.last_check = now
        return self.status

    def summary(self) -> dict:
        return {"status": self.status, "checks": self.checks, "agreeing": self.agreeing,
                "differences": {k: {"ours": v["ours"], "pyscript": v["pyscript"], "since": _iso(v["since"])}
                                for k, v in self.differences.items()},
                "recent_episodes": [dict(e, **{"from": _iso(e["from"]), "to": _iso(e["to"])}) for e in self.episodes]}


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat()
