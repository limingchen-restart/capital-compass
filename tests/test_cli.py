import asyncio
from types import SimpleNamespace

import pytest
import uvicorn

from capital_compass import cli


@pytest.mark.parametrize(
    "platform,expected_loop",
    [
        ("win32", "capital_compass.cli:selector_loop_factory"),
        ("linux", "auto"),
        ("darwin", "auto"),
    ],
)
def test_serve_selects_loop_without_changing_host_or_port(monkeypatch, platform, expected_loop):
    application = object()
    calls = []
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(cli, "create_app", lambda: application)
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))
    cli.serve(port=8765)
    assert calls == [
        (
            application,
            {
                "host": "127.0.0.1",
                "port": 8765,
                "loop": expected_loop,
            },
        )
    ]


def test_uvicorn_resolves_selector_factory():
    config = uvicorn.Config(
        "capital_compass.api.web:create_app", loop="capital_compass.cli:selector_loop_factory"
    )
    factory = config.get_loop_factory()
    assert factory is not None
    loop = factory()
    try:
        assert isinstance(loop, asyncio.SelectorEventLoop)
        assert not loop.is_closed()
    finally:
        loop.close()
