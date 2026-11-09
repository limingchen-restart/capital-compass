import pytest
from fastapi.testclient import TestClient

from capital_compass.config import Settings
from capital_compass.web import create_app


@pytest.mark.parametrize(
    "name,title",
    [
        ("financial-risk", "# CapitalCompass Financial-Risk Notice"),
        ("privacy", "# CapitalCompass Privacy Notice"),
    ],
)
def test_notices_are_readable_before_session_consent(tmp_path, name, title):
    with TestClient(
        create_app(Settings(_env_file=None, history_db_path=tmp_path / "history.sqlite3")),
        base_url="http://localhost",
    ) as client:
        response = client.get(f"/notices/{name}")
        assert response.status_code == 200
        assert response.text.startswith(title)
        assert response.headers["content-type"].startswith("text/plain")
        assert response.headers["cache-control"] == "no-store"
        assert f'href="/notices/{name}"' in client.get("/").text
        assert client.get("/notices/unknown").status_code == 404
