"""
Minimal async client for the Gemini Decisions API (gemini-decision-1).

The Decisions API answers typed questions (``noul`` yes/no, ``choice`` and
``score``) over a shared input in a single forward pass and returns calibrated
probabilities instead of generated text.

Docs: https://aistudio.google.com/docs/decisions-api

The REST endpoint is called directly with ``httpx`` (already a dependency of
``openai``) so the project does not need ``google-genai>=3.2``. The API has no
Batch API support, so "batching" here means firing many independent requests
concurrently, bounded by a semaphore.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

import httpx
from dotenv import load_dotenv

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_MODEL = "gemini-decision-1"
RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class DecisionsAPIError(RuntimeError):
    """Raised when the Decisions API returns a non-retryable error."""

    def __init__(self, status_code: int, message: str, code: str | None = None):
        self.status_code = status_code
        self.code = code
        super().__init__(f"Decisions API error {status_code} ({code}): {message}")


@dataclass
class DecisionsConfig:
    """Configuration for the Decisions API, read from environment variables."""

    api_key: str = ""
    model: str = DEFAULT_MODEL
    base_url: str = DEFAULT_BASE_URL
    concurrency: int = 32
    timeout_s: float = 30.0
    max_retries: int = 3

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    @classmethod
    def from_env(cls) -> "DecisionsConfig":
        load_dotenv(override=True)
        return cls(
            api_key=os.getenv("DECISIONS_API_KEY") or os.getenv("GEMINI_API_KEY", ""),
            model=os.getenv("DECISIONS_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL,
            base_url=(os.getenv("DECISIONS_BASE_URL") or DEFAULT_BASE_URL).rstrip("/"),
            concurrency=int(os.getenv("DECISIONS_CONCURRENCY", "32")),
            timeout_s=float(os.getenv("DECISIONS_TIMEOUT_S", "30")),
            max_retries=int(os.getenv("DECISIONS_MAX_RETRIES", "3")),
        )


@dataclass
class DecisionRequest:
    """One Decisions API call: shared input + map of questions."""

    input: Any  # str | content block | list of content blocks
    questions: Dict[str, Dict[str, Any]]


@dataclass
class DecisionResult:
    """Answers for one request, or the error that prevented them."""

    answers: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    usage: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.error is None


class DecisionsClient:
    """Async Decisions API client with bounded concurrency and retries."""

    def __init__(
        self,
        config: Optional[DecisionsConfig] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        self.config = config or DecisionsConfig.from_env()
        self._transport = transport  # injectable for tests

    def _payload(self, request: DecisionRequest) -> Dict[str, Any]:
        return {
            "model": self.config.model,
            "input": request.input,
            "questions": request.questions,
        }

    async def _post(
        self, http: httpx.AsyncClient, request: DecisionRequest
    ) -> DecisionResult:
        url = f"{self.config.base_url}/decisions"
        headers = {
            "x-goog-api-key": self.config.api_key,
            "Content-Type": "application/json",
        }
        payload = self._payload(request)

        for attempt in range(self.config.max_retries + 1):
            try:
                response = await http.post(url, json=payload, headers=headers)
            except httpx.HTTPError as exc:
                if attempt >= self.config.max_retries:
                    return DecisionResult(error=f"transport error: {exc}")
                await asyncio.sleep(_backoff(attempt))
                continue

            if response.status_code == 200:
                data = response.json()
                return DecisionResult(
                    answers=data.get("answers", {}) or {},
                    usage=data.get("usage", {}) or {},
                )

            if (
                response.status_code in RETRYABLE_STATUS
                and attempt < self.config.max_retries
            ):
                await asyncio.sleep(_backoff(attempt))
                continue

            message, code = _parse_error(response)
            return DecisionResult(
                error=str(DecisionsAPIError(response.status_code, message, code))
            )

        return DecisionResult(error="exhausted retries")  # pragma: no cover

    async def decide(self, request: DecisionRequest) -> DecisionResult:
        """Run a single decision request."""
        return (await self.decide_many([request]))[0]

    async def decide_many(
        self, requests: Sequence[DecisionRequest]
    ) -> List[DecisionResult]:
        """Run many independent decision requests concurrently.

        Results are returned in the same order as ``requests``. Failures are
        captured per request (``DecisionResult.error``) so one bad job never
        sinks the whole batch.
        """
        if not requests:
            return []
        if not self.config.enabled:
            return [
                DecisionResult(error="DECISIONS_API_KEY / GEMINI_API_KEY not set")
                for _ in requests
            ]

        semaphore = asyncio.Semaphore(max(1, self.config.concurrency))
        limits = httpx.Limits(max_connections=max(1, self.config.concurrency))

        async with httpx.AsyncClient(
            timeout=self.config.timeout_s, limits=limits, transport=self._transport
        ) as http:

            async def run(req: DecisionRequest) -> DecisionResult:
                async with semaphore:
                    try:
                        return await self._post(http, req)
                    except Exception as exc:  # defensive: never raise from batch
                        logger.exception("Decisions request failed")
                        return DecisionResult(error=str(exc))

            return list(await asyncio.gather(*(run(r) for r in requests)))


def _backoff(attempt: int) -> float:
    return min(8.0, 0.5 * (2**attempt)) + random.uniform(0, 0.25)


def _parse_error(response: httpx.Response) -> tuple[str, str | None]:
    try:
        err = response.json().get("error", {})
        return str(err.get("message", response.text)), err.get("code")
    except Exception:
        return response.text[:500], None
