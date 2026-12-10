"""
Job scoring and tagging with the Gemini Decisions API, plus the routing logic
that decides which jobs must be re-scored by the generative LLM.

The idea mirrors speculative decoding: a fast, cheap "draft" model
(gemini-decision-1) scores every job, and only the jobs whose outcome is
uncertain relative to the save threshold are "verified" by the slower LLM.

Each job costs exactly one Decisions API request. The resume + job posting is
the shared input and the following questions run in parallel against it:

* ``fit``             - ``score`` question with 11 levels (0..10), mirroring
                        the LLM scoring rubric.
* ``dq_<name>``       - ``noul`` disqualifier checks (internship / seniority /
                        language / degree), composed in code to cap the score.
* ``tag_<name>``      - ``choice`` / ``noul`` tag questions about the posting.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from modules.decisions_client import DecisionRequest, DecisionResult

logger = logging.getLogger(__name__)

DECISIONS_CONFIG_FILE = "config/decisions.json"
DECISIONS_CONFIG_EXAMPLE_FILE = f"{DECISIONS_CONFIG_FILE}.example"

FIT_KEY = "fit"
DQ_PREFIX = "dq_"
TAG_PREFIX = "tag_"

DEFAULT_CASCADE = {
    "uncertain_low": 0.2,
    "uncertain_high": 0.8,
    "disqualifier_cap_at": 0.8,
    "disqualifier_ambiguous_low": 0.35,
    "disqualified_max_score": 2,
    "min_tag_confidence": 0.6,
    "max_description_chars": 20000,
}


# ============= Config =============


def load_decisions_config(path: Optional[str] = None) -> Dict[str, Any]:
    """Load the user config, falling back to the tracked example file."""
    candidates = (
        [path] if path else [DECISIONS_CONFIG_FILE, DECISIONS_CONFIG_EXAMPLE_FILE]
    )
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            try:
                cfg = json.loads(Path(candidate).read_text(encoding="utf-8"))
                cfg["cascade"] = {**DEFAULT_CASCADE, **cfg.get("cascade", {})}
                return cfg
            except json.JSONDecodeError as exc:
                logger.error(f"Invalid JSON in {candidate}: {exc}")
    raise FileNotFoundError(
        f"No Decisions API config found ({DECISIONS_CONFIG_FILE} or "
        f"{DECISIONS_CONFIG_EXAMPLE_FILE})"
    )


def _public_items(section: Dict[str, Any]) -> Dict[str, Any]:
    """Drop ``_comment``-style keys from a config section."""
    return {k: v for k, v in (section or {}).items() if not k.startswith("_")}


# ============= Request building =============


def _safe(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value)
    return default if text.lower() in ("nan", "none", "nat") else text


def build_job_input(
    job_data: Dict[str, Any], resume: str, max_description_chars: int
) -> List[Dict[str, str]]:
    """Shared input: resume + job posting as separate, labelled text blocks."""
    description = _safe(job_data.get("description"), "No description available")
    posting = (
        f"Title: {_safe(job_data.get('title'), 'Unknown')}\n"
        f"Company: {_safe(job_data.get('company'), 'Unknown')}\n"
        f"Location: {_safe(job_data.get('location'), 'Not specified')}\n"
        f"Listed as remote: {_safe(job_data.get('is_remote'), 'unknown')}\n"
        f"Listed job type: {_safe(job_data.get('job_type'), 'unknown')}\n"
        f"Description:\n{description[:max_description_chars]}"
    )
    return [
        {"type": "text", "text": f"CANDIDATE RESUME:\n{resume.strip()}\n\n"},
        {"type": "text", "text": f"JOB POSTING:\n{posting}"},
    ]


def build_questions(
    cfg: Dict[str, Any], include_scoring: bool = True
) -> Dict[str, Any]:
    """Translate the config file into a Decisions API ``questions`` map."""
    questions: Dict[str, Any] = {}

    if include_scoring:
        scoring = cfg["scoring"]
        questions[FIT_KEY] = {
            "type": "score",
            "instructions": scoring["instructions"],
            "criteria": list(scoring["levels"]),
        }
        for name, spec in _public_items(cfg.get("disqualifiers", {})).items():
            q: Dict[str, Any] = {"type": "noul", "instructions": spec["instructions"]}
            if spec.get("criteria"):
                q["criteria"] = spec["criteria"]
            questions[f"{DQ_PREFIX}{name}"] = q

    for name, spec in _public_items(cfg.get("tags", {})).items():
        qtype = spec.get("type", "choice")
        q = {"type": qtype, "instructions": spec["instructions"]}
        if qtype == "choice":
            q["criteria"] = spec["options"]
        elif spec.get("criteria"):
            q["criteria"] = spec["criteria"]
        questions[f"{TAG_PREFIX}{name}"] = q

    return questions


def build_decision_request(
    job_data: Dict[str, Any], resume: str, cfg: Dict[str, Any]
) -> DecisionRequest:
    return DecisionRequest(
        input=build_job_input(
            job_data, resume, int(cfg["cascade"]["max_description_chars"])
        ),
        questions=build_questions(cfg),
    )


# ============= Interpretation & routing =============


@dataclass
class DecisionOutcome:
    """Interpreted Decisions API answers for one job."""

    expected_score: Optional[float] = None
    p_pass: Optional[float] = None
    level_probs: Dict[int, float] = field(default_factory=dict)
    disqualifiers: Dict[str, float] = field(default_factory=dict)
    capped: bool = False
    tags: Dict[str, Any] = field(default_factory=dict)
    tag_confidence: Dict[str, float] = field(default_factory=dict)
    final_score: Optional[int] = None
    needs_llm: bool = False
    escalation_reason: Optional[str] = None
    reasoning: str = ""
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def extract_tags(
    answers: Dict[str, Dict[str, Any]], cfg: Dict[str, Any]
) -> tuple[Dict[str, Any], Dict[str, float]]:
    """Pull tag answers out of a response, nulling low-confidence ones."""
    min_conf = float(cfg["cascade"]["min_tag_confidence"])
    tags: Dict[str, Any] = {}
    confidence: Dict[str, float] = {}
    for name, spec in _public_items(cfg.get("tags", {})).items():
        answer = answers.get(f"{TAG_PREFIX}{name}")
        if not answer:
            continue
        conf = float(answer.get("confidence", 0.0))
        confidence[name] = round(conf, 3)
        if conf < min_conf:
            tags[name] = None
        elif spec.get("type", "choice") == "noul":
            tags[name] = float(answer.get("noul", 0.0)) >= 0.5
        else:
            tags[name] = answer.get("choice")
    return tags, confidence


def interpret_decision(
    result: DecisionResult,
    threshold: int,
    cfg: Dict[str, Any],
    allow_escalation: bool = True,
) -> DecisionOutcome:
    """Turn raw answers into a score and a route (accept / reject / LLM).

    ``threshold`` is the score the job must reach to be kept (``min_score``).
    The job is escalated to the LLM when:

    * the Decisions call failed;
    * P(score >= threshold) lies inside the uncertainty band; or
    * a disqualifier is ambiguous and the job could otherwise pass.
    """
    cascade = cfg["cascade"]
    outcome = DecisionOutcome()

    if not result.ok:
        outcome.error = result.error
        outcome.needs_llm = allow_escalation
        outcome.escalation_reason = f"decisions_error: {result.error}"
        return outcome

    answers = result.answers
    outcome.tags, outcome.tag_confidence = extract_tags(answers, cfg)

    fit = answers.get(FIT_KEY)
    if not fit or "probabilities" not in fit:
        outcome.error = "missing fit answer"
        outcome.needs_llm = allow_escalation
        outcome.escalation_reason = "decisions_error: missing fit answer"
        return outcome

    probs = {int(k): float(v) for k, v in fit["probabilities"].items()}
    total = sum(probs.values()) or 1.0
    probs = {k: v / total for k, v in probs.items()}
    outcome.level_probs = probs
    expected = float(fit.get("score", sum(k * v for k, v in probs.items())))
    outcome.expected_score = round(expected, 3)

    outcome.disqualifiers = {
        key[len(DQ_PREFIX) :]: round(float(a.get("noul", 0.0)), 3)
        for key, a in answers.items()
        if key.startswith(DQ_PREFIX)
    }
    dq_name, dq_max = max(
        outcome.disqualifiers.items(), key=lambda kv: kv[1], default=(None, 0.0)
    )

    cap_at = float(cascade["disqualifier_cap_at"])
    ambiguous_low = float(cascade["disqualifier_ambiguous_low"])
    dq_max_score = int(cascade["disqualified_max_score"])
    low, high = float(cascade["uncertain_low"]), float(cascade["uncertain_high"])

    if dq_max >= cap_at:
        # Hard disqualifier: cap probability mass at the disqualified ceiling.
        outcome.capped = True
        capped_probs: Dict[int, float] = {}
        for level, p in probs.items():
            target = min(level, dq_max_score)
            capped_probs[target] = capped_probs.get(target, 0.0) + p
        probs = capped_probs
        expected = sum(k * v for k, v in probs.items())

    p_pass = sum(p for level, p in probs.items() if level >= threshold)
    outcome.p_pass = round(p_pass, 4)

    score = int(round(expected))
    if p_pass > high:
        score = max(score, threshold)
    elif p_pass < low:
        score = min(score, max(threshold - 1, 0))
    outcome.final_score = max(0, min(10, score))

    if allow_escalation and threshold > 0:
        if not outcome.capped and dq_max >= ambiguous_low and p_pass >= low:
            outcome.needs_llm = True
            outcome.escalation_reason = (
                f"ambiguous disqualifier {dq_name} (p={dq_max:.2f})"
            )
        elif low <= p_pass <= high:
            outcome.needs_llm = True
            outcome.escalation_reason = (
                f"near threshold: P(score>={threshold})={p_pass:.2f}"
            )

    outcome.reasoning = format_decision_reasoning(outcome, threshold)
    return outcome


def format_decision_reasoning(outcome: DecisionOutcome, threshold: int) -> str:
    """Human-readable explanation for jobs scored without the LLM."""
    top_levels = sorted(outcome.level_probs.items(), key=lambda kv: -kv[1])[:3]
    levels = ", ".join(f"{lvl} ({p:.0%})" for lvl, p in top_levels)
    flagged = [f"{k} ({p:.0%})" for k, p in outcome.disqualifiers.items() if p >= 0.35]
    lines = [
        f"[Gemini Decisions] Expected fit {outcome.expected_score:.1f}/10; "
        f"P(score >= {threshold}) = {outcome.p_pass:.0%}.",
        f"Most likely levels: {levels}.",
        "Disqualifier flags: " + (", ".join(flagged) if flagged else "none") + ".",
    ]
    if outcome.capped:
        lines.append("Score capped by a disqualifier.")
    return "\n".join(lines)
