"""The Pydantic AI agent that drives one tenant's Service.

The harness is the reference chatbot. It talks to the same seven methods the
MCP server exposes, in process, so an eval run and a real connector exercise
the same code. Model ids are OpenRouter ids, pinned per run. An `anthropic/...`
id goes straight to Anthropic when `ANTHROPIC_API_KEY` is set (see
`provider_for`), and everything else goes through OpenRouter.

Two things make the harness stricter than a bring-your-own chatbot. It always
calls `get_context` first, and it always calls `log_answer` with its draft
before replying. Those are the two habits a hosted chatbot does not reliably
have, so the numbers the harness produces are an upper bound.

BYO mode (`byo=True`) drops that advantage on purpose. The agent gets the
connector instructions as its whole system prompt and the MCP tool descriptions
as its whole tool documentation, which is exactly what a client's chatbot sees
(`understory.server.surfaces`). Its numbers approximate a real connector.
Design section 9.

The first live run (`knowledge/step4-close-2026-09-21.md`) found the harness
prompt asking for the closing check and the model skipping it on the long
answers, while the one-line connector instruction got it every time. So the
check is now structural: an output validator runs the final reply through
`log_answer` when the model did not, and sends an unsourced review back for one
more turn. A reply with figures in a session that holds no query results goes
back once too, with the instruction to run the query
(`knowledge/harness-hand-back-2026-12-30.md`). `enforce_check` turns that on;
BYO mode leaves it off because a connector has no such hook. `PROMPTS` holds
the system prompts under test: `harness`, the original ten rules, and `lean`,
the connector instructions plus the two lines with evidence behind them.

Tests drive the same agent with `pydantic_ai.models.test.TestModel` or
`FunctionModel`, which is why `model` accepts a `Model` instance as well as a
model id.

Most of an eval's bill is input tokens, because every request in a run re-sends
the system prompt, the seven tool schemas and whatever get_context returned. The
fix is prompt caching: `resolve_model` builds a model with cache breakpoints
on the instructions, on the tool definitions and on the last message of each
request. They become Anthropic `cache_control` blocks, directly or through
OpenRouter, and the profile flags make them a no-op on a model whose
downstream provider has no explicit cache control.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field
from pydantic_ai import Agent, ModelRetry, RunContext, Tool
from pydantic_ai.models import Model

from understory.server.service import Service
from understory.server.session import Session
from understory.server.surfaces import TOOL_DESCRIPTIONS, connector_instructions
from understory.types import AnswerReview, MetricSpec, Status, ToolResponse

DEFAULT_MODEL = "anthropic/claude-sonnet-5"
"""OpenRouter model id the evals pin by default. Chosen for cost per run."""

CHEAP_MODEL = "anthropic/claude-haiku-4.5"
"""The cheap tier the realistic set is also scored on, so a report can publish a
floor (this) and a recommended tier (the default). Half the default's price."""

TIERS = (DEFAULT_MODEL, CHEAP_MODEL)
"""The two models `understory eval --tiers` runs, in report order."""

CACHE_TTL: Literal["5m", "1h"] = "5m"
"""Time to live for every cache breakpoint. Anthropic accepts `5m` or `1h`.

Five minutes is the cheap write. A read refreshes the entry, so a sequential
eval over one tenant keeps the prefix warm from item to item without paying the
longer write premium.
"""

USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "requests",
    "tool_calls",
)
"""Integer counters `_usage` lifts off a `RunUsage`, in report order."""

SYSTEM_PROMPT = """\
You are an analyst for {display_name}. You answer questions about the business
from its governed semantic layer, using only the tools below.

How to work:

1. Call get_context first, before anything else. It carries what the company
   does, what each metric means, and the conventions that apply.
2. Use list_metrics and describe_metric when you are unsure which metric a
   question means, and search_dimension_values before filtering on a value you
   have not seen, so "the West" becomes real values.
3. Answer numeric questions with query_metrics. Send a spec, not a question.
4. When query_metrics returns needs_clarification, do not answer and do not
   guess. Present each clarification's options to the user verbatim, with their
   hints, as a short choice, and stop there. The user replies, and you then call
   query_metrics again with the same spec plus a clarifications entry
   {{"trap": <trap id>, "choice": <option id>}} for each answer.
5. When query_metrics returns unanswerable or invalid, say plainly that the
   governed data cannot answer it and why. Offer the suggestions. Do not invent
   a number.
6. Use run_sql only when no governed metric can answer the question. Pass the
   user's question and a one-line reason the governed metrics could not answer
   it. Any answer built on run_sql must say it came from ad hoc SQL, why, and
   that it is unverified.
7. State every required_disclosure from the tool result in your answer, in your
   own words but without dropping what it says.
8. Never state a number that did not come back in a tool result, except a
   difference, sum, ratio or percent change of numbers that did, stated next to
   them. No estimates.
9. Call log_answer with your draft answer before you reply, every time,
   including when you conclude the question cannot be answered and never ran a
   query. That is how refusals get recorded. If it reports unsourced numbers
   or missing disclosures, fix the draft, then reply with the corrected text.
10. log_answer is an internal check. Never mention it, its verdict, or any
   number it flagged in what you say to the user, and never argue with it or
   explain that you are rephrasing. Your reply is the corrected answer and
   nothing else.

Be brief. Give the number, the window it covers, and the disclosures. No
preamble about what you are about to do.
"""

LEAN_PROMPT = """\
{instructions}

Call get_context first. Use list_metrics and describe_metric when you are unsure
which metric a question means, and search_dimension_values before filtering on a
value you have not seen. State every required_disclosure from the tool result in
your answer, in full.
"""
"""The connector instructions plus the two lines the first live run supported.

No rule about the closing check: `enforce_check` does that. No rule about
brevity: it cost a disclosure and two checks. Nothing named that it forbids.
"""

PROMPTS: dict[str, str] = {"harness": SYSTEM_PROMPT, "lean": LEAN_PROMPT}
"""System prompts by name, for `understory eval --prompt`."""

NUMBERS_KEPT = 400
"""How many of a result's numeric cells the trace keeps per query."""

STRUCTURAL_CHECK = "structural"
"""`ToolCallRecord.args["via"]` on a log_answer call the harness made itself."""


# --------------------------------------------------------------------------- #
# What a run produced
# --------------------------------------------------------------------------- #


class ToolCallRecord(BaseModel):
    name: str
    args: dict[str, Any] = Field(default_factory=dict)
    """A short summary of the arguments, not necessarily the full payload."""
    status: str = "ok"
    """Status the tool reported, or `ok` for tools with no status."""
    spec: dict[str, Any] | None = None
    """The whole spec a query_metrics call sent, question included, for the
    oracle replay (`harness.replay`). None on every other tool."""
    numbers: list[float] = Field(default_factory=list)
    """Numeric cells a resolved query_metrics call returned, capped at
    `NUMBERS_KEPT`, so the replay can tell whether a reply reported them."""


class ClarificationAsked(BaseModel):
    trap: str
    options: list[str]


class Turn(BaseModel):
    """One question through the agent, with everything the evals score."""

    question: str
    answer: str = ""
    tool_calls: list[ToolCallRecord] = Field(default_factory=list)
    statuses: list[str] = Field(default_factory=list)
    """Every status any tool returned, in order."""
    metrics_queried: list[str] = Field(default_factory=list)
    """Governed metrics the resolved query_metrics calls actually ran."""
    governed: bool | None = None
    """Provenance of the last query that returned rows. None when none did."""
    clarifications: list[ClarificationAsked] = Field(default_factory=list)
    required_disclosures: list[str] = Field(default_factory=list)
    log_answer: AnswerReview | None = None
    usage: dict[str, float] = Field(default_factory=dict)
    """Token counters, `requests`, `tool_calls` and `cost` in USD. See `_usage`."""
    error: str | None = None
    """Set when the model run itself failed, e.g. a provider error."""
    error_status: int | None = None
    """HTTP status of a provider error, when it had one. 402 means out of credits."""
    messages: list[Any] = Field(default_factory=list, exclude=True)
    """The run's full message history, to feed the next turn. Never serialized."""

    def called(self, name: str) -> bool:
        return any(c.name == name for c in self.tool_calls)


@dataclass
class Trace:
    """Mutable record the tool wrappers append to during a run."""

    calls: list[ToolCallRecord] = field(default_factory=list)
    statuses: list[str] = field(default_factory=list)
    metrics_queried: list[str] = field(default_factory=list)
    governed: bool | None = None
    clarifications: list[ClarificationAsked] = field(default_factory=list)
    required_disclosures: list[str] = field(default_factory=list)
    review: AnswerReview | None = None
    last_draft: str | None = None
    """The draft the last log_answer call checked, so the structural check can
    tell a reply the model already checked from one it did not."""

    def record(
        self,
        name: str,
        args: dict[str, Any],
        status: str,
        spec: dict[str, Any] | None = None,
        numbers: list[float] | None = None,
    ) -> None:
        self.calls.append(
            ToolCallRecord(name=name, args=args, status=status, spec=spec, numbers=numbers or [])
        )
        self.statuses.append(status)

    def absorb(self, response: ToolResponse) -> None:
        for d in response.required_disclosures:
            if d not in self.required_disclosures:
                self.required_disclosures.append(d)
        for c in response.clarifications:
            self.clarifications.append(
                ClarificationAsked(trap=c.trap, options=[o.id for o in c.options])
            )
        if response.status != Status.resolved or response.provenance is None:
            return
        self.governed = response.provenance.governed
        for m in response.provenance.metrics:
            if m not in self.metrics_queried:
                self.metrics_queried.append(m)


# --------------------------------------------------------------------------- #
# Model resolution
# --------------------------------------------------------------------------- #


def anthropic_id(model: str) -> str | None:
    """Anthropic's own name for an OpenRouter `anthropic/...` id, else None.

    OpenRouter writes versions with dots, Anthropic with dashes:
    `anthropic/claude-haiku-4.5` is `claude-haiku-4-5`.
    """
    if not model.startswith("anthropic/"):
        return None
    return model.removeprefix("anthropic/").replace(".", "-")


def provider_for(model: str | Model) -> Literal["anthropic", "openrouter"] | None:
    """Which API a model id will be sent to. None for a `Model` instance.

    An `anthropic/...` id goes straight to Anthropic when `ANTHROPIC_API_KEY`
    is set, so the run draws on that account's credit. Everything else, and an
    Anthropic id with no Anthropic key, goes to OpenRouter.
    """
    if not isinstance(model, str):
        return None
    if anthropic_id(model) and os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    return "openrouter"


def resolve_model(model: str | Model, api_key: str | None = None) -> Model:
    """Turn a model id into a model on Anthropic or OpenRouter. A `Model` passes through.

    Passing a `Model` is how the tests run the whole agent with no API key.
    `provider_for` picks the API, and `api_key` is a key for that API.

    Straight to Anthropic, the same three breakpoints are `anthropic_cache_*`
    settings and cost is estimated from the token counts (see `_cost`). The rest
    of this docstring is the OpenRouter path.

    The settings do two things beyond naming the model. They ask OpenRouter for
    usage accounting, which is the only way the per-request cost in USD comes
    back, and they place three cache breakpoints:

    - `openrouter_cache_instructions` caches the system prompt, so the prefix is
      shared by every request of a run and by every run of the same tenant.
    - `openrouter_cache_tool_definitions` caches the seven tool schemas, which
      sit in front of the messages and are identical across runs.
    - `openrouter_cache_messages` marks the last message of each request, which
      is what makes the get_context result, and everything after it, a cache
      read on the next request of the same run and on a second turn that
      continues the same history.

    That is three of Anthropic's four allowed breakpoints. All three are gated
    on the resolved model profile, so a model whose downstream provider has no
    explicit cache control just does not get them.
    """
    if isinstance(model, Model):
        return model
    if provider_for(model) == "anthropic":
        from pydantic_ai.models.anthropic import AnthropicModel, AnthropicModelSettings
        from pydantic_ai.providers.anthropic import AnthropicProvider

        key = api_key or os.environ["ANTHROPIC_API_KEY"]
        anthropic_settings = AnthropicModelSettings(
            anthropic_cache_instructions=CACHE_TTL,
            anthropic_cache_tool_definitions=CACHE_TTL,
            anthropic_cache_messages=CACHE_TTL,
        )
        return AnthropicModel(
            anthropic_id(model),
            provider=AnthropicProvider(api_key=key),
            settings=anthropic_settings,
        )
    from pydantic_ai.models.openrouter import OpenRouterModel, OpenRouterModelSettings
    from pydantic_ai.providers.openrouter import OpenRouterProvider

    key = api_key or os.environ.get("OPENROUTER_API_KEY")
    if not key:
        raise RuntimeError(
            "No OpenRouter API key. Set OPENROUTER_API_KEY or pass api_key, or pass a "
            "pydantic_ai Model instance for offline runs."
        )
    settings = OpenRouterModelSettings(
        openrouter_usage={"include": True},
        openrouter_cache_instructions=CACHE_TTL,
        openrouter_cache_tool_definitions=CACHE_TTL,
        openrouter_cache_messages=CACHE_TTL,
    )
    return OpenRouterModel(model, provider=OpenRouterProvider(api_key=key), settings=settings)


def model_id(model: str | Model) -> str:
    return model if isinstance(model, str) else getattr(model, "model_name", str(model))


# --------------------------------------------------------------------------- #
# The agent
# --------------------------------------------------------------------------- #


def build_agent(
    service: Service,
    session: Session,
    *,
    model: str | Model,
    api_key: str | None = None,
    trace: Trace | None = None,
    byo: bool = False,
    prompt: str = "harness",
    enforce_check: bool | None = None,
) -> Agent:
    """An agent over one tenant, with the seven tools bound to one session.

    `trace` collects the tool calls and their statuses. Pass one in to read them
    back after the run; `run_question` does exactly that.

    `byo` swaps the harness prompt and the tool docstrings for the connector
    instructions and the MCP tool descriptions, and nothing else changes. The
    tool functions, the session and the trace are the same.

    `prompt` names a system prompt in `PROMPTS`; BYO mode ignores it.
    `enforce_check` runs the final reply through `log_answer` when the model did
    not, and hands an unsourced review back for one more turn. It defaults to
    on for the harness and off for BYO.
    """
    tr = trace if trace is not None else Trace()
    if enforce_check is None:
        enforce_check = not byo

    def get_context() -> str:
        """Business context for this company.

        What it does, what the metrics mean, the conventions that apply, how
        fresh the data is, and which tables run_sql may touch. Call this first,
        before any other tool.
        """
        text = service.get_context(session)
        tr.record("get_context", {}, "ok")
        return text

    def list_metrics() -> dict[str, Any]:
        """Every governed metric with its label, description, type and synonyms.

        Use it when you do not know which metric a question means. Metric names
        must be spelled exactly as listed here in a query_metrics spec.
        """
        out = service.list_metrics(session)
        tr.record("list_metrics", {}, "ok")
        return out

    def describe_metric(name: str) -> dict[str, Any]:
        """One metric in depth.

        Returns its definition, the filters baked into it, the dimensions that
        are valid with it, how fresh it is, and example specs. Use it before
        grouping or filtering, because not every dimension works with every
        metric.

        Args:
            name: Exact metric name from list_metrics.
        """
        out = service.describe_metric(session, name)
        tr.record("describe_metric", {"name": name}, str(out.get("status", "ok")))
        return out

    def search_dimension_values(dimension: str, query: str = "") -> dict[str, Any]:
        """Real values of a categorical dimension, with row counts.

        Call this before filtering on a value you have not seen, so a phrase
        like "the West" or "our wholesale channel" becomes values that exist.

        Args:
            dimension: Fully qualified name, e.g. order__country.
            query: Optional substring to match. Empty returns the top values.
        """
        out = service.search_dimension_values(session, dimension, query)
        tr.record(
            "search_dimension_values",
            {"dimension": dimension, "query": query},
            str(out.get("status", "ok")),
        )
        return out

    def query_metrics(spec: MetricSpec) -> dict[str, Any]:
        """Run a governed metric query and get rows back.

        The spec fields:

        - metrics: metric names exactly as list_metrics gives them.
        - group_by: dimension names like order__country, or metric_time for a
          time series. Add a grain suffix for time, e.g. metric_time__month.
        - where: clauses of {dimension, op, values}, op one of eq, ne, in,
          not_in, gt, gte, lt, lte.
        - time: {grain, start, end} with ISO dates. An omitted end anchors to
          the latest date with data, never to today.
        - question: the user's latest message, verbatim. Required. It feeds the
          traps check.
        - earlier: on a follow-up, the user's previous messages that the latest
          one builds on, verbatim, oldest first. "Split that by country" needs
          the message that said what "that" is, because the traps check reads
          these too. Leave it empty for a first question or a new subject.
        - clarifications: [{trap, choice}] for every clarification the user has
          already answered.

        The response status is one of resolved, needs_clarification,
        unanswerable, invalid, too_broad or error. On needs_clarification,
        present the options to the user and stop. On resolved, read the rows and
        state every required_disclosure.

        Args:
            spec: The metric spec to run.
        """
        response = service.query_metrics(session, spec)
        tr.absorb(response)
        tr.record(
            "query_metrics",
            _spec_summary(spec),
            str(response.status),
            spec=spec.model_dump(mode="json"),
            numbers=_numbers(response),
        )
        return response.model_dump(mode="json")

    def run_sql(sql: str, question: str, reason: str) -> dict[str, Any]:
        """Escape hatch: one read-only SELECT against the allowed schemas.

        Only for questions no governed metric can answer. The result carries
        governed: false, and any answer built on it must say it came from ad hoc
        SQL, why, and that it is unverified. The question and reason are
        recorded as a gap for the data team.

        Args:
            sql: A single SELECT statement.
            question: The user's question, verbatim.
            reason: One line on why no governed metric could answer it, e.g.
                "no promo_code dimension on orders".
        """
        response = service.run_sql(session, sql, question, reason)
        tr.absorb(response)
        tr.record(
            "run_sql", {"sql": _clip(sql, 200), "reason": _clip(reason, 120)}, str(response.status)
        )
        return response.model_dump(mode="json")

    def log_answer(draft: str) -> dict[str, Any]:
        """Send your draft answer before you show it to the user.

        Checks that every number in the draft traces back to a result this
        session already saw, or is a difference, sum, ratio or percent change of
        numbers the draft states from those results, and that the disclosures of
        the results it quotes are present. Returns pass, the numbers with no
        source, or the disclosures left out. Fix the draft and call again if
        anything came back.

        Args:
            draft: The exact text you are about to reply with.
        """
        review = service.log_answer(session, draft)
        tr.review = review
        tr.last_draft = draft
        tr.record("log_answer", {"chars": len(draft)}, review.status)
        return review.model_dump(mode="json")

    functions = [
        get_context,
        list_metrics,
        describe_metric,
        search_dimension_values,
        query_metrics,
        run_sql,
        log_answer,
    ]
    if byo:
        # The closures are fresh per call, so blanking their docstrings hides the
        # harness's argument notes from this agent only. The connector never
        # had them: the MCP schema carries the description and the types.
        tools: list[Any] = []
        for fn in functions:
            fn.__doc__ = None
            tools.append(Tool(fn, description=TOOL_DESCRIPTIONS[fn.__name__]))
        system = connector_instructions(service.tenant)
    else:
        tools = functions
        if prompt not in PROMPTS:
            raise ValueError(f"unknown prompt {prompt!r}; one of {sorted(PROMPTS)}")
        system = PROMPTS[prompt].format(
            display_name=service.tenant.display_name,
            instructions=connector_instructions(service.tenant).strip(),
        )
    agent: Agent = Agent(
        resolve_model(model, api_key), system_prompt=system, tools=tools, retries=2
    )

    if enforce_check:
        nudged: list[bool] = []
        requeried: list[bool] = []

        @agent.output_validator
        def checked(ctx: RunContext[None], output: str) -> str:
            """The closing step, whether or not the model took it.

            A reply the model already ran through log_answer as its last draft
            passes straight through. Any other reply is checked here; one with
            unsourced numbers goes back to the model with the review. One that
            only left a disclosure out goes back once: presence is a fuzzy
            word match, and a false miss must not cost the run its retries.

            A reply with figures when the session holds no results at all is
            unchecked. It goes back once, whether the model sent it to
            log_answer itself or not, with the instruction to run the query. It
            goes back once only, because a figure the user gave or one from
            get_context needs no query and the second reply may be right.
            """
            own_check = tr.review is not None and tr.last_draft == output
            if own_check:
                review = tr.review
            else:
                review = service.log_answer(session, output)
                tr.review = review
                tr.last_draft = output
                tr.record(
                    "log_answer", {"chars": len(output), "via": STRUCTURAL_CHECK}, review.status
                )
            if review.status == "no_results_in_session" and review.unsourced and not requeried:
                requeried.append(True)
                unchecked = ", ".join(n.number for n in review.unsourced)
                raise ModelRetry(
                    f"These figures in your reply are unchecked: {unchecked}. {review.how_to_read}"
                )
            if own_check:
                return output
            if review.status == "unsourced_numbers":
                unsourced = ", ".join(n.number for n in review.unsourced)
                raise ModelRetry(
                    f"These numbers in your reply did not come from any tool result this "
                    f"session saw: {unsourced}. {review.how_to_read}"
                )
            if review.status == "missing_disclosures" and not nudged:
                nudged.append(True)
                missing = " | ".join(review.disclosures_missing)
                raise ModelRetry(
                    f"Your reply left out these required disclosures: {missing}. "
                    f"{review.how_to_read}"
                )
            return output

    return agent


def run_question(
    service: Service,
    question: str,
    *,
    model: str | Model,
    api_key: str | None = None,
    session_key: str | None = None,
    clarification_answers: dict[str, str] | None = None,
    message_history: list[Any] | None = None,
    byo: bool = False,
    prompt: str = "harness",
    enforce_check: bool | None = None,
) -> Turn:
    """Ask one question and return everything the evals need to score it.

    `byo`, `prompt` and `enforce_check` are passed to `build_agent`.

    `message_history` is the previous turn's `Turn.messages`. Pass it and the
    question becomes the next user message of the same conversation, so the
    model keeps the context it already fetched instead of calling get_context
    again, and the whole prefix is a cache read. That is how the evals answer a
    clarification.

    `clarification_answers` maps trap id to option id and is the no-history
    fallback, for the `ask` CLI, which has no previous turn to continue. The
    answers go into the user prompt so the model can pass them straight back as
    a `clarifications` entry on its next query_metrics call.

    Reuse the same `session_key` across both turns so the session keeps the
    results log_answer checks against.
    """
    session = service.sessions.get(session_key or f"harness:{id(service)}")
    trace = Trace()
    agent = build_agent(
        service,
        session,
        model=model,
        api_key=api_key,
        trace=trace,
        byo=byo,
        prompt=prompt,
        enforce_check=enforce_check,
    )

    prompt = question
    if clarification_answers:
        answers = "; ".join(f"{trap} = {choice}" for trap, choice in clarification_answers.items())
        prompt = (
            f"{question}\n\n"
            "If a tool asks you to clarify, these are my answers, as trap id = option id: "
            f"{answers}. Pass them through as the clarifications field and do not ask me again."
        )

    answer = ""
    error: str | None = None
    error_status: int | None = None
    usage: dict[str, float] = {}
    messages: list[Any] = list(message_history or [])
    try:
        result = agent.run_sync(prompt, message_history=message_history or None)
        answer = str(result.output or "")
        usage = _usage(result)
        messages = list(result.all_messages())
    except Exception as e:  # a provider error is a failed item, not a failed run
        error = f"{type(e).__name__}: {e}"
        status = getattr(e, "status_code", None)
        error_status = status if isinstance(status, int) else None

    return Turn(
        question=question,
        answer=answer,
        tool_calls=trace.calls,
        statuses=trace.statuses,
        metrics_queried=trace.metrics_queried,
        governed=trace.governed,
        clarifications=trace.clarifications,
        required_disclosures=trace.required_disclosures,
        log_answer=trace.review,
        usage=usage,
        error=error,
        error_status=error_status,
        messages=messages,
    )


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _usage(result: Any) -> dict[str, float]:
    """Token counters, request and tool call counts, and cost in USD.

    `AgentRunResult.usage` is a property in pydantic-ai 2.x and was a method
    before it, which is why this reads it either way. The old code called it,
    got a `TypeError` because a `RunUsage` is not callable, and swallowed it, so
    every report carried an empty usage dict.

    Cost comes from OpenRouter's usage accounting, which the model settings turn
    on. It arrives on each response's `provider_details`, so this sums the
    responses this run added, not the history it was handed. `RunUsage.cost`, a
    genai-prices estimate from the token counts, is the fallback.
    """
    u = getattr(result, "usage", None)
    if callable(u):
        try:
            u = u()
        except Exception:
            return {}
    if u is None:
        return {}

    out: dict[str, float] = {}
    for name in USAGE_KEYS:
        value = getattr(u, name, None)
        if isinstance(value, int):
            out[name] = value
    total = out.get("input_tokens", 0) + out.get("output_tokens", 0)
    if total:
        out["total_tokens"] = total
    cost = _cost(result, u)
    if cost is not None:
        out["cost"] = cost
    return out


def _cost(result: Any, usage: Any) -> float | None:
    """USD this run cost, OpenRouter's own number first, the estimate second.

    Anthropic reports no cost, so a response from it is priced by
    `ModelResponse.cost()`, the genai-prices table, from its own token counts.
    """
    reported = 0.0
    try:
        responses = result.new_messages()
    except Exception:
        responses = []
    for message in responses:
        details = getattr(message, "provider_details", None) or {}
        value = details.get("cost") if isinstance(details, dict) else None
        if not isinstance(value, int | float | Decimal) and hasattr(message, "cost"):
            try:
                value = message.cost().total_price
            except Exception:
                value = None
        if isinstance(value, int | float | Decimal):
            reported += float(value)
    if reported:
        return reported
    estimate = getattr(usage, "cost", None)
    if isinstance(estimate, int | float | Decimal):
        return float(estimate)
    return None


def _numbers(response: ToolResponse) -> list[float]:
    """The numeric cells of a result, in row order, up to `NUMBERS_KEPT`."""
    if response.result is None:
        return []
    out: list[float] = []
    for row in response.result.rows:
        for cell in row:
            if isinstance(cell, bool) or not isinstance(cell, int | float):
                continue
            out.append(float(cell))
            if len(out) >= NUMBERS_KEPT:
                return out
    return out


def _spec_summary(spec: MetricSpec | dict[str, Any]) -> dict[str, Any]:
    if isinstance(spec, dict):
        try:
            spec = MetricSpec.model_validate(spec)
        except Exception:
            return {"spec": _clip(str(spec), 200)}
    out: dict[str, Any] = {"metrics": spec.metrics}
    if spec.group_by:
        out["group_by"] = spec.group_by
    if spec.where:
        out["where"] = [f"{w.dimension} {w.op} {w.values}" for w in spec.where]
    if spec.time.start or spec.time.end or spec.time.grain:
        out["time"] = spec.time.model_dump(mode="json", exclude_none=True)
    if spec.clarifications:
        out["clarifications"] = [f"{c.trap}={c.choice}" for c in spec.clarifications]
    return out


def _clip(text: str, n: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


__all__ = [
    "CACHE_TTL",
    "CHEAP_MODEL",
    "DEFAULT_MODEL",
    "LEAN_PROMPT",
    "PROMPTS",
    "STRUCTURAL_CHECK",
    "SYSTEM_PROMPT",
    "TIERS",
    "USAGE_KEYS",
    "ClarificationAsked",
    "ToolCallRecord",
    "Trace",
    "Turn",
    "anthropic_id",
    "build_agent",
    "model_id",
    "provider_for",
    "resolve_model",
    "run_question",
]
