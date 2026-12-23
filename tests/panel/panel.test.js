// Behaviour of the history panel, run in jsdom against answers recorded from
// the integration's real WebSocket API (data.json, see tests/test_panel_data.py).

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { JSDOM } from "jsdom";

const here = (path) => new URL(path, import.meta.url);
const SOURCE = readFileSync(
  here("../../custom_components/norlys_public_charging/frontend/norlys-public-charging-panel.js"),
  "utf8"
);
const RECORDED = readFileSync(here("data.json"), "utf8");
const FRESH = JSON.parse(RECORDED);
const PREFIX = "norlys_public_charging/";

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const clean = (text) => text.replace(/\s+/g, " ").trim();

/** Open the panel. `answers` replaces the answer to a command (value or function). */
async function open({ change = () => {}, answers = {}, language = "en-GB" } = {}) {
  const { window } = new JSDOM("<!DOCTYPE html><body></body>", { runScripts: "outside-only" });
  window.eval(SOURCE);
  const data = JSON.parse(RECORDED);
  change(data);
  const calls = [];
  const hass = {
    locale: { language },
    config: { time_zone: "America/New_York" }, // the entry's own time zone must win
    async callWS(message) {
      const command = message.type.slice(PREFIX.length);
      calls.push({ ...message, type: command });
      const answer = command in answers ? answers[command] : data[command];
      return structuredClone(typeof answer === "function" ? await answer(message) : answer);
    },
  };
  const panel = window.document.createElement("norlys-public-charging-panel");
  panel.hass = hass;
  window.document.body.appendChild(panel);
  await settle();
  const root = panel.shadowRoot;
  const ui = {
    window,
    data,
    calls,
    root,
    $: (selector) => root.querySelector(selector),
    text: (selector = "main") => clean(root.querySelector(selector).textContent),
    /** The value next to a label in the month summary. */
    value(label) {
      const row = [...root.querySelectorAll(".kv tr")].find(
        (tr) => clean(tr.querySelector("th").textContent) === label
      );
      return row && clean(row.querySelector("td").textContent);
    },
    async click(selector) {
      root.querySelector(selector).click();
      await settle();
    },
    async choose(selector, value) {
      const select = root.querySelector(selector);
      select.value = value;
      select.dispatchEvent(new window.Event("change", { bubbles: true }));
      await settle();
    },
    openNovember: () => ui.click('tr[data-month="2026-11"]'),
  };
  return ui;
}

const fail = (message) => () => {
  throw { code: "failed", message };
};

test("the overview shows the current month and every month with its figures", async () => {
  const ui = await open();
  assert.match(ui.text(), /This month: December 2026/);
  const cells = [...ui.root.querySelectorAll('tr[data-month="2026-11"] td')].map((td) =>
    clean(td.textContent)
  );
  assert.deepEqual(cells, [
    "November 2026", "29", "482.72 kWh", "1,692.30 DKK", "1,151.87 DKK", "1,650.87 DKK", "Complete",
  ]);
  assert.deepEqual(ui.calls.map((call) => call.type), ["entries", "overview", "months"]);
  assert.equal(ui.calls[2].limit, 12);
  assert.doesNotMatch(ui.root.innerHTML, /undefined|NaN|\[object/);
});

test("a month shows the calculation and its sessions", async () => {
  const ui = await open();
  await ui.openNovember();
  assert.deepEqual(ui.calls.at(-1), {
    type: "sessions", month: "2026-11", offset: 0, limit: 50, entry_id: "entry-1",
  });
  assert.equal(ui.value("Package"), "250.00 kWh used · 0.00 kWh left");
  assert.equal(ui.value("Overage"), "232.72 kWh");
  assert.equal(ui.value("Energy surcharge"), "337.50 DKK (rate 1.35 DKK/kWh, Published)");
  assert.equal(ui.value("Total (estimate)"), "1,650.87 DKK");
  assert.equal(ui.$(".bar div").style.width, "100%");
  assert.equal(ui.$(".loading"), null);
  assert.equal(ui.root.querySelectorAll("table.list tbody tr").length, 29);
  // 06:57 UTC is 07:57 in Copenhagen, the time zone of the entry.
  assert.match(ui.text("table.list tbody tr"), /^30\/11\/2026, 07:57 1 h 15 min 37\.83 132\.86 DKK Overage/);
  assert.doesNotMatch(ui.root.innerHTML, /undefined|NaN|\[object/);
  await ui.click('[data-action="back"]');
  assert.match(ui.text(), /This month: December 2026/);
});

test("missing values are shown as unknown, never as 0", async () => {
  const missing = [
    "energy_kwh", "recorded_price_dkk", "included_used_kwh", "included_remaining_kwh", "overage_kwh",
    "overage_cost_dkk", "surcharge_rate", "surcharge_dkk", "subscription_dkk", "extra_cost_dkk",
    "total_estimate_dkk",
  ];
  const ui = await open({
    change(data) {
      for (const key of missing) {
        data.sessions.month[key] = null;
        data.months.months[1][key] = null;
      }
      Object.assign(data.sessions.month, { status: "undetermined", issues: ["surcharge_missing"] });
      Object.assign(data.sessions.sessions[0], { consumed_kwh: null, price: null, currency: null });
    },
  });
  assert.equal(ui.root.querySelectorAll('tr[data-month="2026-11"] .unknown').length, 4);
  await ui.openNovember();
  for (const label of [
    "Energy", "Recorded price", "Overage", "Calculated overage price", "Energy surcharge",
    "Subscription", "Extra cost (estimate)", "Total (estimate)",
  ]) {
    assert.equal(ui.value(label), "unknown", label);
  }
  assert.equal(ui.value("Package"), "unknown used · unknown left");
  assert.equal(ui.value("Fees"), "not stated");
  assert.equal(ui.$(".bar"), null);
  assert.match(ui.text(".issues"), /energy surcharge is missing/);
  assert.equal(ui.root.querySelectorAll("table.list tbody tr:first-child .unknown").length, 2);
});

test("text from the API is never read as HTML", async () => {
  const evil = `"'><img src=x onerror=alert(1)>`;
  const ui = await open({
    change(data) {
      data.entries.entries[0].title = evil;
      data.entries.entries.push({ ...data.entries.entries[0], entry_id: evil });
      data.overview.current.plan_name = evil;
      data.overview.sync.last_error = evil;
      data.overview.progress.oldest_window = evil;
      data.sessions.month.plan_name = evil;
      Object.assign(data.sessions.sessions[0], {
        currency: evil, state: evil, stop_reason: evil, coverage_note: evil, id: evil,
      });
      data.sessions.sessions[1].consumed_kwh = evil;
      data.sessions.sessions[1].stopped_at = evil;
    },
  });
  assert.ok(ui.text().includes(evil));
  assert.equal(ui.$("img"), null);
  await ui.openNovember();
  assert.ok(ui.text("table.list").includes(evil));
  assert.equal(ui.$("img"), null);
  assert.equal(ui.root.querySelectorAll("[onerror]").length, 0);

  const failing = await open({ answers: { overview: fail(evil) } });
  assert.ok(failing.text(".error").includes(evil));
  assert.equal(failing.$("img"), null);
});

test("paging asks for the right part and stops at both ends", async () => {
  const ui = await open({
    change(data) {
      data.months.total = 30;
      data.sessions.total_sessions = 120;
    },
    answers: {
      months: ({ offset }) => ({ ...FRESH.months, total: 30, offset }),
      sessions: ({ offset }) => ({ ...FRESH.sessions, total_sessions: 120, offset }),
    },
  });
  const button = (action, index) => ui.root.querySelectorAll(`[data-action="${action}"]`)[index];
  const next = async (action) => {
    button(action, 1).click();
    await settle();
  };
  assert.ok(button("months-page", 0).disabled);
  await next("months-page");
  assert.equal(ui.calls.at(-1).offset, 12);
  assert.match(ui.text(".pager"), /Page 2 of 3/);
  await next("months-page");
  assert.ok(button("months-page", 1).disabled);

  await ui.openNovember();
  await next("sessions-page");
  await next("sessions-page");
  assert.deepEqual(
    [ui.calls.at(-1).month, ui.calls.at(-1).offset, ui.calls.at(-1).limit],
    ["2026-11", 100, 50]
  );
  assert.match(ui.text(".pager"), /Page 3 of 3/);
  assert.ok(button("sessions-page", 1).disabled);
});

test("the month picker and Previous/Next open other months", async () => {
  const ui = await open();
  await ui.openNovember();
  assert.equal(ui.$('[data-action="select-month"]').value, "2026-11");
  await ui.choose('[data-action="select-month"]', "2026-12");
  assert.equal(ui.calls.at(-1).month, "2026-12");
  await ui.click('.toolbar-row [data-month="2026-10"]');
  assert.equal(ui.calls.at(-1).month, "2026-10");
  // A month outside the loaded page of months is still shown as selected.
  assert.equal(ui.$('[data-action="select-month"]').value, "2026-10");
});

test("package coverage is saved with a note, and the month is read again", async () => {
  const ui = await open({ answers: { set_session_coverage: { ok: true } } });
  const prompts = [];
  ui.window.prompt = (question) => {
    prompts.push(question);
    return "Other operator";
  };
  await ui.openNovember();
  const select = '[data-action="coverage"][data-charge="900029"]';
  for (const [value, covered, note] of [
    ["no", false, "Other operator"], ["yes", true, null], ["auto", null, null],
  ]) {
    ui.calls.length = 0;
    await ui.choose(select, value);
    assert.deepEqual(ui.calls[0], {
      type: "set_session_coverage", charge_id: 900029, covered, note, entry_id: "entry-1",
    });
    assert.deepEqual(ui.calls.slice(1).map((call) => call.type), ["overview", "months", "sessions"]);
  }
  assert.equal(prompts.length, 1); // only "Not covered" asks for a note
});

test("CSV export opens the signed URL that Home Assistant returns", async () => {
  const ui = await open({ answers: { export_url: { url: "/api/export?authSig=abc" } } });
  const opened = [];
  ui.window.HTMLAnchorElement.prototype.click = function click() {
    opened.push(this.getAttribute("href"));
  };
  await ui.click('[data-action="export"][data-dialect="danish"]');
  assert.deepEqual(ui.calls.at(-1), { type: "export_url", dialect: "danish", entry_id: "entry-1" });
  await ui.openNovember();
  await ui.click('[data-action="export"][data-dialect="standard"]');
  assert.deepEqual(ui.calls.at(-1), {
    type: "export_url", dialect: "standard", month: "2026-11", entry_id: "entry-1",
  });
  assert.deepEqual(opened, ["/api/export?authSig=abc", "/api/export?authSig=abc"]);
  assert.equal(ui.window.document.querySelector("a"), null);
});

test("a full check reports whether it was accepted", async () => {
  for (const [accepted, message] of [[true, /was requested/], [false, /already running/]]) {
    const ui = await open({ answers: { request_full_check: { ok: true, accepted } } });
    await ui.click('[data-action="full-check"]');
    assert.match(ui.text(".notice"), message);
    await ui.click('.notice [data-action="dismiss"]');
    assert.equal(ui.$(".notice"), null);
  }
});

test("the synchronisation card shows errors and skipped months", async () => {
  const ui = await open({
    change({ overview }) {
      Object.assign(overview.sync, { stale: true, last_error: "timeout: details" });
      overview.unplaced_charges = 3;
      Object.assign(overview.progress, {
        full_check_failed_windows: ["2026-03"],
        full_check_retry_at: "2026-12-13T12:00:00+00:00",
        import_skipped_windows: ["2026-04", "2026-05"],
      });
    },
  });
  const text = ui.text();
  assert.match(text, /Data is stale · timeout/);
  assert.doesNotMatch(text, /details/);
  assert.match(text, /could not read 2026-03 consistently\. Next check: 13\/12\/2026, 13:00/);
  assert.match(text, /could not read 2026-04, 2026-05/);
  assert.match(text, /3 charge\(s\) in the archive/);
});

test("an error can be retried, and a missing entry is explained", async () => {
  let broken = true;
  const ui = await open({
    answers: {
      overview: () => (broken ? fail("Archive is locked")() : FRESH.overview),
    },
  });
  assert.match(ui.text(".error"), /Archive is locked/);
  assert.equal(ui.$(".loading"), null);
  broken = false;
  await ui.click('[data-action="retry"]');
  assert.equal(ui.$(".error"), null);
  assert.match(ui.text(), /December 2026/);

  const empty = await open({ change: (data) => (data.entries.entries[0].loaded = false) });
  assert.match(empty.text(), /No Norlys Charging entry is loaded/);
  assert.equal(empty.calls.length, 1);
});

test("with several accounts every request uses the chosen one", async () => {
  const ui = await open({
    change(data) {
      data.entries.entries.push({ ...data.entries.entries[0], entry_id: "entry-2", title: "Second" });
    },
  });
  await ui.choose('[data-action="select-entry"]', "entry-2");
  await ui.openNovember();
  assert.deepEqual(ui.calls.slice(3).map((call) => [call.type, call.entry_id]), [
    ["overview", "entry-2"], ["months", "entry-2"], ["sessions", "entry-2"],
  ]);
});

test("the panel stays in English when Home Assistant runs in Danish", async () => {
  const ui = await open({ language: "da" });
  assert.match(ui.text(), /December 2026/);
  assert.match(ui.text(), /1,650\.87 DKK/);
});

/** Answers that are held back until the test releases them, in any order. */
function held() {
  const waiting = [];
  return {
    answer: (make) => (message) =>
      new Promise((resolve) => waiting.push(() => resolve(make(message)))),
    async release(index) {
      waiting[index]();
      await settle();
    },
  };
}

const month = (message) => ({
  ...FRESH.sessions,
  month: { ...FRESH.sessions.month, month: message.month, plan_name: message.entry_id },
});

test("a slow answer never replaces a month that was chosen later", async () => {
  const slow = held();
  const ui = await open({ answers: { sessions: slow.answer(month) } });
  await ui.openNovember();
  await ui.click('tr[data-month="2026-12"]');
  await slow.release(1);
  assert.equal(ui.text(".card h2"), "December 2026");
  await slow.release(0);
  assert.equal(ui.text(".card h2"), "December 2026");
  assert.equal(ui.$(".loading"), null);

  // Back also drops a month that is still loading.
  await ui.click('.toolbar-row [data-month="2026-10"]');
  await ui.click('[data-action="back"]');
  await slow.release(2);
  assert.match(ui.text(), /This month: December 2026/);
  assert.equal(ui.$(".loading"), null);
});

test("figures of one account are never shown under another", async () => {
  const slow = held();
  const ui = await open({
    change(data) {
      data.entries.entries.push({ ...data.entries.entries[0], entry_id: "entry-2", title: "Second" });
    },
    answers: {
      sessions: slow.answer(month),
      overview: (message) =>
        message.entry_id === "entry-1" ? FRESH.overview : slow.answer(() => FRESH.overview)(message),
    },
  });
  await ui.openNovember();
  await ui.choose('[data-action="select-entry"]', "entry-2");
  assert.equal(ui.text(), "Loading …"); // nothing from the first account is left
  await slow.release(0);
  assert.equal(ui.text(), "Loading …");
  await slow.release(1);
  assert.match(ui.text(), /This month: December 2026/);
});

test("saving package coverage does not pull the user back to the month", async () => {
  const slow = held();
  const ui = await open({ answers: { set_session_coverage: slow.answer(() => ({ ok: true })) } });
  await ui.openNovember();
  await ui.choose('[data-action="coverage"][data-charge="900029"]', "yes");
  await ui.click('[data-action="back"]');
  ui.data.months.months[1].extra_cost_dkk = "999.00";
  await slow.release(0);
  assert.equal(ui.$(".error"), null);
  assert.match(ui.text(), /This month: December 2026/);
  assert.match(ui.text('tr[data-month="2026-11"]'), /999\.00 DKK/);
});
