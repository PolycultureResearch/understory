"""Which session a request gets: never one another caller could share."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from understory.server import mcp as server_mcp
from understory.server.mcp import LOCAL_SESSION, _session
from understory.server.session import SessionStore, review_answer
from understory.types import Column, Result


@pytest.fixture
def service():
    return SimpleNamespace(
        sessions=SessionStore(),
        tenant=SimpleNamespace(log=SimpleNamespace(user_hash_secret="s3cret")),
    )


@pytest.fixture
def signed_in(monkeypatch):
    def as_subject(subject: str | None) -> None:
        monkeypatch.setattr(server_mcp, "current_subject", lambda: subject)

    as_subject(None)
    return as_subject


def ctx(headers: dict[str, str] | None) -> SimpleNamespace:
    return SimpleNamespace(headers=headers)


def _a_result(value: float) -> Result:
    return Result(columns=[Column(name="net_revenue", type="number")], rows=[[value]], row_count=1)


def test_stdio_has_one_session_per_process(service, signed_in):
    first = _session(service, ctx(None))
    assert first.key == LOCAL_SESSION
    assert _session(service, ctx(None)) is first


def test_http_sessions_follow_the_header(service, signed_in):
    a = _session(service, ctx({"mcp-session-id": "aaa"}))
    b = _session(service, ctx({"mcp-session-id": "bbb"}))
    assert a is not b
    assert _session(service, ctx({"mcp-session-id": "aaa"})) is a
    assert _session(service, ctx({"Mcp-Session-Id": "aaa"})) is a


def test_http_sessions_are_per_subject_too(service, signed_in):
    signed_in("ana")
    ana = _session(service, ctx({"mcp-session-id": "aaa"}))
    signed_in("ben")
    ben = _session(service, ctx({"mcp-session-id": "aaa"}))
    assert ana is not ben
    assert ana.user_hash and ben.user_hash and ana.user_hash != ben.user_hash


def test_http_without_a_session_id_is_per_subject_when_signed_in(service, signed_in):
    signed_in("ana")
    ana = _session(service, ctx({}))
    assert _session(service, ctx({})) is ana
    signed_in("ben")
    assert _session(service, ctx({})) is not ana


def test_http_without_a_session_id_or_a_subject_is_never_shared(service, signed_in):
    one = _session(service, ctx({}))
    two = _session(service, ctx({}))
    assert one is not two
    assert one.session_id != two.session_id
    assert one.key != LOCAL_SESSION and two.key != LOCAL_SESSION
    assert len(service.sessions) == 0, "a request-only session is not stored"


def test_one_callers_result_cannot_source_anothers_draft(service, signed_in):
    """The grill's case: with the shared key this draft passed the check."""
    theirs = _session(service, ctx({}))
    theirs.remember("query_metrics", _a_result(1043396.05), ["net_revenue"])
    mine = _session(service, ctx({}))
    review = review_answer("Net revenue was 1,043,396.05.", mine)
    assert review.status == "no_results_in_session"
    # Same two calls over stdio are one conversation, and the number is sourced.
    local = _session(service, ctx(None))
    local.remember("query_metrics", _a_result(1043396.05), ["net_revenue"])
    assert (
        review_answer("Net revenue was 1,043,396.05.", _session(service, ctx(None))).status
        == "pass"
    )


def test_the_operator_is_warned_once(service, signed_in, caplog, monkeypatch):
    monkeypatch.setattr(server_mcp, "_warned_no_session_id", False)
    with caplog.at_level(logging.WARNING, logger=server_mcp.__name__):
        _session(service, ctx({}))
        _session(service, ctx({}))
        _session(service, ctx({"mcp-session-id": "aaa"}))
    warnings = [r for r in caplog.records if "Mcp-Session-Id" in r.getMessage()]
    assert len(warnings) == 1
