"""Menu-driven configuration and options flows for Variable entities."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import datetime
import logging
import re
from typing import Any
from weakref import WeakValueDictionary

from homeassistant.components import binary_sensor, sensor
from homeassistant.components.device_tracker import TrackerEntity
from homeassistant.components.device_tracker.const import ATTR_LOCATION_NAME, ATTR_SOURCE_TYPE
from homeassistant.components.sensor.const import DEVICE_CLASS_UNITS
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import (
    ATTR_BATTERY_LEVEL,
    ATTR_GPS_ACCURACY,
    ATTR_LATITUDE,
    ATTR_LONGITUDE,
    CONF_DEVICE,
    CONF_DEVICE_CLASS,
    CONF_DEVICE_ID,
    CONF_ENTITY_ID,
    CONF_ICON,
    CONF_NAME,
    CONF_UNIT_OF_MEASUREMENT,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    Platform,
)
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    config_validation as cv,
    entity_platform,
    entity_registry,
    selector,
)
from homeassistant.helpers.entity import Entity
import homeassistant.util.dt as dt_util
from iso4217 import Currency
import voluptuous as vol

from .const import (
    ATTR_ATTRIBUTES,
    ATTR_DELETE_IN_ZONES,
    ATTR_DELETE_LOCATION_NAME,
    ATTR_IN_ZONES,
    ATTR_REPLACE_ATTRIBUTES,
    ATTR_VALUE,
    CONF_ATTRIBUTES,
    CONF_CLEAR_DEVICE_ID,
    CONF_CONFIGURATION_URL,
    CONF_ENTITY_PLATFORM,
    CONF_EXCLUDE_FROM_RECORDER,
    CONF_FORCE_UPDATE,
    CONF_HW_VERSION,
    CONF_MANUFACTURER,
    CONF_MODEL,
    CONF_MODEL_ID,
    CONF_RESTORE,
    CONF_SERIAL_NUMBER,
    CONF_SW_VERSION,
    CONF_TZOFFSET,
    CONF_UPDATED,
    CONF_VALUE,
    CONF_VALUE_TYPE,
    CONF_VARIABLE_ID,
    CONF_YAML_PRESENT,
    CONF_YAML_VARIABLE,
    DEFAULT_EXCLUDE_FROM_RECORDER,
    DEFAULT_FORCE_UPDATE,
    DEFAULT_ICON,
    DEFAULT_RESTORE,
    DOMAIN,
    PLATFORMS,
    SELECT_NONE,
    SERVICE_UPDATE_BINARY_SENSOR,
    SERVICE_UPDATE_DEVICE_TRACKER,
    SERVICE_UPDATE_SENSOR,
)
from .device import update_device
from .helpers import async_update_variable_entry, is_valid_attribute_path, value_to_type


class _OptionalSelect(selector.SelectSelector):
    """Expose lowercase translation keys while accepting legacy form submissions."""

    def __call__(self, data: Any) -> Any:
        """Validate a choice, including the original unset value.

        Args:
            data (Any): Submitted selector value.

        Returns:
            Any: The validated selector value.
        """
        return super().__call__(SELECT_NONE if data == "None" else data)


def _normalize_sensor_device_class(
    device_class: sensor.SensorDeviceClass | str | None,
) -> sensor.SensorDeviceClass | None:
    """Normalize a sensor device class supplied as an enum, value, or name.

    Args:
        device_class (sensor.SensorDeviceClass | str | None): Device class enum or
            selector value to normalize.

    Returns:
        sensor.SensorDeviceClass | None: The matching sensor device class, or
            ``None`` when it is absent or invalid.
    """
    if isinstance(device_class, sensor.SensorDeviceClass):
        return device_class
    if not isinstance(device_class, str) or device_class.lower() == "none":
        return None
    return next(
        (
            member
            for member in sensor.SensorDeviceClass
            if device_class in (member.value, member.name)
        ),
        None,
    )


def _sensor_unit_options(
    device_class: sensor.SensorDeviceClass,
) -> list[selector.SelectOptionDict]:
    """Build unit selector options for a normalized sensor device class.

    Args:
        device_class (sensor.SensorDeviceClass): Normalized sensor device class that
            determines valid units.

    Returns:
        list[selector.SelectOptionDict]: Selector options for units supported by the device class.
    """
    if device_class == sensor.SensorDeviceClass.MONETARY:
        return [
            selector.SelectOptionDict(
                label=f"{currency.currency_name} [{currency.code}]",
                value=str(currency.code),
            )
            for currency in Currency
            if currency.code not in ["XTS", "XXX"]
        ]
    units = (
        unit
        for unit in DEVICE_CLASS_UNITS.get(device_class, set())
        if unit is not None and unit != "None"
    )
    return [
        selector.SelectOptionDict(label=str(unit), value=str(unit))
        for unit in sorted(units, key=str)
    ]


def _sensor_data(data: Mapping[str, Any]) -> dict[str, Any]:
    """Discard unset fields while preserving IDs and names that happen to be 'None'.

    Args:
        data (Mapping[str, Any]): Sensor settings from either configuration flow.

    Returns:
        dict[str, Any]: Settings ready to persist.
    """
    optional = (CONF_DEVICE_CLASS, sensor.CONF_STATE_CLASS, CONF_UNIT_OF_MEASUREMENT, CONF_VALUE)
    return {
        key: value
        for key, value in data.items()
        if value is not None
        and not (key in optional and isinstance(value, str) and value.lower() == "none")
    }


def _sensor_details_schema(
    hass: HomeAssistant,
    settings: dict[str, Any],
    previous: Mapping[str, Any] | None = None,
) -> vol.Schema:
    """Build matching initial-value fields for creating and editing a sensor.

    Args:
        hass (HomeAssistant): Home Assistant instance providing the local time zone.
        settings (dict[str, Any]): First-page input to update with the inferred value type.
        previous (Mapping[str, Any] | None): Saved settings when editing a sensor.

    Returns:
        vol.Schema: Compatible value, state class and unit fields.
    """
    device_class = _normalize_sensor_device_class(settings.get(CONF_DEVICE_CLASS))
    defaults: Mapping[str, Any] = {}
    if previous and _normalize_sensor_device_class(previous.get(CONF_DEVICE_CLASS)) == device_class:
        defaults = previous
    value = defaults.get(CONF_VALUE)
    initial = str(value) if value is not None else vol.UNDEFINED
    fields: dict[vol.Optional, Any] = {}
    if device_class == sensor.SensorDeviceClass.TIMESTAMP:
        value_type = "datetime"
        try:
            timestamp = value_to_type(value, value_type)
        except ValueError:
            # Leave invalid legacy timestamps editable instead of failing to open the form.
            timestamp = None
        if isinstance(timestamp, datetime.datetime):
            initial = timestamp.strftime("%Y-%m-%d %H:%M:%S")
            offset = timestamp.strftime("%z")
        else:
            initial = vol.UNDEFINED
            offset = datetime.datetime.now(dt_util.get_time_zone(hass.config.time_zone)).strftime(
                "%z"
            )
        fields[vol.Optional(CONF_VALUE, default=initial)] = selector.DateTimeSelector()
        fields[vol.Optional(CONF_TZOFFSET, default=offset or "+0000")] = selector.TextSelector()
    elif device_class == sensor.SensorDeviceClass.DATE:
        value_type = "date"
        fields[vol.Optional(CONF_VALUE, default=initial)] = selector.DateSelector()
    else:
        value_type = "string" if device_class is None else "number"
        fields[vol.Optional(CONF_VALUE, default=initial)] = selector.TextSelector()
    settings[CONF_VALUE_TYPE] = value_type
    fields[vol.Optional(CONF_ATTRIBUTES)] = selector.ObjectSelector()

    classes = (
        list(sensor.SensorStateClass)
        if device_class is None
        else sorted(sensor.DEVICE_CLASS_STATE_CLASSES.get(device_class, set()), key=str)
    )
    state_classes = [
        selector.SelectOptionDict(label=member.name, value=member.value) for member in classes
    ]
    units = _sensor_unit_options(device_class) if device_class else []
    for key, options, translation in (
        (sensor.CONF_STATE_CLASS, state_classes, "state_class"),
        (CONF_UNIT_OF_MEASUREMENT, units, "unit"),
    ):
        if not options:
            if previous is not None:
                settings[key] = None
            continue
        default = defaults.get(key) if previous is not None else vol.UNDEFINED
        if default is None or default == "None":
            default = SELECT_NONE
        fields[vol.Optional(key, default=default)] = _OptionalSelect(
            selector.SelectSelectorConfig(
                options=[selector.SelectOptionDict(label="None", value=SELECT_NONE), *options],
                translation_key=translation,
                mode=selector.SelectSelectorMode.DROPDOWN,
            )
        )
    return vol.Schema(fields)


def _sensor_input(user_input: dict[str, Any], value_type: str | None) -> Any:
    """Combine the submitted timestamp and optional time zone offset.

    Args:
        user_input (dict[str, Any]): Original form values.
        value_type (str | None): Expected sensor value type.

    Returns:
        Any: Raw sensor input, with an offset for naive timestamp strings.
    """
    value = user_input.get(CONF_VALUE)
    if value_type != "datetime" or not isinstance(value, str) or not value:
        return value
    if re.search(r"(?:Z|[+-]\d{2}:?\d{2})$", value):
        return value
    offset = str(user_input.get(CONF_TZOFFSET, "")).strip()
    if not re.fullmatch(r"[+-]?\d{2}:?\d{2}", offset):
        offset = "+0000"
    elif offset[0].isdigit():
        offset = "+" + offset
    return value + offset


def _check_attributes(
    user_input: dict[str, Any] | None, errors: dict[str, str], *, live: bool = False
) -> None:
    """Check editor input before saving settings or dispatching a live action.

    Args:
        user_input (dict[str, Any] | None): Original form values, if submitted.
        errors (dict[str, str]): Field errors to populate.
        live (bool): Whether the action will interpret bracket paths.
    """
    if user_input is None or CONF_ATTRIBUTES not in user_input:
        return
    attributes = user_input[CONF_ATTRIBUTES]
    if not isinstance(attributes, dict) or any(
        not isinstance(key, str) or not key or (live and not is_valid_attribute_path(key))
        for key in attributes
    ):
        errors[CONF_ATTRIBUTES] = "invalid_attributes"


def _display_name(data: Mapping[str, Any]) -> str:
    """Identify a variable without repeating its ID when it has no separate name.

    Args:
        data (Mapping[str, Any]): Configuration for the current variable.

    Returns:
        str: Display name and ID, or just the ID.
    """
    variable_id = str(data.get(CONF_VARIABLE_ID, ""))
    name = data.get(CONF_NAME)
    return f"{name} ({variable_id})" if name and name != variable_id else variable_id


_LOGGER = logging.getLogger(__name__)

COMPONENT_CONFIG_URL = "https://github.com/Wibias/hass-variables"

# Note the input displayed to the user will be translated. See the
# translations/<lang>.json file. See here for further information:
# https://developers.home-assistant.io/docs/config_entries_config_flow_handler/#translations

SENSOR_CLASS_SELECTOR = _OptionalSelect(
    selector.SelectSelectorConfig(
        options=[
            SELECT_NONE,
            *(
                cls.value
                for cls in sensor.SensorDeviceClass
                if cls != sensor.SensorDeviceClass.ENUM
            ),
        ],
        translation_key="sensor_device_class",
        mode=selector.SelectSelectorMode.DROPDOWN,
        sort=True,
    )
)

BINARY_CLASS_SELECTOR = _OptionalSelect(
    selector.SelectSelectorConfig(
        options=[SELECT_NONE, *(cls.value for cls in binary_sensor.BinarySensorDeviceClass)],
        translation_key="binary_sensor_device_class",
        mode=selector.SelectSelectorMode.DROPDOWN,
        sort=True,
    )
)

ADD_SENSOR_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_VARIABLE_ID): cv.string,
        vol.Optional(CONF_NAME): cv.string,
        vol.Optional(CONF_ICON, default=DEFAULT_ICON): selector.IconSelector(
            selector.IconSelectorConfig()
        ),
        vol.Optional(CONF_DEVICE_CLASS): SENSOR_CLASS_SELECTOR,
        vol.Optional(CONF_DEVICE_ID): selector.DeviceSelector(selector.DeviceSelectorConfig()),
        vol.Optional(CONF_RESTORE, default=DEFAULT_RESTORE): selector.BooleanSelector(
            selector.BooleanSelectorConfig()
        ),
        vol.Optional(CONF_FORCE_UPDATE, default=DEFAULT_FORCE_UPDATE): selector.BooleanSelector(
            selector.BooleanSelectorConfig()
        ),
        vol.Optional(
            CONF_EXCLUDE_FROM_RECORDER, default=DEFAULT_EXCLUDE_FROM_RECORDER
        ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
    }
)

BINARY_VALUE_SELECTOR = _OptionalSelect(
    selector.SelectSelectorConfig(
        options=[SELECT_NONE, "true", "false"],
        translation_key="boolean_options",
        mode=selector.SelectSelectorMode.LIST,
    )
)

TRACKER_POSITION_FIELDS = {
    vol.Required(ATTR_LATITUDE): selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=-90,
            max=90,
            step="any",
            unit_of_measurement="°",
            mode=selector.NumberSelectorMode.BOX,
        )
    ),
    vol.Required(ATTR_LONGITUDE): selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=-180,
            max=180,
            step="any",
            unit_of_measurement="°",
            mode=selector.NumberSelectorMode.BOX,
        )
    ),
    vol.Optional(ATTR_LOCATION_NAME): cv.string,
}
TRACKER_DETAIL_FIELDS = {
    vol.Optional(ATTR_GPS_ACCURACY): selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=0,
            max=1000000,
            step=1,
            unit_of_measurement="m",
            mode=selector.NumberSelectorMode.BOX,
        )
    ),
    vol.Optional(ATTR_BATTERY_LEVEL): selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=0,
            max=100,
            step=1,
            unit_of_measurement="%",
            mode=selector.NumberSelectorMode.BOX,
        )
    ),
}

ADD_BINARY_SENSOR_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_VARIABLE_ID): cv.string,
        vol.Optional(CONF_NAME): cv.string,
        vol.Optional(CONF_ICON, default=DEFAULT_ICON): selector.IconSelector(
            selector.IconSelectorConfig()
        ),
        vol.Optional(CONF_VALUE, default=SELECT_NONE): BINARY_VALUE_SELECTOR,
        vol.Optional(CONF_ATTRIBUTES): selector.ObjectSelector(selector.ObjectSelectorConfig()),
        vol.Optional(CONF_DEVICE_CLASS): BINARY_CLASS_SELECTOR,
        vol.Optional(CONF_DEVICE_ID): selector.DeviceSelector(selector.DeviceSelectorConfig()),
        vol.Optional(CONF_RESTORE, default=DEFAULT_RESTORE): selector.BooleanSelector(
            selector.BooleanSelectorConfig()
        ),
        vol.Optional(CONF_FORCE_UPDATE, default=DEFAULT_FORCE_UPDATE): selector.BooleanSelector(
            selector.BooleanSelectorConfig()
        ),
        vol.Optional(
            CONF_EXCLUDE_FROM_RECORDER, default=DEFAULT_EXCLUDE_FROM_RECORDER
        ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
    }
)

ADD_DEVICE_TRACKER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_VARIABLE_ID): cv.string,
        vol.Optional(CONF_NAME): cv.string,
        vol.Optional(CONF_ICON, default=DEFAULT_ICON): selector.IconSelector(
            selector.IconSelectorConfig()
        ),
        **TRACKER_POSITION_FIELDS,
        **TRACKER_DETAIL_FIELDS,
        vol.Optional(CONF_ATTRIBUTES): selector.ObjectSelector(selector.ObjectSelectorConfig()),
        vol.Optional(CONF_DEVICE_ID): selector.DeviceSelector(selector.DeviceSelectorConfig()),
        vol.Optional(CONF_RESTORE, default=DEFAULT_RESTORE): selector.BooleanSelector(
            selector.BooleanSelectorConfig()
        ),
        vol.Optional(CONF_FORCE_UPDATE, default=DEFAULT_FORCE_UPDATE): selector.BooleanSelector(
            selector.BooleanSelectorConfig()
        ),
        vol.Optional(
            CONF_EXCLUDE_FROM_RECORDER, default=DEFAULT_EXCLUDE_FROM_RECORDER
        ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
    }
)

ADD_DEVICE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_NAME): cv.string,
        vol.Optional(CONF_CONFIGURATION_URL): cv.string,
        vol.Optional(CONF_MANUFACTURER): cv.string,
        vol.Optional(CONF_HW_VERSION): cv.string,
        vol.Optional(CONF_MODEL): cv.string,
        vol.Optional(CONF_MODEL_ID): cv.string,
        vol.Optional(CONF_SERIAL_NUMBER): cv.string,
        vol.Optional(CONF_SW_VERSION): cv.string,
    }
)


async def validate_sensor_input(hass: HomeAssistant, data: dict) -> dict[str, str]:
    """Derive a config-entry title from submitted Variable fields.

    Args:
        hass (HomeAssistant): Home Assistant instance hosting the configuration flow.
        data (dict): Submitted sensor configuration fields.

    Returns:
        dict[str, str]: Config-entry metadata containing the derived title.
    """
    title = data.get(CONF_NAME) or data.get(CONF_VARIABLE_ID, "")
    return {"title": title if isinstance(title, str) else ""}


class VariableConfigFlow(ConfigFlow, domain=DOMAIN):
    """Create Variable config entries through menu-driven forms."""

    VERSION = 1
    # Connection classes in homeassistant/config_entries.py are now deprecated

    async def async_step_user(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Show the initial configuration-flow menu.

        Args:
            user_input (dict | None): Submitted data for the initial step, if any.

        Returns:
            ConfigFlowResult: The menu result for selecting a Variable helper type.
        """
        platforms_w_device: list = [*PLATFORMS, CONF_DEVICE]
        return self.async_show_menu(
            step_id="user",
            menu_options=["add_" + p for p in platforms_w_device],
        )

    async def async_step_add_sensor(
        self,
        user_input: dict | None = None,
        errors: dict | None = None,
        yaml_variable: bool = False,
    ) -> ConfigFlowResult:
        """Collect initial sensor settings and advance to typed details.

        Args:
            user_input (dict | None): Submitted sensor configuration fields, if any.
            errors (dict | None): Validation errors keyed by form field.
            yaml_variable (bool): Whether this flow imports a YAML-defined variable.

        Returns:
            ConfigFlowResult: The second sensor page after submission, or the first-page form.
        """
        errors = {} if errors is None else errors
        if user_input is not None:
            user_input.update({CONF_ENTITY_PLATFORM: Platform.SENSOR})
            user_input.update({CONF_YAML_VARIABLE: yaml_variable})
            if yaml_variable:
                user_input.update({CONF_YAML_PRESENT: True})
            _LOGGER.debug("[New Sensor Variable] page_1_input: %s", user_input)
            self.add_sensor_input = user_input
            return await self.async_step_sensor_page_2()

        # Show the form again, including any errors found with the input.
        return self.async_show_form(
            step_id="add_sensor",
            data_schema=ADD_SENSOR_SCHEMA,
            errors=errors,
            description_placeholders={
                "component_config_url": COMPONENT_CONFIG_URL,
            },
        )

    async def async_step_sensor_page_2(
        self, user_input: dict | None = None, errors: dict | None = None
    ) -> ConfigFlowResult:
        """Validate typed sensor settings and create a config entry.

        Args:
            user_input (dict | None): Submitted value and attribute fields, if any.
            errors (dict | None): Validation errors keyed by form field.

        Returns:
            ConfigFlowResult: A created sensor entry or the second-page form.
        """
        errors = {} if errors is None else errors
        if user_input is not None or self.add_sensor_input.get(CONF_YAML_VARIABLE) is True:
            _LOGGER.debug("[New Sensor Page 2] page_1_input: %s", self.add_sensor_input)
            _LOGGER.debug("[New Sensor Page 2] page_2_input: %s", user_input)

            if self.add_sensor_input.get(CONF_YAML_VARIABLE) is True:
                user_input = {}
                user_input.update({CONF_VALUE: self.add_sensor_input.get(CONF_VALUE)})
                yaml_value_type = self.yaml_import_get_value_type()
                self.add_sensor_input.update({CONF_VALUE_TYPE: yaml_value_type})
            # normalize user_input to dict to make .get/.update safe for type checkers
            user_input = user_input or {}
            if not self.add_sensor_input.get(CONF_YAML_VARIABLE):
                _check_attributes(user_input, errors)
            val = _sensor_input(user_input, self.add_sensor_input.get(CONF_VALUE_TYPE))
            _LOGGER.debug("[New Sensor Page 2] val: %s", val)
            try:
                newval = value_to_type(
                    val,
                    self.add_sensor_input.get(CONF_VALUE_TYPE),
                )
            except ValueError:
                errors[CONF_VALUE] = "invalid_value_type"
                if self.add_sensor_input.get(CONF_YAML_VARIABLE) is True:
                    _LOGGER.error(
                        "The value is incompatible with the selected device class; "
                        "setting it to None"
                    )
                    self.add_sensor_input[CONF_VALUE] = None
                    user_input.update({CONF_VALUE: None})
            else:
                if not errors:
                    user_input.update({CONF_VALUE: newval})

            if not errors or self.add_sensor_input.get(CONF_YAML_VARIABLE) is True:
                data = _sensor_data({**user_input, **self.add_sensor_input})
                info = await validate_sensor_input(self.hass, data)
                return self.async_create_entry(title=info.get("title", ""), data=data)

        sensor_page_2_schema = self.build_add_sensor_page_2()

        disp_name = _display_name(self.add_sensor_input)
        # Show the form again, including any errors found with the input.
        return self.async_show_form(
            step_id="sensor_page_2",
            data_schema=self.add_suggested_values_to_schema(sensor_page_2_schema, user_input),
            errors=errors,
            description_placeholders={
                "device_class": str(self.add_sensor_input.get(CONF_DEVICE_CLASS, "None")),
                "disp_name": str(disp_name),
                "value_type": str(self.add_sensor_input.get(CONF_VALUE_TYPE, "None")),
            },
        )

    def yaml_import_get_value_type(self) -> str | None:
        """Return the value type inferred from imported YAML attributes.

        Returns:
            str | None: The matching Variable value type, or ``None`` without a device class.
        """
        if self.add_sensor_input.get(CONF_ATTRIBUTES, {}).get(CONF_DEVICE_CLASS) is None:
            return None
        if (
            self.add_sensor_input.get(CONF_ATTRIBUTES, {}).get(CONF_DEVICE_CLASS)
            == sensor.SensorDeviceClass.DATE
        ):
            return "date"
        if (
            self.add_sensor_input.get(CONF_ATTRIBUTES, {}).get(CONF_DEVICE_CLASS)
            == sensor.SensorDeviceClass.TIMESTAMP
        ):
            return "datetime"
        if self.add_sensor_input.get(CONF_ATTRIBUTES, {}).get(CONF_DEVICE_CLASS) in (
            sensor.SensorDeviceClass.MONETARY,
            sensor.SensorDeviceClass.ENUM,
        ):
            return "string"
        return "number"

    def build_add_sensor_page_2(self) -> vol.Schema:
        """Build the schema for the second sensor configuration page.

        Returns:
            vol.Schema: Schema containing the fields compatible with the selected device class.
        """
        return _sensor_details_schema(self.hass, self.add_sensor_input)

    async def async_step_add_binary_sensor(
        self,
        user_input: dict | None = None,
        errors: dict | None = None,
        yaml_variable: bool = False,
    ) -> ConfigFlowResult:
        """Create a binary-sensor entry or display its configuration form.

        Args:
            user_input (dict | None): Submitted binary-sensor configuration fields, if any.
            errors (dict | None): Validation errors keyed by form field.
            yaml_variable (bool): Whether this flow imports a YAML-defined variable.

        Returns:
            ConfigFlowResult: A created binary-sensor entry, or its configuration form.
        """
        errors = {} if errors is None else errors
        _check_attributes(user_input, errors)
        if user_input is not None and not errors:
            user_input.update({CONF_ENTITY_PLATFORM: Platform.BINARY_SENSOR})
            user_input.update({CONF_YAML_VARIABLE: yaml_variable})
            if yaml_variable:
                user_input.update({CONF_YAML_PRESENT: True})
            info = await validate_sensor_input(self.hass, user_input)
            _LOGGER.debug("[New Binary Sensor] updated user_input: %s", user_input)
            return self.async_create_entry(
                title=info.get("title", ""), data=_sensor_data(user_input)
            )

        # Show the form again, including any errors found with the input.
        return self.async_show_form(
            step_id="add_binary_sensor",
            data_schema=self.add_suggested_values_to_schema(ADD_BINARY_SENSOR_SCHEMA, user_input),
            errors=errors,
            description_placeholders={
                "component_config_url": COMPONENT_CONFIG_URL,
            },
        )

    async def async_step_add_device_tracker(
        self,
        user_input: dict | None = None,
        errors: dict | None = None,
        yaml_variable: bool = False,
    ) -> ConfigFlowResult:
        """Create a device-tracker entry or display its configuration form.

        Args:
            user_input (dict | None): Submitted device-tracker configuration fields, if any.
            errors (dict | None): Validation errors keyed by form field.
            yaml_variable (bool): Whether this flow imports a YAML-defined variable.

        Returns:
            ConfigFlowResult: A created device-tracker entry, or its configuration form.
        """
        errors = {} if errors is None else errors
        _check_attributes(user_input, errors)
        if user_input is not None and not errors:
            user_input.update({CONF_ENTITY_PLATFORM: Platform.DEVICE_TRACKER})
            user_input.update({CONF_YAML_VARIABLE: yaml_variable})
            if yaml_variable:
                user_input.update({CONF_YAML_PRESENT: True})
            info = await validate_sensor_input(self.hass, user_input)
            _LOGGER.debug("[New Device Tracker] updated user_input: %s", user_input)
            return self.async_create_entry(title=info.get("title", ""), data=user_input)

        # Show the form again, including any errors found with the input.
        return self.async_show_form(
            step_id="add_device_tracker",
            data_schema=self.add_suggested_values_to_schema(ADD_DEVICE_TRACKER_SCHEMA, user_input),
            errors=errors,
            description_placeholders={
                "component_config_url": COMPONENT_CONFIG_URL,
            },
        )

    async def async_step_add_device(
        self,
        user_input: dict | None = None,
        errors: dict | None = None,
        yaml_variable: bool = False,
    ) -> ConfigFlowResult:
        """Create a virtual-device entry or display its configuration form.

        Args:
            user_input (dict | None): Submitted device configuration fields, if any.
            errors (dict | None): Validation errors keyed by form field.
            yaml_variable (bool): Whether this flow imports a YAML-defined variable.

        Returns:
            ConfigFlowResult: A created virtual-device entry or its configuration form.
        """
        errors = {} if errors is None else errors
        if user_input is not None:
            try:
                user_input.update({CONF_ENTITY_PLATFORM: CONF_DEVICE})
                user_input.update({CONF_YAML_VARIABLE: yaml_variable})

                # Cannot use cv.url validation in the schema itself so apply
                # extra validation here
                if user_input.get(CONF_CONFIGURATION_URL, None):
                    cv.url(user_input.get(CONF_CONFIGURATION_URL))
                info = await validate_sensor_input(self.hass, user_input)
                _LOGGER.debug("[New Device] updated user_input: %s", user_input)
                return self.async_create_entry(title=info.get("title", ""), data=user_input)
            except vol.Invalid:
                errors["base"] = "invalid_url"

        # Show the form again, including any errors found with the input.
        return self.async_show_form(
            step_id="add_device",
            data_schema=self.add_suggested_values_to_schema(ADD_DEVICE_SCHEMA, user_input),
            errors=errors,
            description_placeholders={
                "component_config_url": COMPONENT_CONFIG_URL,
            },
        )

    # this is run to import the configuration.yaml parameters\
    async def async_step_import(self, import_config: dict | None = None) -> ConfigFlowResult:
        """Create a YAML-backed sensor config entry.

        Args:
            import_config (dict | None): YAML-derived configuration fields, if any.

        Returns:
            ConfigFlowResult: A sensor creation result populated from YAML fields.
        """
        return await self.async_step_add_sensor(user_input=import_config, yaml_variable=True)

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> OptionsFlow:
        """Create the handler for an existing Variable entry's options.

        Args:
            config_entry (ConfigEntry): Config entry whose options are being managed.

        Returns:
            OptionsFlow: Handler for the entry's value updates and configuration changes.
        """
        return VariableOptionsFlowHandler()


class VariableOptionsFlowHandler(OptionsFlow):
    """Manage value updates and configuration changes for a Variable entry."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Route an entry to its supported options flow.

        Args:
            user_input (dict[str, Any] | None): Submitted data for the initial options step, if any.

        Returns:
            ConfigFlowResult: An options menu, a device form, or a YAML/unsupported-entry abort.
        """
        if self.config_entry.data.get(CONF_YAML_VARIABLE):
            _LOGGER.debug("[YAML] No Options for YAML Created Variables")
            return self.async_abort(reason="yaml_variable")

        if self.config_entry.data.get(CONF_ENTITY_PLATFORM) in PLATFORMS:
            platform = str(self.config_entry.data.get(CONF_ENTITY_PLATFORM, ""))
            change_value = "change_" + platform + "_value"
            change_options = platform + "_options"
            return self.async_show_menu(
                step_id="init",
                menu_options=[change_value, change_options],
            )
        if self.config_entry.data.get(CONF_ENTITY_PLATFORM) == CONF_DEVICE:
            return await self.async_step_device_options()
        return self.async_abort(reason="unknown")

    async def async_step_change_sensor_value(
        self, user_input: dict[str, Any] | None = None, errors: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Apply sensor updates through its entity service or display its value form.

        Args:
            user_input (dict[str, Any] | None): Submitted sensor value and attributes, if any.
            errors (dict[str, Any] | None): Validation errors keyed by form field.

        Returns:
            ConfigFlowResult: An update-confirmation or missing-entity abort, or the value form.
        """
        return await self._async_change_value(Platform.SENSOR, user_input, errors)

    async def async_step_change_binary_sensor_value(
        self, user_input: dict[str, Any] | None = None, errors: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Apply binary-sensor updates through its entity service or display its value form.

        Args:
            user_input (dict[str, Any] | None): Submitted binary state and attributes.
            errors (dict[str, Any] | None): Validation errors keyed by form field.

        Returns:
            ConfigFlowResult: An update-confirmation or missing-entity abort, or the value form.
        """
        return await self._async_change_value(Platform.BINARY_SENSOR, user_input, errors)

    async def async_step_change_device_tracker_value(
        self, user_input: dict[str, Any] | None = None, errors: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Apply tracker updates through its entity service or display its value form.

        Args:
            user_input (dict[str, Any] | None): Submitted position and attributes.
            errors (dict[str, Any] | None): Validation errors keyed by form field.

        Returns:
            ConfigFlowResult: An update-confirmation or missing-entity abort, or the value form.
        """
        return await self._async_change_value(Platform.DEVICE_TRACKER, user_input, errors)

    def _live_entity(self) -> Entity | None:
        """Find the loaded variable for this entry without retaining it across reloads.

        Returns:
            Entity | None: The loaded entity, or None after removal or unload.
        """
        entries = entity_registry.async_entries_for_config_entry(
            entity_registry.async_get(self.hass), self.config_entry.entry_id
        )
        if not entries:
            return None
        entity_id = entries[0].entity_id
        for platform in entity_platform.async_get_platforms(self.hass, DOMAIN):
            if (entity := platform.entities.get(entity_id)) is not None:
                return entity
        return None

    async def _async_change_value(
        self,
        platform: Platform,
        user_input: dict[str, Any] | None,
        errors: dict[str, str] | None,
    ) -> ConfigFlowResult:
        """Submit a live edit and keep the form open if validation or the action fails.

        Args:
            platform (Platform): Type of variable being edited.
            user_input (dict[str, Any] | None): Submitted values, if any.
            errors (dict[str, str] | None): Previously reported input errors.

        Returns:
            ConfigFlowResult: A confirmation, missing entity message, or editable form.
        """
        entity = self._live_entity()
        if (
            entity is None
            or (state := self.hass.states.get(entity.entity_id)) is None
            or state.state == STATE_UNAVAILABLE
        ):
            return self.async_abort(reason="entity_not_found")

        # user_input can be None; normalize to an empty dict for safe .get()/.update()
        values = user_input or {}
        errors = {} if errors is None else errors
        if values:
            _check_attributes(values, errors, live=True)
            data = self._live_action_data(platform, state.entity_id, values, errors)
            if not errors:
                service = {
                    Platform.SENSOR: SERVICE_UPDATE_SENSOR,
                    Platform.BINARY_SENSOR: SERVICE_UPDATE_BINARY_SENSOR,
                    Platform.DEVICE_TRACKER: SERVICE_UPDATE_DEVICE_TRACKER,
                }[platform]
                try:
                    await self.hass.services.async_call(
                        DOMAIN, service, service_data=data, blocking=True
                    )
                except (HomeAssistantError, vol.Invalid, ValueError) as err:
                    _LOGGER.warning("Unable to update %s: %s", state.entity_id, err)
                    errors["base"] = "update_failed"
                else:
                    return self.async_abort(reason="value_changed")

        config = self.config_entry.data
        placeholders = {"disp_name": _display_name(config)}
        attributes = dict(entity.extra_state_attributes or {})
        if isinstance(entity, sensor.SensorEntity):
            schema, suggestions = self._sensor_value_form(entity)
            placeholders["device_class"] = str(config.get(CONF_DEVICE_CLASS, "None"))
            placeholders["value_type"] = str(config.get(CONF_VALUE_TYPE, "string"))
            if entity.native_unit_of_measurement:
                placeholders["disp_name"] += f" ({entity.native_unit_of_measurement})"
        elif isinstance(entity, TrackerEntity):
            schema, suggestions = self._tracker_value_form(entity, state)
            placeholders["dt_state"] = state.state
            # The tracking type is published only on newer HA versions.
            for key in (
                ATTR_SOURCE_TYPE,
                ATTR_LOCATION_NAME,
                ATTR_BATTERY_LEVEL,
                *(entity.capability_attributes or ()),
            ):
                attributes.pop(key, None)
        else:
            schema = vol.Schema({vol.Optional(CONF_VALUE): BINARY_VALUE_SELECTOR})
            suggestions = {
                CONF_VALUE: {STATE_ON: "true", STATE_OFF: "false"}.get(state.state, SELECT_NONE)
            }

        schema = schema.extend({vol.Optional(CONF_ATTRIBUTES): selector.ObjectSelector()})
        if attributes:
            suggestions[CONF_ATTRIBUTES] = attributes
        suggestions.update(values)
        return self.async_show_form(
            step_id=f"change_{platform}_value",
            data_schema=self.add_suggested_values_to_schema(schema, suggestions),
            errors=errors,
            description_placeholders=placeholders,
        )

    def _live_action_data(
        self,
        platform: Platform,
        entity_id: str,
        values: dict[str, Any],
        errors: dict[str, str],
    ) -> dict[str, Any]:
        """Build the entity action payload without changing the editable values.

        Args:
            platform (Platform): Variable type.
            entity_id (str): Current entity identifier.
            values (dict[str, Any]): Submitted form fields.
            errors (dict[str, str]): Input errors to populate.

        Returns:
            dict[str, Any]: Action arguments for the explicitly submitted fields.
        """
        data: dict[str, Any] = {CONF_ENTITY_ID: [entity_id]}
        if CONF_ATTRIBUTES in values:
            data[ATTR_ATTRIBUTES] = values[CONF_ATTRIBUTES]
            data[ATTR_REPLACE_ATTRIBUTES] = True
        if platform == Platform.DEVICE_TRACKER:
            # Preserve zero coordinates/levels; truthy checks would drop them.
            for key in (
                ATTR_LATITUDE,
                ATTR_LONGITUDE,
                ATTR_GPS_ACCURACY,
                ATTR_BATTERY_LEVEL,
                ATTR_IN_ZONES,
            ):
                if values.get(key) is not None:
                    data[key] = values[key]
            for key in (ATTR_LOCATION_NAME, ATTR_DELETE_LOCATION_NAME, ATTR_DELETE_IN_ZONES):
                if values.get(key):
                    data[key] = values[key]
        elif CONF_VALUE in values:
            if platform == Platform.SENSOR:
                value_type = self.config_entry.data.get(CONF_VALUE_TYPE)
                value = _sensor_input(values, value_type)
                try:
                    value_to_type(value, value_type)
                except ValueError:
                    errors[CONF_VALUE] = "invalid_value_type"
                data[ATTR_VALUE] = value
            else:
                data[ATTR_VALUE] = values[CONF_VALUE]
        return data

    def _sensor_value_form(self, entity: sensor.SensorEntity) -> tuple[vol.Schema, dict[str, Any]]:
        """Suggest the native value consumed by the service, before display conversion.

        Args:
            entity (sensor.SensorEntity): Loaded variable sensor.

        Returns:
            tuple[vol.Schema, dict[str, Any]]: Typed fields and suggested values.
        """
        value = entity.native_value
        suggestions: dict[str, Any] = {}
        value_type = self.config_entry.data.get(CONF_VALUE_TYPE)
        if value_type == "datetime":
            schema = vol.Schema(
                {
                    vol.Optional(CONF_VALUE): selector.DateTimeSelector(),
                    vol.Optional(CONF_TZOFFSET): selector.TextSelector(),
                }
            )
            if isinstance(value, datetime.datetime):
                suggestions[CONF_VALUE] = value.strftime("%Y-%m-%d %H:%M:%S")
                suggestions[CONF_TZOFFSET] = value.strftime("%z") or "+0000"
            else:
                suggestions[CONF_TZOFFSET] = datetime.datetime.now(
                    dt_util.get_time_zone(self.hass.config.time_zone)
                ).strftime("%z")
        else:
            field = selector.DateSelector() if value_type == "date" else selector.TextSelector()
            schema = vol.Schema({vol.Optional(CONF_VALUE): field})
            if value is not None:
                suggestions[CONF_VALUE] = str(value)
        return schema, suggestions

    @staticmethod
    def _tracker_value_form(
        entity: TrackerEntity, state: State
    ) -> tuple[vol.Schema, dict[str, Any]]:
        """Suggest explicit zone overrides without pinning zones inferred from GPS.

        Args:
            entity (TrackerEntity): Loaded tracker with its optional manual override.
            state (State): Current state containing the position and tracker details.

        Returns:
            tuple[vol.Schema, dict[str, Any]]: Tracker fields and suggested values.
        """
        schema = vol.Schema(
            {
                **TRACKER_POSITION_FIELDS,
                vol.Optional(ATTR_DELETE_LOCATION_NAME): selector.BooleanSelector(),
                vol.Optional(ATTR_IN_ZONES): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="zone", multiple=True)
                ),
                vol.Optional(ATTR_DELETE_IN_ZONES): selector.BooleanSelector(),
                **TRACKER_DETAIL_FIELDS,
            }
        )
        suggestions = {
            key: state.attributes[key]
            for key in (
                ATTR_LATITUDE,
                ATTR_LONGITUDE,
                ATTR_LOCATION_NAME,
                ATTR_GPS_ACCURACY,
                ATTR_BATTERY_LEVEL,
            )
            if state.attributes.get(key) is not None
        }
        if entity.in_zones is not None:
            suggestions[ATTR_IN_ZONES] = entity.in_zones
        return schema, suggestions

    def _sensor_suggestions(self, user_input: dict[str, Any] | None) -> dict[str, Any]:
        """Use normalized selector defaults, keeping submitted values on a retry.

        Args:
            user_input (dict[str, Any] | None): Values from the sensor form, if submitted.

        Returns:
            dict[str, Any]: Submitted values or the saved custom attributes.
        """
        if user_input is not None:
            return user_input
        attributes = self.config_entry.data.get(CONF_ATTRIBUTES)
        return {CONF_ATTRIBUTES: attributes} if attributes else {}

    async def _async_save_settings(self, changes: dict[str, Any], errors: dict[str, str]) -> bool:
        """Save settings, keeping the editable input separate from the persisted data.

        Args:
            changes (dict[str, Any]): Submitted settings for the variable.
            errors (dict[str, str]): Form errors to populate when the reload fails.

        Returns:
            bool: Whether Home Assistant loaded the new settings.
        """
        locks: WeakValueDictionary[str, asyncio.Lock] = self.hass.data.setdefault(
            f"{DOMAIN}_settings_locks", WeakValueDictionary()
        )
        async with locks.setdefault(self.config_entry.entry_id, asyncio.Lock()):
            data = {**self.config_entry.data, **changes}
            if data.pop(CONF_CLEAR_DEVICE_ID, False):
                data.pop(CONF_DEVICE_ID, None)
            if data.get(CONF_ENTITY_PLATFORM) in (Platform.SENSOR, Platform.BINARY_SENSOR):
                data = _sensor_data(data)
            data[CONF_UPDATED] = True
            try:
                await async_update_variable_entry(self.hass, self.config_entry, data)
            except HomeAssistantError as err:
                _LOGGER.warning("Unable to apply variable settings: %s", err)
                errors["base"] = "reload_failed"
                return False
        return True

    async def async_step_sensor_options(
        self,
        user_input: dict[str, Any] | None = None,
        errors: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        """Collect first-page sensor options and advance to typed details.

        Args:
            user_input (dict[str, Any] | None): Submitted sensor option fields, if any.
            errors (dict[str, str] | None): Validation errors keyed by form field.

        Returns:
            ConfigFlowResult: The second sensor options page, or the first-page selector form.
        """
        errors = {} if errors is None else errors
        if user_input is not None:
            _LOGGER.debug("[Sensor Options Page 1] page_1_input: %s", user_input)
            self.sensor_options_page_1 = user_input
            return await self.async_step_sensor_options_page_2()

        sensor_options_page_1_schema = self.build_sensor_options_page_1()

        disp_name = _display_name(self.config_entry.data)

        return self.async_show_form(
            step_id="sensor_options",
            data_schema=sensor_options_page_1_schema,
            errors=errors,
            description_placeholders={
                "component_config_url": str(COMPONENT_CONFIG_URL),
                "disp_name": str(disp_name),
            },
        )

    def build_sensor_options_page_1(self) -> vol.Schema:
        """Build the schema for the first sensor options page.

        Returns:
            vol.Schema: Schema for selecting sensor options and device class.
        """
        sensor_options_page_1_schema = vol.Schema(
            {
                vol.Optional(
                    CONF_DEVICE_CLASS,
                    default=str(self.config_entry.data.get(CONF_DEVICE_CLASS)).lower(),
                ): SENSOR_CLASS_SELECTOR,
            }
        )

        if self.config_entry.data.get(CONF_DEVICE_ID, None):
            sensor_options_page_1_schema = sensor_options_page_1_schema.extend(
                {
                    vol.Optional(
                        CONF_DEVICE_ID,
                        default=self.config_entry.data.get(CONF_DEVICE_ID, None),
                    ): selector.DeviceSelector(selector.DeviceSelectorConfig()),
                    vol.Optional(
                        CONF_CLEAR_DEVICE_ID,
                    ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
                }
            )
        else:
            sensor_options_page_1_schema = sensor_options_page_1_schema.extend(
                {
                    vol.Optional(
                        CONF_DEVICE_ID,
                    ): selector.DeviceSelector(selector.DeviceSelectorConfig()),
                }
            )

        return sensor_options_page_1_schema.extend(
            {
                vol.Optional(
                    CONF_RESTORE,
                    default=self.config_entry.data.get(CONF_RESTORE, DEFAULT_RESTORE),
                ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
                vol.Optional(
                    CONF_FORCE_UPDATE,
                    default=self.config_entry.data.get(CONF_FORCE_UPDATE, DEFAULT_FORCE_UPDATE),
                ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
                vol.Optional(
                    CONF_EXCLUDE_FROM_RECORDER,
                    default=self.config_entry.data.get(
                        CONF_EXCLUDE_FROM_RECORDER, DEFAULT_EXCLUDE_FROM_RECORDER
                    ),
                ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
            }
        )

    async def async_step_sensor_options_page_2(
        self,
        user_input: dict[str, Any] | None = None,
        errors: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        """Persist typed sensor options and reload the entity.

        Args:
            user_input (dict[str, Any] | None): Submitted sensor value and attribute fields, if any.
            errors (dict[str, str] | None): Validation errors keyed by form field.

        Returns:
            ConfigFlowResult: An updated config entry, or the second sensor options form.
        """
        errors = {} if errors is None else errors
        if user_input is not None:
            _LOGGER.debug("[Sensor Options Page 2] user_input: %s", user_input)
            _check_attributes(user_input, errors)
            val = _sensor_input(user_input, self.sensor_options_page_1.get(CONF_VALUE_TYPE))
            try:
                newval = value_to_type(
                    val,
                    self.sensor_options_page_1.get(CONF_VALUE_TYPE),
                )
            except ValueError:
                errors[CONF_VALUE] = "invalid_value_type"
            else:
                changes = {**user_input, CONF_VALUE: newval, **self.sensor_options_page_1}
                if not errors and await self._async_save_settings(changes, errors):
                    return self.async_create_entry(title="", data={})

        sensor_options_page_2_schema = self.build_sensor_options_page_2()

        disp_name = _display_name(self.config_entry.data)

        return self.async_show_form(
            step_id="sensor_options_page_2",
            data_schema=self.add_suggested_values_to_schema(
                sensor_options_page_2_schema, self._sensor_suggestions(user_input)
            ),
            errors=errors,
            description_placeholders={
                "disp_name": str(disp_name),
                "value_type": str(self.sensor_options_page_1.get(CONF_VALUE_TYPE, "None")),
                "device_class": str(self.sensor_options_page_1.get(CONF_DEVICE_CLASS, "None")),
            },
        )

    def build_sensor_options_page_2(self) -> vol.Schema:
        """Build the schema for the second sensor options page.

        Returns:
            vol.Schema: Schema with values, attributes, and units for the selected class.
        """
        return _sensor_details_schema(self.hass, self.sensor_options_page_1, self.config_entry.data)

    async def async_step_binary_sensor_options(
        self,
        user_input: dict[str, Any] | None = None,
        errors: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        """Persist binary-sensor options and reload the entity.

        Args:
            user_input (dict[str, Any] | None): Submitted binary-sensor option fields, if any.
            errors (dict[str, str] | None): Validation errors keyed by form field.

        Returns:
            ConfigFlowResult: An updated config entry, or the binary-sensor options form.
        """
        errors = {} if errors is None else errors
        _check_attributes(user_input, errors)
        if (
            user_input is not None
            and not errors
            and await self._async_save_settings(user_input, errors)
        ):
            return self.async_create_entry(title="", data={})

        binary_sensor_options_schema = vol.Schema(
            {
                vol.Optional(
                    CONF_VALUE,
                    default=str(self.config_entry.data.get(CONF_VALUE)).lower(),
                ): BINARY_VALUE_SELECTOR,
                vol.Optional(CONF_ATTRIBUTES): selector.ObjectSelector(),
                vol.Optional(
                    CONF_DEVICE_CLASS,
                    default=str(self.config_entry.data.get(CONF_DEVICE_CLASS)).lower(),
                ): BINARY_CLASS_SELECTOR,
            }
        )

        if self.config_entry.data.get(CONF_DEVICE_ID, None):
            binary_sensor_options_schema = binary_sensor_options_schema.extend(
                {
                    vol.Optional(
                        CONF_DEVICE_ID,
                        default=self.config_entry.data.get(CONF_DEVICE_ID, None),
                    ): selector.DeviceSelector(selector.DeviceSelectorConfig()),
                    vol.Optional(
                        CONF_CLEAR_DEVICE_ID,
                    ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
                }
            )
        else:
            binary_sensor_options_schema = binary_sensor_options_schema.extend(
                {
                    vol.Optional(
                        CONF_DEVICE_ID,
                    ): selector.DeviceSelector(selector.DeviceSelectorConfig()),
                }
            )

        binary_sensor_options_schema = binary_sensor_options_schema.extend(
            {
                vol.Optional(
                    CONF_RESTORE,
                    default=self.config_entry.data.get(CONF_RESTORE, DEFAULT_RESTORE),
                ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
                vol.Optional(
                    CONF_FORCE_UPDATE,
                    default=self.config_entry.data.get(CONF_FORCE_UPDATE, DEFAULT_FORCE_UPDATE),
                ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
                vol.Optional(
                    CONF_EXCLUDE_FROM_RECORDER,
                    default=self.config_entry.data.get(
                        CONF_EXCLUDE_FROM_RECORDER, DEFAULT_EXCLUDE_FROM_RECORDER
                    ),
                ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
            }
        )

        disp_name = _display_name(self.config_entry.data)

        return self.async_show_form(
            step_id="binary_sensor_options",
            data_schema=self.add_suggested_values_to_schema(
                binary_sensor_options_schema, self._sensor_suggestions(user_input)
            ),
            errors=errors,
            description_placeholders={
                "component_config_url": str(COMPONENT_CONFIG_URL),
                "disp_name": str(disp_name),
            },
        )

    async def async_step_device_tracker_options(
        self,
        user_input: dict[str, Any] | None = None,
        errors: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        """Persist device-tracker options and reload the entity.

        Args:
            user_input (dict[str, Any] | None): Submitted device-tracker option fields, if any.
            errors (dict[str, str] | None): Validation errors keyed by form field.

        Returns:
            ConfigFlowResult: An updated config entry, or the device-tracker options form.
        """
        errors = {} if errors is None else errors
        _check_attributes(user_input, errors)
        if (
            user_input is not None
            and not errors
            and await self._async_save_settings(user_input, errors)
        ):
            return self.async_create_entry(title="", data={})

        device_tracker_options_schema = vol.Schema(
            {
                **TRACKER_POSITION_FIELDS,
                **TRACKER_DETAIL_FIELDS,
                vol.Optional(CONF_ATTRIBUTES): selector.ObjectSelector(),
            }
        )

        if self.config_entry.data.get(CONF_DEVICE_ID, None):
            device_tracker_options_schema = device_tracker_options_schema.extend(
                {
                    vol.Optional(
                        CONF_DEVICE_ID,
                        default=self.config_entry.data.get(CONF_DEVICE_ID, None),
                    ): selector.DeviceSelector(selector.DeviceSelectorConfig()),
                    vol.Optional(
                        CONF_CLEAR_DEVICE_ID,
                    ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
                }
            )
        else:
            device_tracker_options_schema = device_tracker_options_schema.extend(
                {
                    vol.Optional(
                        CONF_DEVICE_ID,
                    ): selector.DeviceSelector(selector.DeviceSelectorConfig()),
                }
            )

        device_tracker_options_schema = device_tracker_options_schema.extend(
            {
                vol.Optional(
                    CONF_RESTORE,
                    default=self.config_entry.data.get(CONF_RESTORE, DEFAULT_RESTORE),
                ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
                vol.Optional(
                    CONF_FORCE_UPDATE,
                    default=self.config_entry.data.get(CONF_FORCE_UPDATE, DEFAULT_FORCE_UPDATE),
                ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
                vol.Optional(
                    CONF_EXCLUDE_FROM_RECORDER,
                    default=self.config_entry.data.get(
                        CONF_EXCLUDE_FROM_RECORDER, DEFAULT_EXCLUDE_FROM_RECORDER
                    ),
                ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
            }
        )

        disp_name = _display_name(self.config_entry.data)

        return self.async_show_form(
            step_id="device_tracker_options",
            data_schema=self.add_suggested_values_to_schema(
                device_tracker_options_schema, user_input or self.config_entry.data
            ),
            errors=errors,
            description_placeholders={
                "component_config_url": str(COMPONENT_CONFIG_URL),
                "disp_name": str(disp_name),
            },
        )

    async def async_step_device_options(
        self,
        user_input: dict[str, Any] | None = None,
        errors: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        """Save virtual-device options after updating the registry successfully.

        Args:
            user_input (dict[str, Any] | None): Submitted device option fields, if any.
            errors (dict[str, str] | None): Validation errors keyed by form field.

        Returns:
            ConfigFlowResult: An updated config entry or the virtual-device options form.
        """
        errors = {} if errors is None else errors
        if user_input is not None:
            try:
                # Cannot use cv.url validation in the schema itself so apply
                # extra validation here
                if user_input.get(CONF_CONFIGURATION_URL, None):
                    cv.url(user_input.get(CONF_CONFIGURATION_URL))
                changes = {**self.config_entry.data, **user_input}
                updated = await update_device(self.hass, self.config_entry, changes)
            except vol.Invalid:
                errors["base"] = "invalid_url"
            except HomeAssistantError:
                _LOGGER.exception("Could not update the Variable device")
                errors["base"] = "update_failed"
            else:
                if updated:
                    self.hass.config_entries.async_update_entry(
                        self.config_entry, data=changes, options={}
                    )
                    self.hass.data[DOMAIN][self.config_entry.entry_id] = changes
                    return self.async_create_entry(title="", data={})
                errors["base"] = "update_failed"

        device_options_schema = vol.Schema({})

        options = [
            CONF_CONFIGURATION_URL,
            CONF_MANUFACTURER,
            CONF_HW_VERSION,
            CONF_MODEL,
            CONF_MODEL_ID,
            CONF_SERIAL_NUMBER,
            CONF_SW_VERSION,
        ]
        for option in options:
            if self.config_entry.data.get(option, None):
                device_options_schema = device_options_schema.extend(
                    {vol.Optional(option, default=self.config_entry.data.get(option)): cv.string}
                )
            else:
                device_options_schema = device_options_schema.extend(
                    {vol.Optional(option): cv.string}
                )
        return self.async_show_form(
            step_id="device_options",
            data_schema=self.add_suggested_values_to_schema(device_options_schema, user_input),
            errors=errors,
            description_placeholders={
                "component_config_url": str(COMPONENT_CONFIG_URL),
                "disp_name": str(self.config_entry.data.get(CONF_NAME)),
            },
        )
