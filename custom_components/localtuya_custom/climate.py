"""Platform to locally control Tuya-based climate devices."""

import asyncio
import json
from enum import StrEnum
import logging
from functools import partial
from .config_flow import col_to_select
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    ObjectSelector,
)
from homeassistant.helpers.event import async_call_later, async_track_state_change_event

import voluptuous as vol
from homeassistant.components.climate import (
    DEFAULT_MAX_TEMP,
    DEFAULT_MIN_TEMP,
    DOMAIN,
    ClimateEntity,
)
from homeassistant.components.climate.const import (
    HVACMode,
    HVACAction,
    PRESET_AWAY,
    PRESET_ECO,
    PRESET_HOME,
    PRESET_NONE,
    ClimateEntityFeature,
)
from homeassistant.const import (
    ATTR_TEMPERATURE,
    CONF_TEMPERATURE_UNIT,
    PRECISION_HALVES,
    PRECISION_TENTHS,
    PRECISION_WHOLE,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.util import slugify
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from homeassistant.util.unit_conversion import TemperatureConverter
from .entity import LocalTuyaEntity, async_setup_entry
from .const import (
    CONF_CURRENT_TEMPERATURE_DP,
    CONF_CURRENT_TEMPERATURE_ENTITY,
    CONF_ECO_DP,
    CONF_ECO_VALUE,
    CONF_HEURISTIC_ACTION,
    CONF_HVAC_ACTION_DP,
    CONF_HVAC_ACTION_SET,
    CONF_HVAC_MODE_DP,
    CONF_HVAC_MODE_SET,
    CONF_PRECISION,
    CONF_PRESET_DP,
    CONF_PRESET_SET,
    CONF_TARGET_PRECISION,
    CONF_TARGET_TEMPERATURE_DP,
    CONF_TARGET_TEMPERATURE_ENTITY,
    CONF_TEMPERATURE_STEP,
    CONF_MIN_TEMP,
    CONF_MAX_TEMP,
    CONF_HVAC_ADD_OFF,
    CONF_FAN_SPEED_DP,
    CONF_FAN_SPEED_LIST,
    CONF_SWING_MODE_DP,
    CONF_SWING_MODES,
    CONF_SWING_HORIZONTAL_DP,
    CONF_SWING_HORIZONTAL_MODES,
    DictSelector,
)

_LOGGER = logging.getLogger(__name__)


HVAC_OFF = {HVACMode.OFF.value: "off"}  # Migrate to 3
RENAME_HVAC_MODE_SETS = {  # Migrate to 3
    ("manual", "Manual", "hot", "m", "True"): HVACMode.HEAT.value,
    ("auto", "0", "p", "Program"): HVACMode.AUTO.value,
    ("freeze", "cold", "1"): HVACMode.COOL.value,
    ("wet"): HVACMode.DRY.value,
}
RENAME_ACTION_SETS = {  # Migrate to 3
    ("open", "opened", "heating", "Heat", "True"): HVACAction.HEATING.value,
    ("closed", "close", "no_heating"): HVACAction.IDLE.value,
    ("Warming", "warming", "False"): HVACAction.IDLE.value,
    ("cooling"): HVACAction.COOLING.value,
    ("off"): HVACAction.OFF.value,
}
RENAME_PRESET_SETS = {  # Migrate to 3
    "Holiday": (PRESET_AWAY),
    "Program": (PRESET_HOME),
    "Manual": (PRESET_NONE, "manual"),
    "Auto": "auto",
    "Manual": "manual",
    "Smart": "smart",
    "Comfort": "comfortable",
    "ECO": "eco",
}


HVAC_MODE_SETS = {
    HVACMode.OFF: False,
    HVACMode.AUTO: "auto",
    HVACMode.COOL: "cold",
    HVACMode.HEAT: "warm",
    HVACMode.DRY: "dehumidify",
    HVACMode.FAN_ONLY: "air",
}

HVAC_ACTION_SETS = {
    HVACAction.HEATING: "opened",
    HVACAction.IDLE: "closed",
}


class SupportedTemps(StrEnum):
    C = "celsius"
    F = "fahrenheit"
    C_F = f"celsius/fahrenheit"
    F_C = f"fahrenheit/celsius"


SUPPORTED_TEMPERATURES = {
    UnitOfTemperature.CELSIUS: SupportedTemps.C,
    UnitOfTemperature.FAHRENHEIT: SupportedTemps.F,
    f"Target Temperature: {UnitOfTemperature.CELSIUS} | Current Temperature {UnitOfTemperature.FAHRENHEIT}": SupportedTemps.C_F,
    f"Current Temperature {UnitOfTemperature.CELSIUS} | Target Temperature: {UnitOfTemperature.FAHRENHEIT} ": SupportedTemps.F_C,
}
SUPPORTED_PRECISIONS = [0.01, PRECISION_TENTHS, PRECISION_HALVES, PRECISION_WHOLE]

DEFAULT_TEMPERATURE_UNIT = SupportedTemps.C
DEFAULT_PRECISION = 0.1
DEFAULT_TEMPERATURE_STEP = PRECISION_HALVES
# Empirically tested to work for AVATTO thermostat
MODE_WAIT = 0.1

# Debounce for helper-driven setpoint changes (the helper is usually a slider,
# which fires many state changes while being dragged).
TARGET_HELPER_DEBOUNCE = 1.0

FAN_SPEEDS_DEFAULT = {"1": "Low", "2": "Medium", "3": "High"}

# Midea A1 48-bit IR protocol (Fahrenheit) used by the Lennox unit.
# Frame layout:
#   A1 | 0x80 | (fan << 3) | mode | 0x60 | (temp_f - 62) | FF | FF | checksum
# Fan: auto=0, low=1, middle=2, high=3.
# Mode: cool=0, dry=1, auto=2, heat=3, fan_only=4.
# Fan-only uses 0x7E instead of a temperature, and auto/dry always use the
# auto fan setting.
IR_HEAD_A1 = "010ed80000000000040015004000aa00d5"
IR_HEAD_B2 = "010ed80000000000040014003e00ab00ca"
A1_MIN_TEMP_F = 62
A1_MAX_TEMP_F = 86
A1_MODE_BITS = {
    "cool": 0b000,
    "dry": 0b001,
    "auto": 0b010,
    "heat": 0b011,
    "fan_only": 0b100,
}
A1_FAN_BITS = {
    "auto": 0b00,
    "low": 0b01,
    "middle": 0b10,
    "medium": 0b10,
    "high": 0b11,
}
A1_MODE_ALIASES = {
    "cold": "cool",
    "warm": "heat",
    "dehumidify": "dry",
    "air": "fan_only",
}


def flow_schema(dps):
    """Return schema used in config flow."""
    return {
        vol.Optional(CONF_TARGET_TEMPERATURE_DP): col_to_select(dps, is_dps=True),
        vol.Optional(CONF_CURRENT_TEMPERATURE_DP): col_to_select(dps, is_dps=True),
        vol.Optional(CONF_CURRENT_TEMPERATURE_ENTITY): EntitySelector(
            EntitySelectorConfig(domain="sensor", device_class="temperature")
        ),
        vol.Optional(CONF_TARGET_TEMPERATURE_ENTITY): EntitySelector(
            EntitySelectorConfig(domain="input_number")
        ),
        vol.Optional(CONF_TEMPERATURE_STEP): col_to_select(
            [PRECISION_WHOLE, PRECISION_HALVES, PRECISION_TENTHS]
        ),
        vol.Optional(CONF_MIN_TEMP, default=DEFAULT_MIN_TEMP): vol.Coerce(float),
        vol.Optional(CONF_MAX_TEMP, default=DEFAULT_MAX_TEMP): vol.Coerce(float),
        vol.Optional(CONF_PRECISION, default=str(DEFAULT_PRECISION)): col_to_select(
            SUPPORTED_PRECISIONS
        ),
        vol.Optional(
            CONF_TARGET_PRECISION, default=str(DEFAULT_PRECISION)
        ): col_to_select(SUPPORTED_PRECISIONS),
        vol.Optional(CONF_HVAC_MODE_DP): col_to_select(dps, is_dps=True),
        vol.Optional(CONF_HVAC_MODE_SET, default=HVAC_MODE_SETS): ObjectSelector(),
        vol.Optional(CONF_HVAC_ACTION_DP): col_to_select(dps, is_dps=True),
        vol.Optional(CONF_HVAC_ACTION_SET, default=HVAC_ACTION_SETS): ObjectSelector(),
        vol.Optional(CONF_ECO_DP): col_to_select(dps, is_dps=True),
        vol.Optional(CONF_ECO_VALUE): str,
        vol.Optional(CONF_PRESET_DP): col_to_select(dps, is_dps=True),
        vol.Optional(CONF_PRESET_SET, default={}): ObjectSelector(),
        vol.Optional(CONF_SWING_MODE_DP): col_to_select(dps, is_dps=True),
        vol.Optional(CONF_SWING_MODES, default={}): ObjectSelector(),
        vol.Optional(CONF_SWING_HORIZONTAL_DP): col_to_select(dps, is_dps=True),
        vol.Optional(CONF_SWING_HORIZONTAL_MODES, default={}): ObjectSelector(),
        vol.Optional(CONF_FAN_SPEED_DP): col_to_select(dps, is_dps=True),
        vol.Optional(CONF_FAN_SPEED_LIST, default=FAN_SPEEDS_DEFAULT): ObjectSelector(),
        vol.Optional(CONF_TEMPERATURE_UNIT): col_to_select(SUPPORTED_TEMPERATURES),
        vol.Optional(CONF_HEURISTIC_ACTION): bool,
    }


# Converters
def f_to_c(num):
    return (num - 32) * 5 / 9 if num else num


def c_to_f(num):
    return (num * 1.8) + 32 if num else num


def config_unit(unit):
    if unit == SupportedTemps.F:
        return UnitOfTemperature.FAHRENHEIT
    else:
        return UnitOfTemperature.CELSIUS


def _reverse_bits(value: int) -> int:
    """Reverse the low 8 bits of value."""
    result = 0
    for _ in range(8):
        result = (result << 1) | (value & 1)
        value >>= 1
    return result


def a1_checksum(frame: bytes) -> int:
    """Return the Midea A1 checksum for a 6-byte frame."""
    state = int.from_bytes(frame[:5] + b"\x00", "big")
    total = 0
    for _ in range(5):
        state >>= 8
        total += _reverse_bits(state & 0xFF)
    return _reverse_bits((256 - total) & 0xFF)


def a1_mode_name(mode) -> str:
    """Normalize a Tuya/HA mode to an A1 mode name."""
    mode_name = str(mode).lower()
    mode_name = A1_MODE_ALIASES.get(mode_name, mode_name)
    return mode_name if mode_name in A1_MODE_BITS else "cool"


def build_a1_frame(mode, temp_f, fan_mode="auto") -> bytes:
    """Build a Midea A1 Fahrenheit IR frame."""
    mode_name = a1_mode_name(mode)
    fan_bits = A1_FAN_BITS.get(str(fan_mode).lower(), 0b00)
    if mode_name in ("auto", "dry"):
        fan_bits = 0b00
    byte1 = 0x80 | (fan_bits << 3) | A1_MODE_BITS[mode_name]
    if mode_name == "fan_only":
        byte2 = 0x7E
    else:
        if temp_f is None:
            temp_f = 72
        temp_f = max(A1_MIN_TEMP_F, min(A1_MAX_TEMP_F, round(temp_f)))
        byte2 = 0x60 | (temp_f - A1_MIN_TEMP_F)
    frame = bytes([0xA1, byte1, byte2, 0xFF, 0xFF, 0])
    return frame[:5] + bytes([a1_checksum(frame)])


def a1_key_data(frame: bytes) -> str:
    """Return the Tuya IR key payload for an A1 frame (normal + inverted)."""
    inverted = bytes(byte ^ 0xFF for byte in frame)
    return f"01$$0030{frame.hex().upper()}@%$$0030{inverted.hex().upper()}@%"


class LocalTuyaClimate(LocalTuyaEntity, ClimateEntity):
    """Tuya climate device."""

    _enable_turn_on_off_backwards_compatibility = False

    def __init__(
        self,
        device,
        config_entry,
        switchid,
        **kwargs,
    ):
        """Initialize a new LocalTuyaClimate."""
        super().__init__(device, config_entry, switchid, _LOGGER, **kwargs)
        # Custom variables for Lennox
        self._device = device
        self._previous_hvac_mode = None
        self._previous_target_temp = None
        self._previous_fan_speed = None

        self._state = None
        self._state_on, self._state_off = True, False
        self._target_temperature = None
        self._target_temp_forced_to_celsius = None
        self._current_temperature = None
        self._hvac_mode: HVACMode | None = None
        self._hvac_action: HVACAction | None = None
        self._preset_mode: str | None = None
        self._swing_mode: str | None = None
        self._swing_horizontal_mode: str | None = None
        self._precision = float(self._config.get(CONF_PRECISION, DEFAULT_PRECISION))
        self._precision_target = float(
            self._config.get(CONF_TARGET_PRECISION, DEFAULT_PRECISION)
        )
        # Optional external temperature sensor (e.g. a room TH sensor) used
        # in place of the device's own current-temperature datapoint.
        self._current_temperature_entity = self._config.get(
            CONF_CURRENT_TEMPERATURE_ENTITY
        )

        # Optional Fahrenheit setpoint helper. When present, the entity is
        # Fahrenheit-native and its target is read from this helper, while the
        # temperature DP keeps its configured unit (usually whole °C).
        self._target_temperature_entity = self._config.get(
            CONF_TARGET_TEMPERATURE_ENTITY
        )
        self._auto_target_temperature_entity = (
            f"input_number.{slugify(self.name)}_target_f" if self.name else None
        )
        self._target_helper_unsub = None
        self._target_apply_unsub = None
        self._target_apply_pending = None

        # HVAC Modes
        self._hvac_mode_dp = self._config.get(CONF_HVAC_MODE_DP)
        if hvac_modes := self._config.get(CONF_HVAC_MODE_SET, {}):
            # HA HVAC Modes are all lower case.
            hvac_modes = {k.lower(): v for k, v in hvac_modes.copy().items()}

        self._preset_dp = self._config.get(CONF_PRESET_DP)
        preset_set: dict = self._config.get(CONF_PRESET_SET, {})
        # Sort Modes If the HVAC isn't supported by HA then we add it as preset.
        if self._preset_dp == self._hvac_mode_dp or not self._preset_dp:
            for k in hvac_modes.copy().keys():
                if k not in HVACMode:
                    self._preset_dp = self._hvac_mode_dp
                    preset_set[k] = hvac_modes.pop(k)

        self._preset_set = DictSelector(preset_set)
        self._hvac_mode_set = DictSelector(hvac_modes, reverse=True)

        # HVAC Actions
        self._hvac_action_dp = self._config.get(CONF_HVAC_ACTION_DP)
        if actions_set := self._config.get(CONF_HVAC_ACTION_SET, {}):
            actions_set = {k.lower(): v for k, v in actions_set.copy().items()}
        self._hvac_action_set = DictSelector(actions_set, reverse=True)

        # Fan
        self._fan_speed_dp = self._config.get(CONF_FAN_SPEED_DP)
        self._fan_speeds = DictSelector(self._config.get(CONF_FAN_SPEED_LIST, {}))

        # Swing configurations.
        self._swing_v_mode_dp = self._config.get(CONF_SWING_MODE_DP)
        self._swing_v_modes = DictSelector(self._config.get(CONF_SWING_MODES, {}))
        self._swing_h_mode_dp = self._config.get(CONF_SWING_HORIZONTAL_DP)
        self._swing_h_modes = DictSelector(
            self._config.get(CONF_SWING_HORIZONTAL_MODES, {})
        )

        # Eco!?
        self._eco_dp = self._config.get(CONF_ECO_DP)
        self._eco_value = self._config.get(CONF_ECO_VALUE, "ECO")
        self._has_presets = self._eco_dp or (self._preset_dp and self._preset_set)

        self._min_temp = self._config.get(CONF_MIN_TEMP, DEFAULT_MIN_TEMP)
        self._max_temp = self._config.get(CONF_MAX_TEMP, DEFAULT_MAX_TEMP)

        # Temperature unit
        config_temp_unit = self._config.get(CONF_TEMPERATURE_UNIT, "")
        target_unit, *current_unit = config_temp_unit.split("/")
        set_temp_unit = UnitOfTemperature.CELSIUS
        if current_unit:
            self._target_temp_forced_to_celsius = target_unit == SupportedTemps.F
            if self._target_temp_forced_to_celsius:
                self._min_temp = f_to_c(self._min_temp)
                self._max_temp = f_to_c(self._max_temp)
        else:
            set_temp_unit = config_unit(config_temp_unit)
        # The temperature DP may use a different unit than the entity's target.
        # Keep both so a Fahrenheit-native target can be backed by a Celsius DP.
        self._dp_temperature_unit = set_temp_unit
        self._mixed_temperature_units = bool(current_unit)
        self._temperature_unit = set_temp_unit
        if self._target_temperature_entity and self._mixed_temperature_units:
            _LOGGER.warning(
                "Ignoring target_temperature_entity %s for %s: mixed-unit "
                "configurations (%s) are not supported",
                self._target_temperature_entity,
                self.name,
                config_temp_unit,
            )
            self._target_temperature_entity = None
        elif self._target_temperature_entity:
            # An explicitly configured helper makes the entity Fahrenheit-native.
            self._temperature_unit = UnitOfTemperature.FAHRENHEIT

    @property
    def _is_on(self):
        """Return if the device is on."""
        return self._state and self._state != self._state_off

    @property
    def supported_features(self):
        """Flag supported features."""
        supported_features = ClimateEntityFeature(0)
        if self.has_config(CONF_TARGET_TEMPERATURE_DP):
            supported_features |= ClimateEntityFeature.TARGET_TEMPERATURE
        if self._has_presets:
            supported_features |= ClimateEntityFeature.PRESET_MODE
        if self._fan_speed_dp and self._fan_speeds:
            supported_features |= ClimateEntityFeature.FAN_MODE
        if self._swing_v_mode_dp and self._swing_v_modes:
            supported_features |= ClimateEntityFeature.SWING_MODE
        if self._swing_h_mode_dp and self._swing_h_modes:
            supported_features |= ClimateEntityFeature.SWING_HORIZONTAL_MODE

        supported_features |= ClimateEntityFeature.TURN_OFF
        supported_features |= ClimateEntityFeature.TURN_ON

        return supported_features

    @property
    def precision(self):
        """Return the precision of the system."""
        return self._precision

    @property
    def temperature_unit(self):
        """Return the unit of measurement used by the platform."""
        return self._temperature_unit

    @property
    def min_temp(self):
        """Return the minimum temperature."""
        if (value := self._helper_attribute("min")) is not None:
            return value
        if self._target_temperature_entity:
            # Helper not loaded yet: translate the DP limits to native units.
            return self._dp_to_native(self._min_temp)
        # DEFAULT_MIN_TEMP is in C
        return self._min_temp

    @property
    def max_temp(self):
        """Return the maximum temperature."""
        if (value := self._helper_attribute("max")) is not None:
            return value
        if self._target_temperature_entity:
            return self._dp_to_native(self._max_temp)
        # DEFAULT_MAX_TEMP is in C
        return self._max_temp

    @property
    def hvac_mode(self):
        """Return current operation ie. heat, cool, idle."""
        if not self._is_on:
            return HVACMode.OFF
        if not self._hvac_mode_dp:
            return HVACMode.HEAT

        return self._hvac_mode

    @property
    def hvac_modes(self):
        """Return the list of available operation modes."""
        if not self.has_config(CONF_HVAC_MODE_DP):
            return [HVACMode.OFF]

        modes = self._hvac_mode_set.names
        if self._config.get(CONF_HVAC_ADD_OFF, True) and HVACMode.OFF not in modes:
            modes.append(HVACMode.OFF)
        return modes

    @property
    def hvac_action(self):
        """Return the current running hvac operation if supported."""
        if not self._is_on:
            return HVACAction.OFF

        hvac_action = self._hvac_action
        hvac_mode = self._hvac_mode

        if (
            (self._config.get(CONF_HEURISTIC_ACTION) or not self._hvac_action_dp)
            and (target_temperature := self._target_temperature) is not None
            and (current_temperature := self._current_temperature) is not None
        ):
            # This function assumes that action changes based on target step different from current.
            target_step = self.target_temperature_step
            is_heating = current_temperature < (target_temperature - target_step)
            is_cooling = current_temperature > (target_temperature + target_step)

            if hvac_mode == HVACMode.HEAT:
                if is_heating:
                    hvac_action = HVACAction.HEATING
                elif current_temperature >= target_temperature:
                    hvac_action = HVACAction.IDLE
            elif hvac_mode == HVACMode.COOL:
                if is_cooling:
                    hvac_action = HVACAction.COOLING
                elif current_temperature <= target_temperature:
                    hvac_action = HVACAction.IDLE
            elif hvac_mode == HVACMode.HEAT_COOL:
                if is_heating:
                    hvac_action = HVACAction.HEATING
                elif is_cooling:
                    hvac_action = HVACAction.COOLING
                elif current_temperature == target_temperature:
                    hvac_action = HVACAction.IDLE
            elif hvac_mode == HVACMode.DRY:
                hvac_action = HVACAction.DRYING
            elif hvac_mode == HVACMode.FAN_ONLY:
                hvac_action = HVACAction.FAN

            self._hvac_action = hvac_action

        return hvac_action

    @property
    def preset_mode(self):
        """Return current preset."""
        mode = self.dp_value(CONF_HVAC_MODE_DP)
        if self._preset_dp == self._hvac_mode_dp and (
            mode in self._hvac_mode_set.values
        ):
            return None

        return self._preset_mode

    @property
    def preset_modes(self):
        """Return the list of available presets modes."""
        if not self._has_presets:
            return None

        presets = self._preset_set.names
        if self._eco_dp:
            presets.append(PRESET_ECO)
        return presets

    @property
    def current_temperature(self):
        """Return the current temperature.

        When an external sensor entity is configured, it is read live on
        every access so the display can never fall back to a stale
        datapoint value, regardless of the update path taken. If the
        sensor is momentarily unreadable, the last good sensor reading
        is kept instead of flipping back to the controller value.
        """
        if self._current_temperature_entity and self.hass:
            sensor_state = self.hass.states.get(self._current_temperature_entity)
            if sensor_state is not None:
                try:
                    self._current_temperature = self._converted_sensor_temperature(
                        sensor_state
                    )
                except (ValueError, TypeError):
                    pass
        return self._current_temperature

    def _converted_sensor_temperature(self, sensor_state) -> float:
        """Return a temperature sensor reading in this entity's unit."""
        sensor_value = float(sensor_state.state)
        sensor_unit = sensor_state.attributes.get("unit_of_measurement")
        if sensor_unit and sensor_unit != self._temperature_unit:
            sensor_value = TemperatureConverter.convert(
                sensor_value,
                UnitOfTemperature(sensor_unit),
                self._temperature_unit,
            )
        return sensor_value

    @property
    def target_temperature(self):
        """Return the temperature we try to reach."""
        if (value := self._helper_target_temperature()) is not None:
            return value
        return self._target_temperature

    @property
    def target_temperature_step(self):
        """Return the supported step of target temperature."""
        if (step := self._helper_attribute("step")) is not None:
            return step
        target_step = self._config.get(CONF_TEMPERATURE_STEP, DEFAULT_TEMPERATURE_STEP)
        return float(target_step)

    @property
    def fan_mode(self):
        """Return the fan setting."""
        if not (fan_value := self.dp_value(self._fan_speed_dp)):
            return None
        return self._fan_speeds.to_ha(fan_value)

    @property
    def fan_modes(self) -> list:
        """Return the list of available fan modes."""
        return self._fan_speeds.names

    @property
    def swing_mode(self) -> str | None:
        """Return the swing setting."""
        return self._swing_mode

    @property
    def swing_modes(self) -> list[str] | None:
        """Return the list of available swing modes."""
        return self._swing_v_modes.names

    @property
    def swing_horizontal_mode(self) -> str | None:
        """Return the horizontal swing setting."""
        return self._swing_horizontal_mode

    @property
    def swing_horizontal_modes(self) -> list[str] | None:
        """Return the list of available horizontal swing modes."""
        return self._swing_h_modes.names

    async def async_set_swing_mode(self, swing_mode):
        """Set new target swing operation."""
        await self._device.set_dp(
            self._swing_v_modes.to_tuya(swing_mode), self._swing_v_mode_dp
        )

    async def async_set_swing_horizontal_mode(self, swing_mode):
        """Set new target horizontal swing operation."""
        await self._device.set_dp(
            self._swing_h_modes.to_tuya(swing_mode), self._swing_h_mode_dp
        )

    def _helper_state(self):
        """Return the setpoint helper state, if it is usable."""
        if not self._target_temperature_entity or self.hass is None:
            return None
        state = self.hass.states.get(self._target_temperature_entity)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        return state

    def _helper_temperature_native(self, value, state):
        """Convert a helper value to the entity's native temperature unit."""
        unit = state.attributes.get("unit_of_measurement")
        if unit in ("°F", "F", "fahrenheit"):
            source = UnitOfTemperature.FAHRENHEIT
        elif unit in ("°C", "C", "celsius"):
            source = UnitOfTemperature.CELSIUS
        else:
            return value
        if source == self._temperature_unit:
            return value
        return TemperatureConverter.convert(value, source, self._temperature_unit)

    def _helper_attribute(self, name):
        """Return a numeric helper attribute (min/max/step) in native units."""
        state = self._helper_state()
        if state is None or (raw := state.attributes.get(name)) is None:
            return None
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        if name == "step":
            return value
        return self._helper_temperature_native(value, state)

    def _helper_target_temperature(self):
        """Return the exact setpoint held by the helper, in native units."""
        state = self._helper_state()
        if state is None:
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        return self._helper_temperature_native(value, state)

    def _sync_target_from_helper(self):
        """Keep the internal target in sync with the helper."""
        if (value := self._helper_target_temperature()) is not None:
            self._target_temperature = value

    def _ensure_target_helper_subscription(self):
        """Watch the setpoint helper for changes made outside a service call.

        The helper is often resolved lazily (the input_number platform may not
        be set up yet when the climate entity is added), so the subscription is
        armed from here rather than only from async_added_to_hass(). It is also
        re-armed on every device update: a watch that was torn down (for
        example when the entity was re-added) must not leave a stale handle
        behind, because that would make every later call a silent no-op.
        """
        if self.hass is None:
            return
        if self._target_temperature_entity is None:
            self._resolve_target_temperature_entity()
        if self._target_temperature_entity is None:
            return
        if self._target_helper_unsub is not None:
            return
        self._target_helper_unsub = async_track_state_change_event(
            self.hass,
            [self._target_temperature_entity],
            self._target_temperature_entity_changed,
        )
        _LOGGER.debug(
            "Watching setpoint helper %s for %s",
            self._target_temperature_entity,
            self.entity_id,
        )

    def _cancel_target_helper_subscription(self):
        """Stop watching the setpoint helper.

        The handle is cleared so a later ``_ensure`` call can arm a fresh
        subscription instead of early-returning on a dead one.
        """
        if self._target_helper_unsub is not None:
            self._target_helper_unsub()
            self._target_helper_unsub = None

    def _resolve_target_temperature_entity(self):
        """Resolve the explicit helper, or the conventional one for this entity."""
        if self._mixed_temperature_units:
            return
        if self._target_temperature_entity:
            self._sync_target_from_helper()
            self._ensure_target_helper_subscription()
            return
        if self.hass is None:
            return
        candidates = []
        if self.entity_id:
            object_id = self.entity_id.split(".", 1)[1]
            candidates.append(f"input_number.{object_id}_target_f")
        if self._auto_target_temperature_entity:
            candidates.append(self._auto_target_temperature_entity)
        for candidate in candidates:
            state = self.hass.states.get(candidate)
            if state is not None and state.attributes.get("unit_of_measurement") in (
                "°F",
                "F",
            ):
                self._target_temperature_entity = candidate
                # The DP keeps its configured unit; the entity becomes Fahrenheit.
                self._dp_temperature_unit = self._temperature_unit
                self._temperature_unit = UnitOfTemperature.FAHRENHEIT
                self._sync_target_from_helper()
                self._ensure_target_helper_subscription()
                return

    def _target_temperature_entity_changed(self, event):
        """Apply a target changed outside a service call.

        The helper is the source of truth, so a value changed through its own
        slider or a script has to reach the controller (DP) and the unit (A1
        frame) just like climate.set_temperature does. Changes made by
        async_set_temperature are already applied there and are skipped here.
        """
        new_state = event.data.get("new_state")
        try:
            new_target = float(new_state.state)
        except (AttributeError, TypeError, ValueError):
            self._sync_target_from_helper()
            self.async_write_ha_state()
            return

        previous = self._target_temperature
        self._sync_target_from_helper()
        self.async_write_ha_state()
        if previous is not None and abs(new_target - float(previous)) < 0.5:
            return
        self._schedule_target_apply(new_target)

    def _schedule_target_apply(self, temperature):
        """Debounce helper changes, then push the last value to the unit."""
        if self._target_apply_unsub is not None:
            self._target_apply_unsub()
        self._target_apply_pending = temperature
        self._target_apply_unsub = async_call_later(
            self.hass, TARGET_HELPER_DEBOUNCE, self._async_apply_pending_target
        )

    async def _async_apply_pending_target(self, _now):
        """Write the helper's latest value to the DP and send the A1 frame."""
        self._target_apply_unsub = None
        temperature = self._target_apply_pending
        self._target_apply_pending = None
        if temperature is None or not self.has_config(CONF_TARGET_TEMPERATURE_DP):
            return
        dp_temperature = self._native_to_dp(temperature)
        await self._device.set_dp(
            round(dp_temperature / self._precision_target),
            self._config[CONF_TARGET_TEMPERATURE_DP],
        )
        if self._state:
            await self.turn_on_led()
            await asyncio.sleep(1)
            await self.async_send_ir(
                self.hvac_mode,
                self._ir_temperature_f(temperature),
                self.fan_mode,
            )
            await asyncio.sleep(1)
            await self.turn_off_led()

    def _dp_to_native(self, value):
        """Convert a value from the DP unit to the entity's native unit."""
        if self._dp_temperature_unit == self._temperature_unit:
            return value
        return TemperatureConverter.convert(
            value, self._dp_temperature_unit, self._temperature_unit
        )

    def _native_to_dp(self, value):
        """Convert a value from the entity's native unit to the DP unit."""
        if self._dp_temperature_unit == self._temperature_unit:
            return value
        return TemperatureConverter.convert(
            value, self._temperature_unit, self._dp_temperature_unit
        )

    def _ir_temperature_f(self, temperature):
        """Return a target temperature in Fahrenheit for the A1 frame."""
        if temperature is None:
            return None
        if self._temperature_unit == UnitOfTemperature.FAHRENHEIT:
            return temperature
        return c_to_f(temperature)

    async def async_send_ir(self, mode, temperature_f, fan_mode) -> None:
        """Send a Midea A1 Fahrenheit IR frame to the controller."""
        fan_mode = fan_mode or "auto"
        frame = build_a1_frame(mode, temperature_f, fan_mode)
        mode_name = a1_mode_name(mode)
        temp_f = 72 if temperature_f is None else round(temperature_f)
        key = f"midea_{mode_name}_{temp_f}f_{str(fan_mode).lower()}"
        payload = {
            "head": IR_HEAD_A1,
            "key1": {
                "data": a1_key_data(frame),
                "data_type": 0,
                "key": key,
            },
            "devid": "",
            "ver": "3",
            "delay": 300,
            "control": "send_ir",
            "v_devid": self._device.dev_id,
            "key_num": 1,
        }
        _LOGGER.debug("Sending IR frame %s (%s)", key, frame.hex().upper())
        await self._device.set_dp(json.dumps(payload, separators=(",", ":")), 201)

    async def async_set_temperature(self, **kwargs):
        """Set new target temperature."""
        if ATTR_TEMPERATURE not in kwargs or not self.has_config(
            CONF_TARGET_TEMPERATURE_DP
        ):
            return

        temperature = kwargs[ATTR_TEMPERATURE]

        if self._target_temperature_entity and self.hass is not None:
            # The helper is the source of truth for the exact Fahrenheit target.
            exact_temperature = round(float(temperature))
            # Record the target before the helper service fires its state
            # change, so the helper listener does not send a second A1 frame.
            self._target_temperature = float(exact_temperature)
            await self.hass.services.async_call(
                "input_number",
                "set_value",
                {
                    "entity_id": self._target_temperature_entity,
                    "value": exact_temperature,
                },
                blocking=True,
            )
            ir_temperature_f = self._ir_temperature_f(exact_temperature)
            dp_temperature = self._native_to_dp(exact_temperature)
        else:
            ir_temperature_f = self._ir_temperature_f(temperature)
            if self._target_temp_forced_to_celsius:
                # Revert Temperature to Fahrenheit it was forced to celsius
                temperature = round(c_to_f(temperature))
            dp_temperature = temperature

        await self._device.set_dp(
            round(dp_temperature / self._precision_target),
            self._config[CONF_TARGET_TEMPERATURE_DP],
        )
        # The helper holds the target, so no DP echo will arrive to refresh the
        # card: publish the new setpoint ourselves, before the IR sequence.
        if self._target_temperature_entity and self.hass is not None:
            self.async_write_ha_state()
        if self._state:
            await self.turn_on_led()
            await asyncio.sleep(1)
            await self.async_send_ir(self.hvac_mode, ir_temperature_f, self.fan_mode)
            await asyncio.sleep(1)
            await self.turn_off_led()

    async def async_set_fan_mode(self, fan_mode):
        """Set new target fan mode."""
        if not self._is_on:
            await self._device.set_dp(self._state_on, self._dp_id)

        await self._device.set_dp(
            self._fan_speeds.to_tuya(fan_mode), self._fan_speed_dp
        )

        # The controller datapoint alone does not change the fan on the AC
        # unit itself - the speed also has to be in the IR frame.
        if self.hvac_mode in (HVACMode.COOL, HVACMode.HEAT, HVACMode.FAN_ONLY):
            await self.turn_on_led()
            await asyncio.sleep(1)
            await self.async_send_ir(
                self.hvac_mode,
                self._ir_temperature_f(self.target_temperature),
                fan_mode,
            )
            await asyncio.sleep(1)
            await self.turn_off_led()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode):
        """Set new target operation mode."""
        new_states = {}
        requested_mode = hvac_mode
        _LOGGER.error("Requested Mode=", hvac_mode.value)
        _LOGGER.error("Current Mode=", self.hvac_mode)
        self._previous_hvac_mode = self.hvac_mode
        self._previous_target_temperature = self.target_temperature

        if not self._state and self.hvac_mode == HVACMode.OFF:
            await self._device.set_dp(True, self._dp_id)
            await asyncio.sleep(2)
        elif hvac_mode == HVACMode.OFF:
            self._previous_hvac_mode = self.hvac_mode
            self._previous_target_temperature = self.target_temperature
            await self._device.set_dp(False, self._dp_id)
            await self.async_turn_off()
            new_states[self._dp_id] = False
            return
        await self.turn_on_led()
        await asyncio.sleep(2)
        await self.async_send_ir(
            requested_mode,
            self._ir_temperature_f(self.target_temperature),
            self.fan_mode,
        )
        await asyncio.sleep(2)
        await self.turn_off_led()
        new_states[self._hvac_mode_dp] = self._hvac_mode_set.to_tuya(hvac_mode)
        await self._device.set_dps(new_states)

    async def async_turn_on(self) -> None:
        """Turn the entity on."""
        current_hvac_mode = self.dp_value(self._hvac_mode_dp)
        await self._device.set_dp(True, self._dp_id)
        await self.async_send_ir(
            current_hvac_mode,
            self._ir_temperature_f(self.target_temperature),
            self.fan_mode,
        )

    async def async_turn_off(self) -> None:
        """Turn the entity off."""
        # The B2 4D power-off frame is not temperature-specific and is
        # verified to work on this unit, so keep it separate from the A1
        # Fahrenheit state frames.
        payload = json.dumps(
            {
                "head": IR_HEAD_B2,
                "key1": {
                    "data": "02$$0030B24D7B84E01F@%",
                    "data_type": 0,
                    "key": "power_off",
                },
                "devid": "",
                "ver": "3",
                "delay": 300,
                "control": "send_ir",
                "v_devid": self._device.dev_id,
                "key_num": 1,
            },
            separators=(",", ":"),
        )
        for _ in range(3):
            await self._device.set_dp(payload, 201)
            await asyncio.sleep(1)
        await self._device.set_dp(False, self._dp_id)

    async def async_set_preset_mode(self, preset_mode):
        """Set new target preset mode."""
        if preset_mode == PRESET_ECO:
            await self._device.set_dp(self._eco_value, self._eco_dp)
            return

        preset_value = self._preset_set.to_tuya(preset_mode)
        await self._device.set_dp(preset_value, self._preset_dp)

    async def async_added_to_hass(self) -> None:
        """Subscribe to the external temperature sensor and target helper.

        The climate entity otherwise only re-renders on its own device
        updates, so a room sensor ticking away would never refresh the
        display until the next interaction or device poll. A setpoint
        helper is watched the same way so changing it updates the card
        immediately.
        """
        self._resolve_target_temperature_entity()
        await super().async_added_to_hass()
        if self._current_temperature_entity:
            self.async_on_remove(
                async_track_state_change_event(
                    self.hass,
                    [self._current_temperature_entity],
                    self._external_temperature_changed,
                )
            )
        # The helper watch is armed and torn down by this entity itself, so
        # register the cleanup once here instead of from the arming helper.
        self.async_on_remove(self._cancel_target_helper_subscription)
        self._ensure_target_helper_subscription()

    async def async_will_remove_from_hass(self) -> None:
        """Cancel the helper watch and any pending debounced apply."""
        self._cancel_target_helper_subscription()
        if self._target_apply_unsub is not None:
            self._target_apply_unsub()
            self._target_apply_unsub = None
        await super().async_will_remove_from_hass()

    async def _external_temperature_changed(self, event) -> None:
        """Refresh the display when the external temperature sensor updates."""
        self.async_write_ha_state()

    def connection_made(self):
        """The connection has made with the device and status retrieved. configure entity based on it."""
        super().connection_made()

        match self.dp_value(self._dp_id):
            case str() as v if v.lower() in ("on", "off"):
                self._state_on = "ON" if v.isupper() else "on"
                self._state_off = "OFF" if v.isupper() else "off"
            case int() as v if not isinstance(v, bool) and v in (0, 1):
                self._state_on = 1
                self._state_off = 0

    def status_updated(self):
        """Device status was updated."""
        self._state = self.dp_value(self._dp_id)

        # Resolve the setpoint helper lazily as well: the helper platform may
        # not have been set up yet when the entity was added to hass. The watch
        # is re-armed on every update so a subscription lost across a reload is
        # restored without waiting for a restart.
        self._ensure_target_helper_subscription()

        # Update target temperature
        if self.has_config(CONF_TARGET_TEMPERATURE_DP) and (
            target_dp_value := self.dp_value(CONF_TARGET_TEMPERATURE_DP)
        ):
            self._target_temperature = target_dp_value * self._precision_target
            if self._target_temp_forced_to_celsius:
                self._target_temperature = f_to_c(self._target_temperature)
            elif self._target_temp_forced_to_celsius is None:
                self._target_temperature = self._dp_to_native(self._target_temperature)

        # Update current temperature
        if self.has_config(CONF_CURRENT_TEMPERATURE_DP) and (
            current_dp_temp := self.dp_value(CONF_CURRENT_TEMPERATURE_DP)
        ):
            self._current_temperature = current_dp_temp * self._precision
            if self._target_temp_forced_to_celsius is False:
                self._current_temperature = f_to_c(self._current_temperature)
            elif self._target_temp_forced_to_celsius is None:
                self._current_temperature = self._dp_to_native(
                    self._current_temperature
                )

        # A configured helper is the source of truth for the target, so a DP
        # echo (rounded to whole °C) never pulls it back from 67 °F to 66.2 °F.
        self._sync_target_from_helper()

        # Override current temperature from an external sensor entity when
        # configured (e.g. room TH sensor instead of the IR controller's own
        # reading). Kept in sync here as well so internal consumers such as
        # heuristic_action also run off room temperature.
        if self._current_temperature_entity and self.hass:
            sensor_state = self.hass.states.get(self._current_temperature_entity)
            if sensor_state is not None:
                try:
                    self._current_temperature = self._converted_sensor_temperature(
                        sensor_state
                    )
                except (ValueError, TypeError):
                    _LOGGER.debug(
                        "Ignoring non-numeric temperature from %s: %s",
                        self._current_temperature_entity,
                        sensor_state.state,
                    )

        # Update preset states
        if self._has_presets:
            if self.dp_value(CONF_ECO_DP) == self._eco_value:
                self._preset_mode = PRESET_ECO
            else:
                self._preset_mode = self._preset_set.to_ha(
                    self.dp_value(CONF_PRESET_DP), PRESET_NONE
                )

        # Update swing actions
        if (swing_v := self.dp_value(self._swing_v_mode_dp)) is not None:
            self._swing_mode = self._swing_v_modes.to_ha(swing_v)
        if (swing_h := self.dp_value(self._swing_h_mode_dp)) is not None:
            self._swing_horizontal_mode = self._swing_h_modes.to_ha(swing_h)

        # If device is off there is no needs to check the states.
        if not self._is_on:
            return

        # Update the HVAC Mode
        if (mode := self.dp_value(CONF_HVAC_MODE_DP)) is not None:
            self._hvac_mode = self._hvac_mode_set.to_ha(mode)

        # Update the current action
        if (action := self.dp_value(CONF_HVAC_ACTION_DP)) is not None:
            self._hvac_action = self._hvac_action_set.to_ha(action)

    async def turn_on_led(self):
        _LOGGER.error("Turning on LED for %s", self._device.friendly_name)
        if self._device.friendly_name == 'Master Bedroom AC': 
            await self.toggle_helper_button('input_boolean.master_bedroom_ac_led', 'on')
        elif self._device.friendly_name == 'Bedroom 2 AC': 
            await self.toggle_helper_button('input_boolean.bedroom_2_ac_led', 'on')
        elif self._device.friendly_name == 'Bedroom 3 AC': 
            await self.toggle_helper_button('input_boolean.bedroom_3_ac_led', 'on')
        elif self._device.friendly_name == 'Living Room AC': 
            await self.toggle_helper_button('input_boolean.living_room_ac_led', 'on')

    async def turn_off_led(self):
        _LOGGER.error("Turning off LED for %s", self._device.friendly_name)
        if self._device.friendly_name == 'Master Bedroom AC': 
            await self.toggle_helper_button('input_boolean.master_bedroom_ac_led', 'off')
        elif self._device.friendly_name == 'Bedroom 2 AC': 
            await self.toggle_helper_button('input_boolean.bedroom_2_ac_led', 'off')
        elif self._device.friendly_name == 'Bedroom 3 AC': 
            await self.toggle_helper_button('input_boolean.bedroom_3_ac_led', 'off')
        elif self._device.friendly_name == 'Living Room AC': 
            await self.toggle_helper_button('input_boolean.living_room_ac_led', 'off')

    async def toggle_helper_button(self, button_name, state):
        inputStateObject = self._device.hass.states.get(button_name)
        inputState = inputStateObject.state
        inputAttributesObject = inputStateObject.attributes.copy()
        _LOGGER.error("OFF=", inputStateObject)
        if state != inputState:
            self._device.hass.states.async_set(button_name, state, inputAttributesObject)


async_setup_entry = partial(async_setup_entry, DOMAIN, LocalTuyaClimate, flow_schema)
