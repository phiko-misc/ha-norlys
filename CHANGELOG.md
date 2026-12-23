# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the versions
follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.3.0] – 2026-12-23

### Added

- A blueprint that sends a message when a chosen share of the month's package kWh is used, with
  instructions in the README and in both guides.

### Fixed

- The history panel could show the wrong month, or one account's figures under another
  account's name, when you chose another month or account before a slow answer had arrived.
- After a change of a session's package coverage, the month table in the panel kept showing the
  old amounts until the panel was reloaded.

## [0.2.1] – 2026-12-23

### Added

- The parser of Norlys's energy surcharge page is fuzzed with Atheris in CI.

### Fixed

- Extremely deeply nested data in Norlys's page no longer causes an unexpected error in the
  import; the data is ignored like other unreadable data.

## [0.2.0] – 2026-12-13

### Added

- The energy surcharge is imported from Norlys's public page
  (norlys.dk/kundeservice/opladning/energitillaeg) once a day; on by default, can be turned off
  under *Synchronisation*. Empty months and budget estimates get Norlys's rate as *Published*,
  imported rates follow corrections, and a month Norlys has not published yet stays without a
  rate. A rate you saved yourself as *Published* is never changed; a difference is shown as a
  repair notice. The page is only used if it matches the expected layout exactly; otherwise
  nothing changes and a repair notice explains why. Network problems are retried with growing
  pauses (at most 24 hours).
- A step-by-step guide with screenshots in English and Danish (`docs/guide.md`,
  `docs/guide.da.md`).
- Diagnostics show the status of the import; the panel and the sensors show whether a rate was
  imported (`rate_origin`).

- Repository security: CodeQL, dependency review, secret scan, workflow audit, a PR guard
  that requires the owner's approval for sensitive changes, CODEOWNERS, Dependabot for the
  pinned actions and a security policy (`SECURITY.md`).
- OpenSSF Scorecard, network monitoring of every CI job (Harden-Runner, audit mode) and a
  release workflow that builds the HACS zip reproducibly, signs its provenance (artifact
  attestation) and attaches it with a SHA-256 checksum.

### Changed

- HACS now installs the attested release zip (`hacs.json`: `zip_release`).
- CI installs Python packages only from lock files with hashes.
- All GitHub Actions are pinned to commit SHAs, checkouts no longer keep the token, and the
  workflows cancel superseded runs.
- Archive schema 4 records where each energy surcharge came from (entered or imported). The
  archive is migrated automatically at startup, after a backup copy of the file, as before.

## [0.1.0] – 2026-12-13

First version.

### Changed

- The user interface (setup and options flows, entities), the panel and the documentation are
  English only, also when Home Assistant is set to Danish; the Danish translation was removed.
- The integration is now called "Norlys Charging" (panel at `/norlys-charging`, CSV files
  `norlys_charging_*.csv`). The domain `norlys_public_charging` and the local archive (location
  and file names) are unchanged. Existing long-term statistics keep their ids and history and
  get the new names at the next export, even without new charges.

### Added

- Setup, re-authentication, reconfiguration and options in the user interface (English only).
- Client for the documented Monta Public API with token rotation, its own request budget and
  handling of 429/`Retry-After`.
- Local SQLite archive per Monta account with a versioned schema, revisions, a revision log and
  resumable import, a rolling window, a check of open charging sessions and a full check.
- Budget model using `Decimal`: subscription terms with validity periods, energy surcharge per
  month (Published/Budget estimate), chronological package allocation, and fees and invoice
  entered manually.
- Sensors for the current and previous month, diagnostic sensors and a button to request a full
  check.
- History panel in the sidebar, safe CSV export and long-term statistics.
- Diagnostics without secrets, tokens, account IDs or charging locations; backup support.
- Offline tests and GitHub Actions (HACS, hassfest, pytest).

### Robustness (reviewed before the first release)

- A backup that starts in the middle of setup can no longer cause the archive to be opened or
  written; setup is retried afterwards. Long backups are respected for as long as Home
  Assistant's backup manager reports them as in progress (with a warning in the log); otherwise
  work resumes after 30 minutes, and in any case after 6 hours. The pause for a new backup that
  starts at the same moment as an old pause expires is not lifted by the old one.
- Unexpected errors no longer stop the background jobs; they are logged and retried with an
  increasing delay.
- A locked archive, a full disk and I/O errors when opening the archive lead to automatic
  retries instead of an error.
- Failed import, discovery and probe jobs wait 1, 2, 4 … at most 24 hours; a month that cannot
  be read is skipped and removed from the list once it has been read later.
- A full check with unreadable months is not recorded as completed; its jobs are not deleted
  while it is running.
- The *Request full check* button and service are only for administrators and automations.
- Month input accepts the years 2000–2099 with ordinary digits. Timestamps before 2 January
  2000 or from 31 December 2099 (UTC), e.g. `1970-01-01`, are treated as unknown, so the charge
  is assigned by its start time and flagged instead of disappearing. Charges that cannot be
  placed in any month are counted and shown as a warning.
- A charge whose id is not a plain integer (characters other than the digits 0–9, or outside
  the 64-bit range) no longer stops synchronisation and no longer blocks the month's other
  charges. It is counted in the page consistency check, makes every month in which the charge
  can be billed (from the creation month, or an earlier billing month, to the latest possible
  one) *Provisional* with a note, is logged as a warning and prevents charges from being marked
  as missing in that pass. Only a pass over the whole month (or the current month up to now)
  can reset the count. Older creation months with such charges are re-read daily.
  The import does not finish on the basis of such charges alone: if they alone make up the
  difference to Monta's total, it asks Monta (one request) whether older charges exist. The
  archive moves to schema version 3 (automatic migration, keeping a copy; development builds of
  schema version 2 are also upgraded, and counts without known times are treated as open and
  re-read).
- Data quality problems make a month at least *Provisional*; an unknown status is treated as not
  finished.
- CSV fields are also neutralised against formulas inside the field.
- Setup waits at most 20 seconds for Monta; an interrupted synchronisation then continues
  immediately in the background instead of at the next interval, without Home Assistant's
  startup waiting for it.
- A synchronisation that had just ended with a network or API error is not logged as an error
  on unload; only unexpected errors are.
