"""Helpers for parsing and converting Variable values."""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
import copy
import datetime
import logging
from typing import Any, Never

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
import homeassistant.util.dt as dt_util
import voluptuous as vol
import yaml

from .const import (
    ATTR_ATTRIBUTES,
    ATTR_REMOVE_ATTRIBUTES,
    ATTR_REPLACE_ATTRIBUTES,
    CONF_VARIABLE_ID,
    DEFAULT_REPLACE_ATTRIBUTES,
)

_LOGGER = logging.getLogger(__name__)

ATTRIBUTE_UPDATE_SCHEMA: dict[str | vol.Marker, Any] = {
    vol.Optional(ATTR_ATTRIBUTES): dict,
    vol.Optional(ATTR_REPLACE_ATTRIBUTES, default=DEFAULT_REPLACE_ATTRIBUTES): cv.boolean,
    vol.Optional(ATTR_REMOVE_ATTRIBUTES): vol.All(
        cv.ensure_list, [vol.All(str, vol.Length(min=1))]
    ),
}

_WRAPPING_QUOTE_PAIRS: dict[str, str] = {
    "'": "'",
    '"': '"',
    "\u2018": "\u2019",
    "\u201c": "\u201d",
}


class _AttributePathTypeError(TypeError, ValueError):
    """Report incompatible containers while retaining the legacy ValueError API."""


def _parse_attribute_path(path: str) -> list[str | int]:
    """Tokenize an attribute path into mapping keys and list indexes.

    Dot-delimited path components become string tokens, while numeric components
    enclosed in brackets become integer tokens.

    Args:
        path (str): Attribute path to tokenize.

    Returns:
        list[str | int]: The ordered mapping-key and list-index tokens from the path.

    Raises:
        ValueError: If a bracket is unclosed or contains a non-numeric index.
    """
    tokens: list[str | int] = []
    buffer = ""
    index = 0
    while index < len(path):
        char = path[index]
        if char == ".":
            if buffer:
                tokens.append(buffer)
                buffer = ""
            index += 1
            continue
        if char == "[":
            if buffer:
                tokens.append(buffer)
                buffer = ""
            closing = path.find("]", index)
            if closing == -1:
                raise ValueError(f"Invalid attribute path: {path}")
            index_str = path[index + 1 : closing]
            if not index_str.isdigit():
                raise ValueError(f"Invalid list index in attribute path: {path}")
            tokens.append(int(index_str))
            index = closing + 1
            continue
        buffer += char
        index += 1
    if buffer:
        tokens.append(buffer)
    return tokens


async def async_update_variable_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    data: Mapping[str, Any],
) -> None:
    """Apply a variable configuration with one reload, restoring the old data on failure.

    Args:
        hass (HomeAssistant): Home Assistant instance hosting the integration.
        entry (ConfigEntry): Sensor, binary sensor or tracker being changed.
        data (Mapping[str, Any]): Complete replacement configuration.

    Raises:
        HomeAssistantError: If Home Assistant rejects the new configuration.
    """
    previous_data = entry.data
    previous_options = entry.options
    variable_id = data.get(CONF_VARIABLE_ID, entry.entry_id)
    hass.config_entries.async_update_entry(entry, data=data, options={})
    failure = None
    try:
        if await hass.config_entries.async_reload(entry.entry_id) is not False:
            return
    except HomeAssistantError as err:
        failure = err

    hass.config_entries.async_update_entry(entry, data=previous_data, options=previous_options)
    try:
        rollback_ok = await hass.config_entries.async_reload(entry.entry_id)
    except HomeAssistantError:
        _LOGGER.exception(
            "Error reloading %s after restoring its prior config-entry data", variable_id
        )
    else:
        if rollback_ok is False:
            _LOGGER.error(
                "Reload returned false for %s after restoring its prior config-entry data",
                variable_id,
            )
    raise HomeAssistantError(
        f"Failed to reload variable {variable_id} and restored its prior configuration"
    ) from failure


def is_valid_attribute_path(path: str) -> bool:
    """Check a live editor key without expanding its list indexes.

    Args:
        path (str): Literal attribute name or bracket path.

    Returns:
        bool: True if the path can be assigned at the root of a mapping.
    """
    if "[" not in path:
        return bool(path)
    try:
        tokens = _parse_attribute_path(path)
    except ValueError:
        return False
    return bool(tokens) and isinstance(tokens[0], str)


def _unwrap_matching_quotes(value: str) -> str:
    """Remove one layer of matching wrapping quotes from a string.

    Args:
        value (str): String that may be wrapped in ASCII or typographic quotes.

    Returns:
        str: The inner text when the first and last characters are a matching
            quote pair; otherwise the original string.
    """
    if len(value) < 2:
        return value
    closing = _WRAPPING_QUOTE_PAIRS.get(value[0])
    if closing is not None and value[-1] == closing:
        return value[1:-1]
    return value


def _path_container(
    existing: Any, next_token: str | int, owned: set[int] | None
) -> MutableMapping[str, Any] | list[Any]:
    """Get a compatible child, copying a published container only on first write.

    Args:
        existing (Any): Current value at this point on the path.
        next_token (str | int): Next key or list index to write.
        owned (set[int] | None): IDs of containers private to this batch, or
            None when editing a fully independent mapping in place.

    Returns:
        MutableMapping[str, Any] | list[Any]: A writable child container.
    """
    child: MutableMapping[str, Any] | list[Any]
    if isinstance(next_token, int):
        child = existing if isinstance(existing, list) else []
    else:
        child = existing if isinstance(existing, MutableMapping) else {}

    if owned is not None and id(child) not in owned:
        if child is existing:
            child = child.copy() if isinstance(child, list) else dict(child)
        owned.add(id(child))
    return child


def set_nested_attribute(
    target: MutableMapping[str, Any],
    path: str,
    value: Any,
    *,
    owned: set[int] | None = None,
) -> None:
    """Set a deeply nested mapping or list value from bracket-path notation.

    Args:
        target (MutableMapping[str, Any]): Mutable mapping to update in place.
        path (str): Dot- and bracket-delimited path to the target value.
        value (Any): Value to deep-copy into the target path.
        owned (set[int] | None): Track private containers when updating a shallow
            copy of a published state. Omit for normal in-place changes.

    Raises:
        ValueError: If the path is empty or has invalid bracket notation.
        _AttributePathTypeError: If an existing container conflicts with the path.
    """
    tokens = _parse_attribute_path(path)
    if not tokens:
        raise ValueError("Attribute path cannot be empty")

    current: MutableMapping[str, Any] | list[Any] = target
    for idx, token in enumerate(tokens):
        is_last = idx == len(tokens) - 1
        if isinstance(token, str):
            if not isinstance(current, MutableMapping):
                raise _AttributePathTypeError(
                    f"Expected mapping while navigating attribute path: {path}"
                )
            if is_last:
                current[token] = copy.deepcopy(value)
            else:
                current[token] = _path_container(current.get(token), tokens[idx + 1], owned)
                current = current[token]
        else:
            if not isinstance(current, list):
                raise _AttributePathTypeError(
                    f"Expected list while navigating attribute path: {path}"
                )
            if is_last:
                while len(current) <= token:
                    current.append(None)
                current[token] = copy.deepcopy(value)
            else:
                next_token = tokens[idx + 1]
                while len(current) <= token:
                    current.append([] if isinstance(next_token, int) else {})
                current[token] = _path_container(current[token], next_token, owned)
                current = current[token]


def merge_attribute_dict(
    existing: Mapping[str, Any] | None,
    updates: Mapping[str, Any],
    *,
    share_untouched: bool = False,
) -> dict[str, Any]:
    """Merge attributes, resolving bracket-path keys without modifying either input.

    Args:
        existing (Mapping[str, Any] | None): Existing attributes to preserve, if any.
        updates (Mapping[str, Any]): New attributes to merge into the result.
        share_untouched (bool): Allow a state update to reuse unchanged branches.

    Returns:
        dict[str, Any]: A merged mapping, fully independent by default.
    """
    merged = dict(existing or {})
    owned: set[int] | None = None
    if share_untouched:
        owned = set()
    else:
        merged = copy.deepcopy(merged)
    for attr, value in updates.items():
        if isinstance(attr, str) and "[" in attr:
            set_nested_attribute(merged, attr, value, owned=owned)
        else:
            merged[attr] = copy.deepcopy(value)
    return merged


def prepare_attribute_update(
    existing: Mapping[str, Any] | None,
    data: Mapping[str, Any],
    settings: Mapping[str, str],
    entity_id: str,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Stage custom attributes and special settings before changing an entity.

    Args:
        existing (Mapping[str, Any] | None): The last published custom attributes.
        data (Mapping[str, Any]): Arguments from the entity action.
        settings (Mapping[str, str]): Keys handled by the entity as special settings.
        entity_id (str): Entity identifier for validation errors.

    Returns:
        tuple[dict[str, Any] | None, dict[str, Any]]: New custom attributes, or
            None to keep the current mapping, and the settings safe to apply.
            An invalid batch leaves both unchanged.
    """
    replace = data.get(ATTR_REPLACE_ATTRIBUTES, False)
    remove = data.get(ATTR_REMOVE_ATTRIBUTES, ())
    attributes = data.get(ATTR_ATTRIBUTES)
    if attributes is None:
        if not remove:
            return ({} if replace else None), {}
        attributes = {}
    if isinstance(attributes, str):
        try:
            attributes = yaml.safe_load(attributes)
        except yaml.YAMLError as err:
            _LOGGER.error("(%s) Failed to parse attributes string: %s", entity_id, err)
            return None, {}
    if not isinstance(attributes, Mapping):
        _LOGGER.error("(%s) AttributeError: Attributes must be a dictionary", entity_id)
        return None, {}

    updates: dict[str, Any] = {}
    special: dict[str, Any] = {}
    nested = False
    for key, value in attributes.items():
        if not isinstance(key, str) or not key:
            _LOGGER.error("(%s) AttributeError: Expected nonempty string keys", entity_id)
            return None, {}
        if key in settings:
            special[key] = value
        else:
            updates[key] = value
            nested |= "[" in key
    if not updates and not remove:
        return ({} if replace else None), special

    # A flat patch only replaces top-level keys. Nested writes need a private
    # copy of the old containers so previously published states stay unchanged.
    base = None if replace else existing
    try:
        if nested:
            merged = merge_attribute_dict(base, updates, share_untouched=True)
        else:
            merged = {**(base or {}), **copy.deepcopy(updates)}
    except ValueError as err:
        _LOGGER.error("(%s) AttributeError: %s", entity_id, err)
        return None, {}

    for key in (remove,) if isinstance(remove, str) else remove:
        merged.pop(key, None)
    return merged, special


def to_num(s: str) -> int | float | None:
    """Convert a string to an integer or float when possible.

    Args:
        s (str): String representation of a numeric value.

    Returns:
        int | float | None: The parsed integer or float, or ``None`` when the string is not numeric.
    """
    try:
        return int(s)
    except ValueError:
        try:
            return float(s)
        except ValueError:
            return None


def _raise_conversion_error(source: str, dest_type: str, value: object) -> Never:
    """Raise a consistent conversion error after recording debug context.

    Args:
        source (str): Source value category that could not be converted.
        dest_type (str): Requested Variable value type.
        value (object): Value that failed conversion.

    Raises:
        ValueError: Always, with the conversion context.

    Returns:
        Never: Does not return; raises a ValueError naming the source, destination, and value.
    """
    _LOGGER.debug("Cannot convert %s to %s: %s, returning None", source, dest_type, value)
    raise ValueError(f"Cannot convert {source} to {dest_type}: {value}")


def _normalize_datetime(value: datetime.datetime) -> datetime.datetime:
    """Attach UTC to naive datetime values while retaining aware values.

    Args:
        value (datetime.datetime): Datetime value to normalize.

    Returns:
        datetime.datetime: The original aware datetime or a UTC-aware replacement for a naive one.
    """
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        return value.replace(tzinfo=dt_util.UTC)
    return value


def _string_to_type(
    value: str, dest_type: str | None
) -> str | int | float | datetime.date | datetime.datetime:
    """Convert text to the requested Variable value type.

    Args:
        value (str): String value to convert.
        dest_type (str | None): Requested Variable value type.

    Returns:
        str | int | float | datetime.date | datetime.datetime: Parsed text in the
            requested representation.

    Raises:
        ValueError: If the destination type is invalid or conversion fails.
    """
    if dest_type is None or dest_type == "string":
        return value
    if dest_type == "date":
        try:
            return datetime.date.fromisoformat(value)
        except ValueError:
            _raise_conversion_error("string", dest_type, value)
    if dest_type == "datetime":
        try:
            return _normalize_datetime(datetime.datetime.fromisoformat(value))
        except ValueError:
            _raise_conversion_error("string", dest_type, value)
    if dest_type == "number":
        if (number := to_num(value)) is not None:
            return number
        _raise_conversion_error("string", dest_type, value)
    raise ValueError(f"Invalid dest_type: {dest_type}")


def _number_to_type(
    value: float, dest_type: str | None
) -> str | float | datetime.date | datetime.datetime:
    """Format a number or parse it as the requested temporal value type.

    Args:
        value (float): Numeric value to convert.
        dest_type (str | None): Requested Variable value type.

    Returns:
        str | float | datetime.date | datetime.datetime: Formatted number, parsed
            temporal value, or the original number.

    Raises:
        ValueError: If the destination type is invalid or conversion fails.
    """
    if dest_type is None or dest_type == "string":
        return str(value)
    if dest_type == "date":
        try:
            return datetime.date.fromisoformat(str(value))
        except ValueError:
            _raise_conversion_error("number", dest_type, value)
    if dest_type == "datetime":
        try:
            return _normalize_datetime(datetime.datetime.fromisoformat(str(value)))
        except ValueError:
            _raise_conversion_error("number", dest_type, value)
    if dest_type == "number":
        return value
    raise ValueError(f"Invalid dest_type: {dest_type}")


def _date_to_type(
    value: datetime.date, dest_type: str | None
) -> str | float | datetime.date | datetime.datetime:
    """Serialize a date or normalize its midnight for temporal conversions.

    Args:
        value (datetime.date): Date value to convert.
        dest_type (str | None): Requested Variable value type.

    Returns:
        str | float | datetime.date | datetime.datetime: ISO date text, the original
            date, UTC midnight, or that instant's timestamp.

    Raises:
        ValueError: If the destination type is invalid.
    """
    if dest_type is None or dest_type == "string":
        return value.isoformat()
    if dest_type == "date":
        return value
    combined = _normalize_datetime(datetime.datetime.combine(value, datetime.time.min))
    if dest_type == "datetime":
        return combined
    if dest_type == "number":
        return combined.timestamp()
    raise ValueError(f"Invalid dest_type: {dest_type}")


def _datetime_to_type(
    value: datetime.datetime, dest_type: str | None
) -> str | float | datetime.date | datetime.datetime:
    """Serialize a datetime or project it to a date or timestamp.

    Args:
        value (datetime.datetime): Datetime value to convert.
        dest_type (str | None): Requested Variable value type.

    Returns:
        str | float | datetime.date | datetime.datetime: ISO text, normalized
            datetime, calendar date, or timestamp.

    Raises:
        ValueError: If the destination type is invalid.
    """
    if dest_type is None or dest_type == "string":
        return value.isoformat()
    value = _normalize_datetime(value)
    if dest_type == "date":
        return value.date()
    if dest_type == "datetime":
        return value
    if dest_type == "number":
        return value.timestamp()
    raise ValueError(f"Invalid dest_type: {dest_type}")


def value_to_type(
    init_val: Any, dest_type: str | None
) -> str | int | float | datetime.date | datetime.datetime | None:
    """Normalize external input and convert it to a Variable value type.

    Args:
        init_val (Any): Initial value supplied by YAML, a service, or a template.
            One matching pair of wrapping quotes is stripped before conversion.
        dest_type (str | None): Requested Variable value type.

    Returns:
        str | int | float | datetime.date | datetime.datetime | None: A normalized
            typed value, or ``None`` for empty and unavailable input.

    Raises:
        ValueError: If the input or destination type is invalid.
    """
    if init_val is None or (
        isinstance(init_val, str) and init_val.lower() in ["", "none", "unknown", "unavailable"]
    ):
        _LOGGER.debug("[value_to_type] return value: %s, returning None", init_val)
        return None

    # Convert Wrapper types and other non-native types to strings
    # This handles HA 2026.3.4+ template engine's Wrapper type from | tojson
    if not isinstance(init_val, (str, int, float, datetime.date, datetime.datetime)):
        init_val = str(init_val)

    # Strip one matching quote layer from UI/YAML values such as "'87'".
    if isinstance(init_val, str):
        init_val = _unwrap_matching_quotes(init_val)
        if init_val.lower() in ["", "none", "unknown", "unavailable"]:
            _LOGGER.debug("[value_to_type] return value: %s, returning None", init_val)
            return None
        return _string_to_type(init_val, dest_type)
    if isinstance(init_val, (int, float)):
        return _number_to_type(init_val, dest_type)
    if isinstance(init_val, datetime.datetime):
        return _datetime_to_type(init_val, dest_type)
    if isinstance(init_val, datetime.date):
        return _date_to_type(init_val, dest_type)
    raise ValueError(f"Invalid initial type: {type(init_val)}")
