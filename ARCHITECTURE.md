# CapitalCompass Agent Harness

Component architecture: local-model, single-user, read-only research. The diagram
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
            Dispatch["Tool dispatcher<br/>Allowlist, consent and argument checks"]
            Validate["Evidence and report validation<br/>Source IDs, schema and citation checks"]
            State["Execution state manager<br/>Status, plan versions, step attempts and recovery"]
        end

        Provider["Model adapter<br/>Capabilities and JSON tool actions"]
        Model["Local model<br/>Ollama"]
        Tools["Read-only data adapters<br/>Quotes, opt-in search and portfolio"]
        Store[("Protected history store<br/>SQLite: chats, results and execution checkpoints")]
        Secrets[("OS credential storage<br/>API / broker secrets and history encryption key")]
    end

    Services["External data services<br/>Yahoo Finance, Tavily and Plaid"]

    User <--> App
    App -->|"Request and permitted chat history"| Context
    App <-->|"Web chat history"| Store
    Context <-->|"Budgeted messages / new observations"| Loop
    Loop <-->|"Model requests / actions"| Provider
    Provider <--> Model
    Loop -->|"Requested actions"| Dispatch
    Dispatch -->|"Authorized data requests"| Tools
    Tools -->|"Tool results / errors"| Loop
    Dispatch -->|"submit_report and evidence"| Validate
    Validate -->|"Repair feedback"| Loop
    Validate -->|"Validated report"| App
    Loop <-->|"Plans, records, results and errors"| State
    Context <-->|"Context snapshots / recovery"| State
    State <-->|"Web checkpoint persistence / recovery"| Store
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

* **Agent loop:** coordinates model calls, dispatches authorized actions, collects
  evidence and feeds validation errors back to the model within a fixed step budget.
* **Context manager:** selects recent chat history, estimates input size, compacts
  working messages and snapshots/restores context. Compaction does not overwrite
  full saved evidence; Clear context controls which older turns can be replayed.
* **Execution state manager:** tracks overall status, immutable harness plan
  versions, separate model/tool attempts, results and errors. Web checkpoints
  persist this state and working context together for explicit recovery.
* **Evidence and report validation:** associates tool results with source IDs and
  checks report structure and citations before returning a report. Failed checks
  return feedback to the loop rather than bypassing validation.

## Important boundaries

* **Web versus CLI:** the web layer persists conversations, serializes research,
  publishes activity and exposes Stop. CLI research invokes the same agent
  directly and prints JSON; it does not automatically save a chat or provide
  the web activity/Stop controls.
* **Local inference is not offline research:** Yahoo, optional Tavily search and
  broker operations can still contact external services.
* **Stored data:** sensitive SQLite fields (questions, titles/model selections,
  reports/evidence, errors, preferences and execution checkpoints) use authenticated
  AES-256-GCM encryption with a per-database key in OS credential storage.
  IDs, timestamps, status, schema and the context boundary remain visible.
  Reports can retain portfolio evidence; **Clear context** excludes earlier turns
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
  bounded, and the final research step is reserved for report submission.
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

| Component | Implementation |
|---|---|
| Browser workspace | [index.html](src/capital_compass/static/index.html), [app.js](src/capital_compass/static/app.js), [style.css](src/capital_compass/static/style.css) |
| Web boundaries, orchestration, activity and Stop endpoints | [web.py](src/capital_compass/web.py) |
| CLI entry points | [cli.py](src/capital_compass/cli.py) |
| Agent loop, tool dispatch, evidence and repair | [agent.py](src/capital_compass/agent.py) |
| Context management: history, budgets, compaction and snapshots | [context.py](src/capital_compass/context.py) |
| Requests, tool arguments and structured reports | [schemas.py](src/capital_compass/schemas.py) |
| Provider adapter and local-only gate | [providers.py](src/capital_compass/providers.py) |
| Yahoo and Tavily adapters | [tools.py](src/capital_compass/tools.py) |
| Plaid connections and normalized holdings | [brokers.py](src/capital_compass/brokers.py) |
| Settings and secure storage | [config.py](src/capital_compass/config.py), [settings_store.py](src/capital_compass/settings_store.py) |
| Native credential enforcement and authenticated history encryption | [secure_storage.py](src/capital_compass/secure_storage.py) |
| Persistent conversations and protected SQLite access | [history.py](src/capital_compass/history.py) |
| Execution lifecycle, plans, records and checkpoint recovery | [execution_manager.py](src/capital_compass/execution_manager.py), [execution.py](src/capital_compass/execution.py) |
| Cancellation | [cancellation.py](src/capital_compass/cancellation.py) |
| Upstream error messages | [errors.py](src/capital_compass/errors.py) |

For data-handling and investment limitations, see the
[privacy notice](src/capital_compass/static/PRIVACY_NOTICE.md),
[financial-risk notice](src/capital_compass/static/FINANCIAL_RISK_NOTICE.md)
and [release review](RELEASE_REVIEW.md).
