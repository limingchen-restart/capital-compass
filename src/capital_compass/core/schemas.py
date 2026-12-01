from datetime import datetime
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SecretStr,
    ValidationError,
    model_validator,
)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ContextOptions(BaseModel):
    context_window_tokens: int = Field(default=16384, ge=4096, le=131072)
    max_output_tokens: int = Field(default=4096, ge=256, le=32768)

    @model_validator(mode="after")
    def validate_context_budget(self):
        if self.max_output_tokens + 512 >= self.context_window_tokens:
            raise ValueError(
                "Context window must exceed the output budget plus 512 safety tokens."
            )
        return self


class ResearchRequest(StrictModel):
    provider: Literal["ollama", "remote"] = "ollama"
    model: str = Field(min_length=1, max_length=200)
    question: str = Field(min_length=1, max_length=6000)
    risk_tolerance: Literal["low", "medium", "high"] = "medium"
    horizon_years: int = Field(default=5, ge=1, le=50)
    include_portfolio: bool = False
    include_financial_data: bool = False
    consent_remote: bool = False
    consent_search: bool = False
    allow_tool_approval: bool = False
    compact_context: bool = False


class ChatRequest(ResearchRequest):
    allow_tool_approval: bool = True
    conversation_id: str = Field(min_length=1, max_length=100)


class ApprovalDecision(StrictModel):
    approval_id: str = Field(min_length=1, max_length=100)
    approved: bool = Field(strict=True)


class StopRequest(StrictModel):
    turn_id: int = Field(gt=0)


class Suggestion(StrictModel):
    symbol: str = Field(min_length=1, max_length=40)
    action: Literal["consider_buy", "consider_sell", "hold", "research"]
    rationale: str = Field(min_length=1)
    risks: list[str] = Field(min_length=1)
    source_ids: list[str] = Field(min_length=1)


class SupportingFact(StrictModel):
    text: str = Field(min_length=1)
    source_ids: list[str] = Field(min_length=1)


class Report(StrictModel):
    summary: str = Field(min_length=1)
    suggestions: list[Suggestion] = Field(max_length=20)
    limitations: list[str] = Field(min_length=1)
    facts: list[SupportingFact] = Field(default_factory=list, max_length=50)
    analysis: list[str] = Field(default_factory=list, max_length=50)
    assumptions: list[str] = Field(default_factory=list, max_length=50)
    recommendation: str | None = None
    alternatives: list[str] = Field(default_factory=list, max_length=20)
    risks: list[str] = Field(default_factory=list, max_length=30)
    confidence: Literal["low", "moderate", "high"] | None = None
    data_as_of: str | None = Field(default=None, max_length=100)


class QuoteArgs(StrictModel):
    symbol: str = Field(pattern=r"^[A-Za-z0-9^][A-Za-z0-9.^=-]{0,19}$")


class SearchArgs(StrictModel):
    symbol: str = Field(pattern=r"^[A-Za-z0-9^][A-Za-z0-9.^=-]{0,19}$")
    topic: Literal["news", "fund fees and holdings", "risks", "earnings", "valuation"]


class EmptyArgs(StrictModel):
    pass


class ToolAction(StrictModel):
    name: str = Field(min_length=1, max_length=100)
    arguments: dict[str, JsonValue]


class ToolActions(StrictModel):
    tool_calls: list[ToolAction] = Field(min_length=1, max_length=8)


class ExchangeRequest(StrictModel):
    public_token: str = Field(min_length=1, max_length=1000)
    institution_name: str | None = Field(default=None, max_length=200)
    institution_id: str | None = Field(default=None, max_length=200)


class ModelMetadata(StrictModel):
    model: str = Field(min_length=1, max_length=200)
    base_url: str = Field(min_length=1, max_length=2048)
    capabilities: list[str] | None = None
    context_length: int | None = Field(default=None, gt=0)
    architecture: str | None = None
    parameter_size: str | None = None
    quantization_level: str | None = None
    is_cloud: bool = False
    fetched_at: datetime


class ModelPreference(StrictModel):
    provider: Literal["ollama", "remote"] = "ollama"
    model: str = Field(default="", max_length=200)
    metadata: ModelMetadata | None = None

    @model_validator(mode="after")
    def validate_model_metadata(self):
        if self.metadata is not None and (
            self.provider != "ollama" or self.metadata.model != self.model
        ):
            raise ValueError("Model metadata does not match the selection. Reload models.")
        return self


class ConnectionOptions(StrictModel, ContextOptions):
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


class AppSettingsUpdate(ConnectionOptions, ModelPreference):
    remote_api_key: SecretStr | None = Field(default=None, min_length=1, max_length=4096)
    plaid_secret: SecretStr | None = Field(default=None, min_length=1, max_length=4096)
    tavily_api_key: SecretStr | None = Field(default=None, min_length=1, max_length=4096)
    clear_remote_api_key: bool = False
    clear_plaid_secret: bool = False
    clear_tavily_api_key: bool = False

    @model_validator(mode="after")
    def validate_metadata_endpoint(self):
        if self.metadata is not None and (
            self.metadata.base_url.rstrip("/") != self.ollama_base_url.rstrip("/")
        ):
            raise ValueError("Model metadata belongs to a different endpoint. Reload models.")
        return self


def validation_feedback(
    error: ValidationError, extra_fields: set[str] | None = None
) -> list[dict]:
    known_fields = (
        Report.model_fields.keys()
        | Suggestion.model_fields.keys()
        | QuoteArgs.model_fields.keys()
        | SearchArgs.model_fields.keys()
        | SupportingFact.model_fields.keys()
        | (extra_fields or set())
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
