import os
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from capital_compass.schemas import ContextOptions


class Settings(BaseSettings, ContextOptions):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    ollama_base_url: str = "http://localhost:11434/v1"
    remote_base_url: str = "https://api.openai.com/v1"
    remote_api_key: SecretStr = SecretStr("")
    remote_auth: Literal["api_key", "azure_cli"] = "api_key"
    remote_models: str = ""
    tavily_api_key: SecretStr = SecretStr("")
    plaid_env: Literal["sandbox", "production"] = "sandbox"
    plaid_client_id: str = ""
    plaid_secret: SecretStr = SecretStr("")
    plaid_redirect_uri: str = ""
    max_agent_steps: int = Field(default=8, ge=2, le=20)
    model_timeout_seconds: int = Field(default=600, ge=30, le=3600)
    history_db_path: Path = Field(
        default_factory=lambda: (
            Path(os.environ.get("LOCALAPPDATA", Path.home())) / "FinanceAgent" / "history.sqlite3"
        )
    )
    default_risk_tolerance: Literal["low", "medium", "high"] = "medium"
    default_horizon_years: int = Field(default=5, ge=1, le=50)
