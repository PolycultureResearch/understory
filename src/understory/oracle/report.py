"""What an oracle check reports. No imports from the harness, so the eval
report can carry one."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

TOLERANCE = 0.005
"""Relative slack for `agree`, the same as the eval's answer check."""

EXACT = 1e-9
"""Relative slack for `exact`: float noise and nothing else."""

Verdict = Literal["agree", "disagree", "not_covered", "not_applicable"]


class Mismatch(BaseModel):
    metric: str
    group: list[str]
    governed: float | None
    oracle: float | None


class ItemCheck(BaseModel):
    id: str
    verdict: Verdict
    why: str = ""
    """For not_covered and not_applicable: what the oracle lacks or why no rows."""
    metrics: list[str] = Field(default_factory=list)
    cells: int = 0
    max_rel_diff: float = 0.0
    exact: bool = False
    mismatches: list[Mismatch] = Field(default_factory=list)
    expected_missing: list[float] = Field(default_factory=list)
    """Expected numbers of the golden item that the oracle's values do not hold."""
    verified: bool = False
    """The item's flag as it stands in the file."""

    @property
    def verifiable(self) -> bool:
        return self.verdict == "agree" and not self.expected_missing


class OracleReport(BaseModel):
    tenant: str
    vertical: str | None
    items: list[ItemCheck] = Field(default_factory=list)

    def summary(self) -> dict[str, int]:
        count = {v: 0 for v in ("agree", "disagree", "not_covered", "not_applicable")}
        for item in self.items:
            count[item.verdict] += 1
        count["exact"] = sum(1 for i in self.items if i.verdict == "agree" and i.exact)
        count["verifiable"] = sum(1 for i in self.items if i.verifiable)
        return count

    def headline(self) -> str:
        s = self.summary()
        checked = s["agree"] + s["disagree"]
        line = (
            f"semantic-layer accuracy (governed metric against the raw-table oracle): "
            f"{s['agree']}/{checked} agree"
        )
        if s["agree"]:
            line += f", {s['exact']} of them exactly"
        if s["not_covered"]:
            line += f" | {s['not_covered']} not covered by the oracle"
        return line

    def markdown(self) -> str:
        lines = [
            f"### {self.tenant} - oracle - {self.vertical or 'no vertical'}",
            "",
            self.headline(),
            "",
            "| item | verdict | cells | max rel diff | expected in oracle | why |",
            "|---|---|---|---|---|---|",
        ]
        for i in self.items:
            if i.verdict == "not_applicable":
                continue
            held = "-" if i.verdict != "agree" else ("y" if not i.expected_missing else "n")
            why = i.why or "; ".join(
                f"{m.metric}{m.group or ''}: governed {_fmt(m.governed)}, oracle {_fmt(m.oracle)}"
                for m in i.mismatches[:3]
            )
            if len(i.mismatches) > 3:
                why += f"; and {len(i.mismatches) - 3} more"
            lines.append(
                f"| {i.id} | {i.verdict} | {i.cells} | {i.max_rel_diff:.2g} | {held} | {why} |"
            )
        return "\n".join(lines)


def _fmt(value: float | None) -> str:
    return "null" if value is None else f"{value:,.6g}"
