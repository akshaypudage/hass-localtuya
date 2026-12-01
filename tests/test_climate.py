"""Test for localtuya."""

from . import *
import copy
from types import SimpleNamespace
import json
from homeassistant.const import UnitOfTemperature
from custom_components.localtuya_custom import climate as climate_module
from custom_components.localtuya_custom.climate import (
    LocalTuyaClimate,
    HVACAction,
    HVACMode,
    DOMAIN as PLATFORM_DOMAIN,
)

FAN_SPEED_LIST = ["auto", "low", "middle", "high"]
FAN_SPEED_DICT = {"1": "Silent", "2": "Low", "3": "Middle", "4": "High"}
ENTITY_CONFIG = {
    "friendly_name": "Terrace Floor",
    "entity_category": "None",
    "target_temperature_dp": "16",
    "current_temperature_dp": "24",
    "temperature_step": "1",
    "min_temperature": 7.0,
    "max_temperature": 35.0,
    "precision": "1",
    "target_precision": "1",
    "hvac_mode_dp": "2",
    "hvac_mode_set": {
        "auto": "program",
        "heat": "manual",
        "cool": "COLD",
    },
    "hvac_action_dp": "100",
    "hvac_action_set": {
        "heating": True,
        "idle": False,
    },
    "preset_dp": "5",
    "preset_set": {"holiday": "Holiday Friendly Name"},
    "fan_speed_dp": "6",
    "fan_speed_list": ",".join(FAN_SPEED_LIST),
    "swing_mode_dp": "11",
    "swing_modes": {
        "both": "up-and-down",
        "up": "up-only",
        "down": "down-only",
    },
    "swing_horizontal_dp": "12",
    "swing_horizontal_modes": {
        "both": "left-and-right",
        "left": "left-only",
        "right": "right-only",
    },
    "temperature_unit": "fahrenheit/celsius",
    "id": "1",
    "eco_dp": "101",
    "eco_value": "eco_on",
    "platform": "climate",
    "icon": "",
    "heuristic_action": False,
}
CONFIG = {
    DEVICE_NAME: {
        **DEVICE_CONFIG,
        "entities": [
            ENTITY_CONFIG,
            {**ENTITY_CONFIG, "id": "2", "fan_speed_list": FAN_SPEED_DICT},
        ],
    }
}

DPS_STATUS = {
    "1": True,
    "2": "COLD",
    "5": "holiday",
    "6": "middle",
    "11": "both",
    "12": "right",
    "16": 68,  # F
    "24": 24,  # c
    "100": False,
    "101": "ECO_NOT",
}


async def test_climate():
    device = await init(CONFIG, PLATFORM_DOMAIN, LocalTuyaClimate)
    entities: list[LocalTuyaClimate] = get_entites(device)

    assert len(entities) > 0
    entity_1, entity_2, *_ = entities
    assert type(entity_1) is LocalTuyaClimate

    assert entity_1._is_on == None

    status = {**DPS_STATUS, **{"1": False}}
    device.status_updated(status)
    assert type(entity_1._state_on) is bool

    assert entity_1._is_on == False
    assert entity_1.hvac_action == HVACAction.OFF
    assert entity_1.hvac_mode == HVACMode.OFF

    device.status_updated(DPS_STATUS)
    assert entity_1._is_on == True
    assert entity_1.hvac_action == HVACAction.IDLE
    assert entity_1.hvac_mode == HVACMode.COOL
    assert entity_1.fan_modes == FAN_SPEED_LIST
    assert entity_2.fan_modes == list(FAN_SPEED_DICT.values())
    assert entity_1.preset_mode == "Holiday Friendly Name"
    assert entity_1.current_temperature == 24
    assert entity_1.target_temperature == 20  # f to c
    assert entity_1.fan_mode == "middle"

    # Eco Preset
    device.status_updated({**DPS_STATUS, **{"101": "eco_on"}})
    assert entity_1.preset_mode == "eco"

    # heuristic_action
    entity_1._hvac_action_dp = None
    status = {**DPS_STATUS, **{"2": "manual", "24": 18.9}}
    device.status_updated(status)
    assert entity_1.hvac_action == HVACAction.HEATING
    status = {**DPS_STATUS, **{"2": "manual", "24": 21.1}}
    device.status_updated(status)
    assert entity_1.hvac_action == HVACAction.IDLE

    # String DP ID
    status = {**DPS_STATUS, **{"1": "OFF"}}
    device.status_updated(status)
    assert not entity_1._is_on
    assert type(entity_1._state_on) is str

    # Integer DP ID
    status = {**DPS_STATUS, **{"1": 1}}
    device.status_updated(status)
    assert entity_1._is_on
    assert type(entity_1._state_on) is int

    # Swing modes
    assert entity_1.swing_mode == "up-and-down"
    assert entity_1.swing_horizontal_mode == "right-only"
    device.status_updated({**DPS_STATUS, **{"11": "up", "12": "both"}})
    assert entity_1.swing_mode == "up-only"
    assert entity_1.swing_horizontal_mode == "left-and-right"


async def test_climate_fahrenheit_setpoint_entity(monkeypatch):
    """A Fahrenheit helper drives the target while the DP stays Celsius."""
    config = copy.deepcopy(CONFIG)
    entity_config = config[DEVICE_NAME]["entities"][0]
    entity_config["temperature_unit"] = "celsius"
    entity_config["min_temperature"] = 16
    entity_config["max_temperature"] = 30
    entity_config["precision"] = "0.1"

    device = await init(config, PLATFORM_DOMAIN, LocalTuyaClimate)
    entity: LocalTuyaClimate = get_entites(device)[0]
    hass = device.hass

    entity.hass = hass
    entity.entity_id = "climate.terrace_floor"
    hass.states.async_set(
        "input_number.terrace_floor_target_f",
        "67",
        {"min": 62, "max": 86, "step": 1, "unit_of_measurement": "°F"},
    )
    entity._resolve_target_temperature_entity()

    assert entity._target_temperature_entity == "input_number.terrace_floor_target_f"
    assert entity._target_helper_unsub is not None  # helper changes are watched
    assert entity.temperature_unit == UnitOfTemperature.FAHRENHEIT
    assert entity.target_temperature == 67
    assert entity.min_temp == 62
    assert entity.max_temp == 86
    assert entity.target_temperature_step == 1
    assert round(entity._native_to_dp(67), 2) == 19.44

    device.status_updated({**DPS_STATUS, "16": 19, "24": 194})
    assert entity.target_temperature == 67  # helper wins over 19 °C (66.2 °F)
    assert round(entity.current_temperature, 1) == 66.9  # 19.4 °C in °F

    entity._state = True
    entity._hvac_mode = HVACMode.HEAT
    entity._status = {"1": True, "4": "warm", "5": "auto"}
    entity._device.set_dp = AsyncMock()
    entity.turn_on_led = AsyncMock()
    entity.turn_off_led = AsyncMock()
    monkeypatch.setattr(hass.services.__class__, "async_call", AsyncMock())
    monkeypatch.setattr(climate_module.asyncio, "sleep", AsyncMock())
    entity.async_write_ha_state = Mock()

    await entity.async_set_temperature(temperature=67)

    hass.services.async_call.assert_awaited_once_with(
        "input_number",
        "set_value",
        {"entity_id": "input_number.terrace_floor_target_f", "value": 67},
        blocking=True,
    )
    entity._device.set_dp.assert_any_await(19, "16")
    ir_payload = next(
        call.args[0]
        for call in entity._device.set_dp.await_args_list
        if call.args[1] == 201
    )
    assert "A18365" in json.loads(ir_payload)["key1"]["data"]
    entity.async_write_ha_state.assert_called_once()


async def test_climate_helper_change_applies_to_unit(monkeypatch):
    """A helper change outside the climate service must reach the unit."""
    config = copy.deepcopy(CONFIG)
    entity_config = config[DEVICE_NAME]["entities"][0]
    entity_config["temperature_unit"] = "celsius"
    entity_config["min_temperature"] = 16
    entity_config["max_temperature"] = 30
    entity_config["precision"] = "0.1"

    device = await init(config, PLATFORM_DOMAIN, LocalTuyaClimate)
    entity: LocalTuyaClimate = get_entites(device)[0]
    hass = device.hass
    entity.hass = hass
    entity.entity_id = "climate.terrace_floor"

    helper = "input_number.terrace_floor_target_f"
    attributes = {"min": 62, "max": 86, "step": 1, "unit_of_measurement": "°F"}
    hass.states.async_set(helper, "66", attributes)
    entity._resolve_target_temperature_entity()
    # Drive the handler manually so the debounce timer is the only schedule.
    entity._target_helper_unsub()
    entity._target_helper_unsub = None
    assert entity.target_temperature == 66

    entity._state = True
    entity._hvac_mode = HVACMode.HEAT
    entity._status = {"1": True, "4": "warm", "5": "auto"}
    entity._device.set_dp = AsyncMock()
    entity.turn_on_led = AsyncMock()
    entity.turn_off_led = AsyncMock()
    monkeypatch.setattr(climate_module.asyncio, "sleep", AsyncMock())
    entity.async_write_ha_state = Mock()
    scheduled = Mock(return_value=Mock())
    monkeypatch.setattr(climate_module, "async_call_later", scheduled)

    # A slider change updates the state machine without calling the service.
    hass.states.async_set(helper, "68", attributes)
    entity._target_temperature_entity_changed(
        SimpleNamespace(data={"new_state": hass.states.get(helper)})
    )

    assert entity.target_temperature == 68
    assert entity._target_apply_unsub is not None
    scheduled.assert_called_once()

    await entity._async_apply_pending_target(None)

    entity._device.set_dp.assert_any_await(20, "16")  # 68 °F = 20 °C
    ir_payload = next(
        call.args[0]
        for call in entity._device.set_dp.await_args_list
        if call.args[1] == 201
    )
    assert "A18366" in json.loads(ir_payload)["key1"]["data"]

    # A change that only echoes the value we already applied must not queue a
    # second frame (this is what async_set_temperature relies on).
    entity._target_temperature = 70.0
    hass.states.async_set(helper, "70", attributes)
    entity._target_temperature_entity_changed(
        SimpleNamespace(data={"new_state": hass.states.get(helper)})
    )
    assert entity._target_apply_unsub is None
    assert scheduled.call_count == 1


async def test_helper_watch_rearms_after_removal(monkeypatch):
    """A torn-down helper watch must be re-armed by the next device update.

    Regression: the subscription handle was kept after removal, so every later
    ``_ensure_target_helper_subscription`` call early-returned on the stale
    handle and helper-only target changes never reached the entity.
    """
    config = copy.deepcopy(CONFIG)
    entity_config = config[DEVICE_NAME]["entities"][0]
    entity_config["temperature_unit"] = "celsius"
    entity_config["min_temperature"] = 16
    entity_config["max_temperature"] = 30
    entity_config["precision"] = "0.1"

    device = await init(config, PLATFORM_DOMAIN, LocalTuyaClimate)
    entity: LocalTuyaClimate = get_entites(device)[0]
    hass = device.hass
    entity.hass = hass
    entity.entity_id = "climate.terrace_floor"

    helper = "input_number.terrace_floor_target_f"
    attributes = {"min": 62, "max": 86, "step": 1, "unit_of_measurement": "°F"}
    hass.states.async_set(helper, "66", attributes)

    subscriptions = []
    unsubscribed = []

    def fake_track(hass_, entity_ids, callback):
        entity_ids = tuple(entity_ids)
        subscriptions.append((entity_ids, callback))
        return Mock(side_effect=lambda: unsubscribed.append(entity_ids))

    monkeypatch.setattr(climate_module, "async_track_state_change_event", fake_track)

    entity._resolve_target_temperature_entity()
    assert entity._target_temperature_entity == helper
    assert entity._target_helper_unsub is not None
    assert len(subscriptions) == 1
    assert subscriptions[0][0] == (helper,)

    # Arming again must not stack a second subscription.
    entity._ensure_target_helper_subscription()
    assert len(subscriptions) == 1

    # The entity is removed and HA runs the registered on_remove callbacks.
    entity._cancel_target_helper_subscription()
    assert entity._target_helper_unsub is None
    assert unsubscribed == [(helper,)]

    # The next device update re-arms the watch instead of no-op'ing on the
    # stale handle.
    device.status_updated(DPS_STATUS)
    assert entity._target_helper_unsub is not None
    assert len(subscriptions) == 2
    assert subscriptions[1][1] == entity._target_temperature_entity_changed
