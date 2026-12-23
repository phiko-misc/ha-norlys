"""Sensors for the current month's charging, package and budget estimate.

No sensor per session: sessions live in the archive and the history panel.
Unknown values are reported as unknown (``None``), never as 0.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .billing import (
    STATUS_NOT_CONFIGURED,
    STATUS_OK,
    STATUS_PROVISIONAL,
    STATUS_UNDETERMINED,
    MonthResult,
)
from .coordinator import NorlysConfigEntry, NorlysCoordinator, NorlysData
from .entity import NorlysEntity
from .sync import IMPORT_COMPLETE, IMPORT_PENDING, IMPORT_RUNNING

PARALLEL_UPDATES = 0

CURRENCY = "DKK"
CURRENCY_PER_KWH = "DKK/kWh"


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _text(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


@dataclass(frozen=True, kw_only=True)
class NorlysSensorDescription(SensorEntityDescription):
    """Describes a Norlys sensor."""

    value_fn: Callable[[NorlysData], Any]
    attrs_fn: Callable[[NorlysData], dict[str, Any]] | None = None
    monthly_reset: bool = False


def _cur(data: NorlysData) -> MonthResult:
    return data.snapshot.current


def _month_attrs(data: NorlysData) -> dict[str, Any]:
    result = _cur(data)
    return {
        "month": result.month,
        "sessions": result.session_count,
        "sessions_with_energy": result.positive_count,
        "sessions_zero_kwh": result.zero_count,
        "sessions_unknown_energy": result.unknown_energy_count,
        "sessions_not_final": result.not_final_count,
        "known_energy_kwh": _text(result.energy_kwh_known),
        "active_sessions": data.snapshot.active_charges,
        "calculation_status": result.status,
    }


def _surcharge_rate(data: NorlysData) -> Decimal | None:
    surcharge = _cur(data).surcharge
    return surcharge.rate_dkk_per_kwh if surcharge else None


def _subscription_attrs(data: NorlysData) -> dict[str, Any]:
    terms = _cur(data).terms
    return {
        "plan_name": terms.plan_name if terms else None,
        "valid_from": terms.valid_from if terms else None,
    }


def _surcharge_attrs(data: NorlysData) -> dict[str, Any]:
    surcharge = _cur(data).surcharge
    return {
        "month": _cur(data).month,
        "rate_dkk_per_kwh": _text(surcharge.rate_dkk_per_kwh) if surcharge else None,
        "rate_status": surcharge.status if surcharge else None,
        "source": surcharge.source if surcharge else None,
        "rate_origin": surcharge.origin if surcharge else None,
    }


def _total_attrs(data: NorlysData) -> dict[str, Any]:
    result = _cur(data)
    return {
        "month": result.month,
        "calculation_status": result.status,
        "issues": list(result.issues),
        "plan_name": result.terms.plan_name if result.terms else None,
        "fees_dkk": _text(result.fees_dkk),
        "not_covered_cost_dkk": _text(result.not_covered_cost_dkk),
        "invoiced_dkk": _text(result.invoiced_dkk),
        "invoice_confirmed": result.invoice_confirmed,
    }


def _last_charge_attrs(data: NorlysData) -> dict[str, Any]:
    charge = data.snapshot.last_charge
    if charge is None:
        return {}
    record = charge.record
    duration = record.duration_seconds
    return {
        "consumed_kwh": _text(record.consumed_kwh),
        "price": _text(record.price),
        "currency": record.currency,
        "state": record.state,
        "duration_minutes": round(duration / 60, 1) if duration is not None else None,
    }


def _import_attrs(data: NorlysData) -> dict[str, Any]:
    progress = data.progress
    return {
        "months_imported": progress.windows_done,
        "oldest_month": progress.oldest_window,
        "next_month": progress.next_window,
        "sessions_reported_by_api": progress.total,
        "completed_at": _iso(progress.completed_at),
        "full_check_running": progress.full_check_running,
        "full_check_months_total": progress.full_check_total,
        "full_check_months_remaining": progress.full_check_remaining,
        "full_check_last": _iso(progress.full_check_last),
        "full_check_requested": progress.full_check_requested,
        "full_check_failed_months": list(progress.full_check_failed_windows),
        "full_check_retry_at": _iso(progress.full_check_retry_at),
        "import_skipped_months": list(progress.import_skipped_windows),
        "failed_jobs": progress.failed_jobs,
        "sessions_in_archive": data.snapshot.counts.get("total"),
        "sessions_without_month": data.snapshot.unplaced_charges,
    }


SENSORS: tuple[NorlysSensorDescription, ...] = (
    NorlysSensorDescription(
        key="month_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
        monthly_reset=True,
        value_fn=lambda d: _cur(d).energy_kwh,
        attrs_fn=_month_attrs,
    ),
    NorlysSensorDescription(
        key="package_used",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
        monthly_reset=True,
        value_fn=lambda d: _cur(d).included_used_kwh,
    ),
    NorlysSensorDescription(
        key="package_remaining",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
        value_fn=lambda d: _cur(d).included_remaining_kwh,
        attrs_fn=lambda d: {"included_kwh": _text(_cur(d).included_kwh)},
    ),
    NorlysSensorDescription(
        key="overage_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
        monthly_reset=True,
        value_fn=lambda d: _cur(d).overage_kwh,
        attrs_fn=lambda d: {"package_exceeded_at": _iso(_cur(d).quota_crossed_at)},
    ),
    NorlysSensorDescription(
        key="recorded_price",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY,
        suggested_display_precision=2,
        monthly_reset=True,
        value_fn=lambda d: _cur(d).recorded_price_dkk,
        attrs_fn=lambda d: {"known_part_dkk": _text(_cur(d).recorded_price_known_dkk)},
    ),
    NorlysSensorDescription(
        key="overage_price",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY,
        suggested_display_precision=2,
        monthly_reset=True,
        value_fn=lambda d: _cur(d).overage_cost_dkk,
    ),
    NorlysSensorDescription(
        key="energy_surcharge",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY,
        suggested_display_precision=2,
        monthly_reset=True,
        value_fn=lambda d: _cur(d).surcharge_dkk,
        attrs_fn=_surcharge_attrs,
    ),
    NorlysSensorDescription(
        key="energy_surcharge_rate",
        native_unit_of_measurement=CURRENCY_PER_KWH,
        suggested_display_precision=2,
        value_fn=_surcharge_rate,
        attrs_fn=_surcharge_attrs,
    ),
    NorlysSensorDescription(
        key="subscription",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement=CURRENCY,
        suggested_display_precision=2,
        value_fn=lambda d: _cur(d).subscription_dkk,
        attrs_fn=_subscription_attrs,
    ),
    NorlysSensorDescription(
        key="extra_cost",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY,
        suggested_display_precision=2,
        monthly_reset=True,
        value_fn=lambda d: _cur(d).extra_cost_dkk,
        attrs_fn=_total_attrs,
    ),
    NorlysSensorDescription(
        key="total_estimate",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY,
        suggested_display_precision=2,
        monthly_reset=True,
        value_fn=lambda d: _cur(d).total_estimate_dkk,
        attrs_fn=_total_attrs,
    ),
    NorlysSensorDescription(
        key="previous_month_total",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement=CURRENCY,
        suggested_display_precision=2,
        value_fn=lambda d: d.snapshot.previous.total_estimate_dkk,
        attrs_fn=lambda d: {
            "month": d.snapshot.previous.month,
            "calculation_status": d.snapshot.previous.status,
            "issues": list(d.snapshot.previous.issues),
            "energy_kwh": _text(d.snapshot.previous.energy_kwh),
            "recorded_price_dkk": _text(d.snapshot.previous.recorded_price_dkk),
            "invoiced_dkk": _text(d.snapshot.previous.invoiced_dkk),
            "invoice_confirmed": d.snapshot.previous.invoice_confirmed,
        },
    ),
    NorlysSensorDescription(
        key="calculation_status",
        device_class=SensorDeviceClass.ENUM,
        options=[STATUS_OK, STATUS_PROVISIONAL, STATUS_UNDETERMINED, STATUS_NOT_CONFIGURED],
        value_fn=lambda d: _cur(d).status,
        attrs_fn=lambda d: {"month": _cur(d).month, "issues": list(_cur(d).issues)},
    ),
    NorlysSensorDescription(
        key="latest_charge",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda d: d.snapshot.last_charge.record.stopped_at
        if d.snapshot.last_charge
        else None,
        attrs_fn=_last_charge_attrs,
    ),
    NorlysSensorDescription(
        key="last_sync",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.last_success,
    ),
    NorlysSensorDescription(
        key="import_status",
        device_class=SensorDeviceClass.ENUM,
        options=[IMPORT_PENDING, IMPORT_RUNNING, IMPORT_COMPLETE],
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.progress.state,
        attrs_fn=_import_attrs,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NorlysConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up sensors."""
    coordinator = entry.runtime_data.coordinator
    async_add_entities(NorlysSensor(coordinator, description) for description in SENSORS)


class NorlysSensor(NorlysEntity, SensorEntity):
    """A sensor computed from the coordinator snapshot."""

    entity_description: NorlysSensorDescription

    def __init__(
        self, coordinator: NorlysCoordinator, description: NorlysSensorDescription
    ) -> None:
        """Initialize."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        """Return the value (None = unknown)."""
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def last_reset(self) -> datetime | None:
        """Monthly totals reset at local midnight on the 1st."""
        if self.entity_description.monthly_reset:
            return self.coordinator.data.snapshot.month_start
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Extra attributes (no identifiers or locations)."""
        if self.entity_description.attrs_fn is None:
            return None
        return self.entity_description.attrs_fn(self.coordinator.data)
