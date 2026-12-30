"""`understory ask` and `understory eval`: the harness from the command line.

`ask` is the demo path: one question through the agent, with the tool trace
printed so you can see which tools it reached for and what they said. `eval`
runs a tenant's golden set, prints the summary table and writes the JSON report
under `<tenant>/.evals/`.

`draft-realistic`, `draft-golden`, `fill` and `verify` build the golden sets
without a model: `draft-realistic` writes template questions from the seeded
ground truth, `draft-golden` writes them from the catalog and the traps
registry, `fill` runs every spec through the service once and records the
numbers it saw, and `verify` marks the snapshots a person has checked.

`eval` spends money, so it reads the key's remaining credit first and refuses a
set the balance cannot cover, prints the running total after each item, and
stops at the first out of credits error. `--concurrency` stays at 1 by default
for the same reason: twelve conversations in flight can drain a balance before
the first report lands.

`--model` repeats, and `--tiers` is shorthand for the default and the cheap
model, so one command scores the realistic set on both and prints a comparison
table under the two reports. `--byo` runs the connector surfaces only, which is
what a client's chatbot sees; run it alongside the default mode and report both.

`--id` picks items by name and `--repeat` runs each one several times, which is
how a prompt change is measured on the handful of items that carry the variance
before it is confirmed on the whole set. `--prompt` and `--no-enforce-check`
are the harness variants under test.
"""

from __future__ import annotations

from pathlib import Path

import typer

from understory.cli import app, tenant_option

harness_help = "Harness: ask one question or run a tenant's golden set."


@app.command()
def ask(
    question: str = typer.Argument(..., help="The question to ask."),
    tenant: Path = tenant_option(),
    model: str = typer.Option(
        None,
        "--model",
        "-m",
        help="OpenRouter model id; anthropic/... direct with ANTHROPIC_API_KEY.",
    ),
    answer: list[str] = typer.Option(
        None,
        "--answer",
        "-a",
        help="Clarification answer as trap=choice. Repeatable.",
    ),
    trace: bool = typer.Option(True, help="Print the tool trace."),
) -> None:
    """Ask one question through the harness agent."""
    from understory.harness.agent import DEFAULT_MODEL, run_question
    from understory.server.service import Service
    from understory.tenant import load_tenant

    cfg = load_tenant(tenant)
    answers = _parse_answers(answer)
    service = Service(cfg)
    try:
        turn = run_question(
            service,
            question,
            model=model or DEFAULT_MODEL,
            session_key="cli",
            clarification_answers=answers or None,
        )
    finally:
        service.close()

    if trace:
        typer.echo(f"--- {cfg.display_name} / {model or DEFAULT_MODEL}")
        for call in turn.tool_calls:
            args = ", ".join(f"{k}={v}" for k, v in call.args.items())
            typer.echo(f"  {call.name}({args}) -> {call.status}")
        for c in turn.clarifications:
            typer.echo(f"  asked {c.trap}: {', '.join(c.options)}")
        if turn.log_answer is not None:
            unsourced = [n.number for n in turn.log_answer.unsourced]
            typer.echo(f"  log_answer: {turn.log_answer.status} unsourced={unsourced}")
        if turn.usage:
            typer.echo(f"  usage: {_usage_line(turn.usage)}")
        typer.echo("---")
    if turn.error:
        typer.echo(f"error: {turn.error}")
        raise typer.Exit(1)
    typer.echo(turn.answer)


@app.command("eval")
def eval_command(
    tenant: Path = tenant_option(),
    model: list[str] = typer.Option(
        None,
        "--model",
        "-m",
        help="OpenRouter model id; anthropic/... direct with ANTHROPIC_API_KEY. Repeatable.",
    ),
    tiers: bool = typer.Option(
        False, "--tiers", help="Score on the default model and the cheap one, then compare."
    ),
    byo: bool = typer.Option(
        False,
        "--byo",
        help="Connector surfaces only: instructions, tool descriptions, get_context.",
    ),
    deterministic: bool = typer.Option(
        False, "--deterministic", help="Run the specs through the service with no model."
    ),
    golden_set: str = typer.Option(
        "trap",
        "--set",
        "-s",
        help="Which golden set: 'trap' (questions.yml), 'realistic' or 'multiturn'.",
    ),
    limit: int = typer.Option(0, "--limit", "-n", help="Only the first N items. 0 means all."),
    ids: list[str] = typer.Option(None, "--id", help="Only these item ids. Repeatable."),
    repeat: int = typer.Option(1, "--repeat", "-r", help="Run each item this many times."),
    prompt: str = typer.Option(
        "harness", "--prompt", help="Harness system prompt: 'harness' or 'lean'."
    ),
    enforce_check: bool = typer.Option(
        True,
        "--enforce-check/--no-enforce-check",
        help="Run the closing check on the reply when the model did not. Off in BYO mode.",
    ),
    spec_disclosures: str = typer.Option(
        None,
        "--spec-disclosures",
        help="Override the tenant's checks.spec_disclosures: 'off', 'on', or 'both' to run "
        "every model twice and compare.",
    ),
    concurrency: int = typer.Option(
        1, "--concurrency", "-c", help="Items in flight at once. Keep it at 1 to watch the spend."
    ),
    budget_per_item: float = typer.Option(
        None,
        "--budget-per-item",
        help="USD to budget per item when checking the key's remaining credit.",
    ),
    force: bool = typer.Option(False, "--force", help="Start even when the credit looks short."),
    write: bool = typer.Option(True, help="Write the JSON report under <tenant>/.evals/."),
    oracle: bool = typer.Option(
        True,
        "--oracle/--no-oracle",
        help="Also check the items against the raw-table oracle, when the warehouse has one.",
    ),
) -> None:
    """Run a tenant's golden set and print the summary."""
    from understory.harness.agent import DEFAULT_MODEL, TIERS
    from understory.harness.deterministic import run_deterministic
    from understory.harness.evals import (
        BUDGET_PER_ITEM,
        BudgetError,
        EvalReport,
        compare,
        compare_replay,
        run_evals,
        write_report,
    )
    from understory.harness.golden import load_golden, split_open
    from understory.server.service import Service
    from understory.tenant import load_tenant

    cfg = load_tenant(tenant)
    path = cfg.golden_set_path(golden_set)
    items, open_gaps = split_open(load_golden(path))
    if open_gaps:
        typer.echo(
            f"{cfg.name}: {_open_gaps(open_gaps)}, not scored: "
            + ", ".join(i.id for i in open_gaps)
        )
    if not items:
        typer.echo(f"{cfg.name}: no golden questions to score at {path}")
        raise typer.Exit(0 if open_gaps else 1)
    if ids:
        known = {i.id for i in items}
        missing = [i for i in ids if i not in known]
        if missing:
            typer.echo(f"{cfg.name}: no such items: {missing}")
            raise typer.Exit(1)
        items = [i for i in items if i.id in set(ids)]
    if limit:
        items = items[:limit]
    models = list(TIERS) if tiers else (model or [DEFAULT_MODEL])
    arms = _spec_arms(spec_disclosures, cfg.checks.spec_disclosures)

    reports: list[EvalReport] = []
    service = Service(cfg)
    try:
        for arm in arms:
            # The service reads the switch on every query, so one service runs both arms.
            cfg.checks.spec_disclosures = arm
            if deterministic:
                reports.append(run_deterministic(service, items))
                continue
            for name in models:
                reports.append(
                    run_evals(
                        service,
                        items,
                        model=name,
                        concurrency=concurrency,
                        budget_per_item=(
                            budget_per_item if budget_per_item is not None else BUDGET_PER_ITEM
                        ),
                        force=force,
                        echo=typer.echo,
                        byo=byo,
                        prompt=prompt,
                        enforce_check=enforce_check and not byo,
                        repeat=repeat,
                    )
                )
        if oracle:
            from understory.oracle.check import check_items

            checked = check_items(service, items)
            if checked.vertical is not None:
                for report in reports:
                    report.oracle = checked
    except BudgetError as e:
        typer.echo(f"refusing to start: {e}")
        raise typer.Exit(2) from e
    finally:
        service.close()

    for report in reports:
        typer.echo(report.markdown())
        if write:
            path = write_report(report, cfg.root, golden_set)
            typer.echo(f"report: {path}")
    if len(reports) > 1:
        typer.echo(compare(reports))
        if not deterministic:
            typer.echo(compare_replay(reports))
    if any(report.summary()["failures"] for report in reports):
        raise typer.Exit(1)


@app.command("draft-realistic")
def draft_realistic_command(
    tenant: Path = tenant_option(),
    out: Path = typer.Option(
        None, "--out", "-o", help="Where to write. Default golden/realistic.yml."
    ),
    quiet: int = typer.Option(6, "--quiet", help="How many quiet-month items to pad with."),
    overwrite: bool = typer.Option(False, "--overwrite", help="Replace an existing file."),
) -> None:
    """Draft a realistic set from the warehouse's seeded ground truth. No model, no numbers."""
    from understory.harness.realistic import (
        data_window,
        draft_realistic,
        read_ground_truth,
        write_items,
    )
    from understory.server.service import Service
    from understory.tenant import load_tenant

    cfg = load_tenant(tenant)
    target = out or cfg.realistic_path
    if target.exists() and not overwrite:
        typer.echo(f"{target} exists; pass --overwrite to replace it")
        raise typer.Exit(1)
    service = Service(cfg)
    try:
        events = read_ground_truth(service.warehouse)
        if not events:
            typer.echo(f"{cfg.name}: no ground truth in the warehouse; nothing to draft from")
            raise typer.Exit(1)
        window = data_window(service.catalog, service.warehouse)
        items = draft_realistic(service.catalog, events, window=window, quiet_items=quiet)
    finally:
        service.close()
    header = (
        f"{cfg.display_name} realistic set, drafted from meta.ground_truth.\n"
        "Wording is a template until someone rewrites it. Run `understory fill` to\n"
        "snapshot the numbers, then hand-check them and set verified where you did."
    )
    write_items(target, items, header=header)
    rate = sum(1 for e in events if e.kind == "rate")
    typer.echo(f"{cfg.name}: {len(items)} items from {rate} rate events -> {target}")


@app.command("draft-golden")
def draft_golden_command(
    tenant: Path = tenant_option(),
    out: Path = typer.Option(
        None, "--out", "-o", help="Where to write. Default golden/questions.yml."
    ),
    append: bool = typer.Option(
        False, "--append", help="Add items with new ids to an existing file; keep the rest."
    ),
    overwrite: bool = typer.Option(False, "--overwrite", help="Replace an existing file."),
    by_dimension: bool = typer.Option(
        True, help="Also draft one item per metric grouped by its first categorical dimension."
    ),
) -> None:
    """Draft a trap set from the catalog and the traps registry. No model, no numbers."""
    from understory.harness.authoring import append_items, draft_golden
    from understory.harness.realistic import data_window, write_items
    from understory.server.service import Service
    from understory.tenant import load_tenant

    cfg = load_tenant(tenant)
    target = out or cfg.golden_path
    if target.exists() and not (append or overwrite):
        typer.echo(f"{target} exists; pass --append to add to it or --overwrite to replace it")
        raise typer.Exit(1)
    service = Service(cfg)
    try:
        window = data_window(service.catalog, service.warehouse)
        items = draft_golden(
            service.catalog, service.registry, window=window, by_dimension=by_dimension
        )
    finally:
        service.close()
    if target.exists() and append:
        added = append_items(target, items)
        typer.echo(f"{cfg.name}: {len(added)} of {len(items)} drafted items were new -> {target}")
        return
    header = (
        f"{cfg.display_name} trap set, drafted from the catalog and the traps registry.\n"
        "Wording is a template until someone rewrites it. Run `understory fill` to\n"
        "snapshot the numbers, then `understory verify` on the ones a person checked."
    )
    write_items(target, items, header=header)
    catalog = sum(1 for i in items if i.kind == "catalog")
    typer.echo(f"{cfg.name}: {len(items)} items ({catalog} from the catalog) -> {target}")


@app.command("promote-gaps")
def promote_gaps_command(
    tenant: Path = tenant_option(),
    golden_set: str = typer.Option("realistic", "--set", "-s", help="'realistic' or 'trap'."),
    relation: str = typer.Option(
        None,
        "--relation",
        help="Where the backlog mart lives, e.g. analytics_understory.mart_semantic_backlog.",
    ),
    db: Path = typer.Option(
        None,
        "--db",
        help="Read the mart from this DuckDB file (a local dbt_understory build) "
        "instead of the tenant's warehouse.",
    ),
    min_users: int = typer.Option(1, "--min-users", help="Skip gaps fewer people hit."),
    min_occurrences: int = typer.Option(1, "--min-occurrences", help="Skip rarer gaps."),
    limit: int = typer.Option(0, "--limit", "-n", help="Only the top N gaps. 0 means all."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the items; write nothing."),
) -> None:
    """Draft an open golden item for each gap in mart_semantic_backlog."""
    from understory.harness.authoring import append_items
    from understory.harness.gaps import BACKLOG_RELATION, draft_from_backlog, read_backlog
    from understory.harness.realistic import dump_items, write_items
    from understory.tenant import DuckDBConfig, load_tenant
    from understory.warehouse import make_warehouse

    cfg = load_tenant(tenant)
    target = cfg.golden_set_path(golden_set)
    source = DuckDBConfig(path=str(db)) if db else cfg.warehouse
    warehouse = make_warehouse(source, timeout_s=cfg.limits.timeout_s)
    try:
        rows = read_backlog(warehouse, cfg.name, relation=relation or BACKLOG_RELATION)
    finally:
        close = getattr(warehouse, "close", None)
        if close:
            close()
    items = draft_from_backlog(
        rows, min_users=min_users, min_occurrences=min_occurrences, limit=limit
    )
    typer.echo(f"{cfg.name}: {len(rows)} gaps in the backlog, {len(items)} past the thresholds")
    if dry_run or not items:
        if items:
            typer.echo(dump_items(items).split("questions:\n", 1)[1])
        return
    if target.exists():
        added = append_items(target, items)
    else:
        header = (
            f"{cfg.display_name} {golden_set} set. Gap items come from the backlog and\n"
            "stay open until someone builds the metric and adds a spec."
        )
        write_items(target, items, header=header)
        added = items
    typer.echo(f"{len(added)} new, {len(items) - len(added)} already there -> {target}")
    for item in added:
        typer.echo(f"  {item.id}: {item.question}")


@app.command("oracle")
def oracle_command(
    tenant: Path = tenant_option(),
    golden_set: str = typer.Option(
        "all", "--set", "-s", help="'trap', 'realistic', 'multiturn', or 'all' that exist."
    ),
    mark: bool = typer.Option(
        False,
        "--mark",
        help="Set verified on the items the oracle agrees with, and clear it on items "
        "it verified before and no longer agrees with.",
    ),
    strict: bool = typer.Option(
        False, "--strict", help="Exit 1 when an item the oracle verified no longer agrees."
    ),
) -> None:
    """Check golden numbers against raw tables, without dbt or MetricFlow."""
    from understory.harness.authoring import set_verified
    from understory.harness.golden import load_golden, split_open
    from understory.oracle.check import check_items
    from understory.server.service import Service
    from understory.tenant import load_tenant

    cfg = load_tenant(tenant)
    names = ["trap", "realistic", "multiturn"] if golden_set == "all" else [golden_set]
    paths = {n: cfg.golden_set_path(n) for n in names}
    if golden_set != "all" and not paths[golden_set].exists():
        typer.echo(f"{cfg.name}: no golden set at {paths[golden_set]}")
        raise typer.Exit(1)

    broken: list[str] = []
    service = Service(cfg)
    try:
        for name, path in paths.items():
            if not path.exists():
                continue
            items, _ = split_open(load_golden(path))
            report = check_items(service, items)
            if report.vertical is None:
                typer.echo(f"{cfg.name}: the oracle has no reference for this warehouse")
                raise typer.Exit(1)
            typer.echo(report.markdown().replace(" - oracle - ", f" - {name} - oracle - ", 1))
            by_oracle = {i.id for i in items if i.verified_by == "oracle"}
            lost = [c.id for c in report.items if c.id in by_oracle and not c.verifiable]
            broken += [f"{name}/{i}" for i in lost]
            if mark:
                # A person's verification is never touched.
                new = [c.id for c in report.items if c.verifiable and not c.verified]
                if new:
                    set_verified(path, new, by="oracle")
                if lost:
                    set_verified(path, lost, value=False)
                typer.echo(f"marked {len(new)} verified, cleared {len(lost)} -> {path}")
            typer.echo("")
    finally:
        service.close()
    if broken:
        typer.echo(f"verified by the oracle and no longer agreeing: {', '.join(broken)}")
        if strict:
            raise typer.Exit(1)


@app.command("verify")
def verify_command(
    tenant: Path = tenant_option(),
    ids: list[str] = typer.Argument(None, help="Item ids to mark. None with --list to review."),
    golden_set: str = typer.Option("trap", "--set", "-s", help="'trap' or 'realistic'."),
    clear: bool = typer.Option(False, "--clear", help="Clear the flag instead of setting it."),
    list_items: bool = typer.Option(
        False, "--list", help="Print the unverified items with their numbers, and stop."
    ),
) -> None:
    """Mark snapshots a person has checked against a known report."""
    from understory.harness.authoring import set_verified
    from understory.harness.golden import load_golden
    from understory.tenant import load_tenant

    cfg = load_tenant(tenant)
    path = cfg.golden_set_path(golden_set)
    items = load_golden(path)
    if list_items or not ids:
        pending = [i for i in items if not i.verified and i.expected.numbers]
        done = sum(1 for i in items if i.verified)
        typer.echo(
            f"{cfg.name} {golden_set}: {done} verified, {len(pending)} with numbers to check"
        )
        for i in pending:
            typer.echo(f"  {i.id}: {i.question}")
            typer.echo(f"      {i.expected.metrics or ''} {i.expected.numbers}")
        if not ids:
            return
    known = {i.id for i in items}
    unknown = [i for i in ids if i not in known]
    if unknown:
        typer.echo(f"no such items: {unknown}")
        raise typer.Exit(1)
    found = set_verified(path, ids, value=not clear)
    typer.echo(f"{'cleared' if clear else 'verified'} {len(found)}: {', '.join(found)} -> {path}")


@app.command("fill")
def fill_command(
    tenant: Path = tenant_option(),
    golden_set: str = typer.Option(
        "realistic", "--set", "-s", help="'trap', 'realistic' or 'multiturn'."
    ),
    write: bool = typer.Option(True, help="Write the statuses and numbers back into the file."),
) -> None:
    """Run every spec through the service once and record what it returned."""
    from understory.harness.golden import load_golden, split_open
    from understory.harness.realistic import fill_numbers, patch_expected
    from understory.server.service import Service
    from understory.tenant import load_tenant

    cfg = load_tenant(tenant)
    path = cfg.golden_set_path(golden_set)
    items, open_gaps = split_open(load_golden(path))
    if open_gaps:
        typer.echo(f"skipping {_open_gaps(open_gaps)}: " + ", ".join(i.id for i in open_gaps))
    if not items:
        typer.echo(f"{cfg.name}: nothing at {path}")
        raise typer.Exit(1)
    service = Service(cfg)
    try:
        observations = fill_numbers(service, items)
    finally:
        service.close()
    by_id = {item.id: item for item in items}
    for obs in observations:
        mark = "MISMATCH " if obs.mismatch else ""
        typer.echo(f"{obs.id}: {mark}{obs.status} {obs.metrics or ''} {obs.numbers or ''}")
        for text in obs.disclosures:
            typer.echo(f"    ~ {text[:200]}")
        if obs.clarifications:
            typer.echo(f"    ? {obs.clarifications}")
        if obs.error:
            typer.echo(f"    ! {obs.error[:200]}")
        if obs.mismatch and not obs.error:
            typer.echo(f"    expected {by_id[obs.id].expected.status}; left unfilled")
    if write:
        patch_expected(path, items)
        typer.echo(f"wrote {path}")
    mismatched = [o.id for o in observations if o.mismatch]
    if mismatched:
        typer.echo(f"{len(mismatched)} items did not do what they expect: {mismatched}")
        raise typer.Exit(1)


def _spec_arms(choice: str | None, tenant_default: bool) -> list[bool]:
    """The spec-disclosure settings to run, in order. None keeps the tenant's own."""
    if choice is None:
        return [tenant_default]
    arms = {"off": [False], "on": [True], "both": [False, True]}.get(choice.strip().lower())
    if arms is None:
        raise typer.BadParameter(f"--spec-disclosures must be off, on or both, got {choice!r}")
    return arms


def _open_gaps(items: list) -> str:
    return f"{len(items)} open {'gap' if len(items) == 1 else 'gaps'}"


def _usage_line(usage: dict[str, float]) -> str:
    """One line of tokens and money, cache reads included so caching is visible."""
    parts = [
        f"in={int(usage.get('input_tokens', 0)):,}",
        f"out={int(usage.get('output_tokens', 0)):,}",
        f"cache_read={int(usage.get('cache_read_tokens', 0)):,}",
        f"cache_write={int(usage.get('cache_write_tokens', 0)):,}",
        f"requests={int(usage.get('requests', 0))}",
    ]
    cost = usage.get("cost")
    if cost:
        parts.append(f"cost=${cost:.5f} ({cost * 100:.2f}c)")
    return " ".join(parts)


def _parse_answers(pairs: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in pairs or []:
        trap, sep, choice = pair.partition("=")
        if not sep:
            raise typer.BadParameter(f"--answer must be trap=choice, got {pair!r}")
        out[trap.strip()] = choice.strip()
    return out
