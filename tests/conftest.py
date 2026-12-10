"""Loads the integration's modules without Home Assistant installed.

The package's own __init__ imports Home Assistant, so the modules are loaded
under a stand-in package that only provides the path. `api` and `const` need
nothing else. `water_heater` and `entity` get the few Home Assistant names
they import as minimal stand-ins: enough to run this integration's own logic,
not a test of Home Assistant itself.
"""
from __future__ import annotations

import enum
import importlib
import pathlib
import sys
import types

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


class _Selector:
    PASSWORD = "password"

    def __init__(self, *args, **kwargs) -> None:
        pass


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
        UnitOfTemperature=_Celsius,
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
        HomeAssistantError=_HomeAssistantError,
        ServiceValidationError=_ServiceValidationError,
    )
    _module("homeassistant.helpers")
    _module("homeassistant.helpers.entity_platform", AddEntitiesCallback=object)
    _module("homeassistant.helpers.device_registry", DeviceInfo=dict)
    _module("homeassistant.helpers.update_coordinator", CoordinatorEntity=_CoordinatorEntity)


def load(name: str) -> types.ModuleType:
    _install_stand_ins()
    return importlib.import_module(f"{PKG}.{name}")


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
