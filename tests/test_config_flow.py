"""Integration tests for the Variable config flow."""

import asyncio
import datetime
import json
from pathlib import Path
import re
from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant import config_entries
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.device_tracker import const as tracker_const
from homeassistant.components.device_tracker.const import ATTR_LOCATION_NAME
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.components.sensor.const import CONF_STATE_CLASS
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_BATTERY_LEVEL,
    ATTR_GPS_ACCURACY,
    ATTR_LATITUDE,
    ATTR_LONGITUDE,
    CONF_DEVICE,
    CONF_DEVICE_CLASS,
    CONF_ICON,
    CONF_NAME,
    CONF_UNIT_OF_MEASUREMENT,
    MATCH_ALL,
    STATE_NOT_HOME,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er, selector
from homeassistant.setup import async_setup_component
import pytest
import yaml

from custom_components.variable.config_flow import VariableConfigFlow
from custom_components.variable.const import (
    ATTR_DELETE_IN_ZONES,
    ATTR_IN_ZONES,
    CONF_ATTRIBUTES,
    CONF_ENTITY_PLATFORM,
    CONF_EXCLUDE_FROM_RECORDER,
    CONF_FORCE_UPDATE,
    CONF_RESTORE,
    CONF_TZOFFSET,
    CONF_VALUE,
    CONF_VALUE_TYPE,
    CONF_VARIABLE_ID,
    CONF_YAML_VARIABLE,
    DOMAIN,
    SERVICE_UPDATE_DEVICE_TRACKER,
)
from custom_components.variable.device import _get_device_for_entry
from tests.types import ConfigEntryFactory


@pytest.mark.parametrize("language", ["de", "sk"])
def test_flow_translations_match_english(language: str) -> None:
    """Keep translated forms and template placeholders aligned with English.

    Args:
        language (str): Integration translation to check.
    """
    folder = Path(__file__).parents[1] / "custom_components" / DOMAIN / "translations"
    english = json.loads((folder / "en.json").read_text(encoding="utf-8"))
    translated = json.loads((folder / f"{language}.json").read_text(encoding="utf-8"))

    def check_keys(reference: dict[str, Any], localized: dict[str, Any]) -> None:
        """Compare a translation section recursively.

        Args:
            reference (dict[str, Any]): English labels for this section.
            localized (dict[str, Any]): Translated labels for the same section.
        """
        assert reference.keys() == localized.keys()
        for key, value in reference.items():
            label = localized[key]
            if isinstance(value, dict):
                check_keys(value, label)
            else:
                assert isinstance(label, str) and label.strip()
                assert "{}" not in label.replace("'{}'", "")
                assert sorted(re.findall(r"{\w+}", label)) == sorted(re.findall(r"{\w+}", value))

    for section in ("config", "options", "selector"):
        check_keys(english[section], translated[section])
    assert translated["selector"]["boolean_options"]["options"].keys() == {"none", "true", "false"}
    selectors = translated["selector"]
    for section in selectors.values():
        for key in section["options"]:
            assert re.fullmatch(r"[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?", key), key
    assert selectors["sensor_device_class"]["options"]["temperature"]
    assert selectors["binary_sensor_device_class"]["options"]["window"]
    for key in ("sensor_device_class", "binary_sensor_device_class", "state_class", "unit"):
        assert selectors[key]["options"]["none"] != "None"


def test_action_selectors_and_translated_fields() -> None:
    """Validate action selectors with the installed Core and keep German fields aligned."""
    folder = Path(__file__).parents[1] / "custom_components" / DOMAIN
    actions = yaml.safe_load((folder / "services.yaml").read_text(encoding="utf-8"))
    labels = json.loads((folder / "translations/de.json").read_text(encoding="utf-8"))["services"]
    assert actions.keys() == labels.keys()
    for name, action in actions.items():
        fields = action["fields"]
        assert fields.keys() == labels[name]["fields"].keys()
        for field in fields.values():
            selector.selector(field["selector"])
        if name in {
            "update_sensor",
            "update_binary_sensor",
            "toggle_binary_sensor",
            "update_device_tracker",
        }:
            remove = selector.selector(fields["remove_attributes"]["selector"])
            assert isinstance(remove, selector.TextSelector)
            assert remove(["last_error", "temporary"]) == ["last_error", "temporary"]
    zones = selector.selector(actions["update_device_tracker"]["fields"]["in_zones"]["selector"])
    assert isinstance(zones, selector.EntitySelector)
    assert zones(["zone.home", "zone.work"]) == ["zone.home", "zone.work"]
    binary = actions["update_binary_sensor"]["fields"]["value"]["selector"]["select"]
    assert binary["translation_key"] == "boolean_options"
    assert binary["options"] == ["none", "true", "false"]


def _suggestions(result: config_entries.ConfigFlowResult) -> dict[str, Any]:
    """Collect values shown as editable suggestions to the user.

    Args:
        result (config_entries.ConfigFlowResult): Form returned by the flow.

    Returns:
        dict[str, Any]: Suggested values keyed by form field.
    """
    schema = result["data_schema"]
    assert schema is not None
    return {
        key.schema: key.description["suggested_value"]
        for key in schema.schema
        if key.description and "suggested_value" in key.description
    }


async def _start_sensor_flow(
    hass: HomeAssistant, page_1_input: dict[str, Any]
) -> config_entries.ConfigFlowResult:
    """Start a sensor flow and submit its first page.

    Args:
        hass (HomeAssistant): Home Assistant instance that owns the flow.
        page_1_input (dict[str, Any]): Data submitted to the sensor flow's first page.

    Returns:
        config_entries.ConfigFlowResult: The sensor flow result for its second page.
    """
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_USER},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={"next_step_id": "add_sensor"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "add_sensor"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input=page_1_input
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "sensor_page_2"
    return result


async def test_user_flow_menu(hass: HomeAssistant) -> None:
    """Expose every supported config-entry workflow from the user menu.

    Args:
        hass (HomeAssistant): Home Assistant instance that owns the flow.
    """
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )

    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "user"
    assert result["menu_options"] == [
        "add_sensor",
        "add_binary_sensor",
        "add_device_tracker",
        "add_device",
    ]


async def test_sensor_flow_creates_typed_entry(hass: HomeAssistant) -> None:
    """Create a numeric sensor through both pages of the real flow API.

    Args:
        hass (HomeAssistant): Home Assistant instance that owns the flow.
    """
    result = await _start_sensor_flow(
        hass,
        {
            CONF_VARIABLE_ID: "outside_temperature",
            CONF_NAME: "Outside Temperature",
            CONF_ICON: "mdi:thermometer",
            CONF_DEVICE_CLASS: "temperature",
            CONF_RESTORE: True,
            CONF_FORCE_UPDATE: False,
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "sensor_page_2"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={
            CONF_VALUE: "23.5",
            CONF_ATTRIBUTES: {"source": "flow"},
        },
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Outside Temperature"
    assert result["data"] == {
        CONF_VARIABLE_ID: "outside_temperature",
        CONF_NAME: "Outside Temperature",
        CONF_ICON: "mdi:thermometer",
        CONF_DEVICE_CLASS: "temperature",
        CONF_RESTORE: True,
        CONF_FORCE_UPDATE: False,
        CONF_EXCLUDE_FROM_RECORDER: False,
        CONF_ENTITY_PLATFORM: Platform.SENSOR,
        CONF_YAML_VARIABLE: False,
        CONF_VALUE_TYPE: "number",
        CONF_VALUE: 23.5,
        CONF_ATTRIBUTES: {"source": "flow"},
    }
    await hass.async_block_till_done()
    state = hass.states.get("sensor.outside_temperature")
    assert state is not None
    assert state.state == "23.5"
    assert state.attributes["source"] == "flow"
    registry_entry = er.async_get(hass).async_get("sensor.outside_temperature")
    assert registry_entry is not None
    assert registry_entry.config_entry_id == result["result"].entry_id


@pytest.mark.parametrize(
    (
        "variable_id",
        "device_class",
        "page_2_input",
        "expected_value_type",
        "expected_value",
        "expected_state",
        "expected_attributes",
    ),
    [
        pytest.param(
            "typed_date",
            SensorDeviceClass.DATE,
            {CONF_VALUE: "2026-07-23", CONF_ATTRIBUTES: {"source": "flow"}},
            "date",
            datetime.date(2026, 7, 23),
            "2026-07-23",
            {"device_class": SensorDeviceClass.DATE, "source": "flow"},
            id="date",
        ),
        pytest.param(
            "typed_timestamp_positive",
            SensorDeviceClass.TIMESTAMP,
            {
                CONF_VALUE: "2026-07-23 10:15:00",
                CONF_TZOFFSET: "+0530",
                CONF_ATTRIBUTES: {"source": "flow"},
            },
            "datetime",
            datetime.datetime(
                2026,
                7,
                23,
                10,
                15,
                tzinfo=datetime.timezone(datetime.timedelta(hours=5, minutes=30)),
            ),
            "2026-07-23T04:45:00+00:00",
            {"device_class": SensorDeviceClass.TIMESTAMP, "source": "flow"},
            id="timestamp-positive-offset",
        ),
        pytest.param(
            "typed_timestamp_negative",
            SensorDeviceClass.TIMESTAMP,
            {
                CONF_VALUE: "2026-07-23 10:15:00",
                CONF_TZOFFSET: "-0400",
                CONF_ATTRIBUTES: {"source": "flow"},
            },
            "datetime",
            datetime.datetime(
                2026,
                7,
                23,
                10,
                15,
                tzinfo=datetime.timezone(datetime.timedelta(hours=-4)),
            ),
            "2026-07-23T14:15:00+00:00",
            {"device_class": SensorDeviceClass.TIMESTAMP, "source": "flow"},
            id="timestamp-negative-offset",
        ),
        pytest.param(
            "typed_temperature",
            SensorDeviceClass.TEMPERATURE,
            {
                CONF_VALUE: "21.5",
                CONF_STATE_CLASS: SensorStateClass.MEASUREMENT,
                CONF_UNIT_OF_MEASUREMENT: "°C",
                CONF_ATTRIBUTES: {"source": "flow"},
            },
            "number",
            21.5,
            "21.5",
            {
                "device_class": SensorDeviceClass.TEMPERATURE,
                "state_class": SensorStateClass.MEASUREMENT,
                "unit_of_measurement": "°C",
                "source": "flow",
            },
            id="measurement-temperature",
        ),
        pytest.param(
            "typed_money",
            SensorDeviceClass.MONETARY,
            {
                CONF_VALUE: "19.95",
                CONF_STATE_CLASS: SensorStateClass.TOTAL,
                CONF_UNIT_OF_MEASUREMENT: "USD",
                CONF_ATTRIBUTES: {"source": "flow"},
            },
            "number",
            19.95,
            "19.95",
            {
                "device_class": SensorDeviceClass.MONETARY,
                "state_class": SensorStateClass.TOTAL,
                "unit_of_measurement": "USD",
                "source": "flow",
            },
            id="monetary",
        ),
    ],
)
async def test_typed_sensor_flow_matrix(
    hass: HomeAssistant,
    variable_id: str,
    device_class: SensorDeviceClass,
    page_2_input: dict[str, Any],
    expected_value_type: str,
    expected_value: object,
    expected_state: str,
    expected_attributes: dict[str, Any],
) -> None:
    """Create typed sensors through the public flow and expose their live state.

    Args:
        hass (HomeAssistant): Home Assistant instance that owns the flow.
        variable_id (str): Unique identifier for the variable under test.
        device_class (SensorDeviceClass): Sensor device class that determines value validation.
        page_2_input (dict[str, Any]): Data submitted to the sensor flow's second page.
        expected_value_type (str): Expected stored variable value type.
        expected_value (object): Expected stored variable value.
        expected_state (str): Expected Home Assistant entity state.
        expected_attributes (dict[str, Any]): Expected attributes exposed by the entity.
    """
    result = await _start_sensor_flow(
        hass,
        {
            CONF_VARIABLE_ID: variable_id,
            CONF_NAME: variable_id.replace("_", " ").title(),
            CONF_DEVICE_CLASS: device_class,
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input=page_2_input
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_DEVICE_CLASS] == device_class
    assert result["data"][CONF_VALUE_TYPE] == expected_value_type
    assert result["data"][CONF_VALUE] == expected_value
    for key in (CONF_STATE_CLASS, CONF_UNIT_OF_MEASUREMENT, CONF_TZOFFSET):
        if key in page_2_input:
            assert result["data"][key] == page_2_input[key]

    await hass.async_block_till_done()
    entity_id = f"sensor.{variable_id}"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == expected_state
    assert {key: state.attributes[key] for key in expected_attributes} == expected_attributes
    registry_entry = er.async_get(hass).async_get(entity_id)
    assert registry_entry is not None
    assert registry_entry.config_entry_id == result["result"].entry_id

    options = hass.config_entries.options
    result = await options.async_init(result["result"].entry_id)
    result = await options.async_configure(
        result["flow_id"], user_input={"next_step_id": "sensor_options"}
    )
    result = await options.async_configure(result["flow_id"], user_input={})
    schema = result["data_schema"]
    assert schema is not None
    defaults = {**schema({}), **_suggestions(result)}
    for key, value in page_2_input.items():
        assert defaults[key] == value
    result = await options.async_configure(result["flow_id"], user_input=defaults)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    reloaded = hass.states.get(entity_id)
    assert reloaded is not None
    assert reloaded.state == expected_state
    assert {key: reloaded.attributes[key] for key in expected_attributes} == expected_attributes


async def test_sensor_preserves_id_and_name_matching_selector_sentinel(
    hass: HomeAssistant,
) -> None:
    """Keep legitimate text when the device class selector is unset.

    Args:
        hass (HomeAssistant): Home Assistant instance hosting the flow.
    """
    result = await _start_sensor_flow(
        hass, {CONF_VARIABLE_ID: "none", CONF_NAME: "None", CONF_DEVICE_CLASS: "None"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_VALUE: "ready"}
    )
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.data[CONF_VARIABLE_ID] == "none"
    assert entry.data[CONF_NAME] == "None"
    assert CONF_DEVICE_CLASS not in entry.data
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(
        result["flow_id"], user_input={"next_step_id": "sensor_options"}
    )
    result = await options.async_configure(result["flow_id"], user_input={})
    result = await options.async_configure(result["flow_id"], user_input={})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_VARIABLE_ID] == "none"
    assert entry.data[CONF_NAME] == "None"
    state = hass.states.get("sensor.none")
    assert state is not None
    assert state.state == "ready"


@pytest.mark.parametrize(
    ("variable_id", "device_class", "invalid_value", "raises_invalid_data"),
    [
        pytest.param(
            "bad_date",
            SensorDeviceClass.DATE,
            "2026-02-30",
            True,
            id="date",
        ),
        pytest.param(
            "bad_timestamp",
            SensorDeviceClass.TIMESTAMP,
            "not-a-timestamp",
            True,
            id="timestamp",
        ),
        pytest.param(
            "bad_numeric",
            SensorDeviceClass.TEMPERATURE,
            "warm",
            False,
            id="numeric",
        ),
    ],
)
async def test_typed_sensor_flow_rejects_incompatible_values(
    hass: HomeAssistant,
    variable_id: str,
    device_class: SensorDeviceClass,
    invalid_value: str,
    raises_invalid_data: bool,
) -> None:
    """Keep typed sensor flows open and entry-free for incompatible values.

    Args:
        hass (HomeAssistant): Home Assistant instance that owns the flow.
        variable_id (str): Unique identifier for the variable under test.
        device_class (SensorDeviceClass): Sensor device class that determines value validation.
        invalid_value (str): Value that is incompatible with the device class.
        raises_invalid_data (bool): Whether the flow is expected to raise InvalidData.
    """
    result = await _start_sensor_flow(
        hass,
        {
            CONF_VARIABLE_ID: variable_id,
            CONF_DEVICE_CLASS: device_class,
        },
    )
    flow_id = result["flow_id"]
    if raises_invalid_data:
        with pytest.raises(InvalidData) as err:
            await hass.config_entries.flow.async_configure(
                flow_id, user_input={CONF_VALUE: invalid_value}
            )
        assert err.value.schema_errors[CONF_VALUE]
        result = await hass.config_entries.flow.async_configure(flow_id)
        assert result["errors"] == {}
    else:
        submitted = {
            CONF_VALUE: invalid_value,
            CONF_UNIT_OF_MEASUREMENT: "°C",
            CONF_ATTRIBUTES: {"source": "kitchen"},
        }
        result = await hass.config_entries.flow.async_configure(flow_id, user_input=dict(submitted))
        assert result["errors"] == {CONF_VALUE: "invalid_value_type"}
        assert _suggestions(result) == submitted

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "sensor_page_2"
    assert not hass.config_entries.async_entries(DOMAIN)
    assert hass.states.get(f"sensor.{variable_id}") is None


async def test_yaml_import_discards_incompatible_typed_value(hass: HomeAssistant) -> None:
    """Discard a YAML value that is incompatible with its sensor device class.

    Args:
        hass (HomeAssistant): Home Assistant instance that owns the flow.
    """
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_IMPORT},
        data={
            CONF_VARIABLE_ID: "bad_yaml_temperature",
            CONF_VALUE: "warm",
            CONF_ATTRIBUTES: {CONF_DEVICE_CLASS: SensorDeviceClass.TEMPERATURE},
        },
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_VALUE_TYPE] == "number"
    assert CONF_VALUE not in result["data"]


@pytest.mark.parametrize(
    ("invalid_input", "error_key"),
    [
        pytest.param(
            {CONF_STATE_CLASS: SensorStateClass.TOTAL},
            CONF_STATE_CLASS,
            id="state-class",
        ),
        pytest.param(
            {CONF_UNIT_OF_MEASUREMENT: "USD"},
            CONF_UNIT_OF_MEASUREMENT,
            id="unit",
        ),
    ],
)
async def test_temperature_flow_rejects_invalid_typed_selection(
    hass: HomeAssistant,
    invalid_input: dict[str, Any],
    error_key: str,
) -> None:
    """Reject state classes and units not offered by the typed sensor page.

    Args:
        hass (HomeAssistant): Home Assistant instance that owns the flow.
        invalid_input (dict[str, Any]): Invalid data submitted to the sensor flow's second page.
        error_key (str): Schema field expected to report the validation error.
    """
    result = await _start_sensor_flow(
        hass,
        {
            CONF_VARIABLE_ID: f"bad_temperature_{error_key}",
            CONF_DEVICE_CLASS: SensorDeviceClass.TEMPERATURE,
        },
    )
    flow_id = result["flow_id"]

    with pytest.raises(InvalidData) as err:
        await hass.config_entries.flow.async_configure(
            flow_id,
            user_input={CONF_VALUE: "21.5", **invalid_input},
        )

    assert error_key in err.value.schema_errors
    result = await hass.config_entries.flow.async_configure(flow_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "sensor_page_2"
    assert not hass.config_entries.async_entries(DOMAIN)


@pytest.mark.parametrize(
    ("step_id", "user_input", "expected_platform", "expected_entity_id", "expected_state"),
    [
        pytest.param(
            "add_binary_sensor",
            {
                CONF_VARIABLE_ID: "garage_open",
                CONF_NAME: "Garage Open",
                CONF_VALUE: "true",
                CONF_DEVICE_CLASS: BinarySensorDeviceClass.GARAGE_DOOR,
            },
            Platform.BINARY_SENSOR,
            "binary_sensor.garage_open",
            "on",
            id="binary-sensor",
        ),
        pytest.param(
            "add_device_tracker",
            {
                CONF_VARIABLE_ID: "test_tracker",
                CONF_NAME: "Test Tracker",
                ATTR_LATITUDE: 40.0,
                ATTR_LONGITUDE: -75.0,
                ATTR_GPS_ACCURACY: 12,
                ATTR_BATTERY_LEVEL: 87,
            },
            Platform.DEVICE_TRACKER,
            "device_tracker.test_tracker",
            "not_home",
            id="device-tracker",
        ),
        pytest.param(
            "add_device",
            {
                CONF_NAME: "Virtual Hub",
                "manufacturer": "Variables",
                "configuration_url": "https://example.com/device",
            },
            CONF_DEVICE,
            None,
            None,
            id="device",
        ),
    ],
)
async def test_single_page_flows_create_entries(
    hass: HomeAssistant,
    step_id: str,
    user_input: dict[str, Any],
    expected_platform: str,
    expected_entity_id: str | None,
    expected_state: str | None,
) -> None:
    """Create and fully set up each single-page config flow.

    Args:
        hass (HomeAssistant): Home Assistant instance that owns the flow.
        step_id (str): Menu option that selects the config-flow step.
        user_input (dict[str, Any]): Data submitted to the selected flow step.
        expected_platform (str): Expected platform stored in the config entry.
        expected_entity_id (str | None): Expected entity ID, if the flow creates an entity.
        expected_state (str | None): Expected entity state, if the flow creates an entity.
    """
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={"next_step_id": step_id}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input=user_input
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_ENTITY_PLATFORM] == expected_platform
    assert result["data"][CONF_YAML_VARIABLE] is False
    await hass.async_block_till_done()

    entry = result["result"]
    if expected_entity_id is not None:
        state = hass.states.get(expected_entity_id)
        assert state is not None
        assert state.state == expected_state
        registry_entry = er.async_get(hass).async_get(expected_entity_id)
        assert registry_entry is not None
        assert registry_entry.config_entry_id == entry.entry_id
    else:
        device = _get_device_for_entry(dr.async_get(hass), entry)
        assert device is not None
        assert device.name == "Virtual Hub"
        assert device.manufacturer == "Variables"
        assert str(device.configuration_url) == "https://example.com/device"


async def test_device_flow_rejects_invalid_configuration_url(hass: HomeAssistant) -> None:
    """Report an invalid URL without creating a device config entry.

    Args:
        hass (HomeAssistant): Home Assistant instance that owns the flow.
    """
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={"next_step_id": "add_device"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={
            CONF_NAME: "Invalid Device",
            "configuration_url": "not a URL",
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "add_device"
    assert result["errors"] == {"base": "invalid_url"}


async def test_add_sensor_normalizes_enum_name_device_class(hass: HomeAssistant) -> None:
    """Build typed state-class and unit choices from a device-class enum name.

    Args:
        hass (HomeAssistant): Home Assistant instance that owns the flow.
    """
    flow = VariableConfigFlow()
    flow.hass = hass
    flow.add_sensor_input = {
        CONF_VARIABLE_ID: "enum_name_temperature",
        CONF_DEVICE_CLASS: SensorDeviceClass.TEMPERATURE.name,
    }

    data_schema = flow.build_add_sensor_page_2()
    selectors = {getattr(key, "schema", key): value for key, value in data_schema.schema.items()}

    state_class_options = selectors[CONF_STATE_CLASS].config["options"]
    assert state_class_options[0] == {"label": "None", "value": "none"}
    assert {(option["label"], option["value"]) for option in state_class_options[1:]} == {
        ("MEASUREMENT", "measurement")
    }
    assert {
        option["value"] for option in selectors[CONF_UNIT_OF_MEASUREMENT].config["options"]
    } == {
        "none",
        "K",
        "°C",
        "°F",
    }


async def test_yaml_entry_aborts_options_flow(hass: HomeAssistant) -> None:
    """Reject options for a variable managed through YAML.

    Args:
        hass (HomeAssistant): Home Assistant instance that hosts the integration.
    """
    assert await async_setup_component(
        hass,
        DOMAIN,
        {DOMAIN: {"yaml_managed": {CONF_VALUE: "managed"}}},
    )
    await hass.async_block_till_done()
    entry = next(
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.data.get(CONF_VARIABLE_ID) == "yaml_managed"
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "yaml_variable"


async def test_unsupported_platform_aborts_options_flow(
    hass: HomeAssistant,
    config_entry_factory: ConfigEntryFactory,
) -> None:
    """Abort options cleanly when an entry has an unsupported platform.

    Args:
        hass (HomeAssistant): Home Assistant instance that hosts the integration.
        config_entry_factory (ConfigEntryFactory): Factory that creates the unsupported config entry.
    """
    entry = config_entry_factory(
        {
            CONF_ENTITY_PLATFORM: "unsupported",
            CONF_VARIABLE_ID: "unsupported_platform",
            CONF_YAML_VARIABLE: False,
        }
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "unknown"


async def test_options_flow_changes_loaded_sensor_value(
    hass: HomeAssistant,
    sensor_entry: ConfigEntry,
) -> None:
    """Change a live entity through the options workflow and its entity service.

    Args:
        hass (HomeAssistant): Home Assistant instance that hosts the integration.
        sensor_entry (ConfigEntry): Loaded sensor config entry to update.
    """
    assert await hass.config_entries.async_setup(sensor_entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(sensor_entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["change_sensor_value", "sensor_options"]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"next_step_id": "change_sensor_value"},
    )
    assert result["type"] is FlowResultType.FORM

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={CONF_VALUE: "24.25", "attributes": {"source": "options"}},
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "value_changed"
    state = hass.states.get("sensor.office_temperature")
    assert state is not None
    assert state.state == "24.25"
    assert state.attributes["source"] == "options"


async def test_options_flow_rejects_invalid_typed_sensor_value(
    hass: HomeAssistant,
    sensor_entry: ConfigEntry,
) -> None:
    """Redisplay the change-value form when typed conversion fails.

    Args:
        hass (HomeAssistant): Home Assistant instance that hosts the integration.
        sensor_entry (ConfigEntry): Loaded numeric sensor config entry to update.
    """
    assert await hass.config_entries.async_setup(sensor_entry.entry_id)
    await hass.async_block_till_done()
    original_state = hass.states.get("sensor.office_temperature")
    assert original_state is not None
    original_value = original_state.state

    result = await hass.config_entries.options.async_init(sensor_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"next_step_id": "change_sensor_value"},
    )
    assert result["type"] is FlowResultType.FORM

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={CONF_VALUE: "not-a-number", "attributes": {"source": "bad"}},
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "change_sensor_value"
    assert result["errors"] == {CONF_VALUE: "invalid_value_type"}
    assert _suggestions(result)[CONF_VALUE] == "not-a-number"
    assert _suggestions(result)[CONF_ATTRIBUTES] == {"source": "bad"}
    state = hass.states.get("sensor.office_temperature")
    assert state is not None
    assert state.state == original_value
    assert state.attributes["source"] == "test"


@pytest.mark.parametrize(
    ("platform", "values"),
    [
        (Platform.SENSOR, {CONF_VALUE: "26"}),
        (Platform.BINARY_SENSOR, {CONF_VALUE: "true"}),
        (Platform.DEVICE_TRACKER, {ATTR_LATITUDE: 1.0, ATTR_LONGITUDE: 0.0}),
    ],
)
async def test_live_update_waits_and_preserves_input_on_failure(
    hass: HomeAssistant,
    config_entry_factory: ConfigEntryFactory,
    platform: Platform,
    values: dict[str, Any],
) -> None:
    """Keep edits on action failure and confirm only after a successful retry.

    Args:
        hass (HomeAssistant): Home Assistant instance hosting the options flow.
        config_entry_factory (ConfigEntryFactory): Factory for loaded variables.
        platform (Platform): Variable entity type.
        values (dict[str, Any]): Valid state fields for this platform.
    """
    entity_id = f"{platform}.retry"
    entry = config_entry_factory(
        {
            CONF_ENTITY_PLATFORM: platform,
            CONF_VARIABLE_ID: "retry",
            CONF_YAML_VARIABLE: False,
            CONF_ICON: "mdi:home",
            CONF_ATTRIBUTES: {"note": "old"},
            ATTR_LATITUDE: 51.0,
            ATTR_LONGITUDE: 13.0,
        }
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    step = f"change_{platform}_value"
    result = await options.async_configure(result["flow_id"], {"next_step_id": step})
    assert result["type"] is FlowResultType.FORM
    flow_id = result["flow_id"]
    assert _suggestions(result)[CONF_ATTRIBUTES] == {"note": "old"}
    changes = {**values, CONF_ATTRIBUTES: {"note": "new"}}
    with patch.object(
        type(hass.services), "async_call", side_effect=HomeAssistantError("entity busy")
    ) as action:
        result = await options.async_configure(flow_id, dict(changes))
    assert action.await_args is not None
    assert action.await_args.kwargs["blocking"] is True
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == step
    assert result["errors"] == {"base": "update_failed"}
    suggestions = _suggestions(result)
    assert {key: suggestions[key] for key in changes} == changes

    result = await options.async_configure(flow_id, dict(changes))
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "value_changed"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["note"] == "new"
    assert state.attributes[CONF_ICON] == "mdi:home"


@pytest.mark.parametrize("attributes", [["not a mapping"], {"items[bad]": 1}, {"[1]": 2}])
async def test_live_update_rejects_bad_attributes(
    hass: HomeAssistant, sensor_entry: ConfigEntry, attributes: object
) -> None:
    """Reject the entire form when an attribute batch could not be applied.

    Args:
        hass (HomeAssistant): Home Assistant instance hosting the options flow.
        sensor_entry (ConfigEntry): Sensor with attributes to preserve.
        attributes (object): Invalid object entered into the YAML editor.
    """
    assert await hass.config_entries.async_setup(sensor_entry.entry_id)
    await hass.async_block_till_done()
    before = hass.states.get("sensor.office_temperature")
    options = hass.config_entries.options
    result = await options.async_init(sensor_entry.entry_id)
    result = await options.async_configure(
        result["flow_id"], {"next_step_id": "change_sensor_value"}
    )
    result = await options.async_configure(
        result["flow_id"], {CONF_VALUE: "22", CONF_ATTRIBUTES: attributes}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_ATTRIBUTES: "invalid_attributes"}
    assert _suggestions(result)[CONF_VALUE] == "22"
    assert hass.states.get("sensor.office_temperature") is before

    result = await options.async_configure(
        result["flow_id"], {CONF_VALUE: "22", CONF_ATTRIBUTES: {}}
    )
    assert result["reason"] == "value_changed"
    state = hass.states.get("sensor.office_temperature")
    assert state is not None
    assert state.state == "22"
    assert "source" not in state.attributes


@pytest.mark.parametrize(
    ("tz_offset", "expected_state"),
    [
        pytest.param("+0530", "2026-08-11T06:30:00+00:00", id="explicit-offset"),
        pytest.param("bad", "2026-08-11T12:00:00+00:00", id="invalid-falls-back-utc"),
        pytest.param(None, "2026-08-11T12:00:00+00:00", id="missing-falls-back-utc"),
    ],
)
async def test_options_flow_change_sensor_value_applies_timezone_offset(
    hass: HomeAssistant,
    config_entry_factory: ConfigEntryFactory,
    tz_offset: str | None,
    expected_state: str,
) -> None:
    """Append a valid timezone offset or default UTC when updating datetimes.

    Args:
        hass (HomeAssistant): Home Assistant instance that hosts the integration.
        config_entry_factory (ConfigEntryFactory): Factory that creates the config entry.
        tz_offset (str | None): Submitted timezone offset, or None when omitted.
        expected_state (str): Expected ISO datetime state after conversion.
    """
    entry = config_entry_factory(
        {
            CONF_ENTITY_PLATFORM: Platform.SENSOR,
            CONF_VARIABLE_ID: "timestamp_options",
            CONF_YAML_VARIABLE: False,
            CONF_NAME: "Timestamp Options",
            CONF_RESTORE: False,
            CONF_FORCE_UPDATE: False,
            CONF_VALUE: "2026-08-10 00:00:00+0000",
            CONF_VALUE_TYPE: "datetime",
            CONF_DEVICE_CLASS: SensorDeviceClass.TIMESTAMP,
            CONF_ATTRIBUTES: {"source": "initial"},
        }
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"next_step_id": "change_sensor_value"},
    )
    assert result["type"] is FlowResultType.FORM

    user_input: dict[str, Any] = {
        CONF_VALUE: "2026-08-11 12:00:00",
        "attributes": {"source": "options"},
    }
    if tz_offset is not None:
        user_input[CONF_TZOFFSET] = tz_offset

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input=user_input,
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "value_changed"
    state = hass.states.get("sensor.timestamp_options")
    assert state is not None
    assert state.state == expected_state
    assert state.attributes["source"] == "options"


@pytest.mark.parametrize("unavailable", [False, True])
@pytest.mark.parametrize(
    ("entry_data", "entity_id", "step_id", "user_input"),
    [
        pytest.param(
            {
                CONF_ENTITY_PLATFORM: Platform.SENSOR,
                CONF_VARIABLE_ID: "missing_sensor",
                CONF_YAML_VARIABLE: False,
                CONF_VALUE: 21.5,
                CONF_VALUE_TYPE: "number",
            },
            "sensor.missing_sensor",
            "change_sensor_value",
            {CONF_VALUE: "24.25"},
            id="sensor",
        ),
        pytest.param(
            {
                CONF_ENTITY_PLATFORM: Platform.BINARY_SENSOR,
                CONF_VARIABLE_ID: "missing_binary_sensor",
                CONF_YAML_VARIABLE: False,
                CONF_VALUE: "true",
            },
            "binary_sensor.missing_binary_sensor",
            "change_binary_sensor_value",
            {CONF_VALUE: "false"},
            id="binary-sensor",
        ),
        pytest.param(
            {
                CONF_ENTITY_PLATFORM: Platform.DEVICE_TRACKER,
                CONF_VARIABLE_ID: "missing_device_tracker",
                CONF_YAML_VARIABLE: False,
                ATTR_LATITUDE: 40.0,
                ATTR_LONGITUDE: -75.0,
            },
            "device_tracker.missing_device_tracker",
            "change_device_tracker_value",
            {ATTR_LATITUDE: 41.5, ATTR_LONGITUDE: -74.5},
            id="device-tracker",
        ),
    ],
)
async def test_change_value_submission_aborts_when_runtime_entity_disappears(
    hass: HomeAssistant,
    config_entry_factory: ConfigEntryFactory,
    entry_data: dict[str, Any],
    entity_id: str,
    step_id: str,
    user_input: dict[str, Any],
    unavailable: bool,
) -> None:
    """Abort submitted value changes when the runtime entity has disappeared.

    Args:
        hass (HomeAssistant): Home Assistant instance that hosts the integration.
        config_entry_factory (ConfigEntryFactory): Factory that creates the config entry.
        entry_data (dict[str, Any]): Platform-specific config-entry data.
        entity_id (str): Runtime entity to remove before submission.
        step_id (str): Platform-specific change-value options step.
        user_input (dict[str, Any]): Platform-specific submitted value data.
        unavailable (bool): Keep an unavailable state instead of removing the entity.
    """
    entry = config_entry_factory(entry_data)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": step_id}
    )
    assert result["type"] is FlowResultType.FORM

    if unavailable:
        hass.states.async_set(entity_id, STATE_UNAVAILABLE)
    else:
        hass.states.async_remove(entity_id)
    with patch.object(type(hass.services), "async_call", new_callable=AsyncMock) as async_call:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input=user_input
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "entity_not_found"
    async_call.assert_not_awaited()


@pytest.mark.parametrize("failure", [False, HomeAssistantError("reload rejected")])
async def test_failed_options_reload_keeps_configuration(
    hass: HomeAssistant, sensor_entry: ConfigEntry, failure: bool | HomeAssistantError
) -> None:
    """Keep accepted settings and allow a retry when Home Assistant rejects a reload.

    Args:
        hass (HomeAssistant): Home Assistant instance hosting the sensor.
        sensor_entry (ConfigEntry): Sensor with accepted settings.
        failure (bool | HomeAssistantError): Simulated first reload outcome.
    """
    assert await hass.config_entries.async_setup(sensor_entry.entry_id)
    await hass.async_block_till_done()
    original = dict(sensor_entry.data)
    options = hass.config_entries.options
    result = await options.async_init(sensor_entry.entry_id)
    result = await options.async_configure(result["flow_id"], {"next_step_id": "sensor_options"})
    result = await options.async_configure(
        result["flow_id"], {CONF_DEVICE_CLASS: "None", CONF_RESTORE: False}
    )
    assert _suggestions(result)[CONF_ATTRIBUTES] == {"source": "test"}
    with patch.object(
        hass.config_entries, "async_reload", side_effect=[failure, True]
    ) as reload_entry:
        result = await options.async_configure(result["flow_id"], {CONF_VALUE: "23"})
        await hass.async_block_till_done()
    assert reload_entry.await_count == 2
    assert dict(sensor_entry.data) == original
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "reload_failed"}
    assert _suggestions(result)[CONF_VALUE] == "23"
    result = await options.async_configure(result["flow_id"], {CONF_VALUE: "23"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert sensor_entry.data[CONF_VALUE] == "23"


async def test_failed_options_reload_preserves_concurrent_save(
    hass: HomeAssistant,
    config_entry_factory: ConfigEntryFactory,
) -> None:
    """Keep a second save isolated from a failed reload in another open dialog.

    Args:
        hass (HomeAssistant): Home Assistant instance hosting both options flows.
        config_entry_factory (ConfigEntryFactory): Factory for the shared binary sensor.
    """
    entry = config_entry_factory(
        {
            CONF_ENTITY_PLATFORM: Platform.BINARY_SENSOR,
            CONF_VARIABLE_ID: "concurrent_options",
            CONF_VALUE: "true",
            CONF_RESTORE: False,
            CONF_YAML_VARIABLE: False,
        }
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    options = hass.config_entries.options
    flows = []
    for _ in range(2):
        result = await options.async_init(entry.entry_id)
        result = await options.async_configure(
            result["flow_id"], {"next_step_id": "binary_sensor_options"}
        )
        flows.append(result["flow_id"])

    reload_entry = hass.config_entries.async_reload
    attempts = 0

    async def fail_first_reload(entry_id: str) -> bool:
        """Let the other dialog submit its changes during the first reload.

        Args:
            entry_id (str): Entry being reloaded.

        Returns:
            bool: Whether Home Assistant loaded the settings.
        """
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            await asyncio.sleep(0)
            return False
        return await reload_entry(entry_id)

    with patch.object(hass.config_entries, "async_reload", side_effect=fail_first_reload):
        first, second = await asyncio.gather(
            options.async_configure(flows[0], {CONF_ATTRIBUTES: {"rejected": True}}),
            options.async_configure(flows[1], {CONF_VALUE: "false"}),
        )

    await hass.async_block_till_done()
    assert first["errors"] == {"base": "reload_failed"}
    assert second["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_VALUE] == "false"
    assert CONF_ATTRIBUTES not in entry.data
    state = hass.states.get("binary_sensor.concurrent_options")
    assert state is not None and state.state == "off"
    assert "rejected" not in state.attributes


async def test_sensor_options_flow_updates_entry_and_live_entity(
    hass: HomeAssistant,
    sensor_entry: ConfigEntry,
) -> None:
    """Persist both sensor option pages and reload the live entity.

    Args:
        hass (HomeAssistant): Home Assistant instance that hosts the integration.
        sensor_entry (ConfigEntry): Loaded sensor config entry to update.
    """
    with patch.object(
        hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload
    ) as startup_reload:
        assert await hass.config_entries.async_setup(sensor_entry.entry_id)
        await hass.async_block_till_done()
    startup_reload.assert_not_awaited()

    result = await hass.config_entries.options.async_init(sensor_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"next_step_id": "sensor_options"},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "sensor_options"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            "device_class": "None",
            CONF_RESTORE: False,
            CONF_FORCE_UPDATE: True,
            CONF_EXCLUDE_FROM_RECORDER: True,
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "sensor_options_page_2"
    with patch.object(
        hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload
    ) as settings_reload:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_VALUE: "26.5",
                CONF_ATTRIBUTES: {"source": "sensor-options"},
            },
        )
        await hass.async_block_till_done()
    settings_reload.assert_awaited_once_with(sensor_entry.entry_id)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert sensor_entry.data[CONF_VALUE] == "26.5"
    assert sensor_entry.data[CONF_FORCE_UPDATE] is True
    assert sensor_entry.data[CONF_EXCLUDE_FROM_RECORDER] is True
    assert sensor_entry.data[CONF_ATTRIBUTES] == {"source": "sensor-options"}
    state = hass.states.get("sensor.office_temperature")
    assert state is not None
    assert state.state == "26.5"
    assert state.attributes["source"] == "sensor-options"
    assert state.state_info is not None
    assert MATCH_ALL in state.state_info["unrecorded_attributes"]


async def test_sensor_options_normalizes_string_device_class(
    hass: HomeAssistant,
    sensor_entry: ConfigEntry,
) -> None:
    """Expose state-class choices for a string-valued sensor device class.

    Args:
        hass (HomeAssistant): Home Assistant instance that hosts the integration.
        sensor_entry (ConfigEntry): Sensor config entry whose options flow is under test.
    """
    result = await hass.config_entries.options.async_init(sensor_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"next_step_id": "sensor_options"},
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_DEVICE_CLASS: SensorDeviceClass.TEMPERATURE.value,
            CONF_RESTORE: False,
            CONF_FORCE_UPDATE: False,
            CONF_EXCLUDE_FROM_RECORDER: False,
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "sensor_options_page_2"
    data_schema = result["data_schema"]
    assert data_schema is not None
    state_class_selector = next(
        value
        for key, value in data_schema.schema.items()
        if getattr(key, "schema", key) == CONF_STATE_CLASS
    )
    state_class_options = state_class_selector.config["options"]
    assert state_class_options[0] == {"label": "None", "value": "none"}
    assert {(option["label"], option["value"]) for option in state_class_options[1:]} == {
        ("MEASUREMENT", "measurement")
    }


async def test_sensor_pages_use_identical_monetary_unit_options(
    hass: HomeAssistant,
    sensor_entry: ConfigEntry,
) -> None:
    """Expose the same labeled currency choices in add and options flows.

    Args:
        hass (HomeAssistant): Home Assistant instance that hosts the integration.
        sensor_entry (ConfigEntry): Sensor config entry whose options flow is under test.
    """
    add_flow = VariableConfigFlow()
    add_flow.hass = hass
    add_flow.add_sensor_input = {
        CONF_VARIABLE_ID: "monetary_parity",
        CONF_DEVICE_CLASS: SensorDeviceClass.MONETARY.name,
    }
    add_schema = add_flow.build_add_sensor_page_2()
    add_unit_selector = next(
        value
        for key, value in add_schema.schema.items()
        if getattr(key, "schema", key) == CONF_UNIT_OF_MEASUREMENT
    )

    result = await hass.config_entries.options.async_init(sensor_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"next_step_id": "sensor_options"},
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_DEVICE_CLASS: SensorDeviceClass.MONETARY.value,
            CONF_RESTORE: False,
            CONF_FORCE_UPDATE: False,
            CONF_EXCLUDE_FROM_RECORDER: False,
        },
    )

    assert result["type"] is FlowResultType.FORM
    data_schema = result["data_schema"]
    assert data_schema is not None
    options_unit_selector = next(
        value
        for key, value in data_schema.schema.items()
        if getattr(key, "schema", key) == CONF_UNIT_OF_MEASUREMENT
    )
    assert options_unit_selector.config["options"] == add_unit_selector.config["options"]
    assert {"label": "US Dollar [USD]", "value": "USD"} in add_unit_selector.config["options"]


async def test_binary_sensor_legacy_unknown_selection(
    hass: HomeAssistant,
    config_entry_factory: ConfigEntryFactory,
) -> None:
    """Keep unknown values editable across the selector key change.

    Args:
        hass (HomeAssistant): Home Assistant instance hosting the flow.
        config_entry_factory (ConfigEntryFactory): Factory for the legacy config entry.
    """
    entry = config_entry_factory(
        {
            CONF_ENTITY_PLATFORM: Platform.BINARY_SENSOR,
            CONF_VARIABLE_ID: "legacy_unknown",
            CONF_VALUE: "None",
            CONF_DEVICE_CLASS: "None",
            CONF_ATTRIBUTES: {"source": "legacy"},
            CONF_RESTORE: False,
            CONF_YAML_VARIABLE: False,
        }
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(
        result["flow_id"], user_input={"next_step_id": "binary_sensor_options"}
    )
    schema = result["data_schema"]
    assert schema is not None
    defaults = schema({})
    assert defaults[CONF_DEVICE_CLASS] == defaults[CONF_VALUE] == "none"
    suggestions = _suggestions(result)
    assert suggestions == {CONF_ATTRIBUTES: {"source": "legacy"}}
    defaults.update(suggestions)
    result = await options.async_configure(result["flow_id"], user_input=defaults)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    state = hass.states.get("binary_sensor.legacy_unknown")
    assert state is not None and state.state == STATE_UNKNOWN
    assert CONF_DEVICE_CLASS not in state.attributes

    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(
        result["flow_id"], user_input={"next_step_id": "change_binary_sensor_value"}
    )
    assert _suggestions(result)[CONF_VALUE] == "none"
    result = await options.async_configure(result["flow_id"], user_input={CONF_VALUE: "None"})
    assert result["reason"] == "value_changed"


async def test_binary_sensor_options_update_entry_and_live_entity(
    hass: HomeAssistant,
    config_entry_factory: ConfigEntryFactory,
) -> None:
    """Persist binary sensor options and reload its state and attributes.

    Args:
        hass (HomeAssistant): Home Assistant instance that hosts the integration.
        config_entry_factory (ConfigEntryFactory): Factory that creates the binary-sensor config entry.
    """
    entry = config_entry_factory(
        {
            CONF_ENTITY_PLATFORM: Platform.BINARY_SENSOR,
            CONF_VARIABLE_ID: "configured_binary",
            CONF_NAME: "Configured Binary",
            CONF_VALUE: "true",
            CONF_YAML_VARIABLE: False,
            CONF_RESTORE: False,
            CONF_FORCE_UPDATE: False,
        }
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"next_step_id": "binary_sensor_options"},
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_VALUE: "false",
            CONF_ATTRIBUTES: {"source": "binary-options-form"},
            "device_class": "door",
            CONF_RESTORE: False,
            CONF_FORCE_UPDATE: True,
            CONF_EXCLUDE_FROM_RECORDER: False,
        },
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_VALUE] == "false"
    assert entry.data["device_class"] == "door"
    assert entry.data[CONF_ATTRIBUTES] == {"source": "binary-options-form"}
    assert entry.data[CONF_RESTORE] is False
    assert entry.data[CONF_FORCE_UPDATE] is True
    assert entry.data[CONF_EXCLUDE_FROM_RECORDER] is False
    state = hass.states.get("binary_sensor.configured_binary")
    assert state is not None
    assert state.state == "off"
    assert state.attributes["source"] == "binary-options-form"


async def test_device_tracker_options_update_entry_and_live_entity(
    hass: HomeAssistant,
    config_entry_factory: ConfigEntryFactory,
) -> None:
    """Persist tracker options and reload its coordinates and attributes.

    Args:
        hass (HomeAssistant): Home Assistant instance that hosts the integration.
        config_entry_factory (ConfigEntryFactory): Factory that creates the device-tracker config entry.
    """
    entry = config_entry_factory(
        {
            CONF_ENTITY_PLATFORM: Platform.DEVICE_TRACKER,
            CONF_VARIABLE_ID: "configured_tracker",
            CONF_NAME: "Configured Tracker",
            CONF_YAML_VARIABLE: False,
            ATTR_LATITUDE: 40.0,
            ATTR_LONGITUDE: -75.0,
            ATTR_GPS_ACCURACY: 10,
            ATTR_BATTERY_LEVEL: 80,
            CONF_RESTORE: False,
            CONF_FORCE_UPDATE: False,
        }
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"next_step_id": "device_tracker_options"},
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            ATTR_LATITUDE: 41.25,
            ATTR_LONGITUDE: -74.75,
            ATTR_LOCATION_NAME: "Studio",
            ATTR_GPS_ACCURACY: 4,
            ATTR_BATTERY_LEVEL: 65,
            CONF_ATTRIBUTES: {"source": "tracker-options-form"},
            CONF_RESTORE: False,
            CONF_FORCE_UPDATE: True,
            CONF_EXCLUDE_FROM_RECORDER: False,
        },
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data[ATTR_LATITUDE] == 41.25
    assert entry.data[ATTR_LONGITUDE] == -74.75
    assert entry.data[ATTR_LOCATION_NAME] == "Studio"
    assert entry.data[CONF_ATTRIBUTES] == {"source": "tracker-options-form"}
    assert entry.data[CONF_RESTORE] is False
    assert entry.data[CONF_FORCE_UPDATE] is True
    assert entry.data[CONF_EXCLUDE_FROM_RECORDER] is False
    state = hass.states.get("device_tracker.configured_tracker")
    assert state is not None
    assert state.state == STATE_NOT_HOME
    assert state.attributes[ATTR_LOCATION_NAME] == "Studio"
    assert state.attributes[ATTR_LATITUDE] == 41.25
    assert state.attributes[ATTR_LONGITUDE] == -74.75
    assert state.attributes[ATTR_GPS_ACCURACY] == 4
    assert state.attributes[ATTR_BATTERY_LEVEL] == 65
    assert state.attributes["source"] == "tracker-options-form"


async def test_binary_sensor_options_flow_changes_live_entity(
    hass: HomeAssistant,
    config_entry_factory: ConfigEntryFactory,
) -> None:
    """Change binary state and attributes through the options workflow.

    Args:
        hass (HomeAssistant): Home Assistant instance that hosts the integration.
        config_entry_factory (ConfigEntryFactory): Factory that creates the binary-sensor config entry.
    """
    entry = config_entry_factory(
        {
            CONF_ENTITY_PLATFORM: Platform.BINARY_SENSOR,
            CONF_VARIABLE_ID: "options_binary",
            CONF_NAME: "Options Binary",
            CONF_VALUE: "true",
            CONF_YAML_VARIABLE: False,
            "restore": False,
            "force_update": False,
        }
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"next_step_id": "change_binary_sensor_value"},
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={CONF_VALUE: "false", "attributes": {"source": "binary-options"}},
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "value_changed"
    state = hass.states.get("binary_sensor.options_binary")
    assert state is not None
    assert state.state == "off"
    assert state.attributes["source"] == "binary-options"


async def test_tracker_hides_only_core_tracking_type(
    hass: HomeAssistant, config_entry_factory: ConfigEntryFactory
) -> None:
    """Preserve a custom tracking_type on Core versions without this capability.

    Args:
        hass (HomeAssistant): Home Assistant instance hosting the tracker.
        config_entry_factory (ConfigEntryFactory): Factory that creates the tracker.
    """
    attributes = {"source": "lab"}
    if not hasattr(tracker_const, "ATTR_TRACKING_TYPE"):
        attributes["tracking_type"] = "custom"
    entry = config_entry_factory(
        {
            CONF_ENTITY_PLATFORM: Platform.DEVICE_TRACKER,
            CONF_VARIABLE_ID: "capability_tracker",
            CONF_RESTORE: True,
            ATTR_LATITUDE: 40.0,
            ATTR_LONGITUDE: -75.0,
            CONF_ATTRIBUTES: attributes,
        }
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    state = hass.states.get("device_tracker.capability_tracker")
    assert state is not None
    assert state.attributes["tracking_type"] == attributes.get("tracking_type", "position")
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "change_device_tracker_value"}
    )
    assert _suggestions(result)[CONF_ATTRIBUTES] == attributes


async def test_device_tracker_options_flow_changes_live_entity(
    hass: HomeAssistant,
    config_entry_factory: ConfigEntryFactory,
) -> None:
    """Change tracker coordinates and metadata through the options workflow.

    Args:
        hass (HomeAssistant): Home Assistant instance that hosts the integration.
        config_entry_factory (ConfigEntryFactory): Factory that creates the device-tracker config entry.
    """
    entry = config_entry_factory(
        {
            CONF_ENTITY_PLATFORM: Platform.DEVICE_TRACKER,
            CONF_VARIABLE_ID: "options_tracker",
            CONF_NAME: "Options Tracker",
            CONF_YAML_VARIABLE: False,
            ATTR_LATITUDE: 40.0,
            ATTR_LONGITUDE: -75.0,
            ATTR_GPS_ACCURACY: 10,
            ATTR_BATTERY_LEVEL: 80,
            "restore": False,
            "force_update": False,
        }
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"next_step_id": "change_device_tracker_value"},
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            ATTR_LATITUDE: 41.5,
            ATTR_LONGITUDE: -74.5,
            ATTR_GPS_ACCURACY: 6,
            ATTR_BATTERY_LEVEL: 72,
            "attributes": {"source": "tracker-options"},
        },
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "value_changed"
    state = hass.states.get("device_tracker.options_tracker")
    assert state is not None
    assert state.attributes[ATTR_LATITUDE] == 41.5
    assert state.attributes[ATTR_LONGITUDE] == -74.5
    assert state.attributes[ATTR_GPS_ACCURACY] == 6
    assert state.attributes[ATTR_BATTERY_LEVEL] == 72
    assert state.attributes["source"] == "tracker-options"


async def test_live_sensor_suggests_native_value_and_unit(
    hass: HomeAssistant, config_entry_factory: ConfigEntryFactory
) -> None:
    """Keep the original temperature when the display unit differs from the native unit.

    Args:
        hass (HomeAssistant): Home Assistant instance hosting the options flow.
        config_entry_factory (ConfigEntryFactory): Factory that creates a temperature entry.
    """
    entry = config_entry_factory(
        {
            CONF_ENTITY_PLATFORM: Platform.SENSOR,
            CONF_VARIABLE_ID: "native_temperature",
            CONF_YAML_VARIABLE: False,
            CONF_DEVICE_CLASS: SensorDeviceClass.TEMPERATURE,
            CONF_VALUE_TYPE: "number",
            CONF_VALUE: 68,
            CONF_UNIT_OF_MEASUREMENT: "°F",
        }
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    er.async_get(hass).async_update_entity_options(
        "sensor.native_temperature", Platform.SENSOR, {CONF_UNIT_OF_MEASUREMENT: "°C"}
    )
    await hass.async_block_till_done()
    state = hass.states.get("sensor.native_temperature")
    assert state is not None
    assert float(state.state) == 20
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(
        result["flow_id"], user_input={"next_step_id": "change_sensor_value"}
    )
    assert _suggestions(result)[CONF_VALUE] == "68"
    assert "°F" in str(result["description_placeholders"])
    result = await options.async_configure(
        result["flow_id"], user_input={CONF_ATTRIBUTES: {"keep": True}}
    )
    assert result["reason"] == "value_changed"
    state = hass.states.get("sensor.native_temperature")
    assert state is not None
    assert float(state.state) == 20
    assert state.attributes["keep"] is True


async def test_device_tracker_options_flow_sets_in_zones_state(
    hass: HomeAssistant,
    config_entry_factory: ConfigEntryFactory,
) -> None:
    """Set tracker state from zone membership through the options workflow.

    Args:
        hass (HomeAssistant): Home Assistant instance that hosts the integration.
        config_entry_factory (ConfigEntryFactory): Factory that creates the device-tracker config entry.
    """
    entity_id = "device_tracker.options_zone_tracker"
    zone_id = "zone.workshop"
    hass.states.async_set(
        zone_id,
        "zoning",
        {
            "friendly_name": "Workshop Zone",
            "latitude": 41.5,
            "longitude": -74.5,
            "radius": 100,
            "passive": False,
        },
    )
    entry = config_entry_factory(
        {
            CONF_ENTITY_PLATFORM: Platform.DEVICE_TRACKER,
            CONF_VARIABLE_ID: "options_zone_tracker",
            CONF_NAME: "Options Zone Tracker",
            CONF_YAML_VARIABLE: False,
            ATTR_LATITUDE: 41.5,
            ATTR_LONGITUDE: -74.5,
            "restore": False,
            "force_update": False,
        }
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # A zone derived from the initial coordinates must not pin later GPS fixes.
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes[ATTR_IN_ZONES] == [zone_id]
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(
        result["flow_id"], user_input={"next_step_id": "change_device_tracker_value"}
    )
    assert ATTR_IN_ZONES not in _suggestions(result)
    result = await options.async_configure(
        result["flow_id"], user_input={ATTR_LATITUDE: 40.0, ATTR_LONGITUDE: -75.0}
    )
    assert result["reason"] == "value_changed"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == STATE_NOT_HOME

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"next_step_id": "change_device_tracker_value"},
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            ATTR_LATITUDE: 40.0,
            ATTR_LONGITUDE: -75.0,
            ATTR_IN_ZONES: [zone_id],
        },
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "value_changed"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "Workshop Zone"
    assert state.attributes[ATTR_IN_ZONES] == [zone_id]


async def test_device_tracker_options_flow_clears_in_zones(
    hass: HomeAssistant,
    config_entry_factory: ConfigEntryFactory,
) -> None:
    """Clear explicit zone membership from the options workflow.

    Args:
        hass (HomeAssistant): Home Assistant instance that hosts the integration.
        config_entry_factory (ConfigEntryFactory): Factory that creates the device-tracker config entry.
    """
    entity_id = "device_tracker.options_clear_zones"
    zone_id = "zone.workshop"
    hass.states.async_set(
        zone_id,
        "zoning",
        {
            "friendly_name": "Workshop Zone",
            "latitude": 41.5,
            "longitude": -74.5,
            "radius": 100,
            "passive": False,
        },
    )
    entry = config_entry_factory(
        {
            CONF_ENTITY_PLATFORM: Platform.DEVICE_TRACKER,
            CONF_VARIABLE_ID: "options_clear_zones",
            CONF_YAML_VARIABLE: False,
            ATTR_LATITUDE: 40.0,
            ATTR_LONGITUDE: -75.0,
            "restore": False,
            "force_update": False,
        }
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    await hass.services.async_call(
        DOMAIN,
        SERVICE_UPDATE_DEVICE_TRACKER,
        {"entity_id": [entity_id], ATTR_IN_ZONES: [zone_id]},
        blocking=True,
    )
    zoned = hass.states.get(entity_id)
    assert zoned is not None
    assert zoned.state == "Workshop Zone"

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"next_step_id": "change_device_tracker_value"},
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            ATTR_LATITUDE: 40.0,
            ATTR_LONGITUDE: -75.0,
            ATTR_DELETE_IN_ZONES: True,
        },
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "value_changed"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state != "Workshop Zone"
    assert state.attributes.get(ATTR_IN_ZONES) == []


async def test_change_device_tracker_value_accepts_zero_coordinates(
    hass: HomeAssistant,
    config_entry_factory: ConfigEntryFactory,
) -> None:
    """Preserve zero latitude/longitude and zero battery/accuracy from options.

    Args:
        hass (HomeAssistant): Home Assistant instance that hosts the integration.
        config_entry_factory (ConfigEntryFactory): Factory that creates the device-tracker config entry.
    """
    entry = config_entry_factory(
        {
            CONF_ENTITY_PLATFORM: Platform.DEVICE_TRACKER,
            CONF_VARIABLE_ID: "zero_tracker",
            CONF_NAME: "Zero Tracker",
            CONF_YAML_VARIABLE: False,
            ATTR_LATITUDE: 40.0,
            ATTR_LONGITUDE: -75.0,
            ATTR_GPS_ACCURACY: 10,
            ATTR_BATTERY_LEVEL: 80,
            "restore": False,
            "force_update": False,
        }
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"next_step_id": "change_device_tracker_value"},
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            ATTR_LATITUDE: 0.0,
            ATTR_LONGITUDE: 0.0,
            ATTR_GPS_ACCURACY: 0,
            ATTR_BATTERY_LEVEL: 0,
            "attributes": {"source": "zero-options"},
        },
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "value_changed"
    state = hass.states.get("device_tracker.zero_tracker")
    assert state is not None
    assert state.attributes[ATTR_LATITUDE] == 0.0
    assert state.attributes[ATTR_LONGITUDE] == 0.0
    assert state.attributes[ATTR_GPS_ACCURACY] == 0
    assert state.attributes[ATTR_BATTERY_LEVEL] == 0
    assert state.attributes["source"] == "zero-options"


async def test_device_options_flow_updates_registry_metadata(
    hass: HomeAssistant,
    config_entry_factory: ConfigEntryFactory,
) -> None:
    """Persist device options and update the existing registry record.

    Args:
        hass (HomeAssistant): Home Assistant instance that hosts the integration.
        config_entry_factory (ConfigEntryFactory): Factory that creates the device config entry.
    """
    original_metadata = {
        "configuration_url": "https://example.com/original",
        "hw_version": "1",
        "manufacturer": "Original",
        "model": "Original Model",
        "model_id": "original-model",
        "serial_number": "original-serial",
        "sw_version": "1.0",
    }
    updated_metadata = {
        "configuration_url": "https://example.com/updated",
        "hw_version": "2",
        "manufacturer": "Updated",
        "model": "Updated Model",
        "model_id": "updated-model",
        "serial_number": "updated-serial",
        "sw_version": "2.0",
    }
    entry = config_entry_factory(
        {
            CONF_ENTITY_PLATFORM: CONF_DEVICE,
            CONF_NAME: "Options Hub",
            CONF_YAML_VARIABLE: False,
            **original_metadata,
        }
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    registry = dr.async_get(hass)
    original_device = _get_device_for_entry(registry, entry)
    assert original_device is not None
    assert {
        key: str(getattr(original_device, key)) for key in original_metadata
    } == original_metadata

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "device_options"
    schema = result["data_schema"]
    assert schema is not None
    assert schema({}) == original_metadata
    with patch("custom_components.variable.config_flow.update_device", return_value=False):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input=dict(updated_metadata)
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "update_failed"}
    assert {key: entry.data[key] for key in original_metadata} == original_metadata
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input=dict(updated_metadata)
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert {key: entry.data[key] for key in updated_metadata} == updated_metadata
    assert not entry.options
    assert hass.data[DOMAIN][entry.entry_id] == entry.data
    device = _get_device_for_entry(registry, entry)
    assert device is not None
    assert device.id == original_device.id
    assert {key: str(getattr(device, key)) for key in updated_metadata} == updated_metadata


async def test_device_options_invalid_url_preserves_entry_and_registry(
    hass: HomeAssistant,
    config_entry_factory: ConfigEntryFactory,
) -> None:
    """Keep device data unchanged when its options URL is invalid.

    Args:
        hass (HomeAssistant): Home Assistant instance that hosts the integration.
        config_entry_factory (ConfigEntryFactory): Factory that creates the device config entry.
    """
    entry = config_entry_factory(
        {
            CONF_ENTITY_PLATFORM: CONF_DEVICE,
            CONF_NAME: "Preserved Hub",
            CONF_YAML_VARIABLE: False,
            "manufacturer": "Original",
            "model": "Original Model",
            "configuration_url": "https://example.com/original",
        }
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    registry = dr.async_get(hass)
    original_device = _get_device_for_entry(registry, entry)
    assert original_device is not None
    original_data = dict(entry.data)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            "manufacturer": "Should Not Persist",
            "model": "Should Not Persist",
            "configuration_url": "not a URL",
        },
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "device_options"
    assert result["errors"] == {"base": "invalid_url"}
    assert dict(entry.data) == original_data
    current_device = _get_device_for_entry(registry, entry)
    assert current_device is not None
    assert current_device.id == original_device.id
    assert current_device.manufacturer == "Original"
    assert current_device.model == "Original Model"
    assert str(current_device.configuration_url) == "https://example.com/original"
