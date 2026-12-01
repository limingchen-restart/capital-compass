from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from typer.testing import CliRunner

from capital_compass.api.web import create_app
from capital_compass.cli import app
from capital_compass.configuration.config import Settings
from capital_compass.configuration.settings_store import SettingsStore
from capital_compass.integrations.brokers import Broker


def test_capital_compass_branding_and_cli(tmp_path):
    settings = Settings(_env_file=None, history_db_path=tmp_path / "history.sqlite3")
    with TestClient(create_app(settings), base_url="http://localhost") as client:
        html = client.get("/").text
        assert "<title>CapitalCompass</title>" in html
        assert 'class="brand-mark">C<' in html
        assert "Finance Agent" not in html
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "CapitalCompass" in result.output


def test_rename_preserves_legacy_storage_and_plaid_identity(tmp_path):
    with patch.dict(
        "os.environ", {"LOCALAPPDATA": str(tmp_path), "USERPROFILE": str(tmp_path)}, clear=True
    ):
        settings = Settings(_env_file=None)
    assert settings.history_db_path == Path(tmp_path) / "FinanceAgent" / "history.sqlite3"
    assert SettingsStore.service == "finance-agent.settings"
    broker = Broker(settings)
    assert broker.service == "finance-agent.plaid.sandbox"
    with patch.object(broker, "_post", return_value={"link_token": "test-token"}) as post:
        assert broker.link_token() == "test-token"
    payload = post.call_args.args[1]
    assert payload["client_name"] == "CapitalCompass"
    assert payload["user"]["client_user_id"] == "finance-agent-local-user"
