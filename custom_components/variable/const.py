"""Constants for the Variable integration."""

from homeassistant.const import Platform

VERSION = "3.6.0"

PLATFORM_NAME = "Variables+History"
DOMAIN = "variable"

PLATFORMS: list[str] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.DEVICE_TRACKER,
]

# Defaults
DEFAULT_FORCE_UPDATE = False
DEFAULT_ICON = "mdi:variable"
DEFAULT_REPLACE_ATTRIBUTES = False
DEFAULT_RESTORE = True
DEFAULT_EXCLUDE_FROM_RECORDER = False
SELECT_NONE = "none"

CONF_ATTRIBUTES = "attributes"
CONF_ENTITY_PLATFORM = "entity_platform"
CONF_FORCE_UPDATE = "force_update"
CONF_RESTORE = "restore"
CONF_TZOFFSET = "tz_offset"
CONF_VALUE = "value"
CONF_VALUE_TYPE = "value_type"
CONF_VARIABLE_ID = "variable_id"
CONF_YAML_PRESENT = "yaml_present"
CONF_YAML_VARIABLE = "yaml_variable"
CONF_EXCLUDE_FROM_RECORDER = "exclude_from_recorder"
CONF_UPDATED = "config_updated"
CONF_CLEAR_DEVICE_ID = "clear_device_id"

# Persisted device metadata keys shared by the flows and device registry helpers.
CONF_CONFIGURATION_URL = "configuration_url"
CONF_HW_VERSION = "hw_version"
CONF_MANUFACTURER = "manufacturer"
CONF_MODEL = "model"
CONF_MODEL_ID = "model_id"
CONF_SERIAL_NUMBER = "serial_number"
CONF_SW_VERSION = "sw_version"

ATTR_ATTRIBUTES = "attributes"
ATTR_DELETE_IN_ZONES = "delete_in_zones"
ATTR_DELETE_LOCATION_NAME = "delete_location_name"
ATTR_IN_ZONES = "in_zones"
ATTR_ENTITY = "entity"
ATTR_NATIVE_UNIT_OF_MEASUREMENT = "native_unit_of_measurement"
ATTR_SUGGESTED_UNIT_OF_MEASUREMENT = "suggested_unit_of_measurement"
ATTR_REMOVE_ATTRIBUTES = "remove_attributes"
ATTR_REPLACE_ATTRIBUTES = "replace_attributes"
ATTR_VALUE = "value"
ATTR_VARIABLE = "variable"

SERVICE_UPDATE_SENSOR = "update_sensor"
SERVICE_UPDATE_BINARY_SENSOR = "update_binary_sensor"
SERVICE_UPDATE_DEVICE_TRACKER = "update_device_tracker"
SERVICE_INCREMENT_SENSOR = "increment_sensor"
SERVICE_DECREMENT_SENSOR = "decrement_sensor"

ATTR_VALUE_DELTA = "value_delta"
