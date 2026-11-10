# CapitalCompass Release Rights and Third-Party Terms Review

Reviewed: 2026-11-09 (UTC). Application version: 0.1.0.

This is a technical/documentary review, not legal advice, a copyright-ownership
attestation, a regulatory opinion or approval to launch a financial service.
Public terms and installed dependency metadata were inspected. Your actual
provider agreements, jurisdictions, data licenses and ownership documents were
not available for review.

Current availability update: remote model research and discovery are temporarily
disabled in the UI, API and CLI pending authentication fixes. Their implementation,
settings and history are retained. External research/broker tools remain enabled;
local-only inference does not remove the provider/data-use obligations below.

## Conclusion

The original warning is justified, with an important distinction: publishing
software source is not the same as distributing third-party data, shipping a
bundled executable or offering a hosted financial service.

The repository has an Apache-2.0 license, and package metadata now declares
that license and includes the LICENSE file in distributions. This licenses
project code only to the extent its contributors have the necessary rights.
It does not relicense dependencies, downloaded model weights, search snippets,
Yahoo data, Plaid data or future tax documents.

**Release gates remain open:** contributor ownership/approval, data/service
permissions for the intended deployment, and compliance for bundled dependencies.
A disclaimer does not establish ownership or eliminate regulatory obligations.

## 1. Rights to publish: not verified

Commit authorship and AI assistance do not establish legal ownership. Before
publishing, the person or organization with authority to release the project
must confirm:

- [ ] Contributors have rights to license their contributions under Apache-2.0.
- [ ] Required employer, client or contractor approvals have been obtained, if applicable.
- [ ] Copied/adapted code, assets and documentation have identified permissions
      and retained required attribution.
- [ ] Applicable AI-tool terms, organizational policies and provenance review
      permit the intended release; AI generation is not an ownership guarantee.
- [ ] The project name/branding and any third-party trademarks are appropriately used.
- [ ] Current files, commit history, releases and sample data contain no secrets,
      personal financial information or unauthorized third-party datasets.

The current tracked-file check found no matches for `.env`, `*.sqlite3`,
`.venv/*` or `dist/*`. This is not a secret scan or a review of the full Git history.
No ownership or employer approval is inferred from that result.

## 2. Dependency licenses

The [dependency snapshot](DEPENDENCY_LICENSES.csv) covers 59 resolved runtime
packages on this Windows environment, plus the direct build/test tools below.
Version ranges in pyproject.toml are not a lock file. Other platforms, extras,
future versions and native libraries bundled inside wheels require their own
review.

### Direct dependencies and tooling

| Component | Inspected version | License reported by installed metadata |
|---|---|---|
| FastAPI | 0.162.0 | MIT |
| Uvicorn | 0.54.0 | BSD-3-Clause |
| HTTPX | 0.28.1 | BSD-3-Clause |
| azure-identity | 1.27.0 | MIT |
| pydantic-settings | 2.16.2 | MIT |
| yfinance | 0.2.66 | Apache-2.0; installed LICENSE.txt verified |
| keyring | 25.7.0 | MIT |
| Typer | 0.27.3 | MIT |
| Hatchling, build tool | 1.33.0 | MIT |
| pytest, test tool | 9.2.0 | MIT |
| Ruff, development tool | 0.17.3 | MIT |

These direct licenses are generally usable alongside Apache-2.0, subject to
their conditions. **The runtime closure is not entirely permissively licensed.**

### Findings requiring attention

* **frozendict 2.5.1: LGPL-3.0-only.** Installed metadata and its LGPLv3 license
  text confirm this. Python importing a separately replaceable library does not
  automatically require relicensing all application code, but distributors
  must assess the actual LGPL obligations for the library/combined work,
  especially in bundled or frozen executables. Preserve applicable LGPL/GPL
  texts/notices and satisfy source, modification and replacement/relinking
  requirements where applicable. Do not label the whole dependency stack Apache-only.
* **certifi 2026.10.23: MPL-2.0.** Preserve its notices and satisfy applicable
  file-level source obligations when distributing covered files, especially modifications.
* **peewee 4.5.3:** metadata did not identify a license; the installed LICENSE
  contains the MIT grant. This ambiguity was resolved by reading that file.
* **python-dateutil 3.0.0:** metadata says "Dual License"; the installed license
  describes Apache-2.0-covered contributions and legacy BSD-3-Clause-covered
  material. Retain both applicable notices; do not assume all files are exclusively Apache.
* **NumPy, curl-cffi, cryptography and other binary packages:** a top-level
  package label is not a complete inventory of bundled native code. Preserve
  supplied license/notice files and review the exact wheel or executable you distribute.
* **Ollama/model weights:** not covered by this Python-package snapshot. Check
  licenses and acceptable-use terms for each downloaded model and deployment.

Publishing project source with dependencies installed separately differs from
redistributing those dependencies. If you vendor code, ship an environment,
container, installer or executable, include the required third-party texts,
attributions and any corresponding source/source offers. This report is not
a substitute for those required notices.

Relevant license references:
[Apache-2.0](https://www.apache.org/licenses/LICENSE-2.0),
[LGPLv3](https://www.gnu.org/licenses/lgpl-3.0.html),
[MPL-2.0 FAQ](https://www.mozilla.org/en-US/MPL/2.0/FAQ/).

## 3. Yahoo / yfinance: permission gate

[yfinance 0.2.66's README](https://github.com/ranaroussi/yfinance/blob/0.2.66/README.md)
states that it is unofficial, not endorsed by Yahoo, and intended for research/
education, with Yahoo Finance API use intended for personal use. It explicitly
directs users to Yahoo's terms for downloaded data rights.

[Yahoo Terms of Service](https://legal.yahoo.com/us/en/yahoo/terms/otos/index.html),
section 2.4(9), restrict automated data collection without prior permission.
Sections 2.5 and 2.8 also restrict commercial reuse and make clear that access
does not grant ownership of service content.
[Yahoo Developer API Terms](https://legal.yahoo.com/us/en/yahoo/terms/product-atos/apiforydn/index.html),
section 1(g)(4), restrict selling/sharing API access and deriving income unless
the relevant API documents or express written permission allow it.

The developer API terms are not proof that yfinance's particular unofficial
endpoints are authorized. "Personal use" or "research only" is not blanket
permission for automated access.

**Action:** determine the applicable permissions for the actual endpoints and
deployment. Obtain express permission or use an appropriately licensed feed
before commercial/hosted use or data redistribution. Do not publish copied
market-data exports, broker snapshots or demo reports as if Apache-2.0 covered them.

## 4. Plaid: account, consent and data-distribution gate

The [Developer Policy](https://plaid.com/legal/#developer-policy), effective
April 19, 2026, governs developer access alongside the actual Plaid agreement.
It requires compliance with financial-data/privacy/security laws and limits
data use to authorized purposes. Its Prohibited Conduct section restricts:

* Selling/renting End User Data.
* Collecting/storing credentials or End User Data beyond what is authorized,
  required, permitted by Plaid and permitted by applicable law.
* Transferring, syndicating or distributing services or End User Data without
  express prior written permission.

The [End User Privacy Policy](https://plaid.com/legal/#end-user-privacy-policy)
expressly does not cover the developer application's own handling of data.

**Action:** review your exact account agreement and production approval; do not
share developer credentials. Confirm that holdings passed to a model and saved
in chat evidence are within the user's authorization and contractual permissions.
Document retention, deletion, security and any remote-model disclosure. The
app's checkboxes and these notices alone are not a full compliance program.

## 5. Tavily: API use, content and privacy gate

[Platform Terms](https://www.tavily.com/terms), sections 2 and 3.1-3.2, govern
API access, usage limits and credentials. Integration permissions do not allow
you to freely share API keys or resell the service. Review the specific plan
and Order Form for your deployment.

Sections 3.2(xv)-(xvi) restrict dangerous/high-risk or unlawful use and automated
decisions without human oversight that significantly adversely affect individual
rights in areas including finance. Section 3.4 puts lawful input, notices and
required consents on the application operator; section 3.5 addresses third-party
end users. Section 6.3 requires independent verification of AI outputs and
states they are not professional advice.

The [Privacy Policy](https://www.tavily.com/privacy), "Use the Platform", says
query data may be sent to third-party search indexes and portions may be used
to improve responses unless the contract specifies otherwise.

Section 8.2 prohibits inputs containing financial-account credentials,
tax-return data, GLBA/FCRA-covered information and other listed sensitive data.
User consent does not override this restriction. Sections 9.1-9.2 grant broad
input-use rights to Tavily; section 6.7 also warns about input/output sharing
with third-party AI providers and potential training/use rights.

**Action:** retain ticker/topic minimization and explicit search opt-in; do not
promise no retention/no training. Verify rights to use or redistribute underlying
publisher content; a returned snippet/link is not a blanket copyright license.
Keep tax records and protected financial information out of Tavily requests.
Reassess these terms and negotiate appropriate permissions before future trading
or tax workflows; this may require a different provider or a strictly separated
data flow.

## 6. Financial regulation and privacy: not certified

Code licensing and disclaimers do not replace broker agreements, data licenses,
privacy obligations or any requirements triggered by your actual conduct.
Personalized advice, compensation, solicitation, order execution and tax
services may require additional approvals, registrations or safeguards depending
on the jurisdiction and operating model. Have qualified advisers review these
before enabling them.

The current app is a local, single-user tool, not a secure multi-user hosted
service. A future operator must supply a real privacy contact, lawful bases,
processor/subprocessor arrangements, retention/deletion processes and appropriate
security controls. Do not claim GDPR/CCPA or financial-regulatory compliance
merely because these notices exist.

## Changes made by this review

* Declared Apache-2.0 package metadata and explicit LICENSE inclusion.
* Added separate [financial-risk](src/capital_compass/static/FINANCIAL_RISK_NOTICE.md)
  and [privacy](src/capital_compass/static/PRIVACY_NOTICE.md) notices.
* Linked both notices from README and the app; notice text is readable without
  session authentication, inside the existing loopback boundary.
* Added the installed dependency-license snapshot for reproducibility.

No trading, tax-document capability, new data disclosure or legal acceptance
mechanism was added. Re-review source changes, dependency resolution and current
service terms before each release.
