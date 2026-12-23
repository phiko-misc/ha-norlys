# Norlys Charging – unofficial Home Assistant integration

[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/18630/badge)](https://www.bestpractices.dev/projects/18630)

> **Unofficial.** This integration is not developed, endorsed or supported by Norlys or
> Monta. It reads your own charging sessions from the **documented Monta Public API** and
> produces a **budget estimate**. The invoice from Norlys is always decisive.

The integration (domain `norlys_public_charging`) is made for Norlys's public charging
subscriptions (e.g. *Oplad Ude 15*). It works without a home charger and without other
integrations.

![History panel – overview (test data)](docs/images/panel-overview.png)

## Contents

- [What the integration does](#what-the-integration-does)
- [Status: custom repository vs. HACS catalog](#status-custom-repository-vs-hacs-catalog)
- [Requirements](#requirements)
- [Places to adapt](#places-to-adapt)
- [Installation via HACS (custom repository)](#installation-via-hacs-custom-repository)
- [Setup in the UI](#setup-in-the-ui)
- [Settings](#settings)
- [Entities](#entities)
- [Notification when the package is used](#notification-when-the-package-is-used)
- [History panel and CSV export](#history-panel-and-csv-export)
- [Long-term statistics](#long-term-statistics)
- [Synchronisation and API usage](#synchronisation-and-api-usage)
- [Calculation model and caveats](#calculation-model-and-caveats)
- [Updating](#updating)
- [Archive: location, backup, restore and removal](#archive-location-backup-restore-and-removal)
- [Diagnostics and troubleshooting](#diagnostics-and-troubleshooting)
- [Privacy and security](#privacy-and-security)
- [Development and tests](#development-and-tests)

## What the integration does

- Fetches your charging sessions with `GET /charges` from the Monta Public API and stores them
  in a local, indexed SQLite archive. The archive is the source of all history.
- Calculates for each calendar month: charged energy, used and remaining package kWh, overage,
  calculated overage price, energy surcharge, extra cost and a total estimate.
- Imports the monthly energy surcharge that Norlys publishes on norlys.dk once a day (can be
  turned off; see [Energy surcharge from norlys.dk](#energy-surcharge-from-norlysdk)).
- Shows the history in a sidebar panel with a month picker and paging. The panel ships with
  the integration; no extra card needs to be installed.
- Exports CSV through Home Assistant's authenticated API. No files are written.
- Adds hourly values for energy and recorded price to Home Assistant's long-term statistics.
- Creates no sensor per charging session. The sessions exist only in the archive and the panel.

## Status: custom repository vs. HACS catalog

| | Status |
|---|---|
| **A. Ready as a HACS custom repository** | **Yes.** The repository has the structure HACS requires (`custom_components/norlys_public_charging/`, `manifest.json` with `version`, `hacs.json`, its own brand icons in `brand/`). It can be added as a *Custom repository* of type *Integration*. |
| **B. Included in the HACS default catalog** | **No.** That requires a separate application (a pull request to `hacs/default`) and approval by the HACS team. This has not been done, and nothing in this repository claims that it has. |

Inclusion in the catalog requires, among other things, a GitHub release, a description and
*topics* on the repository, and passing HACS and hassfest validation. See
[hacs.xyz](https://hacs.xyz/docs/publish/).

## Requirements

- Home Assistant **2026.3.0** or newer. The tests run against Home Assistant 2026.10.4.
- HACS 2.x for installation and updates.
- A Monta account with your charging sessions and a **Monta Public API application** with the
  scope `charge-transactions`. You need the application's *Client ID* and *Client secret*.
- A public charging subscription with Norlys. The terms are entered during setup.

## Places to adapt

The repository is at `https://github.com/phiko-misc/ha-norlys`. If you fork or rename it,
these places must be updated:

| File | Field | Current value |
|---|---|---|
| `custom_components/norlys_public_charging/manifest.json` | `documentation` | `https://github.com/phiko-misc/ha-norlys` |
| `custom_components/norlys_public_charging/manifest.json` | `issue_tracker` | `https://github.com/phiko-misc/ha-norlys/issues` |
| `custom_components/norlys_public_charging/manifest.json` | `codeowners` | `["@phiko-misc"]` |
| `README.md` | the installation step below | `https://github.com/phiko-misc/ha-norlys` |

Also note:

- HACS installs the latest **release**. Until a release is published, HACS uses the latest
  commit on the repository's default branch, `main`. Publish a release (e.g. tag `v0.1.0`)
  before everyday use, so HACS has a version number to show.
- The HACS validation in `.github/workflows/validate.yml` requires *topics* on the GitHub
  repository. This repository has them; a fork needs its own (e.g. `home-assistant`, `hacs`,
  `home-assistant-integration`, `ev-charging`, `norlys`, `monta`), otherwise the HACS check
  `topics` fails. Add them with the gear icon next to *About* on the repository's main page.

## Installation via HACS (custom repository)

1. Open **HACS** in Home Assistant.
2. Choose the **⋮** menu in the top right corner → **Custom repositories**.
3. Enter `https://github.com/phiko-misc/ha-norlys`, choose the type **Integration**, and click
   **Add**.
4. Search for **Norlys Charging** in HACS, open it, and click **Download**. Choose the latest
   version.
5. Restart Home Assistant: **Settings → System → Restart**.
6. Go to **Settings → Devices & services → Add integration**, and search for
   **Norlys Charging**.

### Manual installation (without HACS)

Copy the folder `custom_components/norlys_public_charging` to `config/custom_components/` in
your Home Assistant, and restart. Updates then also have to be copied manually.

## Setup in the UI

A step-by-step guide with screenshots is in [docs/guide.md](docs/guide.md) (Danish:
[docs/guide.da.md](docs/guide.da.md)).

The Client ID and Client secret are entered **only locally in Home Assistant**. Never put them
in the repository, in YAML, in issues or in a chat.

### 1. Connect the Monta Public API

If you do not have an API application yet, create one for the Public API in Monta (see Monta's
documentation at [docs.public-api.monta.com](https://docs.public-api.monta.com); applications
are created in Monta Hub under *Profile → Applications*) and give it the scope
`charge-transactions`. The Client secret is only shown once, when the application is created.

Enter the **Client ID** and **Client secret**. The integration verifies the credentials with
three calls: login (`POST /auth/token`), account ID (from the login response or
`GET /auth/me`) and one charging session (`GET /charges?page=0&perPage=1`).

| Error in the form | Meaning |
|---|---|
| Monta rejected the client ID or client secret. | Monta did not accept the Client ID/secret. |
| The API application lacks the scope charge-transactions. | The application does not have the scope `charge-transactions`. |
| Monta's request limit was reached. Wait a minute and try again. | Monta responded with 429, or the account is still in a pause after a 429 response (in which case nothing is sent). Wait a minute and try again. |
| Could not reach the Monta Public API. Try again later. | Network error or an error at Monta (5xx). |

The account is identified by a key derived from the Monta user ID (a SHA-256 value). The key
is a pseudonym, not a secret: a numeric user ID can in principle be recovered from it by
trying possible values. The same Monta account cannot be added twice.

### 2. Subscription terms

| Field | Initial value | Note |
|---|---|---|
| Plan name | Oplad Ude 15 | For display only. |
| Included kWh per calendar month | 250 | Decimal comma or point. |
| Subscription price per month (DKK) | 499 | Initial value; can be changed from a given month. |
| Valid from month (YYYY-MM) | current month | Whole calendar months (`YYYY-MM`, years 2000–2099, no spaces). |
| All public charging on this Monta account is covered by the subscription | off | Without this confirmation, no package or extra cost is calculated (status *Undetermined*). |

If an archive already exists for the same Monta account (e.g. after the integration was
removed and added again), this step is skipped, and the archive with its terms and history is
reused.

After setup, the integration fetches the history in the background. The *History import*
sensor shows the progress.

### Renewed or new API credentials

- **Re-authentication:** If Monta rejects the credentials, Home Assistant starts a
  re-authentication flow. Enter the renewed secret.
- **Reconfigure:** The Client ID and secret can be replaced from the integration's menu.

In both cases the credentials must belong to the **same Monta account**; a different account
is rejected. History, device IDs and settings are kept. To switch accounts, add the
integration again with the new account. It gets its own archive, and the old history is kept
separately.

## Settings

**Settings → Devices & services → Norlys Charging → Configure** has four items. Changes take
effect without a reload, and all changes to terms, energy surcharge, fees and coverage are
logged in the archive. Months are entered as `YYYY-MM` within the years 2000–2099. If the
polling interval is changed, one synchronisation runs immediately, so that the next fetch
follows the new interval.

1. **Subscription terms from a month:** New terms apply from a whole calendar month. Earlier
   periods are kept, so completed months are not silently rewritten. Terms for a month that
   has already started or ended require an extra confirmation. **No pro rata** is calculated
   when a subscription starts or the package changes in the middle of a month.
2. **Energy surcharge for a month:** Rate in DKK/kWh for **one** month, with status
   *Published* or *Budget estimate* and an optional source. The rate is **never** used
   automatically in a new month. Without a rate, the energy surcharge, extra cost and total
   are *unknown*, not 0. Exception: in a month without used package kWh, the energy surcharge
   is 0 regardless of the rate. While the import from norlys.dk is on, months that Norlys has
   published are filled in automatically; a rate you save here as *Published* is kept (see
   [Energy surcharge from norlys.dk](#energy-surcharge-from-norlysdk)).
3. **Fees and invoice for a month:** Fees are only included when they are stated separately.
   The invoiced amount is for comparison only and only counts as confirmed once you have ticked
   *Confirmed against the actual invoice*.
4. **Synchronisation:**

| Setting | Default | Range |
|---|---|---|
| Polling interval (minutes) | 15 min | 15–180 min |
| Own request budget per minute | 3 | 1–6 (Monta documents 10/min) |
| Show data as stale after (hours) | 3 hours | 1–72 hours |
| Days between full checks | every 30 days | 7–365 days |
| Import the energy surcharge from norlys.dk | on | on/off |

### Energy surcharge from norlys.dk

Norlys publishes the energy surcharge of each past month on its public page
[norlys.dk/kundeservice/opladning/energitillaeg](https://norlys.dk/kundeservice/opladning/energitillaeg/)
(in DKK per kWh including VAT). Norlys has no API for it, so the integration reads that page:

- **When:** once a day, at startup if the last successful import is more than a day old, and
  right away when the import is turned on. One request per day; nothing about you or your Monta
  account is sent.
- **What is filled in:** each month gets exactly the rate Norlys lists for that month, with
  status *Published* and the page as source. Months without a rate and months with a
  *Budget estimate* get Norlys's rate, and rates imported earlier follow a correction on the
  page. A month Norlys has not published yet (normally the current month) stays without a
  rate; the previous month's rate is never carried over. Months that disappear from the page
  keep their rate.
- **Your own rates win:** a rate you saved yourself as *Published* is never changed. If it
  differs from Norlys's, a repair notice under **Settings → Repairs** lists the months; it
  disappears when the rates agree. If you remove an imported rate, the next import fills it in
  again; turn the import off to manage the rates yourself.
- **Safe reading:** the page is only used if it looks exactly as expected (the heading, the
  unit *kr./kWh inkl. moms*, a table of months and rates in order, Danish decimal commas,
  rates between 0 and 20 DKK/kWh, no future months, and the page's *latest surcharge* box
  agreeing with the table). Otherwise nothing is changed, a warning is logged and a repair
  notice explains why. Network problems are retried after 1, 2, 4 … at most 24 hours; they
  become a repair notice after four failed attempts in a row.
- Every change made by the import is logged in the archive like a change you make yourself.
  The panel shows *imported from norlys.dk* next to such a rate.

## Entities

All amounts are in DKK and apply to the **current calendar month** in Home Assistant's time
zone, unless stated otherwise. Unknown values are shown as *unknown*, never as 0.

| Entity | Description |
|---|---|
| Charged this month | kWh from charging sessions that stopped in the month. Attributes: number of sessions, and how many of them have 0 kWh, unknown energy or are not finished. |
| Package kWh used / Package kWh remaining | Package usage according to the terms for the month. |
| Overage energy | kWh beyond the package. |
| Recorded price this month | The sum of the `price` field from Monta. This is not necessarily what Norlys invoices. |
| Calculated overage price | The share of the recorded price that falls on the overage. |
| Energy surcharge / Energy surcharge rate | Surcharge on used package kWh, and the month's rate with status and source. |
| Subscription | The monthly price from the applicable terms. |
| Extra cost (estimate) | Overage + energy surcharge + sessions not covered + separately stated fees. |
| Total this month (estimate) / Total last month (estimate) | Subscription + extra cost. |
| Calculation status | *Complete*, *Provisional*, *Undetermined* or *Not configured*; the attribute `issues` gives the reason. |
| Latest charge | Stop time of the latest charging session. |
| Last successful sync, History import, Stale data | Diagnostics. |
| Request full check button | Starts a full check of the archive. The service `norlys_public_charging.request_full_check` does the same. Both can only be used by administrators and automations. If a full check is already running, no new one is queued; the button and the service only write an INFO line to the log, while the panel shows *A full check is already running and covers this request.* If a user without administrator rights presses the button, the request is rejected, but Home Assistant has already updated the button's last-pressed time (this happens before the integration can reject it). |

## Notification when the package is used

A blueprint sends a message to your phone when a chosen share of the month's package kWh is
used, e.g. at 80 % and at 100 %. HACS does not install blueprints, so import it once:

[![Import blueprint](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fphiko-misc%2Fha-norlys%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fnorlys_public_charging%2Fpackage_usage.yaml)

- Create **one automation per limit** and choose the sensor *Package kWh remaining* and a phone
  with the Home Assistant app.
- Each automation sends at most one message per calendar month, also after a restart or a price
  or energy correction. Running the automation by hand counts as that month's message.
- Nothing is sent while the usage is unknown. If the limit was already passed when you create
  the automation, the message comes at the next change of the sensor or restart.
- The message comes when Monta has registered the charge and the integration has fetched it, so
  it can arrive after the charge has ended.

The [guide](docs/guide.md#get-a-message-when-the-package-is-used) shows it step by step.

## History panel and CSV export

The **Norlys Charging** panel in the sidebar is only visible to administrators. It fetches
data over Home Assistant's authenticated WebSocket connection; each response contains at most
12 months or 50 charging sessions.

- **Overview:** the current month, the synchronisation status and a month table (12 per page).
  Warnings show months that the full check could not read (with the time of the next
  attempt), months that the import skipped, and the number of charging sessions that do not
  belong to any month.
- **Month:** month picker, Previous/Next, the calculation for the month and the charging
  sessions (50 per page). The month list starts at the oldest session (or at an earlier month
  that has the note about a charge without a usable id). Timestamps before 2 January 2000 or
  from 31 December 2099 (UTC) are treated as unknown (see
  [Calculation model and caveats](#calculation-model-and-caveats)). Each session shows its
  allocation (Package, Split, Overage, 0 kWh, Undetermined, No terms, Not covered).
- **Package coverage per session:** *Automatic*, *Covered* or *Not covered*. Use *Not covered*
  for sessions that the subscription does not cover, e.g. on other operators' chargers. They
  then use no package kWh, and the whole recorded price counts as extra cost. Changes are
  logged with an optional note.

![History panel – a month (test data)](docs/images/panel-month.png)

*The screenshots show test data from the tests, not a real account.*

**CSV export** (one month or the whole history, as standard CSV or as *CSV for Danish Excel*
with semicolons, decimal commas and a BOM):

- The panel requests a signed URL that is valid for 60 seconds and only for the logged-in
  user. The endpoint `/api/norlys_public_charging/export/{entry_id}` additionally requires
  login and administrator rights.
- The file is generated in memory and sent with `Cache-Control: no-store`. Nothing is written
  to `www/` or anywhere else on disk.
- Free text that could be interpreted as a spreadsheet formula is prefixed with an apostrophe:
  when it starts with `=`, `+`, `-`, `@`, a tab or a line break (also after leading spaces),
  and when one of the characters `=`, `+`, `-`, `@` follows `,`, `;`, a tab or a line break
  inside the field.
- The file contains no charge point or address information.
- *Whole history* covers the months that the panel shows. Sessions that do not belong to any
  of them (see the warning about sessions without a month in the overview) remain in the
  archive but are not included in the export.

## Long-term statistics

The integration writes two external statistics with hourly values by stop time:

- `norlys_public_charging:energy_<key>` – kWh
- `norlys_public_charging:recorded_price_<key>` – recorded price in DKK

`<key>` is the hashed account key. The statistics can be shown in a *Statistics graph* card.
If the history changes (e.g. a later price correction), the statistics are recalculated. The
SQLite archive remains the source. The integration does not write directly to the Recorder
database, only through Home Assistant's documented statistics API.

## Synchronisation and API usage

Only documented endpoints are used: `POST /auth/token`, `POST /auth/refresh`, `GET /auth/me`,
`GET /charges` and `GET /charges/{id}`. No Partner API, app endpoints, webhooks or change
markers are used. Apart from Monta, the integration only requests Norlys's public energy
surcharge page, once a day (see
[Energy surcharge from norlys.dk](#energy-surcharge-from-norlysdk)).

- **Ongoing:** On each update (by default every 15 minutes, see *Polling interval (minutes)*),
  a window covering the previous and the current month by `createdAt` is fetched, page by page
  (at most 100 per page). The window overlaps deliberately.
- **When Home Assistant starts,** the integration waits at most 20 seconds for Monta and
  otherwise shows the archive's data. The synchronisation then continues in the background
  straight away, e.g. when a new login has used up the minute's request budget. Home
  Assistant's startup does not wait for this continuation.
- **First import:** Older months are fetched one at a time in the background. The import
  resumes after a restart, and each month is saved in a single transaction.
- **Checks:** Pages are checked against `meta` (page count, number of items and duplicates).
  On a mismatch, the month is fetched again later. If this does not succeed after five
  attempts, the integration waits 1, 2, 4 … at most 24 hours before the month is retried.
  After three failed jobs, the import moves on to older months; the month remains unverified,
  appears in the attribute `import_skipped_months` and is retried by the gap repair (the
  previous month by the ongoing synchronisation). Once the month has been read, it disappears
  from the list.
- **Duplicates and corrections:** Charging sessions are identified by `id`; the newest
  `updatedAt` wins, and earlier versions are stored as revisions.
- **Charges without a usable id:** If Monta returns a charge whose `id` is not a plain
  integer, it cannot be stored. It is still counted in the page check, so the month's other
  sessions are stored as normal. The count is stored per creation month, together with the
  earliest and latest time the charge could be billed on (stop time, otherwise start or
  creation time). The months from the creation month – or an earlier billing month, e.g. when
  an offline charger reports a session after midnight – up to the latest possible billing
  month get the note about a charge without a usable id and are at least *Provisional*. The
  latest month is at least the month after creation, and at least the current month as long
  as the charge has no stop time and is not finished. In that pass, no sessions are marked as
  missing from the API, and a warning in the log names the month. Creation months before the
  previous month are re-read once a day (one month at a time, normally one request), so that a
  charge Monta has corrected is stored and the notes follow the charge's status; the previous
  and the current month are read anyway on every ongoing synchronisation (by default every
  15 minutes). Only a pass that covers the whole month (or the current month up to now) can
  reset the count; an interrupted or delayed job does not. The history import never finishes
  on the basis of such charges alone: if only they are missing from Monta's total after a
  month with sessions, it asks Monta with one request whether older sessions exist, and
  continues as normal if they do. Months with the note are shown in the history, even if they
  are before the oldest stored session.
- **Unfinished sessions:** Sessions older than the window are checked individually with
  `GET /charges/{id}` in limited background jobs. If a check fails, the integration waits
  30 min, 1 h, 2 h … at most 24 h, and the check schedule for the session is not moved
  forward. A 403 response for a single session is treated as an API error and does not start
  re-authentication.
- **Full check:** Every 30 days (or when you request it), the whole history is read again,
  one month at a time. If a month cannot be read consistently, the check is **not** recorded
  as completed: the month appears in `full_check_failed_months`, and the check is repeated
  after 1, 2, 4 … days, but no later than the configured interval. The time is in the attribute
  `full_check_retry_at`. Completed jobs are deleted after 30 days, except jobs belonging to a
  full check that is still running.
- **If a session disappears from the API,** it is not deleted. It is marked as "no longer in
  API", and the month is at least *Provisional*.
- **Request budget:** The integration sends at most the configured number of requests per
  minute (default 3, maximum 6; Monta's documented limit is 10). On a 429 response,
  `Retry-After` is respected, without busy waiting. The budget and any pause apply per Monta
  account and are kept across reloads; during a pause, the update shows the archive's data
  without sending anything, and re-authentication also waits (the form shows *Monta's request
  limit was reached. Wait a minute and try again.* without sending anything). If the
  integration has to log in during a pause (no stored tokens), Home Assistant retries the
  setup later.
- **Network errors:** No re-authentication, nothing is reset, and the history is kept.
  *Stale data* turns on after 3 hours without a successful synchronisation.
- **Rejected login:** Starts the re-authentication flow (see above). The background jobs
  pause and retry after 30 minutes, so that a temporary rejection does not stop them
  permanently. Tokens from previous credentials are never reused after a new Client ID or
  secret has been entered.
- **Unexpected errors** in the background jobs (e.g. a disk error) are logged as errors with
  details, and the integration waits 1, 2, 4 … at most 60 minutes before retrying; the
  background jobs do not stop.
- **Tokens:** Access and refresh tokens are stored in Home Assistant's private storage
  (`.storage`). Refresh tokens are rotated and stored immediately, and two renewals never run
  at the same time.

## Calculation model and caveats

The model for a month:

1. Charging sessions are grouped by **stop time** in Home Assistant's time zone (daylight
   saving time is handled).
2. Energy is `consumedKwh`. The `cost` field is not used.
3. The package kWh are used **chronologically**. The session that crosses the limit is split
   proportionally.
4. **Overage price** = the recorded price (`price`) for the kWh that lie beyond the package.
5. **Energy surcharge** (called *energitillæg* on Norlys's website) = used package kWh × the
   month's rate.
6. **Extra cost** = overage price + energy surcharge (+ sessions not covered + separately
   stated fees).
7. **Total** = subscription + extra cost. All amounts are calculated with `Decimal` and
   rounded to 0.01 DKK per component.

**Example** (test data for November 2026, Oplad Ude 15, energy surcharge 1.35 DKK/kWh,
published): 29 sessions, of which 23 with energy and 6 with 0 kWh, a total of 482.72 kWh and
1,692.30 DKK recorded. Package 250 kWh → overage 232.72 kWh → overage price 814.37 DKK;
energy surcharge 250 × 1.35 = 337.50 DKK; extra cost 1,151.87 DKK; total 499 + 1,151.87 =
**1,650.87 DKK**.

**Caveats:**

- This is an **estimate**, not an invoice. Norlys's invoice is decisive. You can enter it
  under *Fees and invoice* to compare.
- Monta's ledger line for an operator transaction settled against the Wallet balance (shown in
  Danish as *Operatørtransaktion – Afregning på Wallet-saldo*) is **not** a refund and is not
  included in the calculation.
- The package applies according to Norlys's terms; the integration cannot tell by itself
  whether a session is covered. Mark exceptions as *Not covered* in the panel.
- Other Monta accounts are only calculated when you explicitly confirm that the charging is
  covered. Sessions marked *Not covered* (count, kWh and price) are also shown when there are
  no terms or the coverage has not been confirmed.
- There is **no pro rata rule**, neither when a subscription starts nor when the package
  changes in the middle of a month.
- **Missing information never becomes 0.** Unknown energy makes the subsequent allocations
  undetermined, and an incomplete synchronisation makes the month *Provisional* or
  *Undetermined*. Data quality problems (unknown energy, missing or negative price, another
  currency, missing stop time) always make the month at least *Provisional*; a negative price
  is never used as an amount. A session without a known status is treated as not finished. A
  price of exactly 0 requires no currency. Timestamps before 2 January 2000 or from
  31 December 2099 (UTC), e.g. `1970-01-01` or `9999-12-31`, are treated as unknown; these
  limits ensure that every known time in every time zone belongs to a month between 2000-01
  and 2099-12. A finished session with an unknown stop time is assigned by its start time (or
  creation time) and makes the month at least *Provisional* (missing stop time). Sessions that
  cannot be assigned to any month that can be shown – without any usable time or with a stop
  time after the current month – are counted in the overview's warning and in the attribute
  `sessions_without_month`; they are not included in any calculation until they can be
  placed. Sessions with 0 kWh are kept; positive energy counts, even if the session stopped
  with an error.

## Updating

1. Take a backup: **Settings → System → Backups**.
2. HACS shows an update under **Norlys Charging**. Click **Update/Download**.
3. Restart Home Assistant.

If the archive schema changes in a new version, the archive is migrated automatically on
startup, and a copy is saved first (`archive_<key>.sqlite3.schema<N>.bak`). An archive from a
**newer** version is not opened by an older version; in that case the integration fails
visibly instead of changing the file.

## Archive: location, backup, restore and removal

- **Location:** `<config>/norlys_public_charging/archive_<key>.sqlite3`. There is one file per
  Monta account, and `<key>` is the derived account key (see above). The file is outside
  `custom_components` and `www`.
- **Backup:** The archive is in the configuration folder and is therefore included in Home
  Assistant's regular backups. While a backup is being created, the integration holds back
  writes so that the file is consistent. An integration that is started during a backup waits
  until the backup has finished; this also applies when the backup begins in the middle of
  startup. If the completion is not reported, writes and startup resume after 30 minutes,
  unless Home Assistant's backup manager still reports that a backup is being created. In that
  case the backup manager is asked again every minute, a warning in the log says that writes
  are waiting, and after at most 6 hours they resume regardless (with a warning), e.g. if a
  Supervisor job that Home Assistant has started never finishes. Backups started directly in
  the Supervisor (e.g. from the command line or a backup add-on) are not reported by the
  backup manager; the 30-minute limit applies to them. Unload does not wait for the backup; a
  held-back write is cancelled completely, never halfway.
- **Locked archive:** If the archive file is locked, the disk is full, or an I/O error occurs
  when the archive is opened, Home Assistant retries the setup automatically. An unreadable
  file causes a visible error.
- **Restore:** Restore a Home Assistant backup as usual. Alternatively: stop Home Assistant,
  copy the archive file back to `<config>/norlys_public_charging/`, and start it again. The
  file must belong to the same Monta account; a file from another account is rejected.
- **Removal:** When the integration is deleted in the UI, the stored tokens are deleted, while
  **the archive and the statistics are kept**, so that the history is not lost by mistake. To
  remove everything:
  1. Delete the integration under **Devices & services**.
  2. Delete `<config>/norlys_public_charging/` (e.g. with File editor or Samba).
  3. Delete the statistics under **Developer tools → Statistics**.
  4. Uninstall it in HACS, and restart.

## Diagnostics and troubleshooting

Use **Download diagnostics** on the integration. The file contains **no** Client ID, secret,
tokens, account ID, account key, charging session IDs or charging locations. It contains
versions, settings, token status (yes/no), request budget, synchronisation status, import
progress, the status of the energy surcharge import, the number of records in the archive and
monthly totals.

Debug logging:

```yaml
logger:
  logs:
    custom_components.norlys_public_charging: debug
```

| Symptom | Possible cause |
|---|---|
| *Stale data* is on | Network error or 429 for more than 3 hours. See the attributes `last_error` and `rate_limited_until`. |
| Calculation status *Undetermined* | The energy surcharge for the month is missing, coverage is not confirmed, or a session has no energy. See `issues`. |
| Re-authentication required | The Client secret has been renewed, or the application has been deleted at Monta. |
| *History import* stays at *Running* for a long time | This is normal with a long history; the import uses at most the configured number of requests per minute (default 3). |
| The integration keeps retrying setup | A backup is in progress, the archive file is locked, the disk is full, or Monta has asked for a pause (429). Home Assistant retries by itself. |
| Repair notice *Energy surcharge could not be imported* | norlys.dk could not be reached for several attempts, or the page no longer looks as expected (the reason is in the notice). Nothing was changed; enter the rates yourself or turn the import off under *Synchronisation*. |
| Repair notice *Energy surcharge differs from Norlys* | A rate you entered as *Published* differs from Norlys's. Your rate is used; save Norlys's rate if it is the right one. |

## Privacy and security

- The Client ID and secret are stored only in Home Assistant's configuration; tokens are
  stored in `.storage`.
- The archive contains your charging sessions as Monta returns them, including charge point
  fields. It is stored only locally and in your backups. Treat backups as private.
- The panel, CSV, sensor attributes and diagnostics show no charge point or address
  information.
- The panel, the WebSocket commands, the service, the full check button and the CSV export are
  for administrators only (the button and the service also for automations).
- CSV fields with free text are neutralised against spreadsheet formulas, also after `,`, `;`,
  tab and line break, so the file is safe regardless of which separator the spreadsheet uses.
- The account key in device, entity and statistics IDs is a pseudonym, not a secret (see
  *Setup in the UI*). Tokens are never shown in logs.
- The daily request to norlys.dk is an ordinary request for a public page; it contains no
  account data, credentials or charging data.

## Development and tests

See [CONTRIBUTING.md](CONTRIBUTING.md) for how to report bugs and contribute changes.

```bash
python3.14 -m venv .venv && . .venv/bin/activate
pip install --require-hashes -r requirements_test.lock
pytest
mypy
```

The history panel has its own tests, which need Node.js 22.22 or newer. They run the panel
against answers recorded from the integration (`tests/panel/data.json`); `pytest` fails if the
recording no longer matches:

```bash
cd tests/panel
npm ci --ignore-scripts
npm test
```

The dependencies are installed from lock files with hashes (`requirements_test.lock`,
`requirements_tools.lock`, `requirements_fuzz.lock`). After changing one of the matching `.txt`
files, regenerate them with [uv](https://docs.astral.sh/uv/):

```bash
uv pip compile requirements_test.txt --universal --python-version 3.14.2 --generate-hashes -o requirements_test.lock
uv pip compile requirements_tools.txt --universal --python-version 3.14.2 --generate-hashes -o requirements_tools.lock
uv pip compile requirements_fuzz.txt --universal --python-version 3.14.2 --generate-hashes -o requirements_fuzz.lock
```

The tests run without network access against a fake Monta server that implements the
documented endpoints. Among other things, they cover:

- the November data (482.72 kWh / 1,650.87 DKK)
- login, re-authentication and token rotation
- paging, a restart in the middle of an import, 429 and network errors
- missing data, duplicates, price corrections and old open sessions
- separate accounts, month transitions and daylight saving time, a missing energy surcharge
- many years of history with a limited number of requests
- that archive I/O never runs in the event loop, and that unload leaves no jobs behind
- backups during startup and operation (including a backup that never finishes), a locked
  archive, a pause after 429 across reloads, and that Home Assistant's startup does not wait
  for the synchronisation
- the package usage blueprint, run by Home Assistant's own automation engine
- implausible timestamps, sessions without a month and charges without a usable id (ongoing
  synchronisation, an import that does not stop too early, billing before the creation month,
  daily re-reading and partial passes), migration of the archive schema (including
  development versions) and a new backup in the middle of an expiring pause
- the administrator requirement for the service and the button, CSV formula neutralisation and
  month limits
- reading the norlys.dk energy surcharge page (a test copy built like the real page) and
  rejecting unclear pages, the import rules (empty months, budget estimates, corrections, your
  own rates kept and differences reported), retries and repair notices, at most one request a
  day across restarts, and turning the import off

GitHub Actions runs HACS validation, hassfest, the type check, pytest and the panel tests
(`.github/workflows/validate.yml`, `.github/workflows/tests.yml`).

The fixture `tests/fixtures/norlys_november_2026.json` is **test data**. It must not be
imported as real account records.

## Licence

MIT – see [LICENSE](LICENSE). Norlys and Monta are trademarks of their respective owners. The
project is not affiliated with either of them.
