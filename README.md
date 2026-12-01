# CapitalCompass

An extensible Python agent for investment research, portfolio management, and
financial workflows.

Python personal-finance agent with a local web UI and CLI. It can research
stocks, ETFs, mutual funds and index benchmarks and produce **consider-buy,
consider-sell, hold or research** suggestions. It cannot place orders. Suggestions
are model-generated research, not validated personalized financial advice.

**Temporary local-only mode:** remote models are disabled in the UI, API and
CLI while authentication is being resolved. Only local, tool-capable Ollama
models can run research or model discovery. Saved remote configuration and
credentials remain intact; existing remote chats can be read or deleted, but
cannot receive new research turns. Choose and save a local default in Settings,
then start a new chat. A saved remote model is not silently reused as a local
model. External market-data, search and broker tools remain available.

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

## Personal-finance architecture

The Python implementation follows the personal-finance architecture with a
lightweight, skill-driven runtime rather than introducing a new framework.
Local Ollama and existing read-only Plaid support are retained.

Source is grouped into `api`, `configuration`, `core`, `data`, `integrations`,
`runtime`, `security` and `services` packages; browser assets remain in `static`.
See [the implementation map](ARCHITECTURE.md#implementation-map) for the layout.
The runtime separates `AgentOrchestrator`, `Planner`, `ToolExecutor`,
`SkillManager`, `ContextManager`, `CheckpointStore` and `ExecutionState`.
Finance-specific operations live in services rather than in the runtime.
Version-1 execution checkpoints remain compatible; no database migration is required.
The installed CLI remains unchanged. For direct Uvicorn usage, the application
factory is `capital_compass.api.web:create_app`.

* Six progressively loaded, versioned skills: financial profile, portfolio
  analysis, investment research, buy/sell advisor, retirement planning and news.
* Typed tools for manual records, historical prices, Yahoo fundamentals/statements,
  company news, official SEC filings/company facts and public FRED observations.
* Deterministic Decimal calculations for allocation, gains, net worth, retirement
  and withdrawals, lot-specific illustrative US tax estimates, DCF sensitivity,
  price performance/risk and dated cash-flow XIRR.
* Bounded read execution with timeouts, transient HTTP retries and parallel reads.
  `execute_read_plan` validates IDs, permissions and an acyclic dependency graph.
  Arguments are explicit; result-dependent inputs require another model iteration.
* Clarification turns are saved and displayed in chat. Reply to continue with fresh
  evidence. Completed skill reports separate cited facts, analysis, assumptions,
  recommendation, alternatives, risks, confidence and data dates.
* Approved data reads are discoverable before loading a skill:
  `get_financial_context` reads saved profile, goals and manual holding lots;
  `get_broker_holdings` reads the approved broker snapshot without fetching it twice.
  Specialized calculations still require loading the relevant skill. The runtime
  rejects premature financial clarification when approved manual data has not
  been checked, and sends retrieval instructions back to the LLM.
* Independent encrypted financial records, immutable recommendation/evidence
  snapshots, separately recorded decision outcomes and opt-in monitoring reports.

### Financial workspace

Open **Financial workspace** in the sidebar. Edit the JSON financial snapshot and
confirm it before saving. **View record schema** shows all supported fields.
To let the LLM retrieve these records, approve **Context & permissions > Manual
financial data** before sending the message. Approve **Use portfolio** separately
for linked broker holdings. Merely asking the LLM to "call the tools" does not
change these permissions. Financial goals must be saved here or supplied by you;
broker and public-market tools cannot discover them. Failed reads or genuinely
missing records may still require a clarification.
Money accepts decimal strings (at most 24 digits, eight fractional digits).
Use dated account cash balances, assets, liabilities, independent goals, remaining
acquisition lots and a separate transaction journal. Unknown cost basis is `null`,
never zero. Records reference account IDs; duplicate IDs and future/inconsistent
dates are rejected. Revision checks prevent silently overwriting another editor.

Example initial snapshot (illustrative, not your financial data):

```json
{
  "as_of": "2026-01-01",
  "profile": {
    "currency": "USD", "monthly_income": "5000", "monthly_expenses": "3000",
    "jurisdiction": "US", "filing_status": "single", "risk_tolerance": "medium",
    "effective_date": "2026-01-01"
  },
  "accounts": [
    {"id": "manual-brokerage", "name": "Brokerage", "type": "taxable",
     "cash": "1000", "effective_date": "2026-01-01"}
  ],
  "lots": [
    {"id": "lot-1", "account_id": "manual-brokerage", "symbol": "VTI",
     "acquisition_date": "2025-01-01", "quantity": "10", "cost_per_share": null}
  ],
  "assets": [], "liabilities": [], "transactions": [], "goals": []
}
```

CSV import replaces **all manual open lots**, atomically, after confirmation.
Create accounts first; other financial records are preserved. Required headers:

```csv
id,account_id,symbol,acquisition_date,quantity,cost_per_share
lot-1,manual-brokerage,VTI,2025-01-01,10,
```

The portfolio dashboard retrieves Yahoo historical closes and calculates weights,
cash, unrealized gains and net worth. Different currencies fail explicitly because
FX conversion is not implemented. Do not duplicate account cash under assets or
merge manual holdings with overlapping broker holdings. Transactions are historical
records, not automatically replayed into lots: reconcile splits, dividends, sales,
transfers and remaining quantities yourself before confirming a snapshot.

Enable **Manual financial data** in the composer to authorize retrieval for that
turn. **Use portfolio** remains the separate broker-holdings permission. Earlier
reports may contain personal information even when these boxes are off; use
**Clear context** to exclude earlier turns. The LLM has no financial write or
trade tools. To update records, use the confirmed editor/import API.

### Monitoring and decision journal

Monitoring is disabled by default. Save a watchlist with optional `above`, `below`,
`change_percent`, `earnings` and `news` controls; enable scheduled checks explicitly.
Intervals range from 15 minutes to seven days. The scheduler runs **only while the
local server is running**; it is not an installed Windows service. Checks run within
15 seconds after a due time. **Run saved checks now** performs a one-off check even
when scheduling is disabled.

Price crossings, changes since the previous check, estimated earnings within seven
days and newly observed news links produce journal events. Persistent state suppresses
repeated price/earnings events across restarts. First news checks establish a baseline.
Opt-in portfolio reviews report allocation/concentration, monthly surplus and upcoming
goals. A 25% position threshold flags a review, not a personalized allocation target.
Stale quotes suppress price alerts; unavailable data yields explicit failed/partial
reports. These are historical-close checks, not real-time notifications. Review the
journal in the workspace; there are no email/push notifications.

Every completed analysis saves its original evidence snapshot in the financial decision
journal. Use its recommendation ID to record an observed outcome separately; original
advice/evidence is never rewritten. The UI retrieves the latest 20 entries per category.
Financial records and journal entries are independent of chat deletion and have no
automatic expiration. CLI results are journaled too, but CLI runs still have no
resumable execution checkpoints.

### Public data configuration

Set `SEC_USER_AGENT` in non-secret configuration to an application name and your real
contact email, as required by SEC fair-access policy. SEC requests are serialized at
no more than five per second. The adapter returns recent filing references and selected
reported XBRL company facts with filing dates/units; filing references are not a claim
that the full filing text was reviewed. Missing company/fund metrics stay unknown.
FRED uses a fixed public-series allowlist and public CSV exports; no new API key is
required. Retrieval time is not a fundamentals reporting date.

ETF look-through, automated corporate-action reconciliation, foreign-exchange
conversion, probabilistic retirement simulations and non-US tax models are not
implemented. DCF is an assumption-based sensitivity calculation; XIRR can have
multiple roots. Verify provider terms and suitability before relying on results.

## Out of scope

The application remains **read-only** with respect to financial institutions:

* No trading, money movement or autonomous execution.
* No tax filing or tax-document download workflow.

Illustrative tax estimates assist decision support, not professional tax advice.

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

Broker connections and saved connection settings retain their credential
identifiers. The protected history format is new: older plaintext databases
are rejected, not migrated or deleted. Set `HISTORY_DB_PATH` to a new file to
start protected history; retain the old file separately only if needed.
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

The workspace uses a compact, dark, Copilot-inspired chat layout. The sidebar
contains searchable **Recent chats**, **New chat** for a fresh context,
**Financial workspace**, and **Settings**. Toggle navigation from the chat header;
on small screens it opens as a dismissible drawer.

The composer grows with your message. Its model button opens **Settings > Models**;
saving a model changes the next message, including in an existing local chat.
Expand **Context & permissions** to opt into portfolio data, manual financial
records, web search, or compact context. The control shows how many options are
enabled; changing these options does not erase financial data in earlier messages.
**Clear context** and **Delete chat** remain in the chat header.

Use **Settings** for:

* **Models:** local Ollama endpoint, model discovery
  and default model. Discovery uses unsaved connection details.
  **Load models** fills the **Available models** dropdown with all returned
  IDs, without filtering by the current default, and reads each model's metadata
  from Ollama `/api/show` (up to four concurrent requests, no inference).
  Selecting a model shows its capabilities (such as `tools`, `thinking`, and
  `completion`), advertised maximum context, architecture, parameter size,
  quantization, and metadata timestamp where available. Non-tool/cloud models are
  labeled rather than hidden; metadata failures are shown explicitly.
  **Save settings** persists the selected model and metadata snapshot together in
  the local preferences database. Reopening Settings restores the snapshot without
  querying Ollama. Changing endpoint/model clears mismatched metadata; a manually
  entered, undiscovered model is saved with unknown metadata, not another model's
  capabilities. Snapshots are informational: research still verifies current
  capabilities/context limits before running, and the advertised maximum does not
  increase the configured active context allocation.
  The discovery APIs retain the `models` string list and also return
  `model_metadata` and `metadata_errors` dictionaries keyed by model ID.
* **Brokers:** saved institution connections, login, viewing fresh holdings and
  Plaid setup (expand **Plaid connection setup**).
* **Research:** risk/horizon defaults, Tavily search credentials and agent limits.

Click **Save settings** to apply changes immediately; no server restart is
needed. Connection options and API secrets are stored through `keyring` in the OS
credential store, not browser storage or chat history. Saved keys are never
returned to the browser: blank password inputs preserve them; explicit removal
checkboxes clear them. Only directly selected Windows Credential Manager, macOS
Keychain, Secret Service or KWallet backends are allowed. Plaintext, fallback,
chained or unavailable credential storage causes an explicit error.

`.env` remains the startup baseline for **non-secret settings only**. Nonempty
`REMOTE_API_KEY`, `PLAID_SECRET` or `TAVILY_API_KEY` values in `.env` are rejected;
remove those values and save secrets through Settings. Process environment
variables remain supported for session-only credentials. Once settings are saved, the saved options
and credentials override their corresponding environment values for both web
and CLI; later `.env` edits will not replace those overrides. Change them in
Settings instead. Changing the selected model applies to the next new message,
including in an existing local chat; saved executions still resume with their original model.
Saving settings is blocked while a research reply is running. History location,
server options and other infrastructure-only values remain environment/CLI
configuration.

### Live research activity

The activity log starts collapsed for each run. Its summary updates with the
latest milestone; expand it to view the full timeline. Updates preserve your
expanded/collapsed choice during that run.

While a reply is running, the chat shows a live activity panel with elapsed
time, the current model step, Yahoo/Tavily/broker tool activity, report
validation and repair attempts. Updates are pushed over an authenticated SSE
connection; the timer keeps moving while a long model request is pending. A prolonged model wait is labeled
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
The browser reconnects after stream failures and receives the latest bounded
snapshot, so missing events do not leave its timeline incomplete.

`GET /api/conversations/{id}/activity` returns SSE when requested with
`Accept: text/event-stream`. Each `activity` event contains a JSON snapshot with
`turn_id`, `status`, and `events`. The connection starts with the current snapshot,
then sends updates on publication and heartbeat comments during idle periods.
The browser uses streaming `fetch` to retain the `X-Session-Token` header;
credentials are not placed in URLs. Clients without the SSE Accept header can
still request a single JSON snapshot for compatibility and initial run discovery.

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

* **Ollama:** install/start [Ollama](https://ollama.com), pull a completion-capable
  model (for example `ollama pull qwen3:8b`), select Ollama in Settings and load available
  models. New research runs use schema-constrained JSON tool actions, not native
  tool calling. The app verifies completion support and rejects Ollama cloud models in local
  mode. Older Ollama versions without model capability metadata need upgrading.
* **Remote:** temporarily disabled. The adapter and configuration are retained,
  but selecting a remote default, creating remote chats, discovering remote
  models or running remote research returns an explicit error.

The retained adapter requires HTTPS except loopback development servers and
does not reuse Copilot/ChatGPT subscription credentials. These constraints do
not enable remote use while it is disabled.

### Azure Foundry / Azure OpenAI with `az login` (temporarily unavailable)

The following configuration reference is retained for future restoration.
Remote model discovery and research are currently blocked even with valid
credentials and explicit consent. Remote controls are hidden in Settings.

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
.\.venv\Scripts\capital-compass.exe research "Review my diversification" --model "qwen3:8b" --include-portfolio --consent-search
```

Connect brokers through the web UI first. CLI output is JSON, including sources,
risks, limitations and a run ID. Redirect output yourself if you need to save it;
saved reports contain financial information.

## Harness infrastructure

See the [architecture diagram and component map](ARCHITECTURE.md) for the
agent loop, model/tools, storage, cancellation and trust boundaries.

* Local Ollama tool-calling adapter and model discovery; remote adapter retained
  but disabled at application entry points.
* Pydantic request, tool-argument and report schemas; strict tool allowlist.
* Validation-repair feedback names invalid schema fields and expected types,
  without echoing input values. Repeated invalid reports fail explicitly rather
  than being coerced or replaced with a success-shaped empty report.
* Bounded agent loop, maximum eight tool calls per step, upstream timeouts.
* Evidence registry; reports cannot cite unknown or failed source IDs. All rejected
  reports receive the current valid source IDs and repair guidance. Unsupported
  claims must be removed or backed by retrieved evidence, not relabeled with an
  unrelated quote's source ID.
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
are visible but not replayed. After a server restart, a pending reply with a
checkpoint is marked **interrupted**; legacy replies without checkpoints are
marked failed. The most recently updated conversation reopens on page reload.

Messages and reports are stored in SQLite at
`%LOCALAPPDATA%\FinanceAgent\history.sqlite3` on Windows. Override with
`HISTORY_DB_PATH` if needed. Sensitive fields are encrypted with **AES-256-GCM**:
questions, titles/model selections, reports/evidence, errors, preferences and
execution checkpoints. Each database has its own encryption key in the approved
OS credential store. IDs, timestamps, status, schema and context boundaries
remain visible; this is not whole-database encryption. Protect the OS account,
disk and backups. An existing database's missing key is an error, never a reason
to generate a replacement or discard history. Keep its OS-protected key available
when backing up/restoring history; copying the database alone is not sufficient.
App API credentials, broker access
tokens and raw model reasoning traces are not included in stored records.
Do not paste credentials into chat messages. Deletion removes the conversation and its
turns locally with SQLite secure deletion; remote providers may retain data under
their own policies. Run only one server process against a history database.

**Clear context** excludes all earlier messages and portfolio snapshots from
future model requests in that chat, while preserving visible history, reports
and execution records. Checkpoints from before the boundary cannot resume.
Normal replay behavior is unchanged until you explicitly clear context; turning
off **Use portfolio** only prevents a fresh fetch. The authenticated endpoint is
`POST /api/conversations/{conversation_id}/context/clear`; active research returns
HTTP 409. This is a context reset, not physical deletion or a backup purge.

### Resumable web executions

Web chat turns now have versioned execution checkpoints in the same SQLite
database. Checkpoints include the request, original non-secret execution limits
and endpoint/environment, bounded working context and compaction metadata,
native/JSON tool protocol, model step count, pending tool calls and cursor,
successful evidence, tool/report errors, and a completed result awaiting delivery.
They are saved before model dispatch, after accepted model responses, and after
each tool result. Checkpoint write failures stop execution instead of silently
continuing without durability. Separate provider reasoning fields and credentials
are not checkpointed; model-facing assistant text and financial evidence can be.

One **Execution State Manager** owns status transitions, checkpoint persistence
and recovery, immutable harness plan versions, and individual execution records.
The initial plan has research and report stages and uses JSON tool actions.
The final report-only iteration appends a new version rather than rewriting
the old one. Resuming an older native-tool checkpoint preserves its protocol;
switching that run to JSON also appends a version. These are harness plans,
not model-generated reasoning.
Model requests and tool calls are separate records grouped by iteration
(portfolio preparation uses iteration 0), with attempt numbers, plan references,
timestamps, status, results and sanitized errors. Context-size retries create
another model attempt within the same iteration. Recovery preserves finished
records and records a new attempt when an unfinished tool must be retried.
Older checkpoints receive an adoption plan without fabricated past records.
Open **Execution state and plans** below a saved reply to inspect these records.

Failed or interrupted turns with recoverable work show **Resume execution**.
Protected tool calls in browser chats now pause with **Approve**, **Deny**, and
**Stop execution** controls showing the exact tool, arguments, and data scope.
Private manual-record/journal reads, broker holdings, and Tavily search need approval;
public market reads and calculations using supplied inputs do not. A read plan is
approved as one complete call before any of its steps execute. Denial is returned to
the LLM for replanning; identical denied calls are not prompted again in that run.
Approval never authorizes future calls. Optional Context & permissions checkboxes
instead preapprove the corresponding source for the whole message.

Waiting approvals are encrypted checkpoints, not blocked server workers, and survive
restart. Decisions are bound to the turn and approval ID; stale or repeated decisions
are rejected. Approve/deny continues the original model, pending-tool cursor and step
budget without another planning round just to dispatch the saved call. Finish or stop
a waiting approval before sending another message in that chat. Clearing context
expires its approval; deleting the chat removes it.

`/api/chat` defaults to `allow_tool_approval=true`. Set it to `false` for the previous
preapproval-only behavior. Approvals use
`POST /api/conversations/{conversation_id}/turns/{turn_id}/approval` with
`{"approval_id": "...", "approved": true}` (or `false`) and the session token.
CLI users can opt into interactive prompts with `research --tool-approval`; those
checkpoints are in memory only. Noninteractive CLI and `/api/research` retain explicit
permission flags; `/api/research` rejects dynamic approval mode because it has no
persisted chat in which to make a decision.

Resume continues the **same turn and run ID**, with its original model, endpoint,
permissions, context/output limits, broker environment, and step budget. Current
credentials and model capability checks still apply. The resume request does not
accept replacement questions or permissions. CLI and `/api/research` executions
do not currently persist resumable checkpoints.

* **No extra steps:** a dispatched model step counts even if its response was lost
  during interruption. Resume starts at the next unused step; it cannot extend an
  exhausted budget. Already-checkpointed tool actions may finish without another
  model step, including a pending final report.
* **No automatic refresh:** successful checkpointed market/portfolio evidence and
  original source IDs/timestamps are reused. The model receives a resumption-time
  notice and every resumed report gets an explicit stale-evidence limitation.
  Start a new message for fresh research.
* **Read-only retry semantics:** completed checkpointed tools are skipped. A tool
  interrupted before its result was committed may execute again; this is
  at-least-once recovery, not an exactly-once transaction with external services.
* **Stop is final:** user-stopped and completed turns cannot resume. Stop is
  persisted before acknowledgement so a restart cannot turn it into resumable work.
* **Explicit resume only:** there is no automatic restart, background scheduler,
  or parallel run. Resume shares the normal research lock and activity/Stop UI.
  Unsupported/corrupt checkpoint versions fail explicitly rather than restarting
  silently. Delete chat also deletes its checkpoints.

Authenticated API endpoints:

* `GET /api/conversations/{conversation_id}/turns/{turn_id}/execution` returns a
  structured status summary (phase, used/remaining steps, pending tools, evidence
  count, protocol, resume count, and `can_resume`), not the raw checkpoint payload.
* `GET /api/conversations/{conversation_id}/turns/{turn_id}/execution/records`
  adds saved plan versions, model/tool attempt records, errors and the final
  result. It excludes raw working context and separate provider reasoning, but
  tool arguments/results can contain financial data.
* `POST /api/conversations/{conversation_id}/turns/{turn_id}/resume` resumes a
  recoverable turn with no request body and returns the ordinary chat result.
  Ineligible or concurrently running executions return HTTP 409.

You can switch local models in **Settings > Models** without starting a new chat.
The saved selection applies to the next message in any local chat, preserving
earlier history and each turn's original model. A conversation records the model
used for its most recent new message. Resuming an interrupted execution still uses that execution's
original model, not the newly selected one. Wait for an active reply to finish
before saving a change.

The provider remains fixed for each conversation. Start a new chat to change
providers, so local history cannot silently move to a remote provider. Remote consent covers
the conversation context, including financial details in earlier messages,
reports and portfolio snapshots. Turning **Use portfolio** off
prevents a fresh broker fetch, but does not erase past context; start a new chat
to leave that information behind.

The full history stays on disk and in the UI. A dedicated context manager selects
up to four successful turns within a 24,000-character history allowance, then
checks the entire input before **every** model call, including tool schemas,
portfolio data, and tool results. In **Settings > Research**, configure
**Context window tokens** (default 16,384) and **Maximum output tokens** (default
4,096, including reasoning). Environment equivalents are `CONTEXT_WINDOW_TOKENS`
and `MAX_OUTPUT_TOKENS`; saved UI settings take precedence. Output plus 512 safety
tokens are reserved before calculating the input budget. Input usage is estimated
from UTF-8 bytes / 3 plus message overhead, not an exact model tokenizer count.

Automatic shrinking shortens historical questions/reports, omits older history
pairs, shortens large evidence and assistant text, then removes older completed
tool exchanges if necessary. Tool calls and their responses are removed together;
the latest exchange is retained. The system instructions, current question and
research parameters are never truncated. If essential input still cannot fit,
the request fails explicitly rather than silently discarding it.

Check **Compact context** in the composer (or set `compact_context: true` in
`/api/chat` or `/api/research`) to proactively shorten history and large evidence
for that message. The CLI equivalent is `--compact-context`. Shrinking is
deterministic, not an additional model-generated summary or external service call.
Truncated text and omitted list items are marked for the model. Reports show
context estimates and reduction counts in `context_usage`; activity shows
reductions during a run. Saved history and the complete returned evidence are
unchanged. If current evidence was reduced, the report includes an explicit
limitation. Historical citations remain separate from current evidence, and fresh
market-tool research is still required on each turn. The CLI and existing
`/api/research` remain single-request workflows without history.

Local generation uses Ollama's native `/api/chat` endpoint to set `num_ctx` and
`num_predict` explicitly. The configured window is capped at the installed model's
advertised maximum from `/api/show`. A model advertising 131,072 tokens does not
mean Ollama was previously allocating that much context; larger allocations use
more memory. Only explicit context-size HTTP 400/413 errors trigger one smaller
context retry. Other 400s are not retried as context errors.

The selected provider and model ID are saved when you click **Save settings**, even before a
message is sent, and reused for existing local chats and **New chat**. Reloading or
reopening a local chat retains this selection. Saved remote conversations remain
read-only and are not switched to a local provider. If upgrading with no saved selection, the latest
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

New research runs start with Ollama schema-constrained JSON actions, avoiding
an initial native-tool attempt even when a model advertises tools. Native
tool-calling capability is not required for new runs. Resumed runs preserve
their checkpointed protocol; an older native run that returns prose without
tool calls still switches to JSON actions on the next step.
This changes only the action transport: arguments, consent, market-tool attempts,
report schema, and current evidence citations are still validated by the same
dispatcher. Prose is not parsed as executable instructions or accepted as a
research report. In JSON mode, tool schemas are supplied in the system prompt and
tool results are explicitly marked untrusted observations; context estimation
uses the converted messages rather than assuming native-tool message overhead.
For older native runs, the Activity log announces the switch. Successful results record
`tool_protocol` (`native` or `json`). Invalid JSON action envelopes get one repair
attempt, then fail explicitly instead of repeating eight identical prompts.
The final model step advertises only `submit_report` after a market attempt or
successful evidence for a non-market financial skill. All recovery stays within the configured step limit;
step-limit errors include tool-call, report-attempt, and evidence-source counts.

A `POST /api/chat` HTTP 400 in the app's access log is not enough to diagnose the
cause: the app also returns 400 for research validation errors or exhausted agent
steps. Read the reply error in the UI or the response JSON `detail` field.
For an Ollama HTTP 400, check its server logs for model-template/tool-call parsing
errors as well as context limits. DeepSeek R1 installations that advertise `tools`
are accepted; context compaction cannot repair an incompatible template or malformed
tool output. If reasoning consumes the output limit before tool calls/report
completion, increase Maximum output tokens while retaining enough input capacity.
