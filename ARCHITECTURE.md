# CapitalCompass Agent Harness

Current architecture: local-model, single-user, read-only research. Solid arrows
represent active data/control paths; dashed arrows represent optional paths or
disabled/future components, as labeled.

```mermaid
flowchart TB
    User["User"]

    subgraph Local["Local machine"]
        UI["Browser UI<br/>Chat, history, Settings, reports<br/>Collapsed live activity and Stop"]
        CLI["Typer CLI<br/>Research, model discovery, serve"]
        API["FastAPI web boundary<br/>Loopback host/client and origin checks<br/>Session-token API authorization"]
        Gate["Local-only provider gate<br/>Reject remote research and discovery"]
        Session["Web chat orchestration<br/>Pinned conversation provider/model<br/>Single active research lock"]
        Settings["Runtime SettingsStore<br/>Settings snapshot and model defaults"]

        subgraph Harness["Agent.run: bounded tool-calling loop"]
            Context["Context builder<br/>Research instructions, runtime date, risk/horizon<br/>Last 4 successful turns, 24k-character history budget"]
            Loop["Model/tool orchestration<br/>Configured step limit; max 8 calls per step"]
            Tools["Allowlisted tool dispatch<br/>Pydantic argument validation"]
            Evidence["Per-run evidence IDs<br/>Successful results and tool errors<br/>Untrusted data, not instructions"]
            Validate["submit_report validation<br/>Strict report schema and known evidence IDs<br/>Require a market-tool attempt"]
            Repair["Validation/error feedback<br/>Ask model to repair within step budget"]
            Report["Structured research result<br/>Suggestions, risks, limitations, citations<br/>Evidence, timestamps, run ID and disclaimer"]
        end

        Provider["Provider adapter<br/>Model discovery, local tool-capability check<br/>OpenAI-compatible messages and HTTP"]
        Ollama["Local Ollama model<br/>Loopback inference; cloud models rejected"]
        Yahoo["Yahoo quote adapter<br/>yfinance: latest available daily close<br/>Currency, price date and limitations"]
        Search["Opt-in search adapter<br/>Validated ticker + fixed topic<br/>Tavily API"]
        Broker["Broker adapter<br/>Plaid Link / token exchange / disconnect<br/>Normalized accounts and holdings"]
        Control["RunControl: web Stop<br/>Cancellation checks and async HTTP cancellation<br/>Discard results of stopped synchronous calls"]
        Activity["In-memory web activity<br/>Latest run, up to 200 milestones<br/>Polled by UI; not raw model reasoning"]
        History[("SQLite history<br/>Chats, requests, reports, evidence<br/>Turn status and model defaults")]
        Secrets[("OS keyring<br/>Connection settings and API secrets<br/>Plaid tokens, separated by environment")]
        Env["Environment / optional .env<br/>Startup configuration baseline"]
        Logs["Operational logging<br/>Run IDs, stages and error types"]
        Disabled["DISABLED: remote model adapter<br/>API-key / Azure CLI authentication retained<br/>Saved configuration and history preserved"]
    end

    subgraph External["External services: separate credentials and terms"]
        YF["Yahoo Finance"]
        Tavily["Tavily and search sources"]
        Plaid["Plaid / financial institutions"]
    end

    Future["NOT IMPLEMENTED<br/>User-authorized trading<br/>Tax-document downloads and summaries"]

    User --> UI
    User --> CLI
    UI --> API
    API --> Gate
    CLI --> Gate
    Gate --> Session
    Gate -->|"CLI research directly"| Context
    Session --> Context
    API --> Settings
    CLI --> Settings
    Env --> Settings
    Settings <-->|"Read/write saved settings"| Secrets
    Settings <-->|"Model defaults"| History
    Settings -->|"Per-run configuration"| Context
    History -->|"Successful chat context"| Context
    Context --> Loop
    Loop <-->|"Model responses / tool results"| Provider
    Gate -->|"Model discovery"| Provider
    Provider <--> Ollama
    Loop --> Tools
    Tools --> Yahoo
    Tools -.->|"Search consent"| Search
    Context -.->|"Include portfolio selected: fetch once"| Broker
    API -->|"Connect / view / refresh / disconnect"| Broker
    UI -.->|"Institution login via Plaid Link"| Plaid
    Broker <--> Secrets
    Yahoo <--> YF
    Search <--> Tavily
    Broker <--> Plaid
    Yahoo --> Evidence
    Search --> Evidence
    Broker -->|"Authorized research snapshot"| Evidence
    Broker -->|"Portfolio context"| Loop
    Evidence --> Loop
    Tools -->|"submit_report"| Validate
    Evidence -->|"Valid source IDs"| Validate
    Validate -->|"Invalid"| Repair
    Tools -->|"Invalid arguments / failed tools"| Repair
    Repair --> Loop
    Validate -->|"Valid"| Report
    Report --> Session
    Session -->|"Completed / failed / stopped turns"| History
    Session --> UI
    Report -->|"CLI: JSON to terminal"| CLI
    UI -->|"Stop request through API"| Control
    Session --> Control
    Control --> Loop
    Control --> Provider
    Loop -->|"Progress callbacks"| Activity
    Session --> Activity
    Activity --> UI
    Loop --> Logs
    API --> Logs
    Gate -.->|"Blocked; no remote requests"| Disabled
    Future -.->|"Requires new permissions and safeguards"| Harness

    classDef inactive fill:#f3f4f6,stroke:#89939c,stroke-dasharray:5 5,color:#49515a;
    classDef external fill:#fff7e6,stroke:#bd8c3d,color:#45351e;
    classDef storage fill:#edf3ff,stroke:#6886ac,color:#243c59;
    class Disabled,Future inactive;
    class YF,Tavily,Plaid external;
    class History,Secrets storage;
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
* **Stopping:** pending model HTTP requests are cancelled, but an already-running
  synchronous data request may finish in the background; its result is discarded.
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
| Cancellation | [cancellation.py](src/capital_compass/cancellation.py) |
| Upstream error messages | [errors.py](src/capital_compass/errors.py) |

For data-handling and investment limitations, see the
[privacy notice](src/capital_compass/static/PRIVACY_NOTICE.md),
[financial-risk notice](src/capital_compass/static/FINANCIAL_RISK_NOTICE.md)
and [release review](RELEASE_REVIEW.md).
