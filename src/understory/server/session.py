"""Per-connection session state and the log_answer number check.

The store is in memory only. It remembers the results each session has seen so
`log_answer` can check that every number in a draft traces to one of them, and
the disclosures each result came with. Nothing here is persisted; the telemetry
writer already logged the events. Sessions expire after inactivity.

A number is sourced when a result holds it, or when it is plain arithmetic
over numbers the draft itself sources: a difference, a sum, a ratio, a percent
change, a column total or a share of one. "January was 980,000, February
933,576, down 4.7%" passes. The operands have to be in the draft, so the
reader can redo the sum and a stray number cannot hide behind some pair of
cells in a large result.

A draft owes the disclosures of the results it quotes, and no others. The
server cannot see where one question ends and the next begins, but it can see
which results a draft's numbers came from. A draft that quotes none owes the
disclosures of the results no passing draft has covered yet.
"""

from __future__ import annotations

import math
import re
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import combinations

from understory.types import AnswerReview, NumberCheck, Result

_NUMBER = re.compile(
    r"""
    (?<![\w.])                # not inside a word or a decimal
    [-+]?
    (?:\$|€|£)?               # currency prefix
    (\d{1,3}(?:,\d{3})+|\d+)  # integer part with optional thousands separators
    (\.\d+)?                  # decimal part
    \s?(%|k|m|bn|b|million|thousand|billion)?  # suffix
    (?!\w|\.\d)              # not followed by a word char or another decimal
    """,
    re.IGNORECASE | re.VERBOSE,
)

_SUFFIX = {
    "k": 1e3,
    "thousand": 1e3,
    "m": 1e6,
    "million": 1e6,
    "b": 1e9,
    "bn": 1e9,
    "billion": 1e9,
}

# Numbers that appear in prose without being data: years, small counts, list
# indexes. A draft saying "three regions" or "in 2025" should not fail.
_IGNORE_BELOW = 13
_YEAR_RANGE = (1990, 2100)


@dataclass
class StoredResult:
    result_id: str
    tool: str
    result: Result
    metrics: list[str] = field(default_factory=list)
    numeric_values: list[tuple[str, float]] = field(default_factory=list)
    """(column, value) for every numeric cell, flattened, for the check."""
    disclosures: list[str] = field(default_factory=list)
    """What an answer quoting this result has to say."""
    reviewed: bool = False
    """A draft has passed since this result came back."""


@dataclass
class Session:
    key: str
    user_hash: str | None = None
    results: dict[str, StoredResult] = field(default_factory=dict)
    last_seen: float = field(default_factory=time.monotonic)
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)
    """Tool calls run on worker threads and a chatbot may send two at once."""

    def touch(self) -> None:
        self.last_seen = time.monotonic()

    def remember(
        self,
        tool: str,
        result: Result,
        metrics: list[str] | None = None,
        disclosures: list[str] | None = None,
    ) -> str:
        result_id = f"r_{uuid.uuid4().hex[:10]}"
        values: list[tuple[str, float]] = []
        for row in result.rows:
            for col, cell in zip(result.columns, row, strict=False):
                if isinstance(cell, bool):
                    continue
                if isinstance(cell, int | float) and math.isfinite(cell):
                    values.append((col.name, float(cell)))
        with self.lock:
            self.results[result_id] = StoredResult(
                result_id, tool, result, metrics or [], values, list(disclosures or [])
            )
        self.touch()
        return result_id


class SessionStore:
    def __init__(self, ttl_s: int = 3600) -> None:
        self._ttl = ttl_s
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()

    def get(self, key: str, user_hash: str | None = None) -> Session:
        with self._lock:
            self._expire()
            s = self._sessions.get(key)
            if s is None:
                s = Session(key=key, user_hash=user_hash)
                self._sessions[key] = s
            elif user_hash and not s.user_hash:
                s.user_hash = user_hash
            s.touch()
            return s

    def _expire(self) -> None:
        now = time.monotonic()
        dead = [k for k, s in self._sessions.items() if now - s.last_seen > self._ttl]
        for k in dead:
            del self._sessions[k]

    def __len__(self) -> int:
        return len(self._sessions)


# --------------------------------------------------------------------------- #
# Number check
# --------------------------------------------------------------------------- #


_ISO_DATE = re.compile(r"\b\d{4}-\d{2}(?:-\d{2})?(?:T[\d:]+)?\b")
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
# "Mar 31", "March 31, 2025", "31 March 2025", "1st of June". The day number
# next to a month name is a date, not a figure that needs a source.
_PROSE_DATE = re.compile(
    rf"\b(?:{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?"
    rf"|\d{{1,2}}(?:st|nd|rd|th)?(?:\s+of)?\s+{_MONTH}(?:,?\s+\d{{4}})?)\b",
    re.IGNORECASE,
)


def extract_numbers(text: str) -> list[tuple[str, float]]:
    """Every number in the draft as (literal, value). Percent stays as the shown value.

    Dates are removed first so "2025-03-31" and "Mar 31, 2025" do not yield 31
    as a number that needs a source. Answers quote windows as dates all the
    time, and in the first live eval the false positive leaked into replies.
    """
    out: list[tuple[str, float]] = []
    text = _ISO_DATE.sub(" ", text)
    text = _PROSE_DATE.sub(" ", text)
    for m in _NUMBER.finditer(text):
        literal = m.group(0).strip()
        int_part = m.group(1).replace(",", "")
        dec = m.group(2) or ""
        try:
            value = float(int_part + dec)
        except ValueError:
            continue
        suffix = (m.group(3) or "").lower()
        if suffix in _SUFFIX:
            value *= _SUFFIX[suffix]
        out.append((literal, value))
    return out


def _is_prose_number(literal: str, value: float) -> bool:
    if literal.endswith("%"):
        return False
    if value < _IGNORE_BELOW and float(value).is_integer():
        return True
    looks_like_year = _YEAR_RANGE[0] <= value <= _YEAR_RANGE[1] and float(value).is_integer()
    return looks_like_year and "," not in literal


def _matches(shown: float, actual: float, literal: str) -> bool:
    """Does the shown number plausibly render `actual`?

    Accepts rounding to the precision shown, a half percent relative slack for
    prose rounding ("about 1.2M"), and percent rendering of a ratio.
    """
    candidates = [actual]
    if literal.endswith("%"):
        candidates.append(actual * 100)
    for a in candidates:
        if shown == a:
            return True
        decimals = len(literal.split(".")[1].rstrip("%kmbn ").strip()) if "." in literal else 0
        # Suffixed numbers ("1.2M") carry their precision in the suffix's scale.
        scale = 1.0
        for suf, mult in _SUFFIX.items():
            if literal.lower().rstrip().endswith(suf):
                scale = mult
                break
        tol = 0.5 * (10 ** (-decimals)) * scale
        if abs(shown - a) <= tol:
            return True
        if a != 0 and abs(shown - a) / abs(a) <= 0.005:
            return True
    return False


_OPERANDS_KEPT = 60
"""How many sourced numbers of a draft the arithmetic check combines."""


def _derivations(
    operands: list[float], columns: list[tuple[str, list[float]]]
) -> Iterator[tuple[str, float]]:
    """Every (name, value) the draft could have worked out from what it sources.

    `operands` are the result values behind the draft's sourced numbers.
    `columns` are the numeric columns of the results it quotes, for totals and
    shares of a total the draft need not list row by row.
    """
    totals = [(col, sum(vals)) for col, vals in columns if len(vals) > 1]
    for col, total in totals:
        yield f"total of {col}", total
    for a, b in combinations(operands, 2):
        yield "difference", a - b
        yield "sum", a + b
        for x, y in ((a, b), (b, a)):
            if y != 0:
                yield "ratio", x / y
                yield "percent change", (x - y) / y
    if len(operands) > 2:
        yield "sum", sum(operands)
    for col, total in totals:
        if total != 0:
            for a in operands:
                yield f"share of {col}", a / total


def review_answer(
    draft: str, session: Session, required_disclosures: list[str] | None = None
) -> AnswerReview:
    with session.lock:
        return _review(draft, session, required_disclosures)


def _review(draft: str, session: Session, required_disclosures: list[str] | None) -> AnswerReview:
    # Newest first, so a number two results share is traced to the later one
    # and the draft owes that one's disclosures.
    stored = list(reversed(list(session.results.values())))
    pool: list[tuple[str, str, float]] = [
        (r.result_id, col, v) for r in stored for col, v in r.numeric_values
    ]
    if not pool:
        # Nothing to check against: the process restarted, the session expired,
        # another instance ran the query, or no query was run at all. A draft
        # with figures is then unchecked, which is not the same as passed.
        unchecked = [
            NumberCheck(number=literal, value=value, sourced=False)
            for literal, value in extract_numbers(draft)
            if not _is_prose_number(literal, value)
        ]
        return AnswerReview(
            status="no_results_in_session", checked=unchecked, unsourced=list(unchecked)
        )

    checks: list[NumberCheck] = []
    operands: list[float] = []
    cited: list[str] = []
    for literal, value in extract_numbers(draft):
        if _is_prose_number(literal, value):
            continue
        hit = next(((rid, col, v) for rid, col, v in pool if _matches(value, v, literal)), None)
        checks.append(
            NumberCheck(
                number=literal,
                value=value,
                sourced=hit is not None,
                result_id=hit[0] if hit else None,
                column=hit[1] if hit else None,
            )
        )
        if hit is not None:
            if hit[0] not in cited:
                cited.append(hit[0])
            if hit[2] not in operands:
                operands.append(hit[2])

    # Second pass: what no result holds may still be arithmetic over what the
    # draft does source. The sign is dropped; "down 4.7%" and "-4.7%" both pass.
    if any(not c.sourced for c in checks):
        columns: list[tuple[str, list[float]]] = []
        for rid in cited:
            by_col: dict[str, list[float]] = {}
            for col, v in session.results[rid].numeric_values:
                by_col.setdefault(col, []).append(v)
            columns.extend(by_col.items())
        derived = [(how, abs(v)) for how, v in _derivations(operands[:_OPERANDS_KEPT], columns)]
        for c in checks:
            if c.sourced:
                continue
            how = next((h for h, v in derived if _matches(abs(c.value), v, c.number)), None)
            if how is not None:
                c.sourced = True
                c.derived = how
    unsourced = [c for c in checks if not c.sourced]

    if required_disclosures is not None:
        owed = list(required_disclosures)
    else:
        quoted = [session.results[rid] for rid in cited] or [r for r in stored if not r.reviewed]
        owed = list(dict.fromkeys(d for r in quoted for d in r.disclosures))
    present = [d for d in owed if _disclosure_present(d, draft)]
    missing = [d for d in owed if d not in present]
    if unsourced:
        status = "unsourced_numbers"
    elif missing:
        status = "missing_disclosures"
    else:
        status = "pass"
        for r in stored:
            r.reviewed = True
    return AnswerReview(
        status=status,
        checked=checks,
        unsourced=unsourced,
        disclosures_present=present,
        disclosures_missing=missing,
    )


def _disclosure_present(disclosure: str, draft: str) -> bool:
    """A disclosure counts as present when most of its content words appear in the draft."""
    words = [w for w in re.findall(r"[a-z0-9]+", disclosure.lower()) if len(w) > 3]
    if not words:
        return True
    d = draft.lower()
    hits = sum(1 for w in words if w in d)
    return hits / len(words) >= 0.6
