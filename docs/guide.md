# Guide: Norlys Charging in Home Assistant

[Dansk version](guide.da.md)

This guide shows how to get the credentials from Monta, set up the integration, and use it day
to day. The README has the full reference; this guide is the short, illustrated route.

*The screenshots come from a test installation with made-up charging data, not from a real
account. Your values will differ.*

## Contents

1. [Before you start](#1-before-you-start)
2. [Get the Client ID and Client secret from Monta](#2-get-the-client-id-and-client-secret-from-monta)
3. [Install the integration with HACS](#3-install-the-integration-with-hacs)
4. [Add the integration](#4-add-the-integration)
5. [Daily use](#5-daily-use)
6. [Change settings](#6-change-settings)
   - [Energy surcharge for a month](#61-energy-surcharge-for-a-month)
   - [Fees and invoice for a month](#62-fees-and-invoice-for-a-month)
   - [Synchronisation](#63-synchronisation)
   - [Subscription terms from a month](#64-subscription-terms-from-a-month)
7. [If something goes wrong](#7-if-something-goes-wrong)

## 1. Before you start

You need:

- Home Assistant 2026.3.0 or newer, with [HACS](https://hacs.xyz) installed.
- The Monta account you charge with (the one in the Monta app).
- The terms of your Norlys charging subscription: the included kWh per month and the monthly
  price. You find them in Mit Norlys under **Abonnementer → Opladning**.

## 2. Get the Client ID and Client secret from Monta

The integration reads your charging sessions through Monta's documented **Public API**. For
that you create an *API application* in Monta, which gives you a **Client ID** and a **Client
secret**.

Follow Monta's own guide: **[docs.public-api.monta.com](https://docs.public-api.monta.com)**.
Monta keeps it up to date if their pages change. In short, according to that guide:

- API applications are created in **Monta Hub** under **Profile → Applications**
  ([hub.monta.app/profile/applications](https://hub.monta.app/profile/applications)).
- Give the application the scope **`charge-transactions`** (read charging sessions). The
  integration needs nothing else.
- Monta suggests one application per use, e.g. one called *Home Assistant*.
- The **Client secret is shown only once**, when the application is created. Copy it straight
  into Home Assistant (step 4). If you lose it, use **Reset** on the application in Monta and
  enter the new secret in Home Assistant (see [section 7](#7-if-something-goes-wrong)).

> **Keep the secret private.** Enter the Client ID and Client secret only in Home Assistant's
> form. Do not put them in YAML, in a GitHub issue, in a screenshot or in a chat.

## 3. Install the integration with HACS

1. Open **HACS** in Home Assistant.
2. Choose the **⋮** menu in the top right corner → **Custom repositories**.
3. Enter `https://github.com/phiko-misc/ha-norlys`, choose the type **Integration**, and click
   **Add**.
4. Search for **Norlys Charging** in HACS, open it, and click **Download**.
5. Restart Home Assistant: **Settings → System → Restart**.

## 4. Add the integration

**Settings → Devices & services → Add integration**, and search for **Norlys**.

![Search for Norlys in Add integration](images/guide/01-add-integration.png)

**Connect the Monta Public API:** paste the **Client ID** and **Client secret** from Monta and
click **Submit**. The integration checks them with Monta right away.

![The Client ID and Client secret form](images/guide/02-credentials.png)

**Subscription terms:** enter the terms from your Norlys agreement.

| Field | What to enter |
|---|---|
| Plan name | Any name, for display only, e.g. *Oplad Ude 15*. |
| Included kWh per calendar month | The kWh in your package, e.g. 250. |
| Subscription price per month (DKK) | The monthly price, e.g. 499. |
| Valid from month (YYYY-MM) | The first month these terms apply to. To include older charging history in the calculation, choose the month your subscription started. |
| All public charging on this Monta account is covered by the subscription | Turn on if your Norlys subscription covers all public charging on this Monta account. Without it, no package or extra cost is calculated. |

![The subscription terms form](images/guide/03-terms.png)

Click **Submit**. Home Assistant then asks for a device name and an area; you can just click
**Skip and finish**.

![Name and area](images/guide/04-done.png)

The integration now fetches your charging history in the background. The **History import**
sensor shows the progress. The energy surcharge is fetched from norlys.dk automatically.

## 5. Daily use

### The integration and its sensors

**Settings → Devices & services → Norlys Charging** shows the integration. The **⚙ cog** on
its row opens the settings (section 6).

![The integration page](images/guide/05-integration-page.png)

Click the **Norlys Charging** device to see the sensors: charged kWh this month, package kWh
used and remaining, overage, energy surcharge, extra cost and the total estimate for this and
last month. You can put them on a dashboard like any other sensor. A value that cannot be
calculated yet shows as *Unknown*, never as 0.

![The device with its sensors](images/guide/11-device.png)

### Get a message when the package is used

You can get a message on your phone when most of the month's package kWh are used, and again
when they are all used and you start paying extra.

1. Click the button and then **Preview** and **Import blueprint**:

   [![Import blueprint](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fphiko-misc%2Fha-norlys%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fnorlys_public_charging%2Fpackage_usage.yaml)
2. Under **Settings → Automations & scenes → Blueprints**, click **Norlys Charging - package
   usage**.
3. Choose the sensor **Package kWh remaining**, the limit (e.g. **80 %**) and your phone. The
   phone needs the Home Assistant app.
4. Click **Save** and give the automation a name, e.g. *Charging package 80 %*.
5. Repeat steps 2–4 with the limit **100 %** for a message when the package is used up.

Each automation sends at most one message a month. The message comes when Monta has registered
the charge, so it can arrive a while after you have finished charging.

### The history panel

**Norlys Charging** in the sidebar (administrators only) opens the panel. The overview shows
this month, the synchronisation status and a table of all months.

![The panel overview](images/guide/12-panel-overview.png)

Click a month to see its calculation and every charging session. Here you can:

- see how the package was used and when it ran out;
- see the energy surcharge with its rate and where it came from;
- mark a session as **Not covered** under *Package coverage*, e.g. charging that your
  subscription does not cover;
- download the month as CSV (**CSV for Danish Excel** opens directly in a Danish Excel).

![A month in the panel](images/guide/13-panel-month.png)

> The figures are a **budget estimate**. The invoice from Norlys is always decisive.

## 6. Change settings

**Settings → Devices & services → Norlys Charging → ⚙ (Configure)** opens a menu with four
items. Changes take effect at once, without a restart, and are logged.

![The settings menu](images/guide/06-options-menu.png)

Months are always written as `YYYY-MM`, e.g. `2026-11`. Amounts accept a decimal comma or a
point.

### 6.1 Energy surcharge for a month

You normally **do not need this**: the integration fetches the surcharge Norlys publishes on
norlys.dk once a day. The current month has no rate until Norlys publishes it (usually early
the next month). Until then the energy surcharge and total show as *Unknown*.

Use the form to:

- enter a **budget estimate** for the current month, so that you get a total estimate before
  Norlys publishes the rate;
- enter a rate yourself if the import is off;
- remove a rate (turn on **Remove the rate for this month**).

Steps:

1. Choose **Energy surcharge for a month**. The top of the form lists the saved rates.
2. Enter the **Month**, e.g. `2026-12`.
3. Enter the **Rate (DKK per kWh)** including VAT, e.g. `1,35`.
4. Choose **Published** (the rate Norlys has published) or **Budget estimate** (your own
   guess).
5. Optional: a **Source**, e.g. where you found the rate.
6. Click **Submit**.

![The energy surcharge form](images/guide/07-surcharge.png)

Good to know:

- A rate always applies to **one** month only. The previous month's rate is never carried
  over to a new month.
- A *Budget estimate* is replaced automatically by Norlys's rate when it is published.
- A rate you save as *Published* is never overwritten by the import. If it differs from
  Norlys's rate, a notice appears under **Settings → Repairs**.
- If you remove a rate that Norlys has published, the import fills it in again the next day.
  Turn the import off under *Synchronisation* if you want to manage the rates yourself.

### 6.2 Fees and invoice for a month

Use this when your invoice from Norlys has fees, or to compare the estimate with the actual
invoice.

1. Choose **Fees and invoice for a month**.
2. Enter the **Month**.
3. **Separately stated fees (DKK):** only fees that are listed separately on the invoice, e.g.
   a payment fee. They are added to the extra cost.
4. **Invoiced amount (DKK):** the total on the invoice. It is used only for comparison.
5. Turn on **Confirmed against the actual invoice** once you have checked the amount against
   the invoice. Until then it is not shown as confirmed.
6. Optional: a **Note**.
7. Click **Submit**.

To clear a month again, enter the month and turn on **Remove the saved values for this
month**.

![The fees and invoice form](images/guide/08-fees.png)

### 6.3 Synchronisation

The defaults suit most users.

| Setting | Default | What it does |
|---|---|---|
| Polling interval (minutes) | 15 | How often new charging sessions are fetched from Monta (15–180). |
| Own request budget per minute | 3 | At most this many requests to Monta per minute (1–6). Monta allows 10 per minute for all your API applications together; keep this low if other integrations use the same Monta account. |
| Show data as stale after (hours) | 3 | After this long without a successful sync, the data is marked as stale (1–72). |
| Days between full checks | 30 | How often the whole history is checked again for late changes (7–365). |
| Import the energy surcharge from norlys.dk | on | Fetches the monthly rates from norlys.dk once a day. |

![The synchronisation form](images/guide/09-sync.png)

### 6.4 Subscription terms from a month

Use this when your subscription changes: a new price, a different package or a new plan.

1. Choose **Subscription terms from a month**. The top of the form lists the saved periods.
2. Enter the new **Plan name**, **Included kWh per calendar month** and **Subscription price
   per month (DKK)**.
3. Optional: **Fixed fees per month (DKK)**, only if the invoice states a fixed fee
   separately each month.
4. **Valid from month (YYYY-MM):** the first whole month with the new terms. Earlier months
   keep their terms. No pro rata is calculated for a change in the middle of a month.
5. Keep **All public charging on this Monta account is covered by the subscription** on if
   it still applies.
6. If the month has already started or ended, also turn on **I confirm that this changes a
   month that has already started or ended**.
7. Optional: a **Note**, then **Submit**.

![The subscription terms form](images/guide/10-terms-from.png)

## 7. If something goes wrong

| What you see | What to do |
|---|---|
| *Monta rejected the client ID or client secret* | Check that you copied both values in full. If the secret is lost, use **Reset** on the application in Monta. |
| *The API application lacks the scope charge-transactions* | Give the application the scope `charge-transactions` in Monta and try again. |
| Home Assistant asks you to re-authenticate | The secret was reset or revoked. Enter the new secret in the form that appears. |
| You want to use new credentials | **Settings → Devices & services → Norlys Charging → ⋮ → Reconfigure**. They must belong to the same Monta account. |
| Repair notice *Energy surcharge could not be imported* | norlys.dk could not be reached or the page has changed. Nothing was changed; enter the rate yourself (6.1) or wait for the next attempt. |
| Repair notice *Energy surcharge differs from Norlys* | A rate you entered differs from Norlys's. Save Norlys's rate (6.1) if it is the right one. |
| A value shows *Unknown* | Something the calculation needs is missing, usually the month's energy surcharge. The sensor *Calculation status* says why. |

More details: the [README](../README.md), section *Diagnostics and troubleshooting*.
