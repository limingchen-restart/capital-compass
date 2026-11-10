# CapitalCompass Agent Harness

High-level architecture: local-model, single-user, read-only research. The diagram
shows the main components and data flows; implementation details and boundaries
are described below.

```mermaid
flowchart TB
    User["User"]

    subgraph Local["Local machine"]
        App["Application<br/>Web UI / API and CLI"]
        Agent["Research agent<br/>Context, tool orchestration and report validation"]
        Model["Local model<br/>Ollama"]
        Tools["Read-only tools<br/>Quotes, opt-in search and portfolio"]
        State["Execution state manager<br/>Plans, step tracking and recovery"]
        Store[("SQLite<br/>Web chats, context, results and checkpoints")]
    end

    Services["External data services<br/>Yahoo Finance, Tavily and Plaid"]

    User <--> App
    App <-->|"Research requests / reports"| Agent
    App <-->|"Web chat history"| Store
    Agent <--> Model
    Agent <--> Tools
    Agent <-->|"Execution lifecycle"| State
    State <-->|"Web checkpoint persistence / recovery"| Store
    Tools <-->|"Data retrieval"| Services

    classDef external fill:#fff7e6,stroke:#bd8c3d,color:#45351e;
    classDef storage fill:#edf3ff,stroke:#6886ac,color:#243c59;
    class Services external;
    class Store storage;
```

## Important boundaries

* **Web versus CLI:** the web layer persists conversations, serializes research,
  publishes activity and exposes Stop. CLI research invokes the same agent
  directly and prints JSON; it does not automatically save a chat or provide
  the web activity/Stop controls.
* **Local inference is not offline research:** Yahoo, optional Tavily search and
  broker operations can still contact external services.
* **Stored data:** SQLite is not encrypted by the application. Reports can retain
  portfolio evidence. Disabling a fresh portfolio fetch does not remove older
  snapshots already present in conversation context. Start a new chat to leave
  that context behind.
* **Secrets:** OS-keyring protection depends on the configured backend. Optional
  `.env` files remain plaintext; masking a secret's representation is not encryption.
* **Evidence checks are not fact verification:** schema and citation validation
  ensure the output shape and source references, not accuracy or suitability.
  Model/tool failures are reported explicitly; exhausted steps fail the run.
* **Tool protocol recovery:** prose-only native responses trigger a switch to
  schema-constrained JSON actions, not free-text parsing or fabricated reports.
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
| Context, agent loop, evidence and repair | [agent.py](src/capital_compass/agent.py) |
| Requests, tool arguments and structured reports | [schemas.py](src/capital_compass/schemas.py) |
| Provider adapter and local-only gate | [providers.py](src/capital_compass/providers.py) |
| Yahoo and Tavily adapters | [tools.py](src/capital_compass/tools.py) |
| Plaid connections and normalized holdings | [brokers.py](src/capital_compass/brokers.py) |
| Settings and secure storage | [config.py](src/capital_compass/config.py), [settings_store.py](src/capital_compass/settings_store.py) |
| Persistent conversations | [history.py](src/capital_compass/history.py) |
| Execution lifecycle, plans, records and checkpoint recovery | [execution_manager.py](src/capital_compass/execution_manager.py), [execution.py](src/capital_compass/execution.py) |
| Context snapshots and SQLite store | [context.py](src/capital_compass/context.py), [history.py](src/capital_compass/history.py) |
| Cancellation | [cancellation.py](src/capital_compass/cancellation.py) |
| Upstream error messages | [errors.py](src/capital_compass/errors.py) |

For data-handling and investment limitations, see the
[privacy notice](src/capital_compass/static/PRIVACY_NOTICE.md),
[financial-risk notice](src/capital_compass/static/FINANCIAL_RISK_NOTICE.md)
and [release review](RELEASE_REVIEW.md).
