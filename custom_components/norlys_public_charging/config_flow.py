"""Config, reauth, reconfigure and options flows for Norlys Charging."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from functools import partial
import logging
from typing import Any

from homeassistant.config_entries import (
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.util import dt as dt_util
import voluptuous as vol

from .api import (
    MontaAuthError,
    MontaClient,
    MontaConnectionError,
    MontaError,
    MontaPermissionError,
    MontaRateLimitError,
    MontaServerError,
)
from .archive import Archive, ArchiveError, ArchiveVersionError
from .billing import ORIGIN_NORLYS, add_months, is_valid_month, month_of, to_decimal
from .const import (
    CONF_ACCOUNT_KEY,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_CONFIRM_PAST_MONTH,
    CONF_ELIGIBILITY_CONFIRMED,
    CONF_FEES_DKK,
    CONF_FULL_CHECK_DAYS,
    CONF_INCLUDED_KWH,
    CONF_INITIAL_TERMS,
    CONF_INVOICE_CONFIRMED,
    CONF_INVOICED_DKK,
    CONF_MONTH,
    CONF_MONTHLY_FEES_DKK,
    CONF_NOTE,
    CONF_PLAN_NAME,
    CONF_RATE,
    CONF_RATE_STATUS,
    CONF_REMOVE,
    CONF_REQUESTS_PER_MINUTE,
    CONF_SCAN_INTERVAL_MINUTES,
    CONF_SOURCE,
    CONF_STALE_AFTER_HOURS,
    CONF_SUBSCRIPTION_DKK,
    CONF_SURCHARGE_IMPORT,
    CONF_VALID_FROM,
    DEFAULT_FULL_CHECK_DAYS,
    DEFAULT_INCLUDED_KWH,
    DEFAULT_PLAN_NAME,
    DEFAULT_REQUESTS_PER_MINUTE,
    DEFAULT_SCAN_INTERVAL_MINUTES,
    DEFAULT_STALE_AFTER_HOURS,
    DEFAULT_SUBSCRIPTION_DKK,
    DEFAULT_SURCHARGE_IMPORT,
    DOMAIN,
    MAX_REQUESTS_PER_MINUTE,
    MAX_SCAN_INTERVAL_MINUTES,
    MIN_REQUESTS_PER_MINUTE,
    MIN_SCAN_INTERVAL_MINUTES,
    NAME,
    RATE_STATUS_BUDGET,
    RATE_STATUS_PUBLISHED,
    RATE_STATUSES,
)
from .models import account_key_for
from .ratelimit import RateLimiter

_LOGGER = logging.getLogger(__name__)

TEXT = TextSelector()
PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
MULTILINE = TextSelector(TextSelectorConfig(multiline=True))

CREDENTIALS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_CLIENT_ID): TEXT,
        vol.Required(CONF_CLIENT_SECRET): PASSWORD,
    }
)

# A config flow validation makes at most 3 requests; keep them well inside
# Monta's documented 10 requests/minute.
VALIDATION_REQUESTS_PER_MINUTE = 5


class InvalidCredentials(Exception):
    """Validation failed with a form error key."""

    def __init__(self, error: str) -> None:
        """Initialize."""
        super().__init__(error)
        self.error = error


async def validate_credentials(
    hass: HomeAssistant,
    client_id: str,
    client_secret: str,
    *,
    account_limiter: RateLimiter | None = None,
) -> int:
    """Log in, read the user id and try one GET /charges. Returns the user id.

    ``account_limiter`` is the running entry's request budget (re-auth and
    reconfigure): a pause Monta asked for is respected, and a new HTTP 429
    pauses the entry too.
    """
    if account_limiter is not None and account_limiter.paused_for > 0:
        raise InvalidCredentials("rate_limited")
    client = MontaClient(
        async_get_clientsession(hass),
        client_id.strip(),
        client_secret.strip(),
        RateLimiter(VALIDATION_REQUESTS_PER_MINUTE),
    )
    try:
        await client.async_authenticate()
        user_id = await client.async_get_user_id()
        await client.async_get_charges(from_utc=None, to_utc=None, page=0, per_page=1)
    except MontaPermissionError as err:
        raise InvalidCredentials("missing_scope") from err
    except MontaAuthError as err:
        raise InvalidCredentials("invalid_auth") from err
    except MontaRateLimitError as err:
        if account_limiter is not None:
            account_limiter.pause(err.retry_after)
        raise InvalidCredentials("rate_limited") from err
    except (MontaConnectionError, MontaServerError) as err:
        raise InvalidCredentials("cannot_connect") from err
    except MontaError as err:
        _LOGGER.debug("Unexpected Monta response during validation: %s", err)
        raise InvalidCredentials("unknown") from err
    return user_id


def parse_terms(user_input: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """Validate a terms form. Returns (normalized values, errors)."""
    errors: dict[str, str] = {}
    plan_name = str(user_input.get(CONF_PLAN_NAME, "")).strip()
    if not plan_name or len(plan_name) > 60:
        errors[CONF_PLAN_NAME] = "invalid_text"
    included = to_decimal(user_input.get(CONF_INCLUDED_KWH))
    if included is None or included < 0 or included > 100000:
        errors[CONF_INCLUDED_KWH] = "invalid_number"
    subscription = to_decimal(user_input.get(CONF_SUBSCRIPTION_DKK))
    if subscription is None or subscription < 0 or subscription > 100000:
        errors[CONF_SUBSCRIPTION_DKK] = "invalid_number"
    fees: Decimal | None = None
    raw_fees = user_input.get(CONF_MONTHLY_FEES_DKK)
    if raw_fees not in (None, ""):
        fees = to_decimal(raw_fees)
        if fees is None or fees < 0:
            errors[CONF_MONTHLY_FEES_DKK] = "invalid_number"
    valid_from = str(user_input.get(CONF_VALID_FROM, "")).strip()
    if not is_valid_month(valid_from):
        errors[CONF_VALID_FROM] = "invalid_month"
    values = {
        CONF_PLAN_NAME: plan_name,
        CONF_INCLUDED_KWH: included,
        CONF_SUBSCRIPTION_DKK: subscription,
        CONF_MONTHLY_FEES_DKK: fees,
        CONF_VALID_FROM: valid_from,
        CONF_ELIGIBILITY_CONFIRMED: bool(user_input.get(CONF_ELIGIBILITY_CONFIRMED)),
    }
    return values, errors


def _terms_schema(current_month: str, *, options_flow: bool) -> vol.Schema:
    fields: dict[Any, Any] = {
        vol.Required(CONF_PLAN_NAME, default=DEFAULT_PLAN_NAME): TEXT,
        vol.Required(CONF_INCLUDED_KWH, default=DEFAULT_INCLUDED_KWH): TEXT,
        vol.Required(CONF_SUBSCRIPTION_DKK, default=DEFAULT_SUBSCRIPTION_DKK): TEXT,
    }
    if options_flow:
        fields[vol.Optional(CONF_MONTHLY_FEES_DKK)] = TEXT
    fields[vol.Required(CONF_VALID_FROM, default=current_month)] = TEXT
    fields[vol.Required(CONF_ELIGIBILITY_CONFIRMED, default=False)] = BooleanSelector()
    if options_flow:
        fields[vol.Required(CONF_CONFIRM_PAST_MONTH, default=False)] = BooleanSelector()
        fields[vol.Optional(CONF_NOTE)] = TEXT
    return vol.Schema(fields)


def _existing_archive_info(path: Any, account_key: str) -> tuple[bool, int] | None:
    """Return (has terms, session count) of an existing archive (blocking)."""
    if not path.exists():
        return None
    archive = Archive(path, account_key)
    archive.open()
    try:
        return archive.has_terms(), archive.counts()["total"]
    finally:
        archive.close()


class NorlysConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up a Monta account for Norlys public charging."""

    VERSION = 1
    MINOR_VERSION = 1

    def __init__(self) -> None:
        """Initialize."""
        self._credentials: dict[str, str] = {}
        self._account_key: str | None = None
        self._existing_sessions = 0

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: Any) -> NorlysOptionsFlow:
        """Return the options flow."""
        return NorlysOptionsFlow()

    async def _async_validate(
        self, user_input: Mapping[str, Any], account_key: str | None = None
    ) -> tuple[str | None, dict[str, str]]:
        from . import DATA_LIMITERS

        limiter = (
            self.hass.data.get(DATA_LIMITERS, {}).get(account_key) if account_key else None
        )
        try:
            user_id = await validate_credentials(
                self.hass,
                user_input[CONF_CLIENT_ID],
                user_input[CONF_CLIENT_SECRET],
                account_limiter=limiter,
            )
        except InvalidCredentials as err:
            return None, {"base": err.error}
        except Exception:
            _LOGGER.exception("Unexpected error while validating Monta credentials")
            return None, {"base": "unknown"}
        return account_key_for(user_id), {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the Monta Public API client credentials."""
        errors: dict[str, str] = {}
        if user_input is not None:
            account_key, errors = await self._async_validate(user_input)
            if account_key is not None:
                await self.async_set_unique_id(account_key)
                self._abort_if_unique_id_configured()
                self._account_key = account_key
                self._credentials = {
                    CONF_CLIENT_ID: user_input[CONF_CLIENT_ID].strip(),
                    CONF_CLIENT_SECRET: user_input[CONF_CLIENT_SECRET].strip(),
                }
                return await self._async_after_credentials()
        # Only the client id is suggested again; the secret is never echoed.
        suggested = {CONF_CLIENT_ID: user_input.get(CONF_CLIENT_ID)} if user_input else None
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(CREDENTIALS_SCHEMA, suggested),
            errors=errors,
        )

    async def _async_after_credentials(self) -> ConfigFlowResult:
        from . import archive_path

        assert self._account_key is not None
        path = archive_path(self.hass, self._account_key)
        try:
            info = await self.hass.async_add_executor_job(
                _existing_archive_info, path, self._account_key
            )
        except ArchiveVersionError:
            return self.async_abort(reason="archive_newer")
        except (ArchiveError, OSError) as err:
            _LOGGER.warning("Existing archive could not be read: %s", type(err).__name__)
            return self.async_abort(reason="archive_unreadable")
        if info is not None and info[0]:
            self._existing_sessions = info[1]
            return await self.async_step_existing_archive()
        return await self.async_step_terms()

    async def async_step_existing_archive(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """An archive with settings exists for this account: reuse it."""
        if user_input is not None:
            return self._async_create()
        return self.async_show_form(
            step_id="existing_archive",
            data_schema=vol.Schema({}),
            description_placeholders={"sessions": str(self._existing_sessions)},
        )

    async def async_step_terms(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the subscription terms (whole calendar months)."""
        current = month_of(dt_util.utcnow(), dt_util.get_default_time_zone())
        errors: dict[str, str] = {}
        if user_input is not None:
            values, errors = parse_terms(user_input)
            if not errors:
                initial = {
                    CONF_PLAN_NAME: values[CONF_PLAN_NAME],
                    CONF_INCLUDED_KWH: str(values[CONF_INCLUDED_KWH]),
                    CONF_SUBSCRIPTION_DKK: str(values[CONF_SUBSCRIPTION_DKK]),
                    CONF_VALID_FROM: values[CONF_VALID_FROM],
                    CONF_ELIGIBILITY_CONFIRMED: values[CONF_ELIGIBILITY_CONFIRMED],
                }
                return self._async_create(initial)
        schema = self.add_suggested_values_to_schema(
            _terms_schema(current, options_flow=False), user_input
        )
        return self.async_show_form(step_id="terms", data_schema=schema, errors=errors)

    @callback
    def _async_create(self, initial_terms: dict[str, Any] | None = None) -> ConfigFlowResult:
        assert self._account_key is not None
        data: dict[str, Any] = {**self._credentials, CONF_ACCOUNT_KEY: self._account_key}
        if initial_terms:
            data[CONF_INITIAL_TERMS] = initial_terms
        return self.async_create_entry(
            title=NAME,
            data=data,
            options={
                CONF_SCAN_INTERVAL_MINUTES: DEFAULT_SCAN_INTERVAL_MINUTES,
                CONF_REQUESTS_PER_MINUTE: DEFAULT_REQUESTS_PER_MINUTE,
                CONF_STALE_AFTER_HOURS: DEFAULT_STALE_AFTER_HOURS,
                CONF_FULL_CHECK_DAYS: DEFAULT_FULL_CHECK_DAYS,
            },
        )

    # -- reauth ----------------------------------------------------------------

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Start re-authentication."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for new or renewed credentials of the same account."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            account_key, errors = await self._async_validate(user_input, entry.unique_id)
            if account_key is not None:
                await self.async_set_unique_id(account_key)
                self._abort_if_unique_id_mismatch(reason="wrong_account")
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_CLIENT_ID: user_input[CONF_CLIENT_ID].strip(),
                        CONF_CLIENT_SECRET: user_input[CONF_CLIENT_SECRET].strip(),
                    },
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=self.add_suggested_values_to_schema(
                CREDENTIALS_SCHEMA, {CONF_CLIENT_ID: entry.data.get(CONF_CLIENT_ID)}
            ),
            errors=errors,
        )

    # -- reconfigure -------------------------------------------------------------

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Replace the API credentials (same Monta account only)."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            account_key, errors = await self._async_validate(user_input, entry.unique_id)
            if account_key is not None:
                await self.async_set_unique_id(account_key)
                self._abort_if_unique_id_mismatch(reason="wrong_account")
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_CLIENT_ID: user_input[CONF_CLIENT_ID].strip(),
                        CONF_CLIENT_SECRET: user_input[CONF_CLIENT_SECRET].strip(),
                    },
                )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                CREDENTIALS_SCHEMA, {CONF_CLIENT_ID: entry.data.get(CONF_CLIENT_ID)}
            ),
            errors=errors,
        )


def _fmt(value: Decimal | None) -> str:
    return "–" if value is None else format(value, "f")


class NorlysOptionsFlow(OptionsFlow):
    """Billing settings and sync options. Changes take effect without reload."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the menu."""
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded")
        return self.async_show_menu(
            step_id="init", menu_options=["terms", "surcharge", "month_extras", "sync"]
        )

    def _finish(self) -> ConfigFlowResult:
        return self.async_create_entry(data=dict(self.config_entry.options))

    async def async_step_terms(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add subscription terms from a whole month (earlier months are kept)."""
        runtime = self.config_entry.runtime_data
        now = dt_util.utcnow()
        current = month_of(now, runtime.tz)
        errors: dict[str, str] = {}
        if user_input is not None:
            values, errors = parse_terms(user_input)
            if (
                not errors
                and values[CONF_VALID_FROM] < current
                and not user_input.get(CONF_CONFIRM_PAST_MONTH)
            ):
                errors[CONF_CONFIRM_PAST_MONTH] = "confirm_past_month"
            if not errors:
                note = str(user_input.get(CONF_NOTE) or "").strip()[:200] or None
                await self.hass.async_add_executor_job(
                    partial(
                        runtime.archive.add_terms,
                        valid_from=values[CONF_VALID_FROM],
                        plan_name=values[CONF_PLAN_NAME],
                        included_kwh=values[CONF_INCLUDED_KWH],
                        subscription_dkk=values[CONF_SUBSCRIPTION_DKK],
                        eligibility_confirmed=values[CONF_ELIGIBILITY_CONFIRMED],
                        monthly_fees_dkk=values[CONF_MONTHLY_FEES_DKK],
                        note=note,
                        now=now,
                    )
                )
                await runtime.coordinator.async_publish_now()
                return self._finish()
        terms = await self.hass.async_add_executor_job(runtime.archive.list_terms)
        periods = "\n".join(
            f"- {t.plan_name}: {t.valid_from} → {t.valid_to or '…'}, "
            f"{_fmt(t.included_kwh)} kWh, {_fmt(t.subscription_dkk)} DKK"
            + ("" if t.eligibility_confirmed else " (not confirmed)")
            for t in terms
        ) or "–"
        suggested: dict[str, Any] = {}
        if terms:
            latest = terms[-1]
            suggested = {
                CONF_PLAN_NAME: latest.plan_name,
                CONF_INCLUDED_KWH: format(latest.included_kwh, "f"),
                CONF_SUBSCRIPTION_DKK: format(latest.subscription_dkk, "f"),
                CONF_ELIGIBILITY_CONFIRMED: latest.eligibility_confirmed,
            }
            if latest.monthly_fees_dkk is not None:
                suggested[CONF_MONTHLY_FEES_DKK] = format(latest.monthly_fees_dkk, "f")
        suggested[CONF_VALID_FROM] = add_months(current, 1)
        return self.async_show_form(
            step_id="terms",
            data_schema=self.add_suggested_values_to_schema(
                _terms_schema(current, options_flow=True), user_input or suggested
            ),
            errors=errors,
            description_placeholders={"periods": periods, "current_month": current},
        )

    async def async_step_surcharge(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set or remove the energy surcharge rate of one month."""
        runtime = self.config_entry.runtime_data
        now = dt_util.utcnow()
        current = month_of(now, runtime.tz)
        errors: dict[str, str] = {}
        if user_input is not None:
            month = str(user_input.get(CONF_MONTH, "")).strip()
            rate = to_decimal(user_input.get(CONF_RATE))
            status = user_input.get(CONF_RATE_STATUS, RATE_STATUS_PUBLISHED)
            if not is_valid_month(month):
                errors[CONF_MONTH] = "invalid_month"
            elif user_input.get(CONF_REMOVE):
                await self.hass.async_add_executor_job(
                    runtime.archive.remove_surcharge, month, now
                )
                await self._async_surcharge_changed()
                return self._finish()
            elif rate is None or rate < 0 or rate > 100:
                errors[CONF_RATE] = "invalid_number"
            elif status not in RATE_STATUSES:
                errors[CONF_RATE_STATUS] = "invalid_status"
            if not errors:
                source = str(user_input.get(CONF_SOURCE) or "").strip()[:200] or None
                assert rate is not None
                await self.hass.async_add_executor_job(
                    runtime.archive.set_surcharge, month, rate, status, source, now
                )
                await self._async_surcharge_changed()
                return self._finish()
        surcharges = await self.hass.async_add_executor_job(runtime.archive.list_surcharges)
        known = "\n".join(
            f"- {item.month}: {_fmt(item.rate_dkk_per_kwh)} DKK/kWh ({item.status}"
            f"{', imported from norlys.dk' if item.origin == ORIGIN_NORLYS else ''})"
            for item in sorted(surcharges.values(), key=lambda s: s.month)[-12:]
        ) or "–"
        schema = vol.Schema(
            {
                vol.Required(CONF_MONTH, default=current): TEXT,
                vol.Optional(CONF_RATE): TEXT,
                vol.Required(CONF_RATE_STATUS, default=RATE_STATUS_PUBLISHED): SelectSelector(
                    SelectSelectorConfig(
                        options=[RATE_STATUS_PUBLISHED, RATE_STATUS_BUDGET],
                        mode=SelectSelectorMode.LIST,
                        translation_key=CONF_RATE_STATUS,
                    )
                ),
                vol.Optional(CONF_SOURCE): TEXT,
                vol.Required(CONF_REMOVE, default=False): BooleanSelector(),
            }
        )
        return self.async_show_form(
            step_id="surcharge",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
            description_placeholders={"known": known},
        )

    async def async_step_month_extras(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Separately stated fees and an invoiced amount for one month."""
        runtime = self.config_entry.runtime_data
        now = dt_util.utcnow()
        previous = add_months(month_of(now, runtime.tz), -1)
        errors: dict[str, str] = {}
        if user_input is not None:
            month = str(user_input.get(CONF_MONTH, "")).strip()
            fees_raw = user_input.get(CONF_FEES_DKK)
            invoiced_raw = user_input.get(CONF_INVOICED_DKK)
            fees = to_decimal(fees_raw) if fees_raw not in (None, "") else None
            invoiced = to_decimal(invoiced_raw) if invoiced_raw not in (None, "") else None
            confirmed = bool(user_input.get(CONF_INVOICE_CONFIRMED))
            if not is_valid_month(month):
                errors[CONF_MONTH] = "invalid_month"
            elif user_input.get(CONF_REMOVE):
                await self.hass.async_add_executor_job(
                    runtime.archive.remove_month_extras, month, now
                )
                await runtime.coordinator.async_publish_now()
                return self._finish()
            else:
                if fees_raw not in (None, "") and (fees is None or fees < 0):
                    errors[CONF_FEES_DKK] = "invalid_number"
                if invoiced_raw not in (None, "") and (invoiced is None or invoiced < 0):
                    errors[CONF_INVOICED_DKK] = "invalid_number"
                if confirmed and invoiced is None and CONF_INVOICED_DKK not in errors:
                    errors[CONF_INVOICED_DKK] = "invoice_amount_required"
                if fees is None and invoiced is None and not errors:
                    errors["base"] = "nothing_to_store"
            if not errors:
                note = str(user_input.get(CONF_NOTE) or "").strip()[:200] or None
                await self.hass.async_add_executor_job(
                    partial(
                        runtime.archive.set_month_extras,
                        month,
                        fees_dkk=fees,
                        invoiced_dkk=invoiced,
                        invoice_confirmed=confirmed,
                        note=note,
                        now=now,
                    )
                )
                await runtime.coordinator.async_publish_now()
                return self._finish()
        extras = await self.hass.async_add_executor_job(runtime.archive.list_month_extras)
        known = "\n".join(
            f"- {item.month}: fees {_fmt(item.fees_dkk)} DKK, "
            f"invoice {_fmt(item.invoiced_dkk)} DKK"
            + (" ✔" if item.invoice_confirmed else "")
            for item in sorted(extras.values(), key=lambda s: s.month)[-12:]
        ) or "–"
        schema = vol.Schema(
            {
                vol.Required(CONF_MONTH, default=previous): TEXT,
                vol.Optional(CONF_FEES_DKK): TEXT,
                vol.Optional(CONF_INVOICED_DKK): TEXT,
                vol.Required(CONF_INVOICE_CONFIRMED, default=False): BooleanSelector(),
                vol.Optional(CONF_NOTE): MULTILINE,
                vol.Required(CONF_REMOVE, default=False): BooleanSelector(),
            }
        )
        return self.async_show_form(
            step_id="month_extras",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
            description_placeholders={"known": known},
        )

    async def _async_surcharge_changed(self) -> None:
        runtime = self.config_entry.runtime_data
        await runtime.coordinator.async_publish_now()
        if runtime.surcharge_importer is not None:
            # An entered rate may now agree (or no longer agree) with Norlys's.
            await runtime.surcharge_importer.async_recheck()

    async def async_step_sync(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Polling, request budget and the energy surcharge import."""
        if user_input is not None:
            changed = dict(self.config_entry.options)
            for key, value in user_input.items():
                changed[key] = bool(value) if key == CONF_SURCHARGE_IMPORT else int(value)
            return self.async_create_entry(data=changed)
        options = self.config_entry.options

        def number(low: int, high: int, unit: str) -> NumberSelector:
            return NumberSelector(
                NumberSelectorConfig(
                    min=low, max=high, step=1, mode=NumberSelectorMode.BOX,
                    unit_of_measurement=unit,
                )
            )

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_SCAN_INTERVAL_MINUTES,
                    default=options.get(
                        CONF_SCAN_INTERVAL_MINUTES, DEFAULT_SCAN_INTERVAL_MINUTES
                    ),
                ): number(MIN_SCAN_INTERVAL_MINUTES, MAX_SCAN_INTERVAL_MINUTES, "min"),
                vol.Required(
                    CONF_REQUESTS_PER_MINUTE,
                    default=options.get(CONF_REQUESTS_PER_MINUTE, DEFAULT_REQUESTS_PER_MINUTE),
                ): number(MIN_REQUESTS_PER_MINUTE, MAX_REQUESTS_PER_MINUTE, "/min"),
                vol.Required(
                    CONF_STALE_AFTER_HOURS,
                    default=options.get(CONF_STALE_AFTER_HOURS, DEFAULT_STALE_AFTER_HOURS),
                ): number(1, 72, "h"),
                vol.Required(
                    CONF_FULL_CHECK_DAYS,
                    default=options.get(CONF_FULL_CHECK_DAYS, DEFAULT_FULL_CHECK_DAYS),
                ): number(7, 365, "d"),
                vol.Required(
                    CONF_SURCHARGE_IMPORT,
                    default=options.get(CONF_SURCHARGE_IMPORT, DEFAULT_SURCHARGE_IMPORT),
                ): BooleanSelector(),
            }
        )
        return self.async_show_form(step_id="sync", data_schema=schema)
