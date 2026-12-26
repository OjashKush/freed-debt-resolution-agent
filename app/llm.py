"""OpenAI Responses API adapter with explicit live/offline modes and bounded retries."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field


class ConfigurationError(RuntimeError):
    pass


class ModelCallError(RuntimeError):
    pass


class IntakeSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intents: list[Literal["settlement", "consolidation", "general"]] = Field(min_length=1, max_length=3)
    risk_flags: list[Literal["distress_or_harassment", "guarantee_request"]] = Field(max_length=2)
    income_amount: str | None = None
    income_evidence: str | None = None
    evidence_event_ids: list[str] = Field(max_length=20)


class MessengerSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: str = Field(min_length=1, max_length=2000)


@dataclass(frozen=True)
class RuntimeConfig:
    mode: Literal["live", "offline_replay"]
    model: str
    intake_prompt_version: str
    messenger_prompt_version: str
    max_attempts: int = 2

    @classmethod
    def from_env(cls, mode: str | None = None) -> "RuntimeConfig":
        # Load the project .env when python-dotenv is installed (it is a declared dependency).
        try:
            from dotenv import load_dotenv
            from pathlib import Path
            load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)
        except ImportError:
            pass
        selected = mode or os.getenv("AGENT_MODE", "live")
        if selected not in {"live", "offline_replay"}:
            raise ConfigurationError("AGENT_MODE must be 'live' or 'offline_replay'.")
        attempts = int(os.getenv("OPENAI_MAX_ATTEMPTS", "2"))
        if not 1 <= attempts <= 3:
            raise ConfigurationError("OPENAI_MAX_ATTEMPTS must be between 1 and 3.")
        config = cls(selected, os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
                     os.getenv("INTAKE_PROMPT_VERSION", "intake-v1"),
                     os.getenv("MESSENGER_PROMPT_VERSION", "messenger-v1"), attempts)
        if selected == "live" and not os.getenv("OPENAI_API_KEY"):
            raise ConfigurationError("Live mode requires OPENAI_API_KEY. Add it to the project .env, or explicitly set AGENT_MODE=offline_replay.")
        return config


T = TypeVar("T", bound=BaseModel)


class OpenAIRuntime:
    def __init__(self, config: RuntimeConfig):
        self.config = config
        self.client = None
        self.last_failure: dict[str, object] = {}
        if config.mode == "live":
            try:
                from openai import OpenAI
                self.client = OpenAI()
            except ImportError as exc:
                raise ConfigurationError("Install project dependencies to use live mode: python -m pip install -r requirements.txt") from exc

    def parse(self, schema: type[T], instructions: str, payload: str, prompt_version: str) -> tuple[T, dict[str, object]]:
        if self.config.mode != "live" or self.client is None:
            raise ConfigurationError("OpenAI calls are unavailable outside explicitly selected live mode.")
        started = time.perf_counter()
        last_error: Exception | None = None
        for attempt in range(1, self.config.max_attempts + 1):
            try:
                response = self.client.responses.parse(
                    model=self.config.model,
                    instructions=f"{instructions}\nPrompt version: {prompt_version}.",
                    input=payload,
                    text_format=schema,
                )
                parsed = response.output_parsed
                if parsed is None:
                    raise ModelCallError("The model returned no structured result (refusal or incomplete output).")
                usage = response.usage
                metrics = {
                    "mode": "live", "model": self.config.model, "prompt_version": prompt_version,
                    "attempts": attempt,
                    "input_tokens": getattr(usage, "input_tokens", 0) if usage else 0,
                    "output_tokens": getattr(usage, "output_tokens", 0) if usage else 0,
                    "total_tokens": getattr(usage, "total_tokens", 0) if usage else 0,
                    "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                    "fallback": False,
                }
                return parsed, metrics
            except Exception as exc:  # API, refusal, and parse failures get bounded retries.
                last_error = exc
        self.last_failure = {
            "mode": "live", "model": self.config.model, "prompt_version": prompt_version,
            "attempts": self.config.max_attempts, "input_tokens": 0, "output_tokens": 0,
            "total_tokens": 0, "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "fallback": True, "fallback_reason": type(last_error).__name__ if last_error else "unknown",
        }
        raise ModelCallError(f"OpenAI structured call failed after {self.config.max_attempts} attempts ({type(last_error).__name__}).") from last_error


def offline_metrics(prompt_version: str) -> dict[str, object]:
    return {"mode": "offline_replay", "model": "offline_replay fixtures", "prompt_version": prompt_version,
            "attempts": 0, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0,
            "latency_ms": 0, "fallback": False}
