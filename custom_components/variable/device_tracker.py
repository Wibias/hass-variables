"""Device-tracker entity implementation for Variable config entries."""

from collections.abc import Mapping, MutableMapping
import copy
import logging
from typing import Any

from homeassistant.components import zone
from homeassistant.components.device_tracker import TrackerEntity
from homeassistant.components.device_tracker.const import (
    ATTR_LOCATION_NAME,
    ATTR_SOURCE_TYPE,
    SourceType,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_BATTERY_LEVEL,
    ATTR_FRIENDLY_NAME,
    ATTR_GPS_ACCURACY,
    ATTR_ICON,
    ATTR_LATITUDE,
    ATTR_LONGITUDE,
    CONF_DEVICE_ID,
    CONF_ICON,
    CONF_NAME,
    MATCH_ALL,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv, device_registry as dr, entity_platform
from homeassistant.helpers.entity import generate_entity_id
from homeassistant.helpers.entity_platform import AddEntitiesCallback
import homeassistant.helpers.entity_registry as er
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity
from homeassistant.helpers.typing import StateType
from homeassistant.util import slugify
import voluptuous as vol

from .const import (
    ATTR_DELETE_IN_ZONES,
    ATTR_DELETE_LOCATION_NAME,
    ATTR_IN_ZONES,
    CONF_ATTRIBUTES,
    CONF_EXCLUDE_FROM_RECORDER,
    CONF_FORCE_UPDATE,
    CONF_RESTORE,
    CONF_UPDATED,
    CONF_VARIABLE_ID,
    CONF_YAML_VARIABLE,
    DEFAULT_EXCLUDE_FROM_RECORDER,
    DOMAIN,
)
from .helpers import ATTRIBUTE_UPDATE_SCHEMA, prepare_attribute_update

_LOGGER = logging.getLogger(__name__)

PLATFORM = Platform.DEVICE_TRACKER
ENTITY_ID_FORMAT = PLATFORM + ".{}"
SERVICE_UPDATE_VARIABLE = "update_" + PLATFORM

VARIABLE_ATTR_SETTINGS = {
    ATTR_FRIENDLY_NAME: "_attr_name",
    ATTR_ICON: "_attr_icon",
    ATTR_SOURCE_TYPE: "_attr_source_type",
    ATTR_LATITUDE: "_attr_latitude",
    ATTR_LONGITUDE: "_attr_longitude",
    ATTR_BATTERY_LEVEL: "_attr_battery_level",
    ATTR_IN_ZONES: "_attr_in_zones",
    ATTR_LOCATION_NAME: "_location_name",
    ATTR_GPS_ACCURACY: "_attr_gps_accuracy",
}


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Instantiate and register a device-tracker entity for a config entry.

    Args:
        hass (HomeAssistant): Home Assistant instance hosting the integration.
        config_entry (ConfigEntry): Config entry that defines the variable.
        async_add_entities (AddEntitiesCallback): Callback that adds the created entity.
    """
    platform = entity_platform.async_get_current_platform()

    platform.async_register_entity_service(
        SERVICE_UPDATE_VARIABLE,
        {
            vol.Optional(ATTR_LATITUDE): cv.latitude,
            vol.Optional(ATTR_LONGITUDE): cv.longitude,
            vol.Optional(ATTR_IN_ZONES): vol.All(cv.ensure_list, [cv.string]),
            vol.Optional(ATTR_DELETE_IN_ZONES): cv.boolean,
            vol.Optional(ATTR_LOCATION_NAME): cv.string,
            vol.Optional(ATTR_DELETE_LOCATION_NAME): cv.boolean,
            vol.Optional(ATTR_GPS_ACCURACY): cv.positive_int,
            vol.Optional(ATTR_BATTERY_LEVEL): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
            **ATTRIBUTE_UPDATE_SCHEMA,
        },
        "async_update_variable",
    )

    config = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    unique_id = config_entry.entry_id
    if config.get(CONF_EXCLUDE_FROM_RECORDER, DEFAULT_EXCLUDE_FROM_RECORDER):
        _LOGGER.debug(
            "(%s) Excluding from Recorder.",
            config.get(CONF_NAME, config.get(CONF_VARIABLE_ID)),
        )
        async_add_entities([VariableNoRecorder(hass, config, config_entry, unique_id)])
    else:
        async_add_entities([Variable(hass, config, config_entry, unique_id)])


class Variable(RestoreEntity, TrackerEntity):
    """Home Assistant tracker entity backed by Variable configuration."""

    def __init__(
        self,
        hass: HomeAssistant,
        config: Mapping[str, Any],
        config_entry: ConfigEntry,
        unique_id: str,
    ) -> None:
        """Initialize tracker state and entity metadata from a config entry.

        Args:
            hass (HomeAssistant): Home Assistant instance hosting the entity.
            config (Mapping[str, Any]): Variable configuration fields.
            config_entry (ConfigEntry): Config entry that owns the entity.
            unique_id (str): Stable entity unique identifier.
        """
        super().__init__()
        self._hass = hass
        self._config = dict(config)
        self._config_entry = config_entry
        self._attr_has_entity_name = True
        self._variable_id = slugify(str(config.get(CONF_VARIABLE_ID, "")).lower())
        self._attr_unique_id = unique_id
        self._attr_name = config.get(CONF_NAME, config.get(CONF_VARIABLE_ID))
        self._attr_icon = config.get(CONF_ICON)
        self._restore = config.get(CONF_RESTORE)
        self._force_update = config.get(CONF_FORCE_UPDATE)
        self._yaml_variable = config.get(CONF_YAML_VARIABLE)
        self._exclude_from_recorder = config.get(CONF_EXCLUDE_FROM_RECORDER)
        if (device_id := config.get(CONF_DEVICE_ID)) is not None:
            self.device_entry = dr.async_get(hass).async_get(device_id)
        if (
            config.get(CONF_ATTRIBUTES) is not None
            and config.get(CONF_ATTRIBUTES)
            and isinstance(config.get(CONF_ATTRIBUTES), MutableMapping)
        ):
            self._attr_extra_state_attributes = self._update_attr_settings(
                config.get(CONF_ATTRIBUTES)
            )
        else:
            self._attr_extra_state_attributes = {}
        registry = er.async_get(self._hass)
        current_entity_id = registry.async_get_entity_id(DOMAIN, PLATFORM, self._attr_unique_id)
        if current_entity_id is not None:
            self.entity_id = current_entity_id
        else:
            self.entity_id = generate_entity_id(
                ENTITY_ID_FORMAT, self._variable_id, hass=self._hass
            )
        _LOGGER.debug("(%s) [init] entity_id: %s", self._attr_name, self.entity_id)
        self._attr_source_type = config.get(ATTR_SOURCE_TYPE, SourceType.GPS)
        self._attr_latitude = config.get(ATTR_LATITUDE)
        self._attr_longitude = config.get(ATTR_LONGITUDE)
        self._attr_battery_level = config.get(ATTR_BATTERY_LEVEL)
        self._attr_in_zones = config.get(ATTR_IN_ZONES, self._attr_in_zones)
        self._location_name_deprecated_logged = False
        self._location_name = config.get(ATTR_LOCATION_NAME)
        self._attr_gps_accuracy = config.get(ATTR_GPS_ACCURACY)

    @property
    def extra_restore_state_data(self) -> RestoredExtraData:
        """Remember the explicit zone override separately from public GPS results.

        Returns:
            RestoredExtraData: Manual zone IDs, or None for automatic GPS matching.
        """
        return RestoredExtraData({ATTR_IN_ZONES: self.in_zones})

    def _legacy_zone_override(self, attributes: Mapping[str, Any]) -> list[str] | None:
        """Infer manual zones only for states saved before explicit zone metadata.

        Args:
            attributes (Mapping[str, Any]): Previously published tracker attributes.

        Returns:
            list[str] | None: Explicit selections, or None to resume GPS matching.
        """
        if self.in_zones is not None:
            return self.in_zones
        zones = attributes.get(ATTR_IN_ZONES)
        if not isinstance(zones, list) or not all(isinstance(item, str) for item in zones):
            return None

        latitude = attributes.get(ATTR_LATITUDE)
        longitude = attributes.get(ATTR_LONGITUDE)
        if not isinstance(latitude, int | float) or not isinstance(longitude, int | float):
            return zones or None

        # Use the same four arguments supported by every Core version. A match
        # can also be a manual pin at the exact same location in a legacy state.
        accuracy = attributes.get(ATTR_GPS_ACCURACY)
        _, detected = zone.async_in_zones(
            self.hass, latitude, longitude, accuracy if isinstance(accuracy, int | float) else 0
        )
        return None if set(zones) == set(detected) else zones

    async def async_added_to_hass(self) -> None:
        """Restore saved tracker state and attributes when configured."""
        await super().async_added_to_hass()
        if self._restore is True:
            _LOGGER.info("(%s) Restoring after Reboot", self._attr_name)
            state = await self.async_get_last_state()
            if state:
                _LOGGER.debug("(%s) Restored last state: %s", self._attr_name, state.as_dict())
                if (
                    hasattr(state, "attributes")
                    and state.attributes
                    and isinstance(state.attributes, MutableMapping)
                ):
                    # Avoid restoring Home Assistant's computed friendly_name back into
                    # _attr_name (it may already include the device name prefix).
                    restored_attributes = dict(state.attributes)
                    restored_attributes.pop(ATTR_FRIENDLY_NAME, None)
                    # Only discard tracking_type when Core provides it as a capability.
                    for key in self.capability_attributes or ():
                        restored_attributes.pop(key, None)
                    extra = await self.async_get_last_extra_data()
                    if extra is not None and ATTR_IN_ZONES in (saved := extra.as_dict()):
                        restored_attributes[ATTR_IN_ZONES] = saved[ATTR_IN_ZONES]
                    else:
                        restored_attributes[ATTR_IN_ZONES] = self._legacy_zone_override(
                            restored_attributes
                        )
                    self._attr_extra_state_attributes = self._update_attr_settings(
                        restored_attributes,
                        just_pop=self._config.get(CONF_UPDATED, False),
                    )
                    _LOGGER.debug(
                        "(%s) [restored] attributes: %s",
                        self._attr_name,
                        self._attr_extra_state_attributes,
                    )
            # If there were no attributes restored from state, apply attributes from config
            # A populated state with no custom keys can be an intentional clear.
            if (
                (not state or not state.attributes or self._config.get(CONF_UPDATED, False))
                and not self._attr_extra_state_attributes
                and self._config.get(CONF_ATTRIBUTES)
            ):
                self._attr_extra_state_attributes = self._update_attr_settings(
                    self._config.get(CONF_ATTRIBUTES)
                )
                _LOGGER.debug(
                    "(%s) [restored] applied config attributes: %s",
                    self._attr_name,
                    self._attr_extra_state_attributes,
                )
            try:
                self.async_write_ha_state()
            except RuntimeError as err:
                _LOGGER.debug(
                    "(%s) async_write_ha_state failed during restore: %s",
                    self._attr_name,
                    err,
                )
        if self._config.get(CONF_UPDATED, False):
            self._config.update({CONF_UPDATED: False})
            self._hass.config_entries.async_update_entry(
                self._config_entry,
                data=self._config,
                options={},
            )
            _LOGGER.debug(
                "(%s) Updated config_updated: %s",
                self._attr_name,
                self._config_entry.data.get(CONF_UPDATED),
            )

    def _update_attr_settings(self, new_attributes: Any = None, just_pop: bool = False) -> Any:
        """Apply special entity settings and return unconsumed attributes.

        Args:
            new_attributes (Any): Dynamic attribute payload to process.
            just_pop (bool): Remove special attributes without applying their values.

        Returns:
            Any: A copy of the remaining attributes, the unsupported input unchanged,
            or ``None`` when no attributes were provided.
        """
        if new_attributes is not None:
            _LOGGER.debug(
                "(%s) [update_attr_settings] Updating Special Attributes", self._attr_name
            )
            if isinstance(new_attributes, MutableMapping):
                attributes = copy.deepcopy(new_attributes)
                for attrib, setting in VARIABLE_ATTR_SETTINGS.items():
                    if attrib in attributes:
                        if just_pop:
                            attributes.pop(attrib, None)
                        else:
                            value = attributes.pop(attrib, None)
                            setattr(self, setting, value)
                return attributes
            _LOGGER.error(
                "(%s) AttributeError: Attributes must be a dictionary: %s",
                self._attr_name,
                new_attributes,
            )
            return new_attributes
        return None

    def _warn_location_name_deprecated(self) -> None:
        """Log once that ``location_name`` does not drive tracker state.

        Home Assistant no longer uses ``TrackerEntity.location_name`` as the
        entity state. This integration still stores the value as an extra
        attribute until Home Assistant removes the property.
        """
        if self._location_name_deprecated_logged:
            return
        _LOGGER.warning(
            "(%s) location_name does not set device_tracker state. "
            "Use latitude/longitude so Home Assistant can match zones, or set "
            "in_zones to zone entity IDs. location_name is kept as an extra "
            "attribute until Home Assistant removes it (planned 2027.7).",
            self._attr_name,
        )
        self._location_name_deprecated_logged = True

    async def async_update_variable(self, **kwargs: Any) -> None:
        """Apply an update service payload to tracker state and attributes.

        Args:
            kwargs (Any): Payload containing coordinates, attributes, and update flags.
        """
        _LOGGER.debug("(%s) [async_update_variable] kwargs: %s", self._attr_name, kwargs)

        updated_attributes, settings = prepare_attribute_update(
            self._attr_extra_state_attributes, kwargs, VARIABLE_ATTR_SETTINGS, self.entity_id
        )
        if settings:
            if ATTR_LOCATION_NAME in settings:
                self._warn_location_name_deprecated()
            self._update_attr_settings(settings)
        if updated_attributes is not None:
            self._attr_extra_state_attributes = updated_attributes

        if ATTR_LATITUDE in kwargs:
            self._attr_latitude = kwargs.get(ATTR_LATITUDE)
        if ATTR_LONGITUDE in kwargs:
            self._attr_longitude = kwargs.get(ATTR_LONGITUDE)
        if ATTR_IN_ZONES in kwargs:
            self._attr_in_zones = kwargs.get(ATTR_IN_ZONES)
        if ATTR_DELETE_IN_ZONES in kwargs and kwargs.get(ATTR_DELETE_IN_ZONES) is True:
            self._attr_in_zones = None
        if ATTR_LOCATION_NAME in kwargs:
            self._warn_location_name_deprecated()
            self._location_name = kwargs.get(ATTR_LOCATION_NAME)
        if ATTR_BATTERY_LEVEL in kwargs:
            self._attr_battery_level = kwargs.get(ATTR_BATTERY_LEVEL)
        if ATTR_GPS_ACCURACY in kwargs:
            self._attr_gps_accuracy = kwargs.get(ATTR_GPS_ACCURACY)
        if ATTR_DELETE_LOCATION_NAME in kwargs and kwargs.get(ATTR_DELETE_LOCATION_NAME) is True:
            self._location_name = None
        try:
            self.async_write_ha_state()
        except RuntimeError as err:
            _LOGGER.debug(
                "(%s) async_write_ha_state failed during update: %s", self._attr_name, err
            )

    @property
    def force_update(self) -> bool:
        """Report whether state writes should fire force-update events.

        Returns:
            bool: Whether the configured force-update option is enabled.
        """
        return bool(self._force_update)

    @property
    def location_accuracy(self) -> int:
        """Expose configured location accuracy in meters.

        Returns:
            int: Location accuracy in meters, or zero when no value is configured.
        """
        return self._attr_gps_accuracy if self._attr_gps_accuracy is not None else 0

    @property
    def extra_state_attributes(self) -> dict[str, StateType]:
        """Expose custom attributes configured for the tracker.

        Returns:
            dict[str, StateType]: Attributes configured for the device tracker,
                including location context.
        """
        attr = dict(self._attr_extra_state_attributes or {})
        if self._attr_source_type is not None:
            attr[ATTR_SOURCE_TYPE] = self._attr_source_type
        if self._attr_battery_level is not None:
            attr[ATTR_BATTERY_LEVEL] = self._attr_battery_level
        if self._location_name is not None:
            attr[ATTR_LOCATION_NAME] = self._location_name
        return attr


class VariableNoRecorder(Variable):
    """Device tracker variable whose state attributes are not stored by Recorder."""

    _unrecorded_attributes = frozenset({MATCH_ALL})
