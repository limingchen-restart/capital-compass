import asyncio
import json
import logging
import sys
from typing import Annotated

import httpx
import typer
import uvicorn
from pydantic import ValidationError

from capital_compass.agent import Agent
from capital_compass.config import Settings
from capital_compass.errors import upstream_message
from capital_compass.providers import Provider, require_local_provider
from capital_compass.schemas import ResearchRequest
from capital_compass.settings_store import load_runtime_settings
from capital_compass.web import create_app

app = typer.Typer(help="CapitalCompass: read-only investment research. No trade execution.")


def selector_loop_factory() -> asyncio.AbstractEventLoop:
    return asyncio.SelectorEventLoop()


@app.command()
def serve(port: Annotated[int, typer.Option(min=1024, max=65535)] = 8000):
    """Start the single-user loopback web UI."""
    loop = "capital_compass.cli:selector_loop_factory" if sys.platform == "win32" else "auto"
    uvicorn.run(create_app(), host="127.0.0.1", port=port, loop=loop)


@app.command()
def models(provider: str = "ollama"):
    """List model IDs exposed by local Ollama (remote models are disabled)."""
    if provider not in ("ollama", "remote"):
        raise typer.BadParameter("Provider must be ollama or remote.")
    settings = Settings()
    try:
        require_local_provider(provider)
        settings = load_runtime_settings(settings)
        typer.echo(json.dumps(Provider(settings, provider).models(), indent=2))
    except (ValueError, httpx.HTTPError) as exc:
        detail = upstream_message(exc, settings) if isinstance(exc, httpx.HTTPError) else str(exc)
        typer.echo(f"Could not list models: {detail}", err=True)
        raise typer.Exit(1) from exc


@app.command()
def research(
    question: str,
    model: Annotated[str, typer.Option()],
    provider: str = "ollama",
    risk_tolerance: str = "medium",
    horizon_years: int = 5,
    include_portfolio: bool = False,
    consent_remote: bool = False,
    consent_search: bool = False,
    compact_context: bool = False,
):
    """Research with local Ollama; print a structured report (remote models are disabled)."""
    logging.basicConfig(level=logging.INFO)
    settings = Settings()
    try:
        require_local_provider(provider)
        settings = load_runtime_settings(settings)
        request = ResearchRequest(
            question=question,
            model=model,
            provider=provider,
            risk_tolerance=risk_tolerance,
            horizon_years=horizon_years,
            include_portfolio=include_portfolio,
            consent_remote=consent_remote,
            consent_search=consent_search,
            compact_context=compact_context,
        )
        typer.echo(json.dumps(Agent(settings).run(request), indent=2))
    except (ValidationError, ValueError, httpx.HTTPError) as exc:
        if isinstance(exc, httpx.HTTPError):
            detail = upstream_message(exc, settings)
        elif isinstance(exc, ValidationError):
            detail = "Invalid research options. Check model, provider and risk/horizon values."
        else:
            detail = str(exc)
        typer.echo(
            f"Research failed: {detail}",
            err=True,
        )
        raise typer.Exit(1) from exc


if __name__ == "__main__":
    app()
