# CapitalCompass Agent Harness

Component architecture: local-model, single-user, read-only financial decision support. The diagram
calls out the agent harness and its supporting services without showing every
endpoint or implementation helper.

```mermaid
flowchart TB
    User["User"]

    subgraph Local["Local machine"]
        App["Application<br/>Web UI / API and CLI"]
        subgraph Harness["Agent harness"]
            Context["Context manager<br/>History, token budgets and compaction"]
            Loop["Agent loop<br/>Bounded model-action-result iterations"]
            Planner["Planner<br/>LLM decisions, protocol repair and context retries"]
            Dispatch["Tool dispatcher<br/>Allowlist, consent and argument checks"]
            Validate["Evidence and report validation<br/>Source IDs, schema and citation checks"]
            State["Execution state<br/>Status, plans, step attempts and lifecycle"]
            Checkpoints["Checkpoint store<br/>Encrypted persistence and recovery"]
        end

        Provider["Model adapter<br/>Capabilities and JSON tool actions"]
        Model["Local model<br/>Ollama"]
        Tools["Read-only data adapters<br/>Quotes, opt-in search and portfolio"]
        Skills["Progressive skill catalog<br/>Versioned instructions and tool permissions"]
        Finance["Financial data service<br/>Validated manual snapshots and CSV imports"]
        Math["Deterministic calculations<br/>Portfolio, retirement, tax, risk and valuation"]
        Monitor["Opt-in scheduler<br/>Watchlist and portfolio reviews"]
        Store[("Protected history store<br/>SQLite: chats, results and execution checkpoints")]
        Secrets[("OS credential storage<br/>API / broker secrets and history encryption key")]
    end

    Services["External data services<br/>Yahoo Finance, SEC EDGAR, FRED, Tavily and Plaid"]

    User <--> App
    App -->|"Request and permitted chat history"| Context
    App <-->|"Web chat history"| Store
    Context <-->|"Budgeted messages / new observations"| Loop
    Loop <-->|"Next-action decisions"| Planner
    Planner <-->|"Model requests / actions"| Provider
    Provider <--> Model
    Loop -->|"Requested actions"| Dispatch
    Loop <--> Skills
    Dispatch --> Finance
    Dispatch --> Math
    Finance <--> Store
    App <--> Finance
    Monitor --> Tools
    Monitor --> Math
    Monitor <--> Store
    Dispatch -->|"Authorized data requests"| Tools
    Tools -->|"Tool results / errors"| Loop
    Dispatch -->|"submit_report and evidence"| Validate
    Validate -->|"Repair feedback"| Loop
    Validate -->|"Validated report"| App
    Loop <-->|"Plans, records, results and errors"| State
    Planner -->|"Model attempts"| State
    Loop -->|"State and context snapshots"| Checkpoints
    Context <-->|"Context snapshots / recovery"| Checkpoints
    Checkpoints <--> State
    Checkpoints <-->|"Web checkpoint persistence / recovery"| Store
    App <-->|"Saved connection settings"| Secrets
    Store -->|"Retrieve encryption key"| Secrets
    Tools -->|"Retrieve broker tokens"| Secrets
    Tools <-->|"Data retrieval"| Services

    classDef external fill:#fff7e6,stroke:#bd8c3d,color:#45351e;
    classDef storage fill:#edf3ff,stroke:#6886ac,color:#243c59;
    class Services external;
    class Store storage;
    class Secrets storage;
```

## Harness responsibilities

* **Agent orchestrator:** implements the bounded loop, coordinates components,
  schedules requested tools and saves final reports or clarification turns. It
  does not call model providers, dispatch financial operations or run SQLite queries.
* **Planner:** owns provider capability validation, LLM calls, next-action decisions,
  context-size retries and bounded tool-protocol repair. It records model attempts
  but never executes the requested financial tools.
* **Tool executor:** owns tool definitions, authorization, typed input/output
  validation, read execution and DAG scheduling. Results distinguish observations,
  skill loading, reports, clarifications and explicit errors.
* **Skill manager:** owns discovery, instructions, versions and loaded-skill tool
  permissions. It neither accesses financial records nor invokes the LLM.
* **Context manager:** selects recent chat history, estimates input size, compacts
  working messages and snapshots/restores context. Compaction does not overwrite
  full saved evidence; Clear context controls which older turns can be replayed.
* **Execution state:** holds status, immutable harness plan versions, model/tool
  attempts, results, counters and errors. Its lifecycle helper has no persistence.
* **Checkpoint store:** owns serialization validation, encrypted SQLite persistence,
  recovery, resume eligibility and atomic checkpoint/turn finalization.
* **Evidence and report validation:** associates tool results with source IDs and
  checks report structure and citations before returning a report. Failed checks
  return feedback to the loop rather than bypassing validation.

## Important boundaries

* **Web versus CLI:** the web layer persists conversations, serializes research,
  publishes activity and exposes Stop. CLI research invokes the same agent
  directly and prints JSON; it does not automatically save a chat or provide
  the web activity/Stop controls. Completed CLI analyses do save a financial
  journal entry, independently of conversation history.
* **Live activity:** the authenticated activity route streams SSE snapshots when
  `Accept: text/event-stream` is supplied (plain JSON remains available for initial
  discovery and compatibility). Threaded progress callbacks notify event-loop
  listeners without polling. Each listener sends the latest bounded 200-event
  snapshot, coalescing rapid updates, with 15-second idle heartbeats and cleanup
  on disconnect. Streaming fetch preserves session-header authentication; browser
  reconnects replay current state without cancelling the research worker.
* **Local inference is not offline research:** Yahoo, optional Tavily search and
  broker operations can still contact external services.
* **Stored data:** sensitive SQLite fields (questions, titles/model selections,
  reports/evidence, errors, preferences and execution checkpoints) use authenticated
  AES-256-GCM encryption with a per-database key in OS credential storage.
  IDs, timestamps, status, schema and the context boundary remain visible.
  Separate financial-document and journal tables hold encrypted manual snapshots,
  monitoring state/reports and recommendations/outcomes. These are independent of
  conversation deletion. Reports can retain portfolio evidence; **Clear context** excludes earlier turns
  from future research and blocks their checkpoint resumes without deleting history.
  Turning off a fresh portfolio fetch alone does not clear context.
* **Secrets:** only directly selected Windows Credential Manager, macOS Keychain,
  Secret Service or KWallet backends are accepted; insecure/fallback/chained
  backends fail explicitly. `.env` remains plaintext and is limited to non-secret
  configuration. Nonempty API/broker secret values in it are rejected.
  Encryption protects stored data, not a compromised running OS account or
  financial information deliberately sent to an authorized provider.
* **Evidence checks are not fact verification:** schema and citation validation
  ensure the output shape and source references, not accuracy or suitability.
  Model/tool failures are reported explicitly; exhausted steps fail the run.
* **Tool protocol:** new runs start with schema-constrained JSON actions rather
  than native tool calls. Resumed runs preserve their saved protocol; prose-only
  responses from older native runs trigger a switch to JSON actions.
  There is no free-text parsing or fabricated report fallback.
  The same tool/consent/evidence validation applies. JSON envelope repair is
  bounded, and the final evidence-backed step is reserved for report submission.
  Profile/retirement tasks can finish with financial evidence without an unrelated
  market fetch; investment and buy/sell tasks still require a market attempt.
* **Stopping:** pending model HTTP requests are cancelled, but an already-running
  synchronous data request may finish in the background; its result is discarded.
* **Resuming:** web chat persists structured execution state in SQLite. Explicit
  resume continues a failed/interrupted turn with its original step budget and
  permissions. Checkpointed evidence is reused with timestamps and a stale-data
  limitation. Pending read-only tools may repeat if their results were not
  committed. Stopped/completed turns cannot resume; exhausted budgets are not
  extended. CLI and single-request research have no checkpoint persistence.
* **Execution state manager:** one coordinator owns lifecycle transitions,
  atomic checkpoint persistence/recovery, append-only harness plan versions,
  and separate model/tool attempt records grouped by iteration. Protocol
  fallback and report-only finalization revise the plan; retries retain earlier
  attempts and completed results. The authenticated records API and reply
  viewer expose this state without raw context or separate provider reasoning.
* **No execution:** there is no trade-execution or tax-document tool in the active
  allowlist. Remote models remain blocked at application entry points.

## Implementation map

Python source is organized by responsibility under `src/capital_compass/`:

```text
capital_compass/
  cli.py                 Stable command-line entry point
  api/                   Loopback web app and financial HTTP endpoints
  configuration/         Runtime settings and protected settings persistence
  core/                  Shared schemas and error formatting
  data/                  Financial records, imports, journals and chat storage
  integrations/          Model, market-data and broker adapters
  runtime/               Agent loop, skills, context, execution and cancellation
  security/              Credential access and storage encryption
  services/              Financial calculations and scheduled monitoring
  static/                Browser UI assets and public notices
```

The CLI entry point remains `capital_compass.cli:app`. Direct web factory imports
use `capital_compass.api.web:create_app`. Financial business services and persistence
are separate from HTTP routing, while shared schemas do not depend on the web app.

The runtime follows the requested seven-component responsibility division:

```text
runtime/
  agent_orchestrator.py   AgentOrchestrator: bounded loop and component coordination
  planner.py              Planner: model interaction and next-action decisions
  tool_executor.py        ToolExecutor: authorization, validation and tool execution
  skill_manager.py        SkillManager: discovery, instructions and permissions
  context_manager.py      ContextManager: history, budgets and context snapshots
  checkpoint_store.py     CheckpointStore: encrypted persistence and recovery
  execution_state.py      ExecutionState: state schema and in-memory lifecycle
  cancellation.py         Shared cancellation primitive
```

Finance-specific tool operations live in
[financial_tools.py](src/capital_compass/services/financial_tools.py), outside the
runtime. Existing version-1 checkpoint JSON remains readable and database tables
are unchanged. Optional financial-context and tool-approval state fields default
to no attempt, no approval, and no denied calls for older checkpoints. Legacy
requests default to preapproval-only mode; no migration is required.

| Component | Implementation |
|---|---|
| Browser workspace | [index.html](src/capital_compass/static/index.html), [app.js](src/capital_compass/static/app.js), [style.css](src/capital_compass/static/style.css) |
| Web boundaries, orchestration, activity and Stop endpoints | [web.py](src/capital_compass/api/web.py) |
| CLI entry points | [cli.py](src/capital_compass/cli.py) |
| Agent loop and component coordination | [agent_orchestrator.py](src/capital_compass/runtime/agent_orchestrator.py) |
| LLM interaction, next actions and protocol/context retries | [planner.py](src/capital_compass/runtime/planner.py) |
| Context management: history, budgets, compaction and snapshots | [context_manager.py](src/capital_compass/runtime/context_manager.py) |
| Requests, tool arguments and structured reports | [schemas.py](src/capital_compass/core/schemas.py) |
| Provider adapter and local-only gate | [providers.py](src/capital_compass/integrations/providers.py) |
| Yahoo and Tavily adapters | [tools.py](src/capital_compass/integrations/tools.py) |
| Plaid connections and normalized holdings | [brokers.py](src/capital_compass/integrations/brokers.py) |
| Settings and secure storage | [config.py](src/capital_compass/configuration/config.py), [settings_store.py](src/capital_compass/configuration/settings_store.py) |
| Native credential enforcement and authenticated history encryption | [secure_storage.py](src/capital_compass/security/secure_storage.py) |
| Persistent conversations and protected SQLite access | [history.py](src/capital_compass/data/history.py) |
| Encrypted execution persistence and recovery | [checkpoint_store.py](src/capital_compass/runtime/checkpoint_store.py) |
| Execution state, plans, records and in-memory lifecycle | [execution_state.py](src/capital_compass/runtime/execution_state.py) |
| Cancellation | [cancellation.py](src/capital_compass/runtime/cancellation.py) |
| Upstream error messages | [errors.py](src/capital_compass/core/errors.py) |
| Progressive skill discovery, instructions and tool permissions | [skill_manager.py](src/capital_compass/runtime/skill_manager.py) |
| Finance-specific read operations and typed registry | [financial_tools.py](src/capital_compass/services/financial_tools.py) |
| Authorized tool execution, report validation, DAGs and read budgets | [tool_executor.py](src/capital_compass/runtime/tool_executor.py) |
| Financial models, encrypted document repository, CSV import and decision journal | [finance.py](src/capital_compass/data/finance.py) |
| Deterministic portfolio, retirement, tax, performance, allocation and valuation | [calculations.py](src/capital_compass/services/calculations.py) |
| Public Yahoo adapter, SEC filings/XBRL facts and FRED series | [market.py](src/capital_compass/integrations/market.py) |
| Opt-in scheduler, watchlist checks and periodic portfolio reviews | [monitoring.py](src/capital_compass/services/monitoring.py) |
| Authorized financial management and monitoring API | [finance_api.py](src/capital_compass/api/finance_api.py) |
| Financial editor, dashboard, watchlist and journal | [finance.js](src/capital_compass/static/finance.js) |

## Financial architecture boundaries

Financial documents and conversation context use separate tables in the same
encrypted SQLite database. The user confirms complete snapshots or CSV replacement;
the LLM receives only typed read tools. Open acquisition lots are authoritative,
while transactions are an independent journal: no implicit replay, synchronization
or corporate-action reconciliation occurs. Broker holdings remain a separate,
explicitly authorized context source and are never automatically merged.

Skills are a packaged Python catalog, not a filesystem instruction loader.
Each has a compact description, version, full instructions and a tool permission
list, including discoverable tool names. The model selects `load_skill`; the runtime
exposes specialized tools on subsequent iterations. Manual-record access requires
explicit preapproval or an exact-call approval. With `allow_tool_approval`, protected
tools remain discoverable before consent. Core reads are available immediately:
`get_financial_context` returns a coherent saved profile/accounts/assets/liabilities/
goals/open-lots snapshot, excluding the transaction journal; `get_broker_holdings`
returns this turn's approved broker snapshot under the existing `portfolio` source
ID without duplicating its initial fetch. The request context describes each data
source, its approval state and the corresponding UI control.

The executor validates arguments, availability, and complete read-plan dependencies
before requesting approval. The orchestrator persists `waiting_approval` at the exact
pending-call cursor before dispatching any protected operation, then releases the
worker. The authenticated approval endpoint atomically records an approve/deny
decision for that turn and unique approval ID, preserving the original request and
configuration. Approval applies only to the saved call; denial becomes model-visible
repair feedback, with identical denied calls blocked for the rest of the run.
Unapproved batches execute no steps. Waiting turns survive startup recovery and can
be stopped without a live worker. Clear-context and deletion invalidate decisions.
Personalized report validation uses already-retrieved evidence rather than reading
private records again outside a tool approval.

Before `ask_user` can pause an approved manual-data request, the runtime requires
an attempted financial-context read or successful profile/goals/portfolio review.
Premature clarification receives tool-error feedback so the LLM can retrieve and
replan. Actual retrieval failures permit clarification rather than hiding the error.
Financial-context evidence satisfies profile/goals review for personalized reports,
but deterministic portfolio calculation is still required. Missing records and
goals are not invented, and broker data is never treated as a source of personal goals.
Loaded skills, requested plans, evidence and tool arguments are checkpointed;
there is no separate persistence of hidden reasoning.

Read plans accept up to eight uniquely identified operations and explicit
dependencies. Cycles and unknown/unloaded tools are rejected before execution;
eligible reads run with up to four workers. Results become evidence only when
the plan completes successfully. If a read fails, the model receives an explicit
error and can replan within its remaining step budget. Only transient HTTP
failures get one automatic retry. Standard reads have 45-second timeouts;
portfolio pricing checks a separate total budget between bounded price batches.
An already-dispatched synchronous library request may finish after cancellation
or timeout, but its discarded result cannot become report evidence.

Calculation tools use explicit assumptions and validated inputs. Monetary values
use Decimal; risk/time-series statistics and XIRR output are numerical estimates.
Reports distinguish facts and opinions, and reject unknown evidence IDs.
Personalized buy/sell actions require the advisor skill and material personal
inputs; missing lots/basis or profile/goals require clarification or research-only
actions. A clarification completes its recorded turn, not the financial analysis;
the next chat turn incorporates the question/answer and obtains fresh evidence.

Monitoring is opt-in and local-server-bound, not an OS service. Settings,
deduplication state, recommendations and outcomes are persisted separately from
chats. Scheduled dispatch saves the next due time before public network requests
to avoid tight outage/restart retries. Price/earnings/news checks and deterministic
financial health reviews produce explicit completed/partial/failed reports in
the journal, not trades or push notifications.

For data-handling and investment limitations, see the
[privacy notice](src/capital_compass/static/PRIVACY_NOTICE.md),
[financial-risk notice](src/capital_compass/static/FINANCIAL_RISK_NOTICE.md)
and [release review](RELEASE_REVIEW.md).
