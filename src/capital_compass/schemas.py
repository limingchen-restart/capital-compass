from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ResearchRequest(StrictModel):
    provider: Literal["ollama", "remote"] = "ollama"
    model: str = Field(min_length=1, max_length=200)
    question: str = Field(min_length=1, max_length=6000)
    risk_tolerance: Literal["low", "medium", "high"] = "medium"
    horizon_years: int = Field(default=5, ge=1, le=50)
    include_portfolio: bool = False
    consent_remote: bool = False
    consent_search: bool = False


class ChatRequest(ResearchRequest):
    conversation_id: str = Field(min_length=1, max_length=100)


class StopRequest(StrictModel):
    turn_id: int = Field(gt=0)


class Suggestion(StrictModel):
    symbol: str = Field(min_length=1, max_length=40)
    action: Literal["consider_buy", "consider_sell", "hold", "research"]
    rationale: str = Field(min_length=1)
    risks: list[str] = Field(min_length=1)
    source_ids: list[str] = Field(min_length=1)


class Report(StrictModel):
    summary: str = Field(min_length=1)
    suggestions: list[Suggestion] = Field(max_length=20)
    limitations: list[str] = Field(min_length=1)


class QuoteArgs(StrictModel):
    symbol: str = Field(pattern=r"^[A-Za-z0-9^][A-Za-z0-9.^=-]{0,19}$")


class SearchArgs(StrictModel):
    symbol: str = Field(pattern=r"^[A-Za-z0-9^][A-Za-z0-9.^=-]{0,19}$")
    topic: Literal["news", "fund fees and holdings", "risks", "earnings", "valuation"]


class EmptyArgs(StrictModel):
    pass


class ExchangeRequest(StrictModel):
    public_token: str = Field(min_length=1, max_length=1000)
    institution_name: str | None = Field(default=None, max_length=200)
    institution_id: str | None = Field(default=None, max_length=200)


class ModelPreference(StrictModel):
    provider: Literal["ollama", "remote"] = "ollama"
    model: str = Field(default="", max_length=200)


class ConnectionOptions(StrictModel):
    ollama_base_url: str = Field(default="http://localhost:11434/v1", max_length=2048)
    remote_base_url: str = Field(default="https://api.openai.com/v1", max_length=2048)
    remote_auth: Literal["api_key", "azure_cli"] = "api_key"
    remote_models: str = Field(default="", max_length=2000)
    plaid_env: Literal["sandbox", "production"] = "sandbox"
    plaid_client_id: str = Field(default="", max_length=200)
    plaid_redirect_uri: str = Field(default="", max_length=2048)
    model_timeout_seconds: int = Field(default=600, ge=30, le=3600)
    max_agent_steps: int = Field(default=8, ge=2, le=20)
    default_risk_tolerance: Literal["low", "medium", "high"] = "medium"
    default_horizon_years: int = Field(default=5, ge=1, le=50)


class AppSettingsUpdate(ConnectionOptions):
    provider: Literal["ollama", "remote"] = "ollama"
    model: str = Field(default="", max_length=200)
    remote_api_key: SecretStr | None = Field(default=None, min_length=1, max_length=4096)
    plaid_secret: SecretStr | None = Field(default=None, min_length=1, max_length=4096)
    tavily_api_key: SecretStr | None = Field(default=None, min_length=1, max_length=4096)
    clear_remote_api_key: bool = False
    clear_plaid_secret: bool = False
    clear_tavily_api_key: bool = False


def validation_feedback(error: ValidationError) -> list[dict]:
    known_fields = (
        Report.model_fields.keys()
        | Suggestion.model_fields.keys()
        | QuoteArgs.model_fields.keys()
        | SearchArgs.model_fields.keys()
    )
    issues = []
    for item in error.errors(include_input=False, include_context=False, include_url=False)[:8]:
        path = [
            str(part) if isinstance(part, int) or part in known_fields else "<unknown_field>"
            for part in item["loc"]
        ]
        issues.append(
            {
                "field": ".".join(path),
                "type": item["type"],
                "message": item["msg"],
            }
        )
    return issues
