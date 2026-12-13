/*
 * Norlys Opladning – history panel (unofficial integration).
 *
 * Plain web component without third-party dependencies. All data comes from
 * the integration's authenticated, admin-only WebSocket commands; responses
 * are paged (≤ 12 months, ≤ 50 sessions). CSV downloads use a short-lived
 * signed URL; nothing is written to www/.
 */

const DOMAIN = "norlys_public_charging";

const STRINGS = {
  da: {
    title: "Norlys Opladning",
    unofficial: "Uofficiel integration · data fra Monta Public API · budgetskøn, ikke en faktura",
    account: "Konto",
    loading: "Indlæser …",
    error: "Fejl",
    retry: "Prøv igen",
    no_entries: "Ingen Norlys Opladning-integration er indlæst.",
    current_month: "Denne måned",
    month: "Måned",
    months: "Måneder",
    sessions: "Ladninger",
    energy: "Energi",
    recorded_price: "Registreret pris",
    package: "Pakke",
    used: "brugt",
    remaining: "tilbage",
    overage: "Overforbrug",
    overage_price: "Beregnet pris for overforbrug",
    surcharge: "Energitillæg",
    surcharge_rate: "sats",
    subscription: "Abonnement",
    fees: "Gebyrer",
    fees_none: "ikke angivet",
    not_covered: "Ikke omfattet af pakken",
    extra_cost: "Merudgift (skøn)",
    total: "I alt (skøn)",
    invoiced: "Faktureret",
    invoice_confirmed: "afstemt",
    invoice_unconfirmed: "ikke afstemt",
    status: "Status",
    issues: "Bemærkninger",
    unknown: "ukendt",
    sync: "Synkronisering",
    last_success: "Seneste vellykkede synkronisering",
    stale: "Data er forældede",
    fresh: "Data er aktuelle",
    import: "Historikimport",
    full_check: "Fuld kontrol",
    request_full_check: "Anmod om fuld kontrol",
    full_check_requested: "Fuld kontrol er anmodet og kører i baggrunden.",
    full_check_already_running: "En fuld kontrol kører allerede og dækker anmodningen.",
    full_check_running: "Fuld kontrol i gang: {remaining} af {total} måneder tilbage",
    full_check_failed: "Seneste fulde kontrol kunne ikke læse {months} konsistent. Ny kontrol: {date}.",
    import_skipped: "Importen kunne ikke læse {months} konsistent; måneden prøves igen senere.",
    unplaced:
      "{count} ladning(er) i arkivet har intet brugbart tidspunkt eller et tidspunkt efter denne måned og indgår ikke i nogen måned.",
    export_csv: "Eksportér CSV",
    export_excel: "CSV til dansk Excel",
    export_all: "Hele historikken",
    previous: "Forrige",
    next: "Næste",
    page: "Side {page} af {pages}",
    newer: "Nyere",
    older: "Ældre",
    stopped: "Stoppet",
    duration: "Varighed",
    price: "Pris",
    allocation: "Fordeling",
    calc_overage: "Beregnet merpris",
    state: "Tilstand",
    coverage: "Pakkedækning",
    coverage_auto: "Automatisk",
    coverage_yes: "Omfattet",
    coverage_no: "Ikke omfattet",
    coverage_note_prompt: "Valgfri note (fx tredjepartslader):",
    revisions: "rettet {n}×",
    missing: "ikke længere i API",
    no_sessions: "Ingen ladninger i denne måned.",
    back: "Tilbage til oversigten",
    plan: "Abonnementstype",
    with_energy: "med energi",
    with_zero: "med 0 kWh",
    unknown_energy: "ukendt energi",
    eligibility_missing: "Dækning ikke bekræftet",
    crossed_at: "Pakken opbrugt",
    settings_hint: "Vilkår, energitillæg, gebyrer og faktura ændres under Indstillinger → Enheder og tjenester → Norlys Opladning → Konfigurér.",
    active: "Aktive ladninger",
    statuses: {
      ok: "Fuldstændig",
      provisional: "Foreløbig",
      undetermined: "Ubestemt",
      not_configured: "Ikke konfigureret",
    },
    import_states: { pending: "Afventer", running: "I gang", complete: "Færdig" },
    rate_status: { published: "Offentliggjort", budget: "Budgetskøn" },
    alloc: {
      included: "Pakke",
      split: "Delt",
      overage: "Overforbrug",
      zero_energy: "0 kWh",
      undetermined: "Ubestemt",
      no_terms: "Ingen vilkår",
      not_covered: "Ikke omfattet",
    },
    issue: {
      no_terms: "Ingen abonnementsvilkår for måneden.",
      eligibility_not_confirmed: "Det er ikke bekræftet, at ladningerne er omfattet af abonnementet.",
      surcharge_missing: "Energitillæg for måneden mangler; merudgiften kan ikke beregnes.",
      surcharge_budget: "Energitillægget er et budgetskøn.",
      unknown_energy: "Mindst én ladning mangler energi (kWh).",
      missing_price: "Mindst én ladning mangler pris.",
      missing_currency: "Mindst én ladning mangler valuta.",
      non_dkk_currency: "Mindst én ladning er ikke i DKK.",
      missing_stop_time: "Mindst én ladning mangler stoptidspunkt.",
      session_not_final: "Mindst én ladning er ikke afsluttet endnu.",
      price_without_energy: "Pris uden energi på mindst én ladning.",
      negative_value: "Negativ værdi i data.",
      sync_incomplete: "Måneden er ikke fuldt synkroniseret endnu.",
      open_sessions_pending: "Ældre, uafsluttede ladninger tjekkes stadig.",
      missing_from_api: "Mindst én ladning returneres ikke længere af API'et (bevaret lokalt).",
      unreadable_items:
        "Monta har leveret mindst én ladning uden brugbart id, som kan høre til denne måned; den kan ikke gemmes og indgår ikke i tallene.",
    },
    errors: {
      timeout: "tidsudløb",
      connection: "netværksfejl",
      rate_limited: "Montas grænse for forespørgsler",
      auth: "login afvist",
      api: "API-fejl",
      inconsistent_pages: "inkonsistente sider",
    },
  },
  en: {
    title: "Norlys Opladning",
    unofficial: "Unofficial integration · data from the Monta Public API · budget estimate, not an invoice",
    account: "Account",
    loading: "Loading …",
    error: "Error",
    retry: "Retry",
    no_entries: "No Norlys Opladning entry is loaded.",
    current_month: "This month",
    month: "Month",
    months: "Months",
    sessions: "Sessions",
    energy: "Energy",
    recorded_price: "Recorded price",
    package: "Package",
    used: "used",
    remaining: "left",
    overage: "Overage",
    overage_price: "Calculated overage price",
    surcharge: "Energy surcharge",
    surcharge_rate: "rate",
    subscription: "Subscription",
    fees: "Fees",
    fees_none: "not stated",
    not_covered: "Not covered by the package",
    extra_cost: "Extra cost (estimate)",
    total: "Total (estimate)",
    invoiced: "Invoiced",
    invoice_confirmed: "reconciled",
    invoice_unconfirmed: "not reconciled",
    status: "Status",
    issues: "Notes",
    unknown: "unknown",
    sync: "Synchronisation",
    last_success: "Last successful sync",
    stale: "Data is stale",
    fresh: "Data is current",
    import: "History import",
    full_check: "Full check",
    request_full_check: "Request full check",
    full_check_requested: "A full check was requested and runs in the background.",
    full_check_already_running: "A full check is already running and covers this request.",
    full_check_running: "Full check running: {remaining} of {total} months left",
    full_check_failed: "The last full check could not read {months} consistently. Next check: {date}.",
    import_skipped: "The import could not read {months} consistently; the month is retried later.",
    unplaced:
      "{count} charge(s) in the archive have no usable time or a time after this month and are not part of any month.",
    export_csv: "Export CSV",
    export_excel: "CSV for Danish Excel",
    export_all: "Whole history",
    previous: "Previous",
    next: "Next",
    page: "Page {page} of {pages}",
    newer: "Newer",
    older: "Older",
    stopped: "Stopped",
    duration: "Duration",
    price: "Price",
    allocation: "Allocation",
    calc_overage: "Calculated overage",
    state: "State",
    coverage: "Package coverage",
    coverage_auto: "Automatic",
    coverage_yes: "Covered",
    coverage_no: "Not covered",
    coverage_note_prompt: "Optional note (e.g. third-party charger):",
    revisions: "corrected {n}×",
    missing: "no longer in API",
    no_sessions: "No sessions in this month.",
    back: "Back to overview",
    plan: "Plan",
    with_energy: "with energy",
    with_zero: "with 0 kWh",
    unknown_energy: "unknown energy",
    eligibility_missing: "Coverage not confirmed",
    crossed_at: "Package used up",
    settings_hint: "Terms, energy surcharge, fees and invoice are changed under Settings → Devices & services → Norlys Opladning → Configure.",
    active: "Active sessions",
    statuses: {
      ok: "Complete",
      provisional: "Provisional",
      undetermined: "Undetermined",
      not_configured: "Not configured",
    },
    import_states: { pending: "Pending", running: "Running", complete: "Complete" },
    rate_status: { published: "Published", budget: "Budget estimate" },
    alloc: {
      included: "Package",
      split: "Split",
      overage: "Overage",
      zero_energy: "0 kWh",
      undetermined: "Undetermined",
      no_terms: "No terms",
      not_covered: "Not covered",
    },
    issue: {
      no_terms: "No subscription terms for this month.",
      eligibility_not_confirmed: "It is not confirmed that the sessions are covered by the subscription.",
      surcharge_missing: "The month's energy surcharge is missing; the extra cost cannot be calculated.",
      surcharge_budget: "The energy surcharge is a budget estimate.",
      unknown_energy: "At least one session has no energy (kWh).",
      missing_price: "At least one session has no price.",
      missing_currency: "At least one session has no currency.",
      non_dkk_currency: "At least one session is not in DKK.",
      missing_stop_time: "At least one session has no stop time.",
      session_not_final: "At least one session is not finished yet.",
      price_without_energy: "Price without energy on at least one session.",
      negative_value: "Negative value in the data.",
      sync_incomplete: "The month is not fully synchronised yet.",
      open_sessions_pending: "Older unfinished sessions are still being checked.",
      missing_from_api: "At least one session is no longer returned by the API (kept locally).",
      unreadable_items:
        "Monta returned at least one charge without a usable id that may belong to this month; it cannot be stored and is not included in the figures.",
    },
    errors: {
      timeout: "timeout",
      connection: "network error",
      rate_limited: "Monta request limit",
      auth: "login rejected",
      api: "API error",
      inconsistent_pages: "inconsistent pages",
    },
  },
};

const MONTHS_PAGE = 12;
const SESSIONS_PAGE = 50;

function esc(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

class NorlysPublicChargingPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this.narrow = false;
    this._state = {
      entries: null,
      entryId: null,
      overview: null,
      months: null,
      monthsOffset: 0,
      detail: null,
      detailMonth: null,
      sessionsOffset: 0,
      loading: false,
      error: null,
      notice: null,
    };
    this._started = false;
    this.shadowRoot.addEventListener("click", (ev) => this._onClick(ev));
    this.shadowRoot.addEventListener("change", (ev) => this._onChange(ev));
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (this._menuButton) {
      this._menuButton.hass = hass;
    }
    if (first && this.isConnected) {
      this._start();
    }
  }

  get hass() {
    return this._hass;
  }

  set panel(panel) {
    this._panel = panel;
  }

  connectedCallback() {
    if (this._hass) {
      this._start();
    }
  }

  // -- helpers -----------------------------------------------------------------

  get _lang() {
    const language = (this._hass && this._hass.language) || "en";
    return language.toLowerCase().startsWith("da") ? "da" : "en";
  }

  _t(key, params) {
    const parts = key.split(".");
    let value = STRINGS[this._lang];
    for (const part of parts) {
      value = value ? value[part] : undefined;
    }
    if (value === undefined) {
      return key;
    }
    if (params) {
      return String(value).replace(/\{(\w+)\}/g, (_m, name) => params[name] ?? "");
    }
    return value;
  }

  get _locale() {
    return this._lang === "da" ? "da-DK" : this._hass?.locale?.language || "en";
  }

  get _timeZone() {
    return (
      this._state.overview?.time_zone ||
      this._hass?.config?.time_zone ||
      Intl.DateTimeFormat().resolvedOptions().timeZone
    );
  }

  _num(value, digits = 2) {
    if (value === null || value === undefined || value === "") {
      return `<span class="unknown">${esc(this._t("unknown"))}</span>`;
    }
    const number = Number(value);
    if (!Number.isFinite(number)) {
      return esc(value);
    }
    return esc(
      new Intl.NumberFormat(this._locale, {
        minimumFractionDigits: digits,
        maximumFractionDigits: digits,
      }).format(number)
    );
  }

  _kwh(value) {
    return value === null || value === undefined ? this._num(null) : `${this._num(value, 2)} kWh`;
  }

  _dkk(value) {
    return value === null || value === undefined ? this._num(null) : `${this._num(value, 2)} kr.`;
  }

  _date(iso, withTime = true) {
    if (!iso) {
      return "–";
    }
    const options = withTime
      ? { dateStyle: "short", timeStyle: "short", timeZone: this._timeZone }
      : { dateStyle: "medium", timeZone: this._timeZone };
    try {
      return esc(new Intl.DateTimeFormat(this._locale, options).format(new Date(iso)));
    } catch (_err) {
      return esc(iso);
    }
  }

  _monthLabel(month) {
    const [year, mon] = month.split("-").map(Number);
    const date = new Date(Date.UTC(year, mon - 1, 15));
    return esc(
      new Intl.DateTimeFormat(this._locale, { month: "long", year: "numeric", timeZone: "UTC" }).format(
        date
      )
    );
  }

  _duration(seconds) {
    if (seconds === null || seconds === undefined) {
      return "–";
    }
    const minutes = Math.round(seconds / 60);
    const hours = Math.floor(minutes / 60);
    return hours ? `${hours} t ${minutes % 60} min` : `${minutes} min`;
  }

  async _ws(message) {
    return this._hass.callWS({ ...message, entry_id: this._state.entryId });
  }

  _setError(err) {
    this._state.error = (err && (err.message || err.code)) || String(err);
    this._state.loading = false;
    this._render();
  }

  // -- data loading --------------------------------------------------------------

  async _start() {
    if (this._started) {
      return;
    }
    this._started = true;
    this._render();
    await this._loadEntries();
  }

  async _loadEntries() {
    this._state.loading = true;
    this._state.error = null;
    this._render();
    try {
      const result = await this._hass.callWS({ type: `${DOMAIN}/entries` });
      const loaded = result.entries.filter((entry) => entry.loaded);
      this._state.entries = loaded;
      if (!loaded.length) {
        this._state.loading = false;
        this._render();
        return;
      }
      if (!loaded.some((entry) => entry.entry_id === this._state.entryId)) {
        this._state.entryId = loaded[0].entry_id;
      }
      await this._loadEntry();
    } catch (err) {
      this._setError(err);
    }
  }

  async _loadEntry() {
    this._state.loading = true;
    this._state.error = null;
    this._state.detail = null;
    this._state.detailMonth = null;
    this._state.monthsOffset = 0;
    this._render();
    try {
      const [overview, months] = await Promise.all([
        this._ws({ type: `${DOMAIN}/overview` }),
        this._ws({ type: `${DOMAIN}/months`, offset: 0, limit: MONTHS_PAGE }),
      ]);
      this._state.overview = overview;
      this._state.months = months;
      this._state.loading = false;
      this._render();
    } catch (err) {
      this._setError(err);
    }
  }

  async _loadMonths(offset) {
    this._state.loading = true;
    this._render();
    try {
      this._state.months = await this._ws({ type: `${DOMAIN}/months`, offset, limit: MONTHS_PAGE });
      this._state.monthsOffset = offset;
      this._state.loading = false;
      this._render();
    } catch (err) {
      this._setError(err);
    }
  }

  async _loadDetail(month, offset = 0) {
    this._state.loading = true;
    this._state.error = null;
    this._render();
    try {
      this._state.detail = await this._ws({
        type: `${DOMAIN}/sessions`,
        month,
        offset,
        limit: SESSIONS_PAGE,
      });
      this._state.detailMonth = month;
      this._state.sessionsOffset = offset;
      this._state.loading = false;
      this._render();
    } catch (err) {
      this._setError(err);
    }
  }

  async _export(month, dialect) {
    try {
      const message = { type: `${DOMAIN}/export_url`, dialect };
      if (month) {
        message.month = month;
      }
      const result = await this._ws(message);
      const link = document.createElement("a");
      link.href = result.url;
      link.rel = "noopener";
      link.download = "";
      document.body.appendChild(link);
      link.click();
      link.remove();
    } catch (err) {
      this._setError(err);
    }
  }

  async _requestFullCheck() {
    try {
      const result = await this._ws({ type: `${DOMAIN}/request_full_check` });
      this._state.notice = this._t(
        result && result.accepted === false ? "full_check_already_running" : "full_check_requested"
      );
      this._state.overview = await this._ws({ type: `${DOMAIN}/overview` });
      this._render();
    } catch (err) {
      this._setError(err);
    }
  }

  async _setCoverage(chargeId, value) {
    const covered = value === "auto" ? null : value === "yes";
    let note = null;
    if (covered === false) {
      // eslint-disable-next-line no-alert
      note = window.prompt(this._t("coverage_note_prompt"), "") || null;
    }
    try {
      await this._ws({
        type: `${DOMAIN}/set_session_coverage`,
        charge_id: chargeId,
        covered,
        note,
      });
      const [overview] = await Promise.all([this._ws({ type: `${DOMAIN}/overview` })]);
      this._state.overview = overview;
      await this._loadDetail(this._state.detailMonth, this._state.sessionsOffset);
    } catch (err) {
      this._setError(err);
    }
  }

  // -- events ----------------------------------------------------------------------

  _onClick(ev) {
    const target = ev.target.closest("[data-action]");
    if (!target) {
      return;
    }
    const { action, month, offset, dialect } = target.dataset;
    switch (action) {
      case "retry":
        this._loadEntries();
        break;
      case "open-month":
        this._loadDetail(month, 0);
        break;
      case "back":
        this._state.detail = null;
        this._state.detailMonth = null;
        this._render();
        break;
      case "months-page":
        this._loadMonths(Number(offset));
        break;
      case "sessions-page":
        this._loadDetail(this._state.detailMonth, Number(offset));
        break;
      case "export":
        this._export(month || null, dialect || "standard");
        break;
      case "full-check":
        this._requestFullCheck();
        break;
      case "dismiss":
        this._state.notice = null;
        this._state.error = null;
        this._render();
        break;
      default:
        break;
    }
  }

  _onChange(ev) {
    const target = ev.target;
    if (target.dataset.action === "select-entry") {
      this._state.entryId = target.value;
      this._loadEntry();
    } else if (target.dataset.action === "select-month") {
      if (target.value) {
        this._loadDetail(target.value, 0);
      }
    } else if (target.dataset.action === "coverage") {
      this._setCoverage(Number(target.dataset.charge), target.value);
    }
  }

  // -- rendering ---------------------------------------------------------------------

  _statusBadge(status) {
    return `<span class="badge status-${esc(status)}">${esc(this._t(`statuses.${status}`))}</span>`;
  }

  _issues(issues) {
    if (!issues || !issues.length) {
      return "";
    }
    return `<ul class="issues">${issues
      .map((code) => `<li>${esc(this._t(`issue.${code}`))}</li>`)
      .join("")}</ul>`;
  }

  _monthSummary(m) {
    const usedPct =
      m.included_kwh && m.included_used_kwh !== null && Number(m.included_kwh) > 0
        ? Math.min(100, (Number(m.included_used_kwh) / Number(m.included_kwh)) * 100)
        : null;
    const surcharge =
      m.surcharge_rate !== null
        ? `${this._dkk(m.surcharge_dkk)} <span class="muted">(${esc(this._t("surcharge_rate"))} ${this._num(
            m.surcharge_rate,
            2
          )} kr./kWh, ${esc(this._t(`rate_status.${m.surcharge_status}`))})</span>`
        : this._dkk(null);
    const invoiced =
      m.invoiced_dkk !== null
        ? `${this._dkk(m.invoiced_dkk)} <span class="muted">(${esc(
            m.invoice_confirmed ? this._t("invoice_confirmed") : this._t("invoice_unconfirmed")
          )})</span>`
        : "–";
    const rows = [
      [this._t("sessions"), `${m.session_count} <span class="muted">(${m.positive_count} ${this._t("with_energy")}, ${m.zero_count} ${this._t("with_zero")}${m.unknown_energy_count ? `, ${m.unknown_energy_count} ${this._t("unknown_energy")}` : ""})</span>`],
      [this._t("energy"), this._kwh(m.energy_kwh)],
      [this._t("recorded_price"), this._dkk(m.recorded_price_dkk)],
      [
        this._t("plan"),
        m.plan_name
          ? `${esc(m.plan_name)}${m.eligibility_confirmed === false ? ` <span class="badge warn">${esc(this._t("eligibility_missing"))}</span>` : ""}`
          : "–",
      ],
      [
        this._t("package"),
        m.included_kwh !== null
          ? `${this._kwh(m.included_used_kwh)} ${esc(this._t("used"))} · ${this._kwh(m.included_remaining_kwh)} ${esc(
              this._t("remaining")
            )}${usedPct !== null ? `<div class="bar"><div style="width:${usedPct.toFixed(1)}%"></div></div>` : ""}`
          : "–",
      ],
      [this._t("overage"), this._kwh(m.overage_kwh)],
      [this._t("overage_price"), this._dkk(m.overage_cost_dkk)],
      [this._t("surcharge"), surcharge],
    ];
    if (m.not_covered_count) {
      rows.push([
        this._t("not_covered"),
        `${m.not_covered_count} · ${this._kwh(m.not_covered_kwh)} · ${this._dkk(m.not_covered_cost_dkk)}`,
      ]);
    }
    rows.push(
      [this._t("subscription"), this._dkk(m.subscription_dkk)],
      [this._t("fees"), m.fees_dkk !== null ? this._dkk(m.fees_dkk) : `<span class="muted">${esc(this._t("fees_none"))}</span>`],
      [this._t("extra_cost"), `<strong>${this._dkk(m.extra_cost_dkk)}</strong>`],
      [this._t("total"), `<strong>${this._dkk(m.total_estimate_dkk)}</strong>`],
      [this._t("invoiced"), invoiced]
    );
    if (m.quota_crossed_at) {
      rows.push([this._t("crossed_at"), this._date(m.quota_crossed_at)]);
    }
    return `
      <div class="summary-head">${this._statusBadge(m.status)}</div>
      <table class="kv">${rows
        .map(([key, value]) => `<tr><th>${esc(key)}</th><td>${value}</td></tr>`)
        .join("")}</table>
      ${this._issues(m.issues)}`;
  }

  _syncCard(o) {
    const sync = o.sync;
    const progress = o.progress;
    const error = sync.last_error ? ` · ${esc(this._t(`errors.${sync.last_error.split(":")[0]}`))}` : "";
    const fullCheck = progress.full_check_running
      ? `<p>${esc(
          this._t("full_check_running", {
            remaining: progress.full_check_remaining,
            total: progress.full_check_total,
          })
        )}</p>`
      : `<p class="muted">${esc(this._t("full_check"))}: ${this._date(progress.full_check_last)}</p>`;
    const failedMonths = progress.full_check_failed_windows || [];
    const skippedMonths = progress.import_skipped_windows || [];
    const warnings = [
      failedMonths.length
        ? this._t("full_check_failed", {
            months: failedMonths.join(", "),
            date: this._date(progress.full_check_retry_at),
          })
        : "",
      skippedMonths.length ? this._t("import_skipped", { months: skippedMonths.join(", ") }) : "",
      o.unplaced_charges ? this._t("unplaced", { count: o.unplaced_charges }) : "",
    ]
      .filter(Boolean)
      .map((text) => `<p class="badge warn">${esc(text)}</p>`)
      .join("");
    return `
      <div class="card">
        <h2>${esc(this._t("sync"))}</h2>
        <p>${
          sync.stale
            ? `<span class="badge warn">${esc(this._t("stale"))}</span>`
            : `<span class="badge ok">${esc(this._t("fresh"))}</span>`
        }${error}</p>
        <p>${esc(this._t("last_success"))}: ${this._date(sync.last_success)}</p>
        <p>${esc(this._t("import"))}: ${esc(this._t(`import_states.${progress.state}`))}${
          progress.oldest_window ? ` · ${esc(progress.oldest_window)} – ${esc(o.current.month)}` : ""
        }</p>
        <p>${esc(this._t("active"))}: ${esc(o.active_charges)}</p>
        ${fullCheck}
        ${warnings}
        <div class="actions">
          <button data-action="full-check">${esc(this._t("request_full_check"))}</button>
          <button data-action="export" data-dialect="standard">${esc(this._t("export_csv"))} · ${esc(this._t("export_all"))}</button>
          <button data-action="export" data-dialect="danish">${esc(this._t("export_excel"))}</button>
        </div>
        <p class="muted small">${esc(this._t("settings_hint"))}</p>
      </div>`;
  }

  _monthsTable() {
    const data = this._state.months;
    if (!data) {
      return "";
    }
    const pages = Math.max(1, Math.ceil(data.total / data.limit));
    const page = Math.floor(data.offset / data.limit) + 1;
    const rows = data.months
      .map(
        (m) => `
        <tr class="clickable" data-action="open-month" data-month="${esc(m.month)}">
          <td>${this._monthLabel(m.month)}</td>
          <td class="num">${esc(m.session_count)}</td>
          <td class="num">${this._kwh(m.energy_kwh)}</td>
          <td class="num">${this._dkk(m.recorded_price_dkk)}</td>
          <td class="num">${this._dkk(m.extra_cost_dkk)}</td>
          <td class="num">${this._dkk(m.total_estimate_dkk)}</td>
          <td>${this._statusBadge(m.status)}</td>
        </tr>`
      )
      .join("");
    return `
      <div class="card">
        <h2>${esc(this._t("months"))}</h2>
        <div class="scroll"><table class="list">
          <thead><tr>
            <th>${esc(this._t("month"))}</th><th class="num">${esc(this._t("sessions"))}</th>
            <th class="num">${esc(this._t("energy"))}</th><th class="num">${esc(this._t("recorded_price"))}</th>
            <th class="num">${esc(this._t("extra_cost"))}</th><th class="num">${esc(this._t("total"))}</th>
            <th>${esc(this._t("status"))}</th>
          </tr></thead>
          <tbody>${rows}</tbody>
        </table></div>
        <div class="pager">
          <button data-action="months-page" data-offset="${Math.max(0, data.offset - data.limit)}" ${
            data.offset === 0 ? "disabled" : ""
          }>${esc(this._t("newer"))}</button>
          <span>${esc(this._t("page", { page, pages }))}</span>
          <button data-action="months-page" data-offset="${data.offset + data.limit}" ${
            data.offset + data.limit >= data.total ? "disabled" : ""
          }>${esc(this._t("older"))}</button>
        </div>
      </div>`;
  }

  _monthSelect(selected) {
    const months = this._state.months ? this._state.months.months.map((m) => m.month) : [];
    if (selected && !months.includes(selected)) {
      months.unshift(selected);
    }
    return `<select data-action="select-month" aria-label="${esc(this._t("month"))}">
      ${months
        .map(
          (month) =>
            `<option value="${esc(month)}" ${month === selected ? "selected" : ""}>${this._monthLabel(month)}</option>`
        )
        .join("")}
    </select>`;
  }

  _coverageSelect(session) {
    const value = session.covered === null ? "auto" : session.covered ? "yes" : "no";
    const option = (key, label) =>
      `<option value="${key}" ${value === key ? "selected" : ""}>${esc(this._t(label))}</option>`;
    return `<select data-action="coverage" data-charge="${esc(session.id)}" aria-label="${esc(
      this._t("coverage")
    )}">${option("auto", "coverage_auto")}${option("yes", "coverage_yes")}${option("no", "coverage_no")}</select>${
      session.coverage_note ? `<div class="muted small">${esc(session.coverage_note)}</div>` : ""
    }`;
  }

  _detailView() {
    const detail = this._state.detail;
    const m = detail.month;
    const pages = Math.max(1, Math.ceil(detail.total_sessions / detail.limit));
    const page = Math.floor(detail.offset / detail.limit) + 1;
    const rows = detail.sessions
      .map((s) => {
        const alloc = s.allocation;
        const flags = [];
        if (s.missing_since) {
          flags.push(`<span class="badge warn">${esc(this._t("missing"))}</span>`);
        }
        if (s.revisions) {
          flags.push(`<span class="badge">${esc(this._t("revisions", { n: s.revisions }))}</span>`);
        }
        return `
          <tr>
            <td>${this._date(s.stopped_at || s.started_at || s.created_at)}</td>
            <td class="num">${esc(this._duration(s.duration_seconds))}</td>
            <td class="num">${s.consumed_kwh === null ? this._num(null) : this._num(s.consumed_kwh, 2)}</td>
            <td class="num">${s.price === null ? this._num(null) : this._num(s.price, 2)} ${esc(s.currency || "")}</td>
            <td>${alloc ? esc(this._t(`alloc.${alloc.status}`)) : "–"}${
              alloc && alloc.status === "split"
                ? `<div class="muted small">${this._num(alloc.included_kwh, 2)} + ${this._num(alloc.overage_kwh, 2)} kWh</div>`
                : ""
            }</td>
            <td class="num">${alloc && alloc.overage_cost !== null ? this._num(alloc.overage_cost, 2) : "–"}</td>
            <td>${esc(s.state || "–")}${s.stop_reason ? `<div class="muted small">${esc(s.stop_reason)}</div>` : ""} ${flags.join(" ")}</td>
            <td>${this._coverageSelect(s)}</td>
          </tr>`;
      })
      .join("");
    return `
      <div class="toolbar-row">
        <button data-action="back">← ${esc(this._t("back"))}</button>
        <button data-action="open-month" data-month="${esc(detail.previous_month || "")}" ${
          detail.previous_month ? "" : "disabled"
        }>‹ ${esc(this._t("previous"))}</button>
        ${this._monthSelect(this._state.detailMonth)}
        <button data-action="open-month" data-month="${esc(detail.next_month || "")}" ${
          detail.next_month ? "" : "disabled"
        }>${esc(this._t("next"))} ›</button>
      </div>
      <div class="grid">
        <div class="card">
          <h2>${this._monthLabel(m.month)}</h2>
          ${this._monthSummary(m)}
          <div class="actions">
            <button data-action="export" data-month="${esc(m.month)}" data-dialect="standard">${esc(this._t("export_csv"))}</button>
            <button data-action="export" data-month="${esc(m.month)}" data-dialect="danish">${esc(this._t("export_excel"))}</button>
          </div>
        </div>
      </div>
      <div class="card">
        <h2>${esc(this._t("sessions"))} (${esc(detail.total_sessions)})</h2>
        ${
          detail.sessions.length
            ? `<div class="scroll"><table class="list">
                <thead><tr>
                  <th>${esc(this._t("stopped"))}</th><th class="num">${esc(this._t("duration"))}</th>
                  <th class="num">kWh</th><th class="num">${esc(this._t("price"))}</th>
                  <th>${esc(this._t("allocation"))}</th><th class="num">${esc(this._t("calc_overage"))}</th>
                  <th>${esc(this._t("state"))}</th><th>${esc(this._t("coverage"))}</th>
                </tr></thead>
                <tbody>${rows}</tbody>
              </table></div>
              <div class="pager">
                <button data-action="sessions-page" data-offset="${Math.max(0, detail.offset - detail.limit)}" ${
                  detail.offset === 0 ? "disabled" : ""
                }>${esc(this._t("previous"))}</button>
                <span>${esc(this._t("page", { page, pages }))}</span>
                <button data-action="sessions-page" data-offset="${detail.offset + detail.limit}" ${
                  detail.offset + detail.limit >= detail.total_sessions ? "disabled" : ""
                }>${esc(this._t("next"))}</button>
              </div>`
            : `<p class="muted">${esc(this._t("no_sessions"))}</p>`
        }
      </div>`;
  }

  _overviewView() {
    const o = this._state.overview;
    return `
      <div class="grid">
        <div class="card">
          <h2>${esc(this._t("current_month"))}: ${this._monthLabel(o.current.month)}</h2>
          ${this._monthSummary(o.current)}
          <div class="actions">
            <button data-action="open-month" data-month="${esc(o.current.month)}">${esc(this._t("sessions"))} →</button>
          </div>
        </div>
        ${this._syncCard(o)}
      </div>
      ${this._monthsTable()}`;
  }

  _ensureToolbar() {
    if (this._menuButton !== undefined) {
      return;
    }
    this._menuButton = null;
    if (customElements.get("ha-menu-button")) {
      this._menuButton = document.createElement("ha-menu-button");
      this._menuButton.hass = this._hass;
      this._menuButton.narrow = this.narrow;
    }
  }

  _render() {
    if (!this._hass) {
      return;
    }
    this._ensureToolbar();
    const s = this._state;
    const entries = s.entries || [];
    const entrySelect =
      entries.length > 1
        ? `<label>${esc(this._t("account"))}
             <select data-action="select-entry">${entries
               .map(
                 (entry) =>
                   `<option value="${esc(entry.entry_id)}" ${entry.entry_id === s.entryId ? "selected" : ""}>${esc(
                     entry.title
                   )}</option>`
               )
               .join("")}</select></label>`
        : "";
    let body = "";
    if (s.error) {
      body += `<div class="card error"><strong>${esc(this._t("error"))}:</strong> ${esc(s.error)}
        <button data-action="retry">${esc(this._t("retry"))}</button>
        <button data-action="dismiss">×</button></div>`;
    }
    if (s.notice) {
      body += `<div class="card notice">${esc(s.notice)} <button data-action="dismiss">×</button></div>`;
    }
    if (s.entries && !entries.length) {
      body += `<div class="card">${esc(this._t("no_entries"))}</div>`;
    } else if (s.detail) {
      body += this._detailView();
    } else if (s.overview) {
      body += this._overviewView();
    }
    if (s.loading) {
      body += `<div class="loading">${esc(this._t("loading"))}</div>`;
    }
    this.shadowRoot.innerHTML = `
      <style>${STYLE}</style>
      <div class="header">
        <span class="menu"></span>
        <div class="titles">
          <h1>${esc(this._t("title"))}</h1>
          <div class="muted small">${esc(this._t("unofficial"))}</div>
        </div>
        ${entrySelect}
      </div>
      <main>${body}</main>`;
    if (this._menuButton) {
      this._menuButton.narrow = this.narrow;
      this.shadowRoot.querySelector(".menu").appendChild(this._menuButton);
    }
  }
}

const STYLE = `
  :host { display: block; color: var(--primary-text-color); background: var(--primary-background-color);
          min-height: 100vh; font-family: var(--paper-font-body1_-_font-family, inherit); }
  .header { display: flex; align-items: center; gap: 12px; padding: 8px 16px; flex-wrap: wrap;
            background: var(--app-header-background-color, var(--primary-color));
            color: var(--app-header-text-color, var(--text-primary-color, #fff)); }
  .header .muted { color: inherit; opacity: 0.85; }
  .titles { flex: 1; min-width: 200px; }
  h1 { font-size: 20px; margin: 4px 0 0; font-weight: 400; }
  h2 { font-size: 16px; margin: 0 0 12px; font-weight: 500; }
  main { padding: 16px; max-width: 1200px; margin: 0 auto; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 16px; margin-bottom: 16px; }
  .card { background: var(--card-background-color, #fff); border-radius: var(--ha-card-border-radius, 12px);
          box-shadow: var(--ha-card-box-shadow, none); border: 1px solid var(--divider-color, #e0e0e0);
          padding: 16px; margin-bottom: 16px; }
  .card.error { border-color: var(--error-color, #db4437); }
  .card.notice { border-color: var(--primary-color); }
  table { border-collapse: collapse; width: 100%; }
  table.kv th { text-align: left; font-weight: 400; color: var(--secondary-text-color); padding: 4px 8px 4px 0; width: 45%; vertical-align: top; }
  table.kv td { padding: 4px 0; }
  table.list th, table.list td { padding: 6px 8px; border-bottom: 1px solid var(--divider-color, #e0e0e0); text-align: left; vertical-align: top; }
  table.list th { font-weight: 500; color: var(--secondary-text-color); white-space: nowrap; }
  .num { text-align: right !important; white-space: nowrap; }
  .scroll { overflow-x: auto; }
  tr.clickable { cursor: pointer; }
  tr.clickable:hover { background: var(--secondary-background-color, rgba(0,0,0,0.04)); }
  .muted { color: var(--secondary-text-color); }
  .small { font-size: 12px; }
  .unknown { color: var(--warning-color, #ff9800); font-style: italic; }
  .badge { display: inline-block; padding: 2px 8px; border-radius: 10px; font-size: 12px;
           background: var(--secondary-background-color, #eee); color: var(--primary-text-color); }
  .badge.ok, .badge.status-ok { background: var(--success-color, #43a047); color: #fff; }
  .badge.warn, .badge.status-provisional { background: var(--warning-color, #ff9800); color: #fff; }
  .badge.status-undetermined, .badge.status-not_configured { background: var(--error-color, #db4437); color: #fff; }
  .issues { margin: 8px 0 0; padding-left: 20px; color: var(--secondary-text-color); }
  .bar { height: 6px; background: var(--divider-color, #e0e0e0); border-radius: 3px; margin-top: 4px; overflow: hidden; }
  .bar > div { height: 100%; background: var(--primary-color); }
  .actions, .pager, .toolbar-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 12px; }
  .toolbar-row { margin: 0 0 16px; }
  .pager { justify-content: center; }
  button, select { font: inherit; padding: 6px 12px; border-radius: 6px; border: 1px solid var(--divider-color, #ccc);
                   background: var(--card-background-color, #fff); color: var(--primary-text-color); cursor: pointer; }
  button:hover:not([disabled]) { border-color: var(--primary-color); }
  button[disabled] { opacity: 0.5; cursor: default; }
  .header select { color: var(--primary-text-color); }
  .loading { position: fixed; bottom: 16px; right: 16px; background: var(--card-background-color, #fff);
             border: 1px solid var(--divider-color); padding: 8px 16px; border-radius: 8px; }
`;

if (!customElements.get("norlys-public-charging-panel")) {
  customElements.define("norlys-public-charging-panel", NorlysPublicChargingPanel);
}
