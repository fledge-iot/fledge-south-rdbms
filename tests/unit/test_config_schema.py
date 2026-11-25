"""_DEFAULT_CONFIG must satisfy Fledge 3.1.0's category validation rules.

Fledge validates a plugin's config schema when a service instance is created
(``ConfigurationManager._validate_category_val``). A schema it rejects fails at
instance-creation time with only a generic message -

    ERROR: fledge.common.configuration_manager: Unable to create new category
    based on category_name <svc> and category_description RDBMS south plugin

- so the specific ValueError never reaches the operator. These tests re-state
the rules locally, keeping the check in the unit suite (CI has no Fledge
install) rather than waiting to discover a bad schema on a live system.

Rules mirrored from Fledge 3.1.0 ``python/fledge/common/configuration_manager.py``
(``_valid_type_strings``, ``_optional_items``, ``_validate_category_val``).
"""
from __future__ import annotations

import pytest

from python.fledge.plugins.south.rdbms.rdbms import _DEFAULT_CONFIG, plugin_info

# configuration_manager.py: _valid_type_strings
VALID_TYPES = {
    "boolean", "integer", "float", "string", "IPv4", "IPv6", "X509 certificate",
    "password", "JSON", "URL", "enumeration", "script", "code", "northTask",
    "ACL", "bucket", "list", "kvlist",
}

# configuration_manager.py: expected_item_entries / optional_item_entries.
REQUIRED_KEYS = {"description", "default", "type"}
OPTIONAL_KEYS = {
    "readonly", "order", "length", "maximum", "minimum", "deprecated",
    "displayName", "rule", "validity", "mandatory", "group", "listSize",
    "listName", "permissions", "options",
}

BOOLEAN_KEYS = ("readonly", "deprecated", "mandatory")
INTEGER_KEYS = ("order", "length", "maximum", "minimum")

ITEMS = sorted(_DEFAULT_CONFIG.items())
IDS = [name for name, _ in ITEMS]


@pytest.mark.parametrize("name,item", ITEMS, ids=IDS)
def test_item_has_the_required_keys_and_no_unknown_ones(name, item):
    assert isinstance(item, dict)
    assert REQUIRED_KEYS <= set(item), f"{name} is missing {REQUIRED_KEYS - set(item)}"
    unknown = set(item) - REQUIRED_KEYS - OPTIONAL_KEYS
    assert not unknown, f"{name} has entries Fledge would discard: {sorted(unknown)}"


@pytest.mark.parametrize("name,item", ITEMS, ids=IDS)
def test_item_type_is_one_fledge_accepts(name, item):
    assert item["type"] in VALID_TYPES


@pytest.mark.parametrize("name,item", ITEMS, ids=IDS)
def test_entry_values_are_strings(name, item):
    """Every entry value must be a str, except the `options` list."""
    for key, value in item.items():
        if key in ("options", "permissions"):
            continue
        assert isinstance(value, str), f"{name}.{key} must be a string, got {type(value)}"


@pytest.mark.parametrize("name,item", ITEMS, ids=IDS)
def test_mandatory_items_have_a_non_empty_default(name, item):
    """Regression: Fledge refuses to create the category otherwise.

    ``if entry_name == 'mandatory' and entry_val == 'true':
    if not len(item_val['default'].strip()): raise ValueError``
    """
    if item.get("mandatory") == "true":
        assert item["default"].strip(), (
            f"{name} is mandatory but defaults to empty; Fledge rejects the "
            f"whole category, so no service instance can be created"
        )


@pytest.mark.parametrize("name,item", ITEMS, ids=IDS)
def test_enumeration_options_are_valid(name, item):
    if item["type"] != "enumeration":
        assert "options" not in item, f"{name} has options but is not an enumeration"
        return
    options = item.get("options")
    assert isinstance(options, list) and options, f"{name} needs a non-empty options list"
    assert all(isinstance(option, str) for option in options)
    assert item["default"] in options, f"{name} default is not one of its options"


@pytest.mark.parametrize("name,item", ITEMS, ids=IDS)
def test_boolean_and_integer_entries_parse(name, item):
    for key in BOOLEAN_KEYS:
        if key in item:
            assert item[key] in ("true", "false"), f"{name}.{key} must be 'true'/'false'"
    for key in INTEGER_KEYS:
        if key in item:
            int(item[key])  # raises if Fledge's integer check would fail
    if item["type"] == "integer":
        int(item["default"])
    if item["type"] == "boolean":
        assert item["default"] in ("true", "false")


def test_mandatory_sql_default_is_a_runnable_template():
    """The seeded query must survive plugin_init so the failure is a clear one.

    A default that trips engine validation (e.g. placeholders without a
    watermark type) would make every freshly created service log a config error
    before the user has typed anything.
    """
    from python.fledge.plugins.south.rdbms import rdbms as plugin

    config = {key: {"value": value["default"]} for key, value in _DEFAULT_CONFIG.items()}
    handle = plugin.plugin_init(config)

    assert handle["alive"], "the default config must build a live engine"
    plugin.plugin_shutdown(handle)


def test_plugin_info_config_is_the_schema():
    info = plugin_info()
    assert info["config"] == _DEFAULT_CONFIG
    assert info["mode"] == "poll"
