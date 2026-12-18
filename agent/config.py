"""The agent's configuration: models, prompt version and limits, from configs/agent.yaml.

Kept out of code so AgentCI can swap models or limits and compare runs. Each
conversation stores `version()`, so a past chat always says which models and
prompt produced it.
"""

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

from core.settings import get_settings


class Price(BaseModel):
    input: float = Field(ge=0)  # US dollars per million tokens
    output: float = Field(ge=0)


class Limits(BaseModel):
    model_calls_per_message: int = Field(ge=1)
    identical_tool_calls: int = Field(ge=2)
    cost_cap_per_message_inr: float = Field(gt=0)
    model_timeout_seconds: float = Field(gt=0)
    model_retries: int = Field(ge=0)
    model_requests_per_minute: int = Field(ge=1)
    tool_result_max_chars: int = Field(ge=500)
    history_messages: int = Field(ge=0)
    new_conversation_after_hours: float = Field(gt=0)
    preferences_in_prompt: int = Field(ge=0)


class AgentConfig(BaseModel):
    provider: Literal["gemini"]
    main_model: str
    cheap_model: str
    thinking_level: Literal["minimal", "low", "medium", "high"]
    prompt_version: str = Field(pattern=r"^[a-z0-9_]+$")
    prices_usd_per_million: dict[str, Price]
    usd_to_inr: float = Field(gt=0)
    limits: Limits

    def price(self, model: str) -> Price:
        """A model without a listed price counts as free (and is shown as such in costs)."""
        return self.prices_usd_per_million.get(model, Price(input=0, output=0))

    def cost_inr(self, model: str, input_tokens: int, output_tokens: int) -> float:
        price = self.price(model)
        usd = (input_tokens * price.input + output_tokens * price.output) / 1_000_000
        return usd * self.usd_to_inr

    def version(self) -> str:
        """A short fingerprint of everything that changes the agent's behaviour."""
        summary = json.dumps(self.model_dump(), sort_keys=True)
        prompt = Path("prompts", f"{self.prompt_version}.md").read_text(encoding="utf-8")
        digest = hashlib.sha256((summary + prompt).encode()).hexdigest()[:12]
        return f"{self.main_model}+{self.prompt_version}+{digest}"


def load_config(path: str | Path) -> AgentConfig:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    config = AgentConfig.model_validate(raw)
    settings = get_settings()
    updates = {}
    if settings.llm_model:
        updates["main_model"] = settings.llm_model
    if settings.llm_cheap_model:
        updates["cheap_model"] = settings.llm_cheap_model
    return config.model_copy(update=updates)


@lru_cache
def get_config() -> AgentConfig:
    return load_config(get_settings().agent_config_path)
