from unittest.mock import patch

from custom_components.ally_otgw.const import OPTIONS_DEFAULTS, CONF_USE_DERIVATIVE, CONF_HEATING_SYSTEM, HEATING_SYSTEM_RADIATORS
from custom_components.ally_otgw.errors import Error
from custom_components.ally_otgw.util import create_pid_controller


def warm_up_fast(use_derivative: bool):
    """A TRV next to its radiator warms up fast: the error drops from 1.4 to 0.4 in a few minutes."""
    pid = create_pid_controller({**OPTIONS_DEFAULTS, CONF_HEATING_SYSTEM: HEATING_SYSTEM_RADIATORS, CONF_USE_DERIVATIVE: use_derivative})

    now = 1000.0
    with patch("custom_components.ally_otgw.pid.monotonic", side_effect=lambda: now), patch("custom_components.ally_otgw.pid.seconds_since", side_effect=lambda t: now - t):
        pid.update_reset(Error("climate.radiator_1", 1.4), 35.0)
        for error in (1.3, 1.1, 0.9, 0.6, 0.4):
            now += 60
            pid.update(Error("climate.radiator_1", error), 35.0, 50.0)

    return pid


def test_derivative_damps_a_fast_warm_up() -> None:
    pid = warm_up_fast(True)

    assert pid.kd > 0
    assert pid.derivative < 0


def test_derivative_can_be_turned_off() -> None:
    pid = warm_up_fast(False)

    assert pid.kd == 0
    assert pid.derivative == 0
    assert pid.output == pid.proportional + pid.integral


def test_derivative_is_on_by_default() -> None:
    assert OPTIONS_DEFAULTS[CONF_USE_DERIVATIVE]
