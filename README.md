# CapitalCompass

An extensible Python agent for investment research, portfolio management, and
financial workflows.

Python investment-research harness with a local web UI and CLI. It can research
stocks, ETFs, mutual funds and index benchmarks and produce **consider-buy,
consider-sell, hold or research** suggestions. It cannot place orders. Suggestions
are model-generated research, not validated personalized financial advice.

## License, financial risk, and privacy

Project code is offered under [Apache-2.0](LICENSE). Dependencies, model
weights, market data, broker data and search content retain their own licenses
and terms; the project license does not grant rights to redistribute them.

* [Financial-risk notice](src/capital_compass/static/FINANCIAL_RISK_NOTICE.md)
* [Privacy notice](src/capital_compass/static/PRIVACY_NOTICE.md)
* [Release rights, dependency licenses and service-terms review](RELEASE_REVIEW.md)
* [Installed dependency-license snapshot](DEPENDENCY_LICENSES.csv)

The web UI links to both notices without requiring session authentication.
They describe the current local, single-user, read-only application, not a
hosted service or future trading/tax features. They do not certify legal compliance.
In particular, Yahoo automated access/commercial data reuse and the LGPL
runtime dependency require review before distributing a commercial or bundled
product. Confirm contributor rights and any employer approvals before publishing.

## Roadmap

The current release is **read-only**. These are planned capabilities, not
implemented features:

* Trading with explicit user approval, broker permissions and execution safeguards.
* Downloading broker tax documents and generating source-linked summaries.

Tax summaries would assist document review, not replace professional tax advice.

## Run on Windows

Python 3.12 or newer is required. From the `CapitalCompass` folder in PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
Copy-Item .env.example .env
.\.venv\Scripts\capital-compass.exe serve
```

Open `http://127.0.0.1:8000`. If this workspace already has the installed virtual
environment, run the last command. Open **Settings** to configure your model,
broker connection and research defaults.

### Upgrading from Finance Agent

The project folder is now `CapitalCompass`, the Python package is
`capital_compass`, and the installed CLI is `capital-compass`.

Existing chats, defaults, broker connections and secrets remain compatible.
The default database stays at `%LOCALAPPDATA%\FinanceAgent\history.sqlite3`,
and OS credential services retain their legacy `finance-agent.settings` and
`finance-agent.plaid.*` identifiers. These are stable storage keys, not product
branding; keeping them avoids losing or duplicating your saved information.
The stable Plaid local-user identifier is unchanged as well.

If moving an existing checkout, recreate its virtual environment in the new
folder and reinstall the package: Windows virtual environments contain absolute
paths. Keep your existing `.env` private; do not copy it over with the example
when upgrading.

### Workspace and Settings

The main panel is for chat and research tasks. Use **Conversation history** at
the top to reopen a chat, **New chat** for a fresh context, and **Settings** for:

* **Models:** local/remote provider, endpoint, authentication, model discovery
  and default model. Discovery uses unsaved connection details.
* **Brokers:** saved institution connections, login, viewing fresh holdings and
  Plaid setup (expand **Plaid connection setup**).
* **Research:** risk/horizon defaults, Tavily search credentials and agent limits.

Click **Save settings** to apply changes immediately; no server restart is
needed. Settings and API secrets are stored through `keyring` in the OS
credential store, not browser storage or chat history. Saved keys are never
returned to the browser: blank password inputs preserve them; explicit removal
checkboxes clear them. Unavailable credential storage causes an explicit error.

`.env` remains the startup baseline. Once settings are saved, the saved options
and credentials override their corresponding environment values for both web
and CLI; later `.env` edits will not replace those overrides. Change them in
Settings instead. Changing the default model does not change an existing chat.
Saving settings is blocked while a research reply is running. History location,
server options and other infrastructure-only values remain environment/CLI
configuration.

### Live research activity

While a reply is running, the chat shows a live activity panel with elapsed
time, the current model step, Yahoo/Tavily/broker tool activity, report
validation and repair attempts. Updates are polled every second; the timer keeps
moving while a long model request is pending. A prolonged model wait is labeled
explicitly rather than shown as a frozen screen or a fabricated percentage.
This shows actual execution milestones, **not raw internal model reasoning**.
It does not make inference faster or prove that a pending model is generating
tokens; provider timeouts still apply.

Activity is session-authenticated, scoped to the current conversation and turn,
bounded to 200 events for the most recent run, and kept only in server memory.
It contains no tool arguments, holdings, prompts or raw model output, and is not
stored in chat history. Reloaded history still contains saved reports and errors.
If live updates fail, a separate warning appears while the original request
continues. Losing the browser connection does not cancel server-side research.

Use **Stop** in the activity panel to stop the active turn. It cancels the
pending model HTTP request, prevents further tools/model steps, and saves the
turn as **stopped**, not as a completed report. The research lock is released so
you can send another message. Reopening a running conversation restores activity
and Stop after a page refresh. Cancellation is scoped to the displayed turn, so
a delayed Stop cannot cancel a later message.

A third-party read-only data request or Azure CLI credential lookup already in
progress may finish in the background; its result is discarded and the agent
does not continue. Closing the inference connection requests cancellation but
cannot guarantee that a remote provider stops computation or billing.

On Windows, the serve command explicitly uses `SelectorEventLoop` to avoid
Proactor transport-cleanup tracebacks when a client abruptly disconnects
(`WinError 10054`). Other platforms keep Uvicorn's automatic loop selection.
This is a single-user socket server; its Azure CLI credential acquisition uses
synchronous subprocesses, not Windows asyncio subprocess transports. Real
provider/network failures are still reported; no exception handler hides them.
Uvicorn 0.36 or newer is required for the custom loop factory.

### Model selection

* **Ollama:** install/start [Ollama](https://ollama.com), pull a model with tool
  calling (for example `ollama pull qwen3:8b`), select Ollama in Settings and load available
  models. The app verifies tool support and rejects Ollama cloud models in local
  mode. Older Ollama versions without model capability metadata need upgrading.
* **Remote:** configure the endpoint and API key in Settings (or Azure CLI auth below), then load models or
  enter an exact model ID. `REMOTE_MODELS` can supply a comma-separated list for
  providers that do not implement `/models`. The endpoint must support OpenAI
  `/chat/completions` function tools; not every vendor/model does.
* Names such as **Sol/Luna** are not assumed to be public API IDs. If your provider
  exposes them, use its documented endpoint, credentials and exact model IDs.
  This app does not reuse Copilot/ChatGPT subscription credentials.

Remote research requires explicit consent for the question and any selected
portfolio. Remote endpoints require HTTPS except loopback development servers.

### Azure Foundry / Azure OpenAI with `az login`

Install [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli-windows)
if needed, open a new terminal, and run `az login` (or `az login --tenant TENANT_ID`
for the resource's tenant). The app uses **AzureCliCredential**, specifically
your Azure CLI identity, not a chain that might select unrelated credentials.

In **Settings > Models**, choose Remote, select **Azure CLI (az login)**, enter
the inference endpoint and deployment name, then save. Alternatively, before
saving overrides, configure `.env`:

```dotenv
REMOTE_AUTH=azure_cli
REMOTE_BASE_URL=https://YOUR-RESOURCE.services.ai.azure.com/openai/v1
REMOTE_MODELS=YOUR-DEPLOYMENT-NAME
REMOTE_API_KEY=
```

Azure OpenAI resource hosts ending in `.openai.azure.com` are also supported.
An `/api/projects/PROJECT` address is a project endpoint, not this inference URL.
Use the resource's model **Consume / View code** page to confirm the endpoint
and deployment name. Changes made through Settings apply immediately; `.env`
changes require a restart and browser refresh when there are no saved overrides.

The Azure Identity SDK obtains, caches and refreshes bearer tokens for
`https://ai.azure.com/.default`. Tokens are not stored by the app or printed.
The logged-in identity needs the appropriate inference role on the resource
(for example **Cognitive Services OpenAI User** for Azure OpenAI); `az login`
alone does not grant access. On HTTP 403, check tenant and resource RBAC.

To prevent sending Azure credentials to arbitrary servers, this mode only
accepts public Azure Foundry/OpenAI HTTPS inference endpoints on port 443.
Sovereign clouds, custom gateways and Responses-only/tool-incompatible models
need another adapter. Default `REMOTE_AUTH=api_key` preserves other providers.

### Slow models and connection errors

Model generation has a configurable per-call read timeout of 600 seconds. Cold
local model loading or CPU inference can take several minutes. If research times
out, try a smaller tool-capable model or increase the timeout in
**Settings > Research > Agent limits** (range: 30-3600). A longer timeout does not speed up
inference or guarantee completion; the agent may need several model calls.

Errors identify the service and distinguish timeouts, connection failures,
authentication problems, missing models and quota limits without displaying
credentials or upstream response bodies. If you see a session-token 403 after
restarting the server, refresh the browser page; do not retry using the old page.

For a hostname/DNS error, copy the actual inference endpoint from your deployed
model's **Consume / View code** page instead of an example resource name. A
private Azure endpoint may require VPN/network access and private DNS resolution.
Changing authentication or disabling TLS cannot fix a DNS failure. Restart the
app after correcting `REMOTE_BASE_URL` if using `.env`; Settings changes apply immediately.

### Finance data and search

Yahoo Finance prices come through `yfinance`, with timestamps, currencies and
source URLs. They are historical daily closes, not real-time trading quotes.
Yahoo availability, symbol coverage, rate limits and terms apply; `yfinance` is
an unofficial client. Do not treat it as a licensed production market-data feed.

The runtime date is explicitly UTC, with local date context also supplied.
It is not a request for a price on that exact calendar date. On weekends and
holidays, the agent should use the last available trading close and disclose its
timestamp. A date beyond the model's training cutoff does not imply future data
or missing tool access. Before any report can finish, the harness requires at
least one authorized, valid Yahoo/search tool attempt (portfolio access alone
does not count). Actual tool failures may still produce an empty report with
explicit errors; the harness never fabricates prices or forces buy/sell actions.

### General comparisons versus portfolio-specific research

Portfolio holdings, tax details and personal trade history are not prerequisites
for general educational comparisons. Without them, the agent should use your
selected risk tolerance and horizon, label hypothetical assumptions, compare
relevant instruments, and prefer `research` actions rather than personalized
buy/sell instructions. Unknown fees or other unverified facts stay explicitly
unknown. A valid report may still contain no suggestions if evidence is unusable.

For portfolio-specific analysis, select **Use portfolio**
and describe your goals in the question. Connecting or viewing holdings
does not automatically authorize sending them to the model. Missing tax, income,
debt or goal details still prevent establishing personal suitability.

Set the Tavily API key in **Settings > Research** and opt in to **Web search** to retrieve public snippets and
URLs. Search queries are constructed from a validated ticker and fixed financial
topic, not arbitrary portfolio text. External data remains untrusted; model
prompt-injection defenses reduce risk but cannot guarantee correct analysis.

### Broker chooser and login

Configure the client ID, secret and environment in **Settings > Brokers >
Plaid connection setup**, then save. **Connect broker**
opens [Plaid Link](https://plaid.com/docs/link/web/), which owns the institution
chooser and authentication. Users select their supported institution there.
Multiple connections are supported. Holdings and account balances come from
Plaid Investments, with account identifiers removed before model use.

Get your app credentials from the [Plaid dashboard](https://dashboard.plaid.com/),
enter both values in Settings, and save before connecting.
Use `http://127.0.0.1:8000` with the default serve command; a previous preview on
port 8765 may no longer be running. Broker errors appear directly below the
broker buttons. The Plaid SDK loads only when connecting; network/content-blocker
failures show an explicit error and can be retried.

**Sandbox is the default and contains test data only.** For real Fidelity,
Morgan Stanley or other accounts, you need Plaid production approval,
Investments access and current coverage for that particular institution/account.
This project does not claim that every named brokerage is supported. Unsupported
institutions require another broker adapter; there is no credential-scraping
fallback or direct Fidelity/Morgan Stanley integration.

Some institutions require OAuth and a Plaid-approved HTTPS redirect URI. Set
`PLAID_REDIRECT_URI` accordingly. The UI resumes OAuth only when it returns to
the same browser origin where Link was opened. The default loopback HTTP server
is not a production OAuth deployment: provide a local HTTPS reverse proxy and
approved callback before using institutions that require one.

Broker access tokens live in the OS credential store through `keyring`, separately
for sandbox and production. Broker passwords never enter this app. **Disconnect
all** revokes linked Plaid Items and removes stored connections. Holdings are
fetched only for local viewing or explicitly selected model context. Holdings
may be stale; review the price dates returned by the institution.

### CLI

```powershell
.\.venv\Scripts\capital-compass.exe models --provider ollama
.\.venv\Scripts\capital-compass.exe research "Compare VTI and SPY" --model "qwen3:8b"
.\.venv\Scripts\capital-compass.exe research "Review my diversification" --model "YOUR_MODEL_ID" --provider remote --include-portfolio --consent-remote --consent-search
```

Connect brokers through the web UI first. CLI output is JSON, including sources,
risks, limitations and a run ID. Redirect output yourself if you need to save it;
saved reports contain financial information.

## Harness infrastructure

* Provider adapter and model discovery: local/remote share a tool-calling protocol.
* Pydantic request, tool-argument and report schemas; strict tool allowlist.
* Validation-repair feedback names invalid schema fields and expected types,
  without echoing input values. Repeated invalid reports fail explicitly rather
  than being coerced or replaced with a success-shaped empty report.
* Bounded agent loop, maximum eight tool calls per step, upstream timeouts.
* Evidence registry; reports cannot cite unknown or failed source IDs.
* Follow-up conversation context, opt-in fresh portfolio and external-search permissions.
* Metadata-only Python logging with run IDs; explicit tool failures in reports.
* FastAPI single-user loopback boundary, host/origin validation and per-process
  session token. This is **not** an authenticated multi-user service.
* OS-backed broker secrets, sandbox separation and explicit upstream failures.

The model decides which research tools to call, but cannot access a shell,
filesystem, arbitrary URL fetcher or trading API. It can still make incorrect
claims or misinterpret cited sources. Taxes, income, debts, investment objectives
and jurisdiction are not fully modeled; suitability cannot be established.
No autonomous trading, background scheduler or multi-user
deployment is included.

## Chat and local history

The web UI supports repeated messages in a conversation, not just replacement
reports. Use **New chat**, select a saved conversation to continue it, or use
**Delete chat**. Each turn shows the user question, report, evidence and any
failure. New messages use recent successful turns as model context; failed turns
are visible but not replayed. An interrupted reply is marked failed after the
server restarts. The most recently updated conversation reopens on page reload.

Messages and reports are stored in SQLite at
`%LOCALAPPDATA%\FinanceAgent\history.sqlite3` on Windows. Override with
`HISTORY_DB_PATH` if needed. This file can contain financial data and is **not
encrypted by this app**; protect it with your OS account permissions/disk
encryption and do not share it. App configuration/API credentials, broker access
tokens and raw model reasoning traces are not included in stored records.
Do not paste credentials into chat messages. Deletion removes the conversation and its
turns locally with SQLite secure deletion; remote providers may retain data under
their own policies. Run only one server process against a history database.

Provider and model are fixed for each conversation. Start a new chat to switch,
so local history cannot silently move to a remote provider. Remote consent covers
the conversation context, including financial details in earlier messages,
reports and portfolio snapshots. Turning **Use portfolio** off
prevents a fresh broker fetch, but does not erase past context; start a new chat
to leave that information behind.

The full history stays on disk and in the UI. Model context is bounded to the
last four successful turns and 24,000 characters; omitted turns are explicitly
noted to the model. Historical citations are separate from current evidence,
and fresh market-tool research is still required on each turn. The CLI and
existing `/api/research` remain single-request workflows without history.

The default provider and model ID are saved when you click **Save settings**, even before a
message is sent, and reused for **New chat**. Existing conversations still keep
their original provider/model. If upgrading with no saved default, the latest
conversation provides the initial default.

Saved broker connections and institution names appear on reload. Tokens and
broker labels remain in the OS credential store, separated by Plaid environment.
Existing token-only entries are read compatibly and upgraded when saved; use
**Refresh names** to retrieve missing names from Plaid without fetching
holdings. “Saved” indicates a stored connection, not a verified live login.
Holdings are fetched only on request; this feature adds no holdings cache.
Disconnecting removes remembered connections and labels.

## Validate

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check .
```

Tests use fake providers and broker data: no paid API calls, real broker login or
live trades. Real provider, Yahoo, Tavily and Plaid connectivity must be checked
with your own configured services. Do not publish the server or environment file.

`Pandas4Warning` messages emitted inside `yfinance` are third-party deprecation
warnings, not report-validation failures. They do not by themselves mean a quote
failed. Repeated `submit_report` validation errors mean the model returned the
wrong report shape; field-level feedback is now supplied for correction. If a
small local model still cannot repair its output, try a stronger tool-calling
model. The harness does not suppress dependency warnings or weaken validation.
