"""Constants for the Norlys Charging integration (unofficial)."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "norlys_public_charging"
NAME: Final = "Norlys Charging"
MANUFACTURER: Final = "Unofficial integration (Monta Public API)"

# --- Monta Public API -------------------------------------------------------
API_BASE_URL: Final = "https://public-api.monta.com/api/v1"
API_TOKEN_PATH: Final = "/auth/token"
API_REFRESH_PATH: Final = "/auth/refresh"
API_CHARGES_PATH: Final = "/charges"
API_MAX_PER_PAGE: Final = 100
API_REQUEST_TIMEOUT: Final = 30  # seconds per HTTP request

# Monta documents 10 requests/minute across all of a user's API applications.
# We deliberately use far less so other integrations (e.g. the Monta
# integration) keep room in the shared budget.
DOCUMENTED_RATE_LIMIT_PER_MINUTE: Final = 10
DEFAULT_REQUESTS_PER_MINUTE: Final = 3
MIN_REQUESTS_PER_MINUTE: Final = 1
MAX_REQUESTS_PER_MINUTE: Final = 6
DEFAULT_RETRY_AFTER_SECONDS: Final = 60
MAX_RETRY_AFTER_SECONDS: Final = 60 * 60

# Refresh an access token this long before the documented expiry.
TOKEN_EXPIRY_MARGIN: Final = timedelta(seconds=120)

# --- Config entry keys ------------------------------------------------------
CONF_CLIENT_ID: Final = "client_id"
CONF_CLIENT_SECRET: Final = "client_secret"
CONF_ACCOUNT_KEY: Final = "account_key"
CONF_INITIAL_TERMS: Final = "initial_terms"

# Terms fields used in flows and storage
CONF_PLAN_NAME: Final = "plan_name"
CONF_INCLUDED_KWH: Final = "included_kwh"
CONF_SUBSCRIPTION_DKK: Final = "subscription_dkk"
CONF_VALID_FROM: Final = "valid_from"
CONF_ELIGIBILITY_CONFIRMED: Final = "eligibility_confirmed"
CONF_MONTH: Final = "month"
CONF_RATE: Final = "rate_dkk_per_kwh"
CONF_RATE_STATUS: Final = "rate_status"
CONF_SOURCE: Final = "source"
CONF_REMOVE: Final = "remove"
CONF_FEES_DKK: Final = "fees_dkk"
CONF_MONTHLY_FEES_DKK: Final = "monthly_fees_dkk"
CONF_INVOICED_DKK: Final = "invoiced_dkk"
CONF_INVOICE_CONFIRMED: Final = "invoice_confirmed"
CONF_NOTE: Final = "note"
CONF_CONFIRM_PAST_MONTH: Final = "confirm_past_month"

# Options
CONF_SCAN_INTERVAL_MINUTES: Final = "scan_interval_minutes"
CONF_REQUESTS_PER_MINUTE: Final = "requests_per_minute"
CONF_STALE_AFTER_HOURS: Final = "stale_after_hours"
CONF_FULL_CHECK_DAYS: Final = "full_check_days"
# Import the monthly energy surcharge published on norlys.dk (default on).
CONF_SURCHARGE_IMPORT: Final = "surcharge_import"
DEFAULT_SURCHARGE_IMPORT: Final = True

DEFAULT_SCAN_INTERVAL_MINUTES: Final = 15
MIN_SCAN_INTERVAL_MINUTES: Final = 15
MAX_SCAN_INTERVAL_MINUTES: Final = 180
DEFAULT_STALE_AFTER_HOURS: Final = 3
DEFAULT_FULL_CHECK_DAYS: Final = 30

DEFAULT_PLAN_NAME: Final = "Oplad Ude 15"
DEFAULT_INCLUDED_KWH: Final = "250"
DEFAULT_SUBSCRIPTION_DKK: Final = "499"

RATE_STATUS_PUBLISHED: Final = "published"
RATE_STATUS_BUDGET: Final = "budget"
RATE_STATUSES: Final = (RATE_STATUS_PUBLISHED, RATE_STATUS_BUDGET)

# --- Storage ----------------------------------------------------------------
# The archive lives in <config>/norlys_public_charging/, i.e. outside
# custom_components, so HACS updates never touch it.
ARCHIVE_DIR_NAME: Final = "norlys_public_charging"
ARCHIVE_FILE_TEMPLATE: Final = "archive_{account_key}.sqlite3"
TOKEN_STORE_VERSION: Final = 1
TOKEN_STORE_KEY_TEMPLATE: Final = DOMAIN + ".tokens.{entry_id}"

# --- Sync -------------------------------------------------------------------
# Rolling window: current and previous calendar month (by createdAt).
ROLLING_MONTHS_BACK: Final = 1
# createdAt windows older than this many months before a billing month are not
# needed to call that billing month complete (sessions are assumed to be
# shorter than one month; longer ones are handled by open-session checks).
OPEN_SESSION_CHECK_SCHEDULE: Final = (
    timedelta(hours=1),
    timedelta(hours=6),
    timedelta(days=1),
    timedelta(days=3),
    timedelta(days=7),
)
OPEN_SESSION_MAX_INTERVAL: Final = timedelta(days=14)
OPEN_SESSION_CHECKS_PER_CYCLE: Final = 1
# Earliest createdAt the initial import will walk back to (Monta was founded
# in 2016; this is only a safety floor, the import normally stops earlier).
IMPORT_FLOOR_YEAR: Final = 2015
MAX_WINDOW_ATTEMPTS: Final = 5
BACKGROUND_IDLE_SLEEP: Final = timedelta(minutes=5)

# --- Frontend ---------------------------------------------------------------
PANEL_URL_PATH: Final = "norlys-charging"
PANEL_COMPONENT_NAME: Final = "norlys-public-charging-panel"
PANEL_ICON: Final = "mdi:ev-station"
STATIC_URL_PREFIX: Final = "/norlys_public_charging_static"
PANEL_JS_FILE: Final = "norlys-public-charging-panel.js"
EXPORT_URL_TEMPLATE: Final = "/api/norlys_public_charging/export/{entry_id}"
EXPORT_SIGN_SECONDS: Final = 60

MAX_SESSIONS_PAGE_SIZE: Final = 50
MAX_MONTHS_PAGE_SIZE: Final = 12

SERVICE_REQUEST_FULL_CHECK: Final = "request_full_check"
ATTR_CONFIG_ENTRY_ID: Final = "config_entry_id"
