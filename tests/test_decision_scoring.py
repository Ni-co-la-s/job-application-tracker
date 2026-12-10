"""Tests for Decisions API scoring, routing and the cascade (no network)."""

import asyncio
import json

import httpx
import pytest

from modules import langgraph_pipeline as lp
from modules.decision_scoring import (
    build_decision_request,
    interpret_decision,
    load_decisions_config,
)
from modules.decisions_client import (
    DecisionResult,
    DecisionsClient,
    DecisionsConfig,
)

CFG = load_decisions_config("config/decisions.json.example")


def fit_answer(probs):
    probs = {str(k): v for k, v in probs.items()}
    score = sum(int(k) * v for k, v in probs.items())
    return {
        "type": "score",
        "score": score,
        "probabilities": probs,
        "confidence": max(probs.values()),
    }


def make_result(probs, dq=None, tags=None):
    answers = {"fit": fit_answer(probs)}
    for name in (
        "internship_mismatch",
        "seniority_mismatch",
        "language_barrier",
        "degree_mismatch",
    ):
        p = (dq or {}).get(name, 0.02)
        answers[f"dq_{name}"] = {"type": "noul", "noul": p, "confidence": max(p, 1 - p)}
    answers.update(tags or {})
    return DecisionResult(answers=answers, usage={"total_tokens": 1000})


# ---------- request building ----------


def test_request_has_one_question_per_check_and_valid_keys():
    req = build_decision_request(
        {"title": "ML Engineer", "company": "Acme", "description": "x" * 50},
        "My resume",
        CFG,
    )
    q = req.questions
    assert q["fit"]["type"] == "score" and len(q["fit"]["criteria"]) == 11
    assert {k for k in q if k.startswith("dq_")} == {
        "dq_internship_mismatch",
        "dq_seniority_mismatch",
        "dq_language_barrier",
        "dq_degree_mismatch",
    }
    assert q["tag_seniority"]["type"] == "choice"
    assert q["tag_mentions_salary"]["type"] == "noul"
    import re

    assert all(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", k) for k in q)
    assert not any(k.startswith("_") for k in q["tag_seniority"]["criteria"])
    assert req.input[0]["text"].startswith("CANDIDATE RESUME:")


# ---------- routing ----------


def test_confident_pass_is_accepted_without_llm():
    out = interpret_decision(make_result({7: 0.5, 8: 0.4, 5: 0.1}), 6, CFG)
    assert not out.needs_llm
    assert out.p_pass == pytest.approx(0.9)
    assert out.final_score >= 6


def test_confident_fail_is_rejected_without_llm():
    out = interpret_decision(make_result({2: 0.3, 3: 0.6, 6: 0.1}), 6, CFG)
    assert not out.needs_llm
    assert out.final_score < 6


def test_near_threshold_is_escalated():
    out = interpret_decision(make_result({5: 0.5, 6: 0.4, 7: 0.1}), 6, CFG)
    assert out.needs_llm
    assert "near threshold" in out.escalation_reason


def test_hard_disqualifier_caps_score_and_skips_llm():
    out = interpret_decision(
        make_result({8: 0.8, 9: 0.2}, dq={"seniority_mismatch": 0.93}), 6, CFG
    )
    assert out.capped and not out.needs_llm
    assert out.final_score <= 2


def test_ambiguous_disqualifier_on_passing_job_is_escalated():
    out = interpret_decision(
        make_result({8: 0.8, 9: 0.2}, dq={"language_barrier": 0.55}), 6, CFG
    )
    assert out.needs_llm
    assert "language_barrier" in out.escalation_reason


def test_no_threshold_means_no_escalation():
    out = interpret_decision(make_result({5: 0.5, 6: 0.5}), 0, CFG)
    assert not out.needs_llm


def test_decisions_error_falls_back_to_llm_or_errors_in_decisions_mode():
    err = DecisionResult(error="boom")
    assert interpret_decision(err, 6, CFG).needs_llm
    strict = interpret_decision(err, 6, CFG, allow_escalation=False)
    assert not strict.needs_llm and strict.final_score is None


def test_tags_low_confidence_are_nulled():
    tags = {
        "tag_seniority": {
            "type": "choice",
            "choice": "senior",
            "confidence": 0.9,
            "probabilities": {"senior": 0.9},
        },
        "tag_work_mode": {
            "type": "choice",
            "choice": "remote",
            "confidence": 0.4,
            "probabilities": {"remote": 0.4},
        },
        "tag_mentions_salary": {"type": "noul", "noul": 0.95, "confidence": 0.95},
    }
    out = interpret_decision(make_result({8: 1.0}, tags=tags), 6, CFG)
    assert out.tags["seniority"] == "senior"
    assert out.tags["work_mode"] is None
    assert out.tags["mentions_salary"] is True


# ---------- REST client ----------


def test_client_posts_payload_and_retries_429():
    calls = []

    def handler(request: httpx.Request):
        calls.append(json.loads(request.content))
        assert request.headers["x-goog-api-key"] == "k"
        assert request.url.path.endswith("/v1beta/decisions")
        if len(calls) == 1:
            return httpx.Response(429, json={"error": {"message": "slow down"}})
        return httpx.Response(
            200,
            json={
                "answers": {"fit": fit_answer({7: 1.0})},
                "usage": {"total_tokens": 5},
            },
        )

    client = DecisionsClient(
        DecisionsConfig(api_key="k", max_retries=2),
        transport=httpx.MockTransport(handler),
    )
    req = build_decision_request({"title": "t"}, "r", CFG)
    import modules.decisions_client as dc

    dc._backoff = lambda attempt: 0  # no sleeping in tests
    res = asyncio.run(client.decide(req))
    assert res.ok and res.answers["fit"]["score"] == 7
    assert calls[0]["model"] == "gemini-decision-1" and "questions" in calls[0]
    assert len(calls) == 2


def test_client_reports_non_retryable_error():
    transport = httpx.MockTransport(
        lambda r: httpx.Response(
            400, json={"error": {"code": "safety", "message": "blocked"}}
        )
    )
    client = DecisionsClient(DecisionsConfig(api_key="k"), transport=transport)
    res = asyncio.run(client.decide(build_decision_request({}, "r", CFG)))
    assert not res.ok and "safety" in res.error


# ---------- cascade ----------


class FakeClient:
    def __init__(self, results):
        self.results = results
        self.batch_sizes = []

    async def decide_many(self, requests):
        self.batch_sizes.append(len(requests))
        return self.results[: len(requests)]


def test_cascade_only_sends_uncertain_jobs_to_llm(tmp_path, monkeypatch):
    resume = tmp_path / "resume.txt"
    resume.write_text("resume")
    monkeypatch.setattr(lp, "RESUME_FILE", str(resume))

    llm_calls = []

    async def fake_job_scoring(state):
        llm_calls.append(state["job_data"]["title"])
        state["llm_score"] = 7
        state["llm_reasoning"] = "LLM says good"
        return state

    monkeypatch.setattr(lp, "job_scoring", fake_job_scoring)

    states = [
        lp.new_initial_state({"title": t}) for t in ("pass", "fail", "close", "err")
    ]
    client = FakeClient(
        [
            make_result({8: 0.9, 7: 0.1}),
            make_result({2: 0.9, 3: 0.1}),
            make_result({5: 0.5, 6: 0.5}),
            DecisionResult(error="timeout"),
        ]
    )
    stats = asyncio.run(
        lp.cascade_score(
            states,
            threshold=6,
            llm_concurrency=4,
            decisions_client=client,
            decisions_cfg=CFG,
        )
    )

    assert client.batch_sizes == [4]  # one Decisions batch for all jobs
    assert sorted(llm_calls) == ["close", "err"]  # one LLM batch for the rest
    assert stats["escalated"] == 2 and stats["decisions_errors"] == 1
    by_title = {s["job_data"]["title"]: s for s in states}
    assert by_title["pass"]["score_source"] == "decisions"
    assert by_title["pass"]["llm_score"] >= 6
    assert by_title["fail"]["llm_score"] < 6
    assert by_title["close"]["score_source"] == "llm"
    assert "Re-scored by LLM" in by_title["close"]["llm_reasoning"]


def test_migration_adds_decision_columns(tmp_path):
    from modules.database import JobDatabase

    db = JobDatabase(str(tmp_path / "jobs.db"))
    cols = {r[1] for r in db.conn.execute("PRAGMA table_info(jobs)")}
    assert {"tags", "score_source", "decision_score", "decision_p_pass"} <= cols


def test_process_batch_cascade_end_to_end(tmp_path, monkeypatch):
    """Prefilter graph -> one Decisions batch -> LLM for uncertain -> save."""
    from modules.database import JobDatabase

    resume = tmp_path / "resume.txt"
    resume.write_text("resume")
    db_path = str(tmp_path / "jobs.db")
    monkeypatch.setattr(lp, "RESUME_FILE", str(resume))
    monkeypatch.setattr(lp, "JOBS_DB", db_path)

    async def fake_extract(state):
        state["extracted_skills"] = ["python"]
        return state

    async def fake_match(state):
        heur = 0.0 if state["job_data"]["title"] == "heuristic_reject" else 1.0
        state["match_result"] = lp.SkillsMatch(
            matched=["python"], partial=[], missing=[]
        )
        state["heuristic_score"] = heur
        return state

    llm_calls = []

    async def fake_job_scoring(state):
        llm_calls.append(state["job_data"]["title"])
        state["llm_score"] = 8
        state["llm_reasoning"] = "verified"
        return state

    by_title = {
        "pass": make_result({8: 0.95, 7: 0.05}),
        "fail": make_result({1: 0.9, 2: 0.1}),
        "close": make_result({5: 0.5, 6: 0.5}),
    }

    class TitleClient:
        async def decide_many(self, requests):
            out = []
            for r in requests:
                title = r.input[1]["text"].split("Title: ")[1].split("\n")[0]
                out.append(by_title[title])
            return out

    monkeypatch.setattr(lp, "skills_extraction", fake_extract)
    monkeypatch.setattr(lp, "skills_matching", fake_match)
    monkeypatch.setattr(lp, "job_scoring", fake_job_scoring)
    monkeypatch.setattr(lp, "DecisionsClient", lambda: TitleClient())
    monkeypatch.setattr(lp, "load_decisions_config", lambda: CFG)

    jobs = [
        {
            "job_url": f"u{i}",
            "title": t,
            "company": f"c{i}",
            "description": f"{t} description {i} " * 20,
        }
        for i, t in enumerate(["pass", "heuristic_reject", "fail", "close"])
    ]
    pipeline = lp.LangGraphPipeline(scoring_mode="cascade")
    assert "job_scoring" not in pipeline.workflow.get_graph().nodes
    results = asyncio.run(pipeline.process_batch(jobs, min_score=6, batch_size=2))

    assert [r["status"] for r in results] == [
        "accepted",
        "rejected",
        "low_score",
        "accepted",
    ]
    assert [r["score_source"] for r in results] == [
        "decisions",
        None,
        "decisions",
        "llm",
    ]
    assert llm_calls == ["close"]

    rows = (
        JobDatabase(db_path)
        .conn.execute(
            "SELECT title, score_source, llm_score, tags FROM jobs ORDER BY title"
        )
        .fetchall()
    )
    assert [(r[0], r[1]) for r in rows] == [("close", "llm"), ("pass", "decisions")]
