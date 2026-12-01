# CapitalCompass Privacy Notice

Reviewed: 2026-11-09 (UTC). Scope: the current local, single-user application.

This notice explains the software's default behavior. It is not a complete
privacy policy for an organization hosting or operating the software for other
people. Such an operator must identify itself, provide a contact channel and
document its own legal bases, purposes, retention, disclosures and rights process.

Remote models are temporarily disabled while authentication is being resolved.
The UI, API and CLI cannot initiate remote model discovery or research. Saved
remote credentials and historical reports remain stored. Remote-model and
Azure authentication descriptions below document the retained implementation
and prior disclosures, not capabilities available in the current local-only mode.
Market-data, search and broker requests may still leave your computer.

Manual financial records and scheduled monitoring are also supported. Records
are confirmed by the user, stored in separate encrypted SQLite tables and
retrieved by the agent only after approval of its exact tool call, or the turn's
optional **Manual financial data** preapproval. Browser chats show the tool,
arguments and source scope with Approve/Deny controls before protected operations.
Read plans require approval before any listed step runs. Approval applies only to
that call unless a source was explicitly preapproved for the whole message.
Previously saved reports can still contain personal facts when that permission
is off; use **Clear context** to exclude prior conversation turns.

## Information handled by the application

The app handles your questions, investment preferences, model/provider choices,
reports, citations, tool evidence, timestamps and reply status or errors.
Questions and reports can contain financial or other personal information.

If you connect a broker, the app handles institution labels and connection
tokens. When holdings are requested, it retrieves account types, balances,
security details, quantities, values, price dates and available cost bases.
Account identifiers are removed from model-facing holdings, but these financial
details are not anonymous.

Do not put passwords, API secrets, Social Security numbers or unnecessary
personal information in chat. Tax-document upload/download and trading are
not implemented in this release.

## Local storage and retention

* Chat requests, reports and evidence are stored in SQLite. The default Windows
  path is `%LOCALAPPDATA%\FinanceAgent\history.sqlite3`, retained for compatibility
  with the previous project name. `HISTORY_DB_PATH` can change the location.
* Web research also saves execution checkpoints in that database, including
  intermediate model-facing messages, tool arguments/results, portfolio snapshots,
  non-secret execution configuration, counters and pending actions. The execution
  state manager also retains harness plan versions and per-attempt model/tool
  records with timestamps, status, results and sanitized errors. The authenticated
  execution viewer/API can display these records, including financial tool data. Failed runs
  can therefore retain financial data even without a completed report. These
  checkpoints support explicit resume and are deleted with their conversation.
  Waiting approval requests and decisions are encrypted in those checkpoints and
  survive restart. Denied calls do not retrieve their protected data.
  Separate provider reasoning fields and API/broker credentials are not checkpointed.
* Sensitive history fields use authenticated AES-256-GCM encryption with a
  per-database key in approved OS credential storage. IDs, timestamps, status,
  table structure and the context boundary remain visible; this is field-level
  encryption, not whole-file encryption. There is no automatic chat expiration.
  Protect the OS account, disk and backups. Losing the encryption key makes
  history unreadable; the app never silently creates a replacement for an
  existing encrypted database. Older plaintext databases are rejected without
  migration or deletion; use a new `HISTORY_DB_PATH`.
* A portfolio snapshot used for research can be saved inside a report's evidence.
  Viewing holdings alone does not create a separate app holdings cache.
* Confirmed manual profiles, accounts/cash, assets, liabilities, open lots,
  transactions and goals use separate protected financial-document tables in the
  same SQLite database. The financial decision journal retains original reports
  and evidence, clarifications, separately observed outcomes and monitoring
  reports. Completed CLI analyses are journaled too. These records survive
  conversation deletion and have no automatic expiration. Saving a replacement
  financial snapshot does not erase previously journaled evidence.
* Opt-in monitoring retains watchlist thresholds, scheduling/deduplication state,
  public-price snapshots and optional portfolio-health reports. It runs only while
  the local server is running. Symbols go to Yahoo, SEC and FRED public-data
  endpoints; financial balances and identifiers are not added to public queries.
  SEC requests include the contact email explicitly configured in `SEC_USER_AGENT`.
  Monitoring results are local journal entries, not emails or push notifications.
* Saved connection settings, API keys, broker tokens/labels and history encryption
  keys require a directly selected Windows Credential Manager, macOS Keychain,
  Secret Service or KWallet backend. Plaintext, fallback and chained keyring
  backends are rejected. This does not protect against a compromised running
  OS account. `SecretStr` masking is not encryption.
* Optional `.env` configuration is plaintext and must contain only non-secret
  settings; nonempty API/broker secrets in it are rejected. Use Settings for
  OS-backed persistence, or process environment variables for session-only use.
  Saving or clearing a key in
  Settings does not remove separate copies in `.env`, environment variables,
  backups or another provider's storage.
* **Clear context** keeps visible chat history and execution records, but excludes
  all earlier turns from subsequent research, disables resuming those runs, and
  expires their pending tool approvals.
  It does not erase stored snapshots or backups. Turning off **Use portfolio**
  only disables a new fetch; use Clear context or New chat to leave prior
  portfolio context behind, and Delete chat to remove the saved conversation.
* The browser keeps the local session token in JavaScript memory and temporarily
  stores a Plaid Link token in sessionStorage for OAuth resumption. The Link
  token is removed on successful login or exit callbacks.
* Activity milestones are kept in server memory for the most recent run,
  limited to 200 events. Separate internal model-reasoning fields are not
  deliberately saved by the harness.
* yfinance creates separate local market-metadata and cookie caches in its
  `py-yfinance` cache directory. Deleting a CapitalCompass chat does not delete
  those library-managed caches.

## External services and disclosures

Local inference does not mean the application is entirely offline.

| Service | Information sent or exposed | When |
|---|---|---|
| Local Ollama endpoint | Current question, selected preferences, bounded prior successful chat context, and any included portfolio snapshot or tool evidence | Local-model research |
| Configured remote model endpoint | The corresponding model context, which can include financial information, plus authentication credentials | Remote-model research requires explicit remote consent |
| Yahoo Finance | Requested symbols and ordinary network/request information | Market-data tools; these may run with either model provider |
| Tavily | Validated ticker/topic search queries, API credentials and ordinary request information | Exact-call approval or optional per-message Web search preapproval |
| Plaid and the connected institution | Connection/login information in Plaid's flow; API credentials/tokens and requests for institution/account information | Connecting, refreshing, viewing holdings, disconnecting, or authorized portfolio research |
| Microsoft identity services/Azure CLI | Authentication-related information under your Azure CLI account | Azure CLI authentication, if selected |

Plaid Link loads a third-party browser SDK from Plaid's CDN when connecting.
That flow is governed by Plaid and the institution's privacy practices.
The app does not collect broker login passwords through its own form.

Model discovery also contacts the chosen provider, but does not intentionally
include your chat or portfolio. Review the configured endpoint before granting
remote consent; endpoint settings can be changed.

Search queries are constrained to ticker/topic pairs rather than arbitrary
portfolio text, but may still reveal investment interests. Tavily's published
policy says queries may be shared with third-party search index providers and,
unless the customer contract specifies otherwise, portions may be used to
improve responses. Do not assume query deletion or a no-training guarantee.

Tavily's terms also prohibit inputs containing certain sensitive information,
including financial-account credentials, tax-return data and information subject
to GLBA/FCRA. Its standard input-use license is broad. Do not send such records
to search; consent alone does not remove those contractual restrictions.

Third parties have their own retention, security, international-transfer and
use policies. The app does not override them or guarantee their deletion of
information. Review the terms for your exact provider/account configuration:

* Yahoo: https://legal.yahoo.com/us/en/yahoo/terms/otos/index.html
* Plaid: https://plaid.com/legal/#end-user-privacy-policy
* Tavily: https://www.tavily.com/privacy
* Remote models: the privacy terms and processing agreements of your chosen provider.

## Your controls and their limits

* Use a local model to avoid intentionally sending model context to a remote
  inference endpoint. Yahoo, search, broker and authentication requests may
  still leave your computer.
* Leave source preapproval checkboxes off to approve or deny each protected call.
  Deny Web search or broker calls when not needed. Connecting/viewing a
  broker alone does not authorize sending fresh holdings to a model.
* Earlier reports or portfolio snapshots can remain in conversation context
  even with Use portfolio off. Start a new chat to leave that context behind.
* Delete a chat to remove its local conversation and turns. SQLite secure
  deletion is enabled, but deletion does not erase remote copies, backups,
  exports, screenshots, browser/OS artifacts or guarantee forensic erasure.
  Saved model defaults remain independent of chat deletion.
* Disconnect all revokes and removes broker items as each request succeeds.
  Errors are reported; review remaining connections after a partial failure.
  Disconnecting does not delete historical reports or all records held by Plaid.
* Stop prevents further agent steps and cancels the pending model request.
  It does not undo data already sent. An existing read-only data request may
  finish in the background, and a provider may continue processing or billing.
  Stopped runs cannot resume. Explicitly resuming a failed/interrupted run reuses
  saved evidence and original permissions; evidence may be stale and an unfinished
  read-only request may be sent again.

## Logs, maintainers and hosted deployments

Application logging focuses on operation IDs, stages and error types. Server
access logs include request paths and network metadata; third-party libraries,
debugging or an operator's logging setup can record additional diagnostics.
CLI research prints report JSON to the terminal, which can be retained by shell
logging or redirection. Review logs and reports before sharing them.
There is no built-in application
analytics or automatic crash-report upload configured to a project-maintainer
service. Operating your own copy does not automatically give maintainers access
to your chat database.

The app is not an authenticated multi-user hosted service. Do not expose it to
the Internet as-is. Before hosting for others, provide appropriate authentication,
separation of users' data, security controls, privacy contacts, retention/deletion
procedures and required contractual or legal notices.

For instance-specific privacy questions or deletion requests, contact the person
or organization operating that instance. Software issues may be reported through
the project's support channel; do not include financial records or credentials.
