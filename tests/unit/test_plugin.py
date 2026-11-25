"""Plugin entry points and config contract (rdbms.py)."""
from __future__ import annotations

from python.fledge.plugins.south.rdbms import rdbms as plugin


def _fledge_config(**overrides) -> dict:
    """Build a Fledge-shaped config ({key: {'value': ...}}) from the defaults."""
    cfg = {key: {"value": item["default"]} for key, item in plugin._DEFAULT_CONFIG.items()}
    for key, value in overrides.items():
        cfg.setdefault(key, {"value": ""})["value"] = value
    return cfg


# --- plugin_info contract ----------------------------------------------------

def test_plugin_info_identity():
    info = plugin.plugin_info()
    assert info["name"] == "rdbms"
    assert info["type"] == "south"
    assert info["mode"] == "poll"
    assert info["interface"] == "2.0"
    assert info["version"] == plugin.__version__


def test_every_config_item_has_required_metadata():
    for name, item in plugin._DEFAULT_CONFIG.items():
        for field in ("description", "type", "default", "displayName", "order", "group"):
            assert field in item, f"{name} missing {field}"


def test_enumerations_have_options():
    for name, item in plugin._DEFAULT_CONFIG.items():
        if item["type"] == "enumeration":
            assert item.get("options"), f"{name} enumeration has no options"
            assert item["default"] in item["options"]


def test_password_item_is_password_type():
    assert plugin._DEFAULT_CONFIG["password"]["type"] == "password"


def test_plugin_item_is_readonly():
    assert plugin._DEFAULT_CONFIG["plugin"]["readonly"] == "true"


def test_sql_is_mandatory():
    assert plugin._DEFAULT_CONFIG["sql"].get("mandatory") == "true"


def test_no_poll_interval_item():
    # poll interval is a Fledge schedule concern, not a plugin config item
    assert "pollInterval" not in plugin._DEFAULT_CONFIG


# --- lifecycle ---------------------------------------------------------------

def test_plugin_init_valid_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEDGE_DATA", str(tmp_path))
    handle = plugin.plugin_init(_fledge_config(sql="SELECT tank, level FROM tanks"))
    assert handle["alive"] is True
    assert handle["engine"] is not None
    plugin.plugin_shutdown(handle)


def test_plugin_init_invalid_config_yields_dead_handle(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEDGE_DATA", str(tmp_path))
    # placeholders but watermarkType 'none' -> ConfigError -> dead handle, no crash
    handle = plugin.plugin_init(_fledge_config(
        sql="SELECT ts AS FLEDGE_TS, flow FROM t WHERE ts > {start} AND ts <= {end}",
        watermarkType="none",
    ))
    assert handle["alive"] is False
    assert handle["engine"] is None


def test_plugin_poll_dead_handle_returns_empty():
    assert plugin.plugin_poll({"alive": False, "engine": None}) == []
    assert plugin.plugin_poll(None) == []


def test_plugin_shutdown_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEDGE_DATA", str(tmp_path))
    handle = plugin.plugin_init(_fledge_config(sql="SELECT tank, level FROM tanks"))
    plugin.plugin_shutdown(handle)
    plugin.plugin_shutdown(handle)  # second call must not raise
    assert handle["alive"] is False


def test_plugin_reconfigure_keeps_old_handle_on_invalid(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEDGE_DATA", str(tmp_path))
    good = plugin.plugin_init(_fledge_config(sql="SELECT tank, level FROM tanks"))
    bad_cfg = _fledge_config(
        sql="SELECT ts AS FLEDGE_TS FROM t WHERE ts > {start} AND ts <= {end}",
        watermarkType="none",
    )
    result = plugin.plugin_reconfigure(good, bad_cfg)
    assert result is good  # kept because the new config was invalid
    plugin.plugin_shutdown(good)


# --- helpers -----------------------------------------------------------------

def test_unwrap_handles_wrapped_and_plain():
    assert plugin._unwrap({"a": {"value": "1"}, "b": "2"}) == {"a": "1", "b": "2"}
    assert plugin._unwrap({}) == {}
