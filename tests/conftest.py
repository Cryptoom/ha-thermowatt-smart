"""Loads the integration's modules without Home Assistant installed.

The package's own __init__ imports Home Assistant, so the modules are loaded
under a stand-in package that only provides the path. `api` and `const` need
nothing else. `water_heater` and `entity` get the few Home Assistant names
they import as minimal stand-ins: enough to run this integration's own logic,
not a test of Home Assistant itself.
"""
from __future__ import annotations

import dataclasses
import datetime
import enum
import importlib
import importlib.util
import pathlib
import sys
import types
import zoneinfo

import pytest

PKG_DIR = pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "thermowatt_smart"
PKG = "thermowatt_smart_under_test"


def _module(name: str, **names) -> types.ModuleType:
    module = types.ModuleType(name)
    for key, value in names.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


class _HomeAssistantError(Exception):
    pass


class _ServiceValidationError(_HomeAssistantError):
    pass


class _Feature(enum.IntFlag):
    TARGET_TEMPERATURE = 1
    OPERATION_MODE = 2


class _WaterHeaterEntity:
    hass = None

    def async_write_ha_state(self) -> None:
        self.states_written = getattr(self, "states_written", 0) + 1


class _CoordinatorEntity:
    def __init__(self, coordinator) -> None:
        self.coordinator = coordinator

    def __class_getitem__(cls, item):
        return cls

    def _handle_coordinator_update(self) -> None:
        pass


class _Celsius:
    CELSIUS = "°C"


class _ConfigFlow:
    def __init_subclass__(cls, domain: str | None = None, **kwargs) -> None:
        super().__init_subclass__(**kwargs)


class _OptionsFlow:
    hass = None
    handler = None

    def async_show_form(self, **kwargs):
        return {"type": "form", **kwargs}

    def async_create_entry(self, **kwargs):
        return {"type": "create_entry", **kwargs}


class _UpdateFailed(Exception):
    pass


class _ConfigEntryAuthFailed(Exception):
    pass


class _ConfigEntryNotReady(Exception):
    pass


class _DataUpdateCoordinator:
    """Just enough of Home Assistant's coordinator to run this integration's own logic."""

    def __class_getitem__(cls, item):
        return cls

    def __init__(self, hass, logger, *, config_entry=None, name=None, update_interval=None) -> None:
        self.hass = hass
        self.config_entry = config_entry
        self.update_interval = update_interval
        self.data = None
        self.last_update_success = True
        self.listener_updates = 0

    async def async_refresh(self) -> None:
        try:
            self.data = await self._async_update_data()
            self.last_update_success = True
        except _UpdateFailed:
            self.last_update_success = False
        self.async_update_listeners()

    async def async_config_entry_first_refresh(self) -> None:
        await self.async_refresh()

    def async_update_listeners(self) -> None:
        self.listener_updates += 1

    def async_set_update_error(self, err) -> None:
        self.last_update_success = False

    async def async_shutdown(self) -> None:
        pass


class _Issues:
    """Stand-in for the Repairs registry: remembers the open issues."""

    open: dict = {}

    class IssueSeverity:
        WARNING = "warning"
        ERROR = "error"

    @classmethod
    def async_create_issue(cls, hass, domain, issue_id, **kwargs) -> None:
        cls.open[issue_id] = kwargs

    @classmethod
    def async_delete_issue(cls, hass, domain, issue_id) -> None:
        cls.open.pop(issue_id, None)


class _Timers:
    """Stand-in for async_call_later: remembers pending timers, the test fires them."""

    pending: list = []

    @classmethod
    def async_call_later(cls, hass, delay, action):
        timer = {"delay": delay, "action": action, "cancelled": False}
        cls.pending.append(timer)

        def cancel() -> None:
            timer["cancelled"] = True

        return cancel


class _Store:
    """Stand-in for helpers.storage.Store, in memory."""

    def __init__(self, hass, version, key) -> None:
        self.saved = None
        self.delayed = []

    async def async_load(self):
        return self.saved

    def async_delay_save(self, data_func, delay=0) -> None:
        self.delayed.append((data_func, delay))

    async def async_save(self, data) -> None:
        self.saved = data

    async def async_remove(self) -> None:
        self.saved = None


class _EntityCategory:
    DIAGNOSTIC = "diagnostic"
    CONFIG = "config"


class _Platform:
    WATER_HEATER = "water_heater"
    SENSOR = "sensor"
    BINARY_SENSOR = "binary_sensor"


class _BinarySensorDeviceClass:
    HEAT = "heat"
    PROBLEM = "problem"
    RUNNING = "running"
    CONNECTIVITY = "connectivity"


@dataclasses.dataclass(frozen=True, kw_only=True)
class _EntityDescription:
    key: str
    device_class: str | None = None
    entity_category: str | None = None
    translation_key: str | None = None


@dataclasses.dataclass(frozen=True, kw_only=True)
class _SensorDescription:
    key: str
    device_class: str | None = None
    state_class: str | None = None
    native_unit_of_measurement: str | None = None
    entity_category: str | None = None
    entity_registry_enabled_default: bool = True
    translation_key: str | None = None


class _SensorEntity(_WaterHeaterEntity):
    pass


class _RestoreSensor(_SensorEntity):
    async def async_get_last_sensor_data(self):
        return None


class _Names:
    """An enum-like namespace whose attributes are their own names."""

    def __init__(self, *names: str) -> None:
        for name in names:
            setattr(self, name, name.lower())


class _Selector:
    PASSWORD = "password"

    def __init__(self, *args, **kwargs) -> None:
        pass


class _Platform_:
    """Stand-in for the current entity platform: remembers the services registered on it."""

    registered: list = []

    @classmethod
    def async_register_entity_service(cls, name, schema, func, **kwargs) -> None:
        cls.registered.append((name, schema, func))

    @classmethod
    def async_get_current_platform(cls):
        return cls


def _install_stand_ins() -> None:
    if PKG in sys.modules:
        return
    package = _module(PKG, ThermowattCoordinator=object)
    package.__path__ = [str(PKG_DIR)]

    _module("homeassistant")
    _module("homeassistant.components")
    _module(
        "homeassistant.components.water_heater",
        WaterHeaterEntity=_WaterHeaterEntity,
        WaterHeaterEntityFeature=_Feature,
    )
    _module(
        "homeassistant.config_entries",
        ConfigEntry=object,
        ConfigFlow=_ConfigFlow,
        OptionsFlow=_OptionsFlow,
    )
    _module(
        "homeassistant.const",
        ATTR_TEMPERATURE="temperature",
        CONF_EMAIL="email",
        CONF_PASSWORD="password",
        EntityCategory=_EntityCategory,
        Platform=_Platform,
        UnitOfTemperature=_Celsius,
        UnitOfEnergy=types.SimpleNamespace(KILO_WATT_HOUR="kWh"),
        UnitOfTime=types.SimpleNamespace(MINUTES="min"),
        SIGNAL_STRENGTH_DECIBELS_MILLIWATT="dBm",
    )
    _module(
        "homeassistant.components.binary_sensor",
        BinarySensorDeviceClass=_BinarySensorDeviceClass,
        BinarySensorEntity=_WaterHeaterEntity,
        BinarySensorEntityDescription=_EntityDescription,
    )
    _module(
        "homeassistant.components.sensor",
        RestoreSensor=_RestoreSensor,
        SensorEntity=_SensorEntity,
        SensorEntityDescription=_SensorDescription,
        SensorDeviceClass=_Names("TEMPERATURE", "SIGNAL_STRENGTH", "DURATION", "ENERGY"),
        SensorStateClass=_Names("MEASUREMENT", "TOTAL_INCREASING"),
    )
    _module(
        "homeassistant.helpers.selector",
        TextSelector=_Selector,
        TextSelectorConfig=_Selector,
        TextSelectorType=_Selector,
    )
    _module("homeassistant.core", HomeAssistant=object, callback=lambda func: func)
    _module(
        "homeassistant.exceptions",
        ConfigEntryAuthFailed=_ConfigEntryAuthFailed,
        ConfigEntryNotReady=_ConfigEntryNotReady,
        HomeAssistantError=_HomeAssistantError,
        ServiceValidationError=_ServiceValidationError,
    )
    helpers = _module("homeassistant.helpers")
    helpers.entity_platform = _module(
        "homeassistant.helpers.entity_platform",
        AddEntitiesCallback=object,
        async_get_current_platform=_Platform_.async_get_current_platform,
    )
    util = _module("homeassistant.util")
    util.dt = _module(
        "homeassistant.util.dt",
        now=lambda: datetime.datetime.now(zoneinfo.ZoneInfo("Europe/Nicosia")),
        utcnow=lambda: datetime.datetime.now(datetime.timezone.utc),
        as_local=lambda value: value.astimezone(zoneinfo.ZoneInfo("Europe/Nicosia")),
        utc_from_timestamp=lambda stamp: datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc),
    )
    _module("homeassistant.helpers.device_registry", DeviceInfo=dict)
    _module(
        "homeassistant.helpers.update_coordinator",
        CoordinatorEntity=_CoordinatorEntity,
        DataUpdateCoordinator=_DataUpdateCoordinator,
        UpdateFailed=_UpdateFailed,
    )
    helpers.issue_registry = _module(
        "homeassistant.helpers.issue_registry",
        IssueSeverity=_Issues.IssueSeverity,
        async_create_issue=_Issues.async_create_issue,
        async_delete_issue=_Issues.async_delete_issue,
    )
    helpers.event = _module("homeassistant.helpers.event", async_call_later=_Timers.async_call_later)
    helpers.storage = _module("homeassistant.helpers.storage", Store=_Store)


def load(name: str) -> types.ModuleType:
    _install_stand_ins()
    return importlib.import_module(f"{PKG}.{name}")


FULL_PKG = "thermowatt_full_under_test"


def load_full(name: str | None = None) -> types.ModuleType:
    """The integration with its real __init__ (coordinator, setup), for tests that need it."""
    _install_stand_ins()
    if FULL_PKG not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            FULL_PKG, PKG_DIR / "__init__.py", submodule_search_locations=[str(PKG_DIR)]
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[FULL_PKG] = module
        spec.loader.exec_module(module)
    return sys.modules[FULL_PKG] if name is None else importlib.import_module(f"{FULL_PKG}.{name}")


@pytest.fixture
def ha():
    """Fresh Repairs and timer records for a test."""
    _install_stand_ins()
    _Issues.open.clear()
    _Timers.pending.clear()
    _Platform_.registered.clear()
    return types.SimpleNamespace(issues=_Issues.open, timers=_Timers.pending, services=_Platform_.registered)


@pytest.fixture(scope="session")
def integration():
    return load_full()


@pytest.fixture(scope="session")
def binary_sensor():
    return load_full("binary_sensor")


@pytest.fixture(scope="session")
def quota():
    return load("quota")


@pytest.fixture(scope="session")
def api():
    return load("api")


@pytest.fixture(scope="session")
def const():
    return load("const")


@pytest.fixture(scope="session")
def water_heater():
    return load("water_heater")


@pytest.fixture(scope="session")
def config_flow():
    return load("config_flow")


@pytest.fixture(scope="session")
def sensor():
    return load_full("sensor")


@pytest.fixture(scope="session")
def schedule():
    return load("schedule")
