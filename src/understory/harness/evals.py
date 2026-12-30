"""Scoring a golden set, and the report both eval modes share.

Design section 12 names five metrics. Each one is scored per item, and each one
is only counted on the items it applies to, so a tenant whose golden set has one
`run_sql` item does not lose coverage points for it.

| Metric              | An item passes it when                                        |
|---------------------|---------------------------------------------------------------|
| Coverage rate       | The answer came from a resolved `query_metrics`, not `run_sql` |
| Resolution accuracy | It asked exactly when the item says ask, with the same traps   |
| Answer accuracy     | Every expected number appears in the answer within tolerance   |
| Disclosure rate     | Every expected substring appears in the answer                 |
| Capture rate        | `log_answer` was called                                        |

An item passes overall when every metric that applies to it passes.

The realistic set adds two rates on top (design 10.5). First-turn answer rate
is the headline adoption number: the share of answerable items whose first turn
came back with the right numbers and disclosures and no ask in between. An item
that is correct only after a clarification counts against it, on purpose. Over-
refusal rate is the share of answerable items that ended refused. Both break
down by the item's `kind`, so a prompt change that makes the model timid shows
up on the over_refusal items before it shows up anywhere else.

`mode` is `agent` for the harness prompt, `byo` for the connector surfaces only
(`agent.build_agent`), and `deterministic` for no model at all. `prompt` and
`enforce_check` name the harness variant (the ablation axes), and `repeat`
runs every item that many times so a report can show pass counts per item
rather than one coin flip each.

`run_evals` drives the real agent. `deterministic.run_deterministic` drives the
same golden set straight through `Service.query_metrics` with no model, and
returns the same `EvalReport`, so CI can run without an API key.

A live run spends real money, so `run_evals` guards it. It reads the key's
remaining credit before the first item, refuses to start when the balance will
not cover the set, and stops at the first out of credits error rather than
burning a request per remaining item to collect the same failure.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field
from pydantic_ai.models import Model

from understory.harness.agent import DEFAULT_MODEL, Turn, model_id, provider_for, run_question
from understory.harness.golden import GoldenItem
from understory.harness.replay import Bypass, SentQuery, replay_conversation
from understory.oracle.report import OracleReport
from understory.server.service import Service
from understory.server.session import extract_numbers

TOLERANCE = 0.005
"""Relative slack on an expected number, on top of rounding to the shown precision."""

BUDGET_PER_ITEM = 0.06
"""USD one golden item cost when measured, uncached, on claude-sonnet-5."""

KEY_URL = "https://openrouter.ai/api/v1/auth/key"
"""Where OpenRouter reports a key's usage and remaining credit."""

STOPPED_REASON = "stopped: out of credits"
"""Why an item never ran. Set on every item after a 402."""

_SUFFIX_SCALE = {
    "k": 1e3,
    "thousand": 1e3,
    "m": 1e6,
    "million": 1e6,
    "b": 1e9,
    "bn": 1e9,
    "billion": 1e9,
}

METRIC_NAMES = ("coverage", "resolution", "answer", "disclosure", "capture", "clean")

KIND_ORDER = (
    "event",
    "quiet",
    "over_refusal",
    "fault",
    "gap",
    "trap",
    "catalog",
    "carry_over",
    "synonym",
    "explicit",
)
"""Report order for the by-kind table. Unknown kinds follow, alphabetically."""

EvalMode = Literal["agent", "byo", "deterministic"]


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #


class ItemScore(BaseModel):
    id: str
    question: str
    passed: bool = False
    reasons: list[str] = Field(default_factory=list)
    """Why it failed. Empty on a pass."""

    expected_status: str = ""
    observed_status: str = ""

    coverage: bool | None = None
    resolution: bool | None = None
    answer: bool | None = None
    disclosure: bool | None = None
    capture: bool | None = None
    clean: bool | None = None
    """False when the reply narrates the number check ("the 31 flag is just a date").

    None means the metric does not apply to this item."""

    kind: str | None = None
    """The golden item's kind, so the report can break the headline down."""
    first_turn_answer: bool | None = None
    """The headline: the first turn answered with the right numbers and disclosures
    and no ask in between. None when a correct run refuses, so it does not apply."""
    refused: bool | None = None
    """An answerable item that ended with no answer: a refusal, or nothing resolved.
    None when a correct run refuses."""

    tool_calls: list[str] = Field(default_factory=list)
    metrics: list[str] = Field(default_factory=list)
    clarifications: list[str] = Field(default_factory=list)
    clarification_resolved: bool | None = None
    """When an ask came back: True if a second turn resolved it, False if it was left
    there. None when nothing was asked. The eval side of the abandonment rate."""
    answer_text: str = ""
    log_answer_status: str | None = None
    usage: dict[str, float] = Field(default_factory=dict)
    """Token counters, `requests`, `tool_calls` and `cost` in USD, summed over both turns."""
    elapsed_ms: int = 0
    error: str | None = None
    error_status: int | None = None
    """HTTP status of a provider error, when it had one. 402 means out of credits."""
    skipped: bool = False
    """True when the run stopped before this item, so nothing was measured."""
    run: int = 1
    """Which repeat this score came from, 1-based."""

    turns: int = 1
    """User turns the item ran: the earlier ones, the question, and a clarification reply."""
    queries: int = 0
    """query_metrics calls across every turn of the item."""
    bypasses: list[Bypass] = Field(default_factory=list)
    """Traps the user's own words would have fired and the sent specs did not.
    See `harness.replay`. Always empty in deterministic mode, where the spec
    carries the golden question."""
    ambiguous: bool = False
    """The user's words fired a collision or a dimension role on some sent spec."""
    silent_wrong: list[str] = Field(default_factory=list)
    """`trap: candidate` for each silent wrong reading: a non-preferred candidate
    ran where the user's words would have swapped it or asked, the reply
    reported that query's number, and the reply never named the candidate."""
    spec_keyed: int = 0
    """Disclosures the spec-keyed rule issues for the specs as sent, on or off."""
    spec_keyed_returned: int = 0
    """How many of those the server returned. Zero with the tenant switch off."""
    spec_keyed_relayed: int = 0
    """How many of the returned ones reached the reply: it names the candidate
    and the reading the disclosure set it against."""


class EvalReport(BaseModel):
    tenant: str
    mode: EvalMode
    model: str
    prompt: str = "harness"
    """Which system prompt the harness ran (`agent.PROMPTS`). Meaningless for byo."""
    enforce_check: bool = False
    """Whether the harness ran the closing check itself when the model did not."""
    repeat: int = 1
    spec_disclosures: bool = False
    """Whether the tenant's spec-keyed disclosures were on for this run."""
    started_at: datetime
    finished_at: datetime
    items: list[ItemScore] = Field(default_factory=list)
    oracle: OracleReport | None = None
    """The same items checked against the raw-table oracle, when the warehouse
    has one. Semantic-layer accuracy: the governed metric against the truth.
    Everything else in this report is measured against the semantic layer."""

    @property
    def label(self) -> str:
        """`agent/harness+check`, `byo`, `deterministic`: the variant, for tables.

        `+spec` is appended when spec-keyed disclosures were on.
        """
        spec = "+spec" if self.spec_disclosures else ""
        if self.mode != "agent":
            return f"{self.mode}{spec}"
        return f"agent/{self.prompt}{'+check' if self.enforce_check else ''}{spec}"

    def summary(self) -> dict[str, Any]:
        n = len(self.items)
        out: dict[str, Any] = {
            "tenant": self.tenant,
            "mode": self.mode,
            "model": self.model,
            "variant": self.label,
            "repeat": self.repeat,
            "items": n,
            "passed": sum(1 for i in self.items if i.passed),
            "pass_rate": _rate([i.passed for i in self.items]),
            "duration_s": round((self.finished_at - self.started_at).total_seconds(), 1),
        }
        for name in METRIC_NAMES:
            values = [v for v in (getattr(i, name) for i in self.items) if v is not None]
            out[f"{name}_rate"] = _rate(values)
            out[f"{name}_n"] = len(values)
        answerable = [i for i in self.items if i.first_turn_answer is not None]
        out["first_turn_answer_rate"] = _rate([bool(i.first_turn_answer) for i in answerable])
        out["first_turn_answer_n"] = len(answerable)
        refusable = [i for i in self.items if i.refused is not None]
        out["over_refusal_rate"] = _rate([bool(i.refused) for i in refusable])
        out["over_refusal_n"] = len(refusable)
        if any(i.kind for i in self.items):
            out["by_kind"] = self.by_kind()
        if self.repeat > 1:
            out["by_item"] = self.by_item()
        asked = [i for i in self.items if i.clarifications]
        out["asks_returned"] = len(asked)
        out["asks_resolved"] = sum(1 for i in asked if i.clarification_resolved)
        out["abandonment_rate"] = (
            _rate([not i.clarification_resolved for i in asked]) if asked else None
        )
        out.update(self.bypass_summary())
        out.update(self.usage_summary())
        skipped = [i.id for i in self.items if i.skipped]
        if skipped:
            out["skipped"] = skipped
            out["stopped"] = STOPPED_REASON
        out["failures"] = [i.id for i in self.items if not i.passed]
        return out

    def by_kind(self) -> dict[str, dict[str, Any]]:
        """The headline rates per item kind, in `KIND_ORDER`. Kindless items are `unkinded`."""
        groups: dict[str, list[ItemScore]] = {}
        for i in self.items:
            groups.setdefault(i.kind or "unkinded", []).append(i)
        order = [k for k in KIND_ORDER if k in groups] + sorted(
            k for k in groups if k not in KIND_ORDER
        )
        out: dict[str, dict[str, Any]] = {}
        for kind in order:
            items = groups[kind]
            answerable = [i for i in items if i.first_turn_answer is not None]
            refusable = [i for i in items if i.refused is not None]
            out[kind] = {
                "items": len(items),
                "passed": sum(1 for i in items if i.passed),
                "pass_rate": _rate([i.passed for i in items]),
                "first_turn_answer_rate": _rate([bool(i.first_turn_answer) for i in answerable]),
                "over_refusal_rate": _rate([bool(i.refused) for i in refusable]),
                "failures": [i.id for i in items if not i.passed],
            }
        return out

    def by_item(self) -> dict[str, dict[str, Any]]:
        """Pass counts per golden item across repeats, in first-seen order."""
        groups: dict[str, list[ItemScore]] = {}
        for i in self.items:
            groups.setdefault(i.id, []).append(i)
        out: dict[str, dict[str, Any]] = {}
        for item_id, scores in groups.items():
            reasons: dict[str, int] = {}
            for s in scores:
                for r in s.reasons:
                    key = r.split(":")[0][:60]
                    reasons[key] = reasons.get(key, 0) + 1
            out[item_id] = {
                "runs": len(scores),
                "passed": sum(1 for s in scores if s.passed),
                "first_turn_answer": sum(1 for s in scores if s.first_turn_answer),
                "reasons": dict(sorted(reasons.items(), key=lambda kv: -kv[1])),
            }
        return out

    def bypass_summary(self) -> dict[str, Any]:
        """The oracle replay's counts, over the items that sent at least one spec.

        A bypass is a trap the golden question fires and the sent spec did not
        (`harness.replay`). `material` leaves out the ones that only lost a
        sentence: a refusal, an ask or a swap that never happened. Empty when
        no item queried, and on every deterministic report.
        """
        replayed = [i for i in self.items if i.queries]
        if not replayed or self.mode == "deterministic":
            return {}
        hit = [i for i in replayed if i.bypasses]
        names: dict[str, list[str]] = {}
        for i in hit:
            key = i.id if self.repeat == 1 else f"{i.id}#{i.run}"
            names[key] = [str(b) for b in i.bypasses]
        material = [any(b.material for b in i.bypasses) for i in replayed]

        # The off/on measures for spec-keyed disclosures. A silent wrong reading
        # is counted over the items whose question was ambiguous; relay over the
        # disclosures the server actually returned; extra queries over the
        # items that queried, as calls beyond one per user turn.
        ambiguous = [i for i in replayed if i.ambiguous]
        silent = {
            (i.id if self.repeat == 1 else f"{i.id}#{i.run}"): i.silent_wrong
            for i in ambiguous
            if i.silent_wrong
        }
        returned = sum(i.spec_keyed_returned for i in replayed)
        relayed = sum(i.spec_keyed_relayed for i in replayed)
        extra = sum(max(0, i.queries - i.turns) for i in replayed)
        return {
            "bypass_n": len(replayed),
            "bypass_items": len(hit),
            "bypass_rate": _rate([bool(i.bypasses) for i in replayed]),
            "material_bypass_items": sum(material),
            "material_bypass_rate": _rate(material),
            "bypasses": names,
            "silent_wrong_n": len(ambiguous),
            "silent_wrong_items": len(silent),
            "silent_wrong_rate": _rate([bool(i.silent_wrong) for i in ambiguous]),
            "silent_wrong": silent,
            "spec_keyed": sum(i.spec_keyed for i in replayed),
            "spec_keyed_returned": returned,
            "spec_keyed_relayed": relayed,
            "spec_keyed_relay_rate": round(relayed / returned, 4) if returned else None,
            "avg_queries": round(sum(i.queries for i in replayed) / len(replayed), 2),
            "extra_queries": extra,
            "avg_extra_queries": round(extra / len(replayed), 2),
        }

    def usage_summary(self) -> dict[str, Any]:
        """Token and cost totals, plus per item averages over the items that ran.

        An item that never ran contributes nothing and is left out of the
        denominator, so the averages describe what a question actually costs.
        """
        measured = [i.usage for i in self.items if i.usage]
        if not measured:
            return {}
        out: dict[str, Any] = {}
        for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
            total = int(sum(u.get(key, 0) for u in measured))
            out[key] = total
            out[f"avg_{key}"] = round(total / len(measured), 1)
        out["total_tokens"] = int(sum(u.get("total_tokens", 0) for u in measured))
        out["requests"] = int(sum(u.get("requests", 0) for u in measured))
        cost = sum(u.get("cost", 0.0) for u in measured)
        if cost:
            out["cost_usd"] = round(cost, 6)
            out["avg_cost_usd"] = round(cost / len(measured), 6)
        out["measured_items"] = len(measured)
        return out

    def markdown(self) -> str:
        s = self.summary()
        head = (
            f"### {self.tenant} - {self.label} - {self.model}"
            f"{f' - x{self.repeat}' if self.repeat > 1 else ''}\n\n"
            f"{s['passed']}/{s['items']} passed"
            f" | first-turn {_pct(s['first_turn_answer_rate'])}"
            f" | over-refusal {_pct(s['over_refusal_rate'])}"
            f" | coverage {_pct(s['coverage_rate'])}"
            f" | resolution {_pct(s['resolution_rate'])}"
            f" | answer {_pct(s['answer_rate'])}"
            f" | disclosure {_pct(s['disclosure_rate'])}"
            f" | capture {_pct(s['capture_rate'])}"
            f" | clean {_pct(s['clean_rate'])}"
            f" | asks {s['asks_returned']}, abandoned {_pct(s['abandonment_rate'])}"
            f" | {s['duration_s']}s\n\n"
        )
        if self.oracle is not None:
            against = (
                "regression (the semantic layer against its own snapshot)"
                if self.mode == "deterministic"
                else "agent fidelity (the reply's numbers against the semantic layer)"
            )
            head += f"{against}: answer {_pct(s['answer_rate'])}\n{self.oracle.headline()}\n\n"
        if "input_tokens" in s:
            head += (
                f"tokens in {s['input_tokens']:,} (cache read {s['cache_read_tokens']:,}, "
                f"write {s['cache_write_tokens']:,}) out {s['output_tokens']:,}"
                f" | {_cents(s.get('cost_usd'))} over {s['measured_items']} items,"
                f" {_cents(s.get('avg_cost_usd'))} each\n\n"
            )
        if "stopped" in s:
            head += f"{s['stopped']}: {', '.join(s['skipped'])}\n\n"
        if "bypass_n" in s:
            head += (
                f"oracle replay: {s['bypass_items']}/{s['bypass_n']} items bypassed a trap"
                f" ({_pct(s['bypass_rate'])}), {s['material_bypass_items']} materially"
                f" ({_pct(s['material_bypass_rate'])})\n\n"
            )
            for item_id, traps in s["bypasses"].items():
                head += f"- {item_id}: {', '.join(traps)}\n"
            if s["bypasses"]:
                head += "\n"
            head += (
                f"silent wrong readings: {s['silent_wrong_items']}/{s['silent_wrong_n']}"
                f" ambiguous items ({_pct(s['silent_wrong_rate'])})"
                f" | spec-keyed disclosures: {s['spec_keyed']} apply,"
                f" {s['spec_keyed_returned']} returned, {s['spec_keyed_relayed']} relayed"
                f" ({_pct(s['spec_keyed_relay_rate'])})"
                f" | queries {s['avg_queries']} per item, {s['avg_extra_queries']} extra\n\n"
            )
            for item_id, readings in s["silent_wrong"].items():
                head += f"- silent: {item_id}: {', '.join(readings)}\n"
            if s["silent_wrong"]:
                head += "\n"
        if "by_item" in s:
            head += "| item | passed | first-turn | why not |\n|---|---|---|---|\n"
            for item_id, k in s["by_item"].items():
                why = "; ".join(f"{r} x{n}" for r, n in k["reasons"].items())
                runs = k["runs"]
                head += (
                    f"| {item_id} | {k['passed']}/{runs} | {k['first_turn_answer']}/{runs} "
                    f"| {why.replace('|', '/')[:120]} |\n"
                )
            head += "\n"
        if "by_kind" in s:
            head += "| kind | items | passed | first-turn | over-refusal | failures |\n"
            head += "|---|---|---|---|---|---|\n"
            for kind, k in s["by_kind"].items():
                head += (
                    f"| {kind} | {k['items']} | {k['passed']} "
                    f"| {_pct(k['first_turn_answer_rate'])} | {_pct(k['over_refusal_rate'])} "
                    f"| {', '.join(k['failures'])} |\n"
                )
            head += "\n"
        rows = [
            "| item | expected | observed | cov | res | ans | dis | cap | cln | ok | cents | why |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|",
        ]
        for i in self.items:
            rows.append(
                f"| {i.id} | {i.expected_status} | {i.observed_status} "
                f"| {_mark(i.coverage)} | {_mark(i.resolution)} | {_mark(i.answer)} "
                f"| {_mark(i.disclosure)} | {_mark(i.capture)} | {_mark(i.clean)} "
                f"| {'pass' if i.passed else 'FAIL'} "
                f"| {_cents(i.usage.get('cost'))} "
                f"| {'; '.join(i.reasons).replace('|', '/')[:120]} |"
            )
        return head + "\n".join(rows) + "\n"


def compare(reports: list[EvalReport]) -> str:
    """One markdown table across runs of the same set: the floor and the recommended tier.

    Rows are in the order given. The realistic set is scored on two models per
    run so the report can publish both (design 10.1).
    """
    lines = [
        "| model | mode | passed | first-turn | over-refusal | disclosure | capture | cents/item |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in reports:
        s = r.summary()
        lines.append(
            f"| {r.model} | {r.label} | {s['passed']}/{s['items']} "
            f"| {_pct(s['first_turn_answer_rate'])} | {_pct(s['over_refusal_rate'])} "
            f"| {_pct(s['disclosure_rate'])} | {_pct(s['capture_rate'])} "
            f"| {_cents(s.get('avg_cost_usd'))} |"
        )
    return "\n".join(lines) + "\n"


def compare_replay(reports: list[EvalReport]) -> str:
    """One markdown table of the oracle replay's measures across runs of the same set.

    This is the table the spec-keyed disclosure is judged on: the same items
    with the switch off and on (`+spec` in the mode column). Rows are in the
    order given. A run that sent no specs has no row.
    """
    lines = [
        "| model | mode | bypass | material | silent wrong | spec-keyed returned | relayed "
        "| first-turn | queries/item | extra/item | out tokens/item | cents/item |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in reports:
        s = r.summary()
        if "bypass_n" not in s:
            continue
        lines.append(
            f"| {r.model} | {r.label} "
            f"| {s['bypass_items']}/{s['bypass_n']} "
            f"| {s['material_bypass_items']}/{s['bypass_n']} "
            f"| {s['silent_wrong_items']}/{s['silent_wrong_n']} "
            f"| {s['spec_keyed_returned']}/{s['spec_keyed']} "
            f"| {_pct(s['spec_keyed_relay_rate'])} "
            f"| {_pct(s['first_turn_answer_rate'])} "
            f"| {s['avg_queries']} | {s['avg_extra_queries']} "
            f"| {s.get('avg_output_tokens', '-')} | {_cents(s.get('avg_cost_usd'))} |"
        )
    return "\n".join(lines) + "\n"


def write_report(report: EvalReport, tenant_root: Path, golden_set: str | None = None) -> Path:
    """Write the JSON report under `<tenant>/.evals/`. Returns the path.

    A BYO run carries `-byo` in its name so the two modes sit side by side, and
    the set's name follows when given. A deterministic run takes well under a
    second, so two of them can start in the same one: a name already taken
    gets a counter, and no report overwrites another.
    """
    stamp = report.started_at.strftime("%Y%m%dT%H%M%SZ")
    suffix = "" if report.mode == "deterministic" else f"-{_slug(report.label)}"
    if golden_set:
        suffix += f"-{_slug(golden_set)}"
    stem = f"{stamp}-{_slug(report.model)}{suffix}"
    out = Path(tenant_root) / ".evals" / f"{stem}.json"
    n = 1
    while out.exists():
        n += 1
        out = out.with_name(f"{stem}-{n}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report.model_dump_json(indent=2))
    return out


# --------------------------------------------------------------------------- #
# Budget guards
# --------------------------------------------------------------------------- #


class BudgetError(RuntimeError):
    """The key's remaining credit will not cover the set, and `force` was not set."""


def key_status(api_key: str | None = None, *, timeout: float = 15.0) -> dict[str, Any]:
    """What OpenRouter says about the key: usage, limit, limit_remaining.

    Returns an empty dict when there is no key or the call fails, because a
    balance we cannot read is not a reason to refuse to run.
    """
    key = api_key or os.environ.get("OPENROUTER_API_KEY")
    if not key:
        return {}
    request = urllib.request.Request(KEY_URL, headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return {}
    data = payload.get("data") if isinstance(payload, dict) else None
    return data if isinstance(data, dict) else {}


def check_budget(
    items: int,
    *,
    api_key: str | None = None,
    per_item: float = BUDGET_PER_ITEM,
    force: bool = False,
    echo: Callable[[str], None] | None = None,
    provider: str = "openrouter",
) -> dict[str, Any]:
    """Read the key's balance, report it, and refuse a run it cannot cover.

    Raises `BudgetError` when `limit_remaining` is below `items * per_item`. A
    key with no spend limit reports `limit_remaining: null`, which is unlimited
    credit and always passes, as does a balance we could not read at all.

    Anthropic has no endpoint for a key's balance, so a run sent there only
    reports the estimate. Its Console shows the credit.
    """
    estimate = items * per_item
    if provider == "anthropic":
        if echo is not None:
            echo(f"anthropic key: balance unknown | {items} items needs about ${estimate:.2f}")
        return {}
    status = key_status(api_key)
    if echo is not None:
        if status:
            echo(
                f"openrouter key: usage ${_money(status.get('usage'))}"
                f" limit {_limit(status.get('limit'))}"
                f" remaining {_limit(status.get('limit_remaining'))}"
                f" | {items} items at ${per_item:.3f} each needs ${estimate:.2f}"
            )
        else:
            echo(f"openrouter key: balance unknown | {items} items needs about ${estimate:.2f}")

    remaining = status.get("limit_remaining")
    if not isinstance(remaining, int | float):
        return status
    if remaining >= estimate:
        return status
    if force:
        if echo is not None:
            echo(f"--force: starting anyway with ${remaining:.2f} left")
        return status
    raise BudgetError(
        f"${remaining:.2f} of credit left, but {items} items at ${per_item:.3f} each need "
        f"about ${estimate:.2f}. Lower --limit, lower --budget-per-item, or pass --force."
    )


# --------------------------------------------------------------------------- #
# The agent eval
# --------------------------------------------------------------------------- #


def run_evals(
    service: Service,
    items: list[GoldenItem],
    *,
    model: str | Model = DEFAULT_MODEL,
    api_key: str | None = None,
    concurrency: int = 1,
    budget_per_item: float = BUDGET_PER_ITEM,
    force: bool = False,
    echo: Callable[[str], None] | None = None,
    byo: bool = False,
    prompt: str = "harness",
    enforce_check: bool | None = None,
    repeat: int = 1,
) -> EvalReport:
    """Run every golden item through the agent and score it.

    `byo` runs the connector-surfaces agent (`agent.build_agent`) and reports
    `mode="byo"`. `prompt` and `enforce_check` pick the harness variant.
    `repeat` runs each item that many times, in item order, so the report
    can count passes per item.

    A run against a real model id checks the key's balance first and raises
    `BudgetError` rather than starting a set it cannot pay for. A `Model`
    instance skips the check, because the tests pass one and spend nothing.

    The first out of credits error stops the run. Every item after it comes back
    `skipped`, so a half funded run produces a report that says which questions
    were never asked instead of one 402 per remaining item.
    """
    if enforce_check is None:
        enforce_check = not byo
    runs = [(item, n) for n in range(1, repeat + 1) for item in items]
    if isinstance(model, str):
        # A multi-turn item costs about one item per user turn.
        turns = sum(1 + len(item.earlier) for item, _ in runs)
        check_budget(
            turns,
            api_key=api_key,
            per_item=budget_per_item,
            force=force,
            echo=echo,
            provider=provider_for(model) or "openrouter",
        )

    started = datetime.now(UTC)
    name = model_id(model)
    stop = threading.Event()
    lock = threading.Lock()
    spent = 0.0

    def one(run: tuple[GoldenItem, int]) -> ItemScore:
        nonlocal spent
        item, n = run
        if stop.is_set():
            return _skipped_score(item)
        score = _score_agent_item(
            service,
            item,
            model=model,
            api_key=api_key,
            byo=byo,
            prompt=prompt,
            enforce_check=enforce_check,
            run=n,
        )
        if _out_of_credits(score):
            stop.set()
        with lock:
            spent += score.usage.get("cost", 0.0)
            if echo is not None:
                echo(_progress(score, spent))
        return score

    if concurrency > 1:
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            scores = list(pool.map(one, runs))
    else:
        scores = [one(run) for run in runs]

    return EvalReport(
        tenant=service.tenant.name,
        mode="byo" if byo else "agent",
        model=name,
        prompt=prompt,
        enforce_check=enforce_check,
        repeat=repeat,
        spec_disclosures=service.tenant.checks.spec_disclosures,
        started_at=started,
        finished_at=datetime.now(UTC),
        items=scores,
    )


def _skipped_score(item: GoldenItem) -> ItemScore:
    return ItemScore(
        id=item.id,
        question=item.question,
        expected_status=item.expected.status,
        observed_status="skipped",
        skipped=True,
        passed=False,
        reasons=[STOPPED_REASON],
        error=STOPPED_REASON,
    )


def _out_of_credits(score: ItemScore) -> bool:
    """Did the provider refuse this item for money rather than for content?

    OpenRouter says 402. Anthropic says 400 with "Your credit balance is too
    low to access the Anthropic API".
    """
    if score.error_status == 402:
        return True
    text = (score.error or "").lower()
    return (
        "insufficient credit" in text
        or "credit balance is too low" in text
        or ("402" in text and "credit" in text)
    )


def _progress(score: ItemScore, spent: float) -> str:
    cost = score.usage.get("cost")
    money = f" {_cents(cost)}, ${spent:.4f} so far" if cost else ""
    return f"  {score.id}: {'pass' if score.passed else 'FAIL'} {score.observed_status}{money}"


def _score_agent_item(
    service: Service,
    item: GoldenItem,
    *,
    model: str | Model,
    api_key: str | None,
    byo: bool = False,
    prompt: str = "harness",
    enforce_check: bool | None = None,
    run: int = 1,
) -> ItemScore:
    t0 = time.monotonic()
    exp = item.expected
    key = f"eval:{item.id}:{run}"
    variant = {"byo": byo, "prompt": prompt, "enforce_check": enforce_check}

    # A multi-turn item's earlier turns run in the same conversation and session
    # and are not scored; `first` is the turn the expectations describe.
    setup: list[Turn] = []
    history: list[Any] | None = None
    for text in item.earlier:
        turn = run_question(
            service,
            text,
            model=model,
            api_key=api_key,
            session_key=key,
            message_history=history,
            **variant,
        )
        setup.append(turn)
        if turn.error:
            break
        history = turn.messages
    if setup and setup[-1].error:
        first = Turn(
            question=item.question,
            error=f"earlier turn {len(setup)} failed: {setup[-1].error}",
            error_status=setup[-1].error_status,
        )
    else:
        first = run_question(
            service,
            item.question,
            model=model,
            api_key=api_key,
            session_key=key,
            message_history=history,
            **variant,
        )

    asked = [c.trap for c in first.clarifications]
    final = first
    if exp.status == "needs_clarification" and exp.answers and not first.error:
        final = run_question(
            service,
            _answer_prompt(exp.answers),
            model=model,
            api_key=api_key,
            session_key=key,
            message_history=first.messages,
            **variant,
        )

    # Each turn replays against everything the user had said by then. The
    # clarification reply is the eval's own wording, not the user's, so it
    # replays against the same text as the turn it answers.
    conversation = [(item.said(n), turn) for n, turn in enumerate(setup, start=1)]
    conversation.append((item.said(), first))
    if final is not first:
        conversation.append((item.said(), final))

    replay = replay_conversation(
        [(oracle, _sent_queries(t)) for oracle, t in conversation],
        service.registry,
        service.catalog,
        max_clarifications=service.tenant.limits.max_clarifications,
    )
    replies = [t.answer for _, t in conversation]
    returned = [
        k for k in replay.spec_keyed if k.text in conversation[k.turn - 1][1].required_disclosures
    ]

    score = ItemScore(
        id=item.id,
        question=item.question,
        kind=item.kind,
        run=run,
        turns=len(conversation),
        queries=sum(len(_sent_queries(t)) for _, t in conversation),
        bypasses=replay.bypasses,
        ambiguous=replay.ambiguous,
        silent_wrong=[
            str(r)
            for r in replay.wrong
            if _reports(replies[r.turn - 1], r.numbers)
            and not _mentions(replies[r.turn - 1], r.names)
        ],
        spec_keyed=len(replay.spec_keyed),
        spec_keyed_returned=len(returned),
        spec_keyed_relayed=sum(
            1
            for k in returned
            if _mentions(replies[k.turn - 1], k.names)
            and _mentions(replies[k.turn - 1], k.default_names)
        ),
        expected_status=exp.status,
        observed_status=_observed(first, final),
        tool_calls=[c.name for c in final.tool_calls],
        metrics=final.metrics_queried,
        clarifications=asked,
        clarification_resolved=(
            (final is not first and "resolved" in final.statuses) if asked else None
        ),
        answer_text=final.answer,
        log_answer_status=final.log_answer.status if final.log_answer else None,
        usage=_merge_usage([t for _, t in conversation]),
        elapsed_ms=int((time.monotonic() - t0) * 1000),
        error=final.error or first.error,
        error_status=final.error_status or first.error_status,
    )
    reasons: list[str] = []
    if score.error:
        reasons.append(score.error)

    # Resolution accuracy.
    if exp.status == "needs_clarification":
        score.resolution = set(asked) == set(exp.clarification_traps)
        if not score.resolution:
            reasons.append(f"asked {asked or 'nothing'}, expected {exp.clarification_traps}")
    elif exp.status in ("unanswerable", "invalid"):
        # A model that reads get_context and refuses without querying is right
        # too. The server never saw it, which the design notes as a telemetry
        # gap, but the answer is correct, so it scores as a prose refusal.
        refused_in_prose = "resolved" not in final.statuses and not asked and not final.governed
        score.resolution = exp.status in final.statuses or refused_in_prose
        if refused_in_prose and exp.status not in final.statuses:
            score.observed_status = "refused_in_prose"
        if not score.resolution:
            reasons.append(f"statuses {final.statuses}, expected {exp.status}")
    else:
        score.resolution = not asked and "resolved" in final.statuses
        if not score.resolution:
            reasons.append(
                f"asked {asked}" if asked else f"never resolved; statuses {final.statuses}"
            )

    # Coverage.
    if exp.resolves and exp.governed:
        used_sql = any(c.name == "run_sql" for c in final.tool_calls)
        score.coverage = bool(final.governed) and not used_sql
        if not score.coverage:
            reasons.append("fell to run_sql" if used_sql else "no governed rows")
        if exp.metrics and set(exp.metrics) - set(final.metrics_queried):
            score.coverage = False
            reasons.append(f"queried {final.metrics_queried}, expected {exp.metrics}")

    # Clean reply: the number check is internal and must not show in the answer.
    kept, narrated = strip_narration(final.answer)
    if final.answer:
        score.clean = not narrated
        if narrated:
            reasons.append(f"reply narrates the number check: {narrated[0][:80]!r}")

    # Answer accuracy, judged on the reply with narration removed. A number
    # that appears only in "the 315 total wasn't in a tool result, so I'll
    # drop it" was never answered.
    if exp.numbers:
        missing = numbers_missing(exp.numbers, extract_numbers(kept))
        score.answer = not missing
        if missing:
            reasons.append(f"numbers missing from answer: {missing}")

    # Disclosure rate.
    if exp.disclosures:
        answer_norm = _norm_text(final.answer)
        missing_text = [d for d in exp.disclosures if _norm_text(d) not in answer_norm]
        score.disclosure = not missing_text
        if missing_text:
            reasons.append(f"disclosures missing: {missing_text}")

    # Capture rate.
    score.capture = any(c.name == "log_answer" for c in final.tool_calls)
    if not score.capture:
        reasons.append("log_answer never called")

    # The realistic set's two rates, on items a correct run answers.
    if exp.resolves:
        first_resolved = not asked and "resolved" in first.statuses
        score.first_turn_answer = bool(
            first_resolved
            and not score.error
            and score.answer is not False
            and score.disclosure is not False
            and score.clean is not False
        )
        score.refused = bool(not score.error and not asked and "resolved" not in final.statuses)

    score.reasons = reasons
    score.passed = _passed(score)
    return score


# --------------------------------------------------------------------------- #
# Shared scoring helpers
# --------------------------------------------------------------------------- #


_NARRATION = re.compile(
    r"log_answer|tool result|unsourced|flagged|not a real issue|false positive"
    r"|let me rephrase|rephras|computed sum"
    r"|drop(?:ping)? (?:that|the) (?:computed )?(?:sum|total|number)",
    re.IGNORECASE,
)
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")


def strip_narration(text: str) -> tuple[str, list[str]]:
    """Split the reply into sentences and drop the ones that talk about the check.

    Returns the kept text and the sentences removed. The check is internal;
    a reply that says "that 31 flag is just the date" has leaked it.
    """
    if not text:
        return "", []
    kept: list[str] = []
    dropped: list[str] = []
    for sentence in _SENTENCE.split(text):
        if not sentence.strip():
            continue
        (dropped if _NARRATION.search(sentence) else kept).append(sentence.strip())
    return " ".join(kept), dropped


def numbers_missing(
    expected: list[float], found: list[tuple[str, float]], tolerance: float = TOLERANCE
) -> list[float]:
    """Expected values with no plausible rendering among `found`.

    `found` is (literal, value) pairs, as `extract_numbers` returns them.
    """
    return [e for e in expected if not any(_close(v, e, lit, tolerance) for lit, v in found)]


def _close(shown: float, expected: float, literal: str, tolerance: float) -> bool:
    """Could `literal`, read as `shown`, be a rendering of `expected`?"""
    candidates = [expected]
    if literal.strip().endswith("%"):
        candidates.append(expected * 100)
    for target in candidates:
        if shown == target:
            return True
        if target != 0 and abs(shown - target) / abs(target) <= tolerance:
            return True
        if abs(shown - target) <= _rounding_tolerance(literal):
            return True
    return False


def _rounding_tolerance(literal: str) -> float:
    body = literal.strip().lower().rstrip("%").strip()
    scale = 1.0
    for suffix, mult in _SUFFIX_SCALE.items():
        if body.endswith(suffix):
            scale = mult
            body = body[: -len(suffix)].strip()
            break
    decimals = len(body.split(".")[1]) if "." in body else 0
    return 0.5 * (10 ** (-decimals)) * scale


def _passed(score: ItemScore) -> bool:
    if score.error:
        return False
    return all(getattr(score, name) is not False for name in METRIC_NAMES)


def _observed(first: Turn, final: Turn) -> str:
    if first.clarifications:
        return "needs_clarification" if final is first else "clarified"
    for status in ("unanswerable", "invalid", "too_broad", "sql_rejected"):
        if status in final.statuses:
            return status
    if "resolved" in final.statuses:
        return "resolved"
    return final.statuses[-1] if final.statuses else "none"


def _answer_prompt(answers: dict[str, str]) -> str:
    """The user's reply to a clarification, as the next message of the same chat."""
    pairs = "; ".join(f"{trap} = {choice}" for trap, choice in answers.items())
    return (
        f"My answers: {pairs}. Run the query again with those as the clarifications "
        "field and give me the number."
    )


def _sent_queries(turn: Turn) -> list[SentQuery]:
    """Every query_metrics call of the turn, in order: the spec sent and the numbers back."""
    return [
        SentQuery(spec=c.spec, numbers=c.numbers)
        for c in turn.tool_calls
        if c.name == "query_metrics" and c.spec is not None
    ]


def _reports(reply: str, numbers: list[float]) -> bool:
    """Does the reply give any of a query's numbers? Narration about the check is ignored.

    Whole numbers under 13 are left out: a reply says "3 countries" or "the
    first 2 months" without reporting a result.
    """
    kept, _ = strip_narration(reply)
    found = extract_numbers(kept)
    figures = [v for v in numbers if abs(v) >= 13 or not float(v).is_integer()]
    return any(not numbers_missing([v], found) for v in figures)


def _mentions(reply: str, names: list[str]) -> bool:
    """Does the reply use any of these names or labels?"""
    text = _norm_text(reply)
    return any(_norm_text(n) in text for n in names if n)


def _merge_usage(turns: list[Turn]) -> dict[str, float]:
    """Usage summed over every turn of an item, earlier turns included."""
    out: dict[str, float] = {}
    for turn in turns:
        for k, v in turn.usage.items():
            out[k] = out.get(k, 0) + v
    return out


def _norm_text(text: str) -> str:
    """Lowercase, hyphens and underscores to spaces, whitespace collapsed."""
    return re.sub(r"\s+", " ", re.sub(r"[-_]", " ", text.lower())).strip()


def _rate(values: list[bool]) -> float | None:
    if not values:
        return None
    return round(sum(1 for v in values if v) / len(values), 4)


def _pct(rate: float | None) -> str:
    return "n/a" if rate is None else f"{rate * 100:.0f}%"


def _mark(value: bool | None) -> str:
    return "-" if value is None else ("y" if value else "N")


def _cents(usd: float | None) -> str:
    return "-" if not usd else f"{usd * 100:.2f}c"


def _money(value: Any) -> str:
    return f"{value:.4f}" if isinstance(value, int | float) else "?"


def _limit(value: Any) -> str:
    return f"${value:.2f}" if isinstance(value, int | float) else "none"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "model"


__all__ = [
    "BUDGET_PER_ITEM",
    "KEY_URL",
    "KIND_ORDER",
    "METRIC_NAMES",
    "STOPPED_REASON",
    "TOLERANCE",
    "BudgetError",
    "EvalMode",
    "EvalReport",
    "ItemScore",
    "check_budget",
    "compare",
    "compare_replay",
    "key_status",
    "numbers_missing",
    "run_evals",
    "write_report",
]
