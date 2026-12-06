"""Integration tests using Home Assistant's own test harness.

The device is replaced with a fake so these run offline, but everything above
the socket — coordinator, entity state, service plumbing — is exercised for
real.
"""

from __future__ import annotations

import datetime as dt
from unittest.mock import Mock, patch

import pytest
from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_EFFECT,
    ATTR_RGB_COLOR,
    ATTR_RGBW_COLOR,
    ATTR_WHITE,
    ColorMode,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    CONF_HOST,
    CONF_NAME,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.surplife.const import (
    CONF_MAC,
    DOMAIN,
    SERVICE_APPLY_PRESET,
    SERVICE_CLEAR_TIMER,
    SERVICE_SET_SCRIBBLE,
    SERVICE_SET_SEGMENTS,
    SERVICE_SET_TIMER,
)
from custom_components.surplife.protocol import SurplifeState, Timer

from . import golden

HOST = "192.168.1.50"
LIGHT = "light.soffit_west"


def _state(
    power: bool = True, pattern: int = 0x6E, speed: int = 80
) -> SurplifeState:
    """A state frame in plain-colour mode.

    The default pattern byte is ``0x6E``, which is what the device reports after
    a plain ``E0 01`` colour command and is *not* a documented effect id. The
    factory value ``0x65`` would parse as "Static Gradient" even though the
    device was never asked for it, so tests that want a colour start from a
    frame that does not claim a pattern; a test that wants a real pattern sets
    ``pattern`` to an effect id and drives it through the effect path.
    """
    from custom_components.surplife.protocol.state import parse_state

    frame = bytearray(golden.STATE_PRISTINE_INNER)
    frame[6] = 0x23 if power else 0x24
    frame[8] = pattern
    frame[9] = speed
    return parse_state(bytes(frame))


@pytest.fixture
def fake_client():
    """A stand-in for SurplifeClient with the same surface.

    Every client method is a plain ``Mock``, not an ``AsyncMock``: the
    coordinator calls the client through :func:`asyncio.to_thread`, so an
    ``AsyncMock`` would return a coroutine object instead of a value.
    """
    with patch(
        "custom_components.surplife.coordinator.SurplifeClient", autospec=True
    ) as factory:
        client = factory.return_value
        client.get_state = Mock(side_effect=lambda: _state())
        client.set_power = Mock()
        client.set_color = Mock()
        client.set_levels = Mock()
        client.set_warm_white = Mock()
        client.set_effect = Mock()
        client.set_segments = Mock()
        client.set_scribble = Mock(return_value=2)
        client.sync_clock = Mock(return_value=dt.datetime(2026, 11, 2, 12, 0))
        client.get_timers = Mock(
            return_value=[
                Timer(slot=1, active=True, hour=20, minute=0, action=0x23, repeat_mask=0xFE),
                *[Timer(slot=n, active=False) for n in range(2, 7)],
            ]
        )
        client.set_timer = Mock()
        client.clear_timer = Mock()
        client.close = Mock()
        yield client


@pytest.fixture
async def entry(hass: HomeAssistant, fake_client):
    """Set up the integration with a fake device."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Soffit West",
        data={
            CONF_HOST: HOST,
            CONF_NAME: "Soffit West",
            CONF_MAC: "AABBCCDDEEFF",
            "hw_version": "AK001-ZJ21413",
            "firmware_info": "+ok=B6_26_20240514_ZG-BL-UFO",
            "led_count": 35,
        },
        unique_id="AABBCCDDEEFF",
    )
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry


async def test_light_is_created(hass: HomeAssistant, entry) -> None:
    """The controller appears as a light entity."""
    state = hass.states.get(LIGHT)
    assert state is not None
    assert state.state == STATE_ON


async def test_light_reports_supported_features(hass: HomeAssistant, entry) -> None:
    """RGBW, white and effects are advertised; colour temp is not."""
    attributes = hass.states.get(LIGHT).attributes
    assert ColorMode.RGBW in attributes["supported_color_modes"]
    assert ColorMode.WHITE in attributes["supported_color_modes"]
    assert ColorMode.COLOR_TEMP not in attributes["supported_color_modes"]
    assert attributes["supported_features"] & 4  # EFFECT


async def test_effect_list_is_the_native_set(hass: HomeAssistant, entry) -> None:
    """The effect list is the 24 native effects plus a way out of pattern mode.

    ``Static`` is first so the card can always return to a plain colour; the
    rest are the native effect names and nothing else.
    """
    effects = hass.states.get(LIGHT).attributes["effect_list"]
    assert effects[0] == "Static"
    assert len(effects) == 25
    assert "Wave" in effects
    assert "Rainbow Bridge" in effects
    assert "Static Gradient" in effects
    # flux_led's generic list must not leak in.
    assert "colorloop" not in effects
    assert "red_fade" not in effects


async def test_turn_off(hass: HomeAssistant, entry, fake_client) -> None:
    await hass.services.async_call(
        "light", "turn_off", {ATTR_ENTITY_ID: LIGHT}, blocking=True
    )
    fake_client.set_power.assert_called_once_with(False)


async def test_turn_on_with_rgb(hass: HomeAssistant, entry, fake_client) -> None:
    """An RGB request writes the colour channels and zeroes the W channel."""
    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_RGB_COLOR: (255, 0, 0), ATTR_BRIGHTNESS: 255},
        blocking=True,
    )
    fake_client.set_levels.assert_called_once_with(
        red=255, green=0, blue=0, white=0, write_mode=0x00
    )


async def test_rgb_is_scaled_by_brightness(hass: HomeAssistant, entry, fake_client) -> None:
    """Brightness multiplies the colour, since the device has one value byte."""
    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_RGB_COLOR: (255, 0, 0), ATTR_BRIGHTNESS: 128},
        blocking=True,
    )
    fake_client.set_levels.assert_called_once_with(
        red=128, green=0, blue=0, white=0, write_mode=0x00
    )


async def test_rgb_state_is_optimistic(hass: HomeAssistant, entry) -> None:
    """Colour survives even though the firmware never echoes it."""
    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_RGB_COLOR: (0, 0, 255), ATTR_BRIGHTNESS: 255},
        blocking=True,
    )
    state = hass.states.get(LIGHT)
    assert state.attributes["rgb_color"] == (0, 0, 255)
    assert state.attributes["color_mode"] == ColorMode.RGBW


async def test_colour_is_reported_before_anything_is_commanded(
    hass: HomeAssistant, entry
) -> None:
    """A freshly loaded light must still expose a colour to the frontend.

    The firmware never echoes colour, so on a cold start there is nothing to
    read back. Home Assistant takes both the colour wheel's position and the
    white slider's value from ``rgbw_color``, and the Lovelace card tints its
    icon from ``rgb_color``. Reporting ``None`` for either while claiming
    ``color_mode: rgbw`` makes the frontend drop the colour controls
    completely: the card shows a switch and a brightness slider and no way to
    pick a colour.

    This is a regression test for exactly that. It must hold with no command
    issued at all, which is what a restart looks like.
    """
    state = hass.states.get(LIGHT)
    assert state.attributes["color_mode"] == ColorMode.RGBW
    assert state.attributes["rgbw_color"] is not None
    assert state.attributes["rgb_color"] is not None


async def test_bare_turn_on_keeps_the_colour_controls(
    hass: HomeAssistant, entry
) -> None:
    """``turn_on`` with no arguments must not wipe the colour attributes.

    This is the path a user hits by tapping the entity in the UI: no colour is
    passed, so nothing is converted, and the reported mix has to survive.
    """
    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_RGB_COLOR: (255, 0, 0)},
        blocking=True,
    )
    await hass.services.async_call(
        "light", "turn_off", {ATTR_ENTITY_ID: LIGHT}, blocking=True
    )
    await hass.services.async_call(
        "light", "turn_on", {ATTR_ENTITY_ID: LIGHT}, blocking=True
    )

    state = hass.states.get(LIGHT)
    assert state.state == STATE_ON
    assert state.attributes["color_mode"] == ColorMode.RGBW
    assert state.attributes["rgbw_color"] is not None
    assert state.attributes["rgb_color"] == (255, 0, 0)


async def test_bare_turn_on_resumes_the_device_last_status(
    hass: HomeAssistant, entry, fake_client
) -> None:
    """A timer turn-on must not paint anything, exactly like the app's switch.

    The app's power button sends only ``71 23 0f`` and the controller brings
    back whatever it was last showing. Re-sending our remembered state instead
    is what repainted the strip white on every timer turn-on: on a cold start
    the only "remembered" colour is the neutral placeholder Home Assistant
    needs so its colour controls do not disappear.
    """
    fake_client.get_state = Mock(side_effect=lambda: _state(power=False))
    await hass.data[DOMAIN][entry.entry_id].async_refresh()
    fake_client.set_levels.reset_mock()
    fake_client.set_effect.reset_mock()
    fake_client.set_warm_white.reset_mock()
    fake_client.set_power.reset_mock()

    await hass.services.async_call(
        "light", "turn_on", {ATTR_ENTITY_ID: LIGHT}, blocking=True
    )

    fake_client.set_power.assert_called_once_with(True)
    fake_client.set_levels.assert_not_called()
    fake_client.set_effect.assert_not_called()
    fake_client.set_warm_white.assert_not_called()


async def test_bare_turn_on_after_a_colour_resumes_it_on_the_device(
    hass: HomeAssistant, entry, fake_client
) -> None:
    """A colour commanded earlier is left to the controller to resume.

    The device keeps its last status across a power-off, so the right command
    is the power byte; re-sending the colour would only add a flash and, after
    a restart, would repaint the placeholder white.
    """
    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_RGB_COLOR: (255, 0, 0)},
        blocking=True,
    )
    await hass.services.async_call(
        "light", "turn_off", {ATTR_ENTITY_ID: LIGHT}, blocking=True
    )
    fake_client.set_levels.reset_mock()
    fake_client.set_effect.reset_mock()
    fake_client.set_power.reset_mock()

    await hass.services.async_call(
        "light", "turn_on", {ATTR_ENTITY_ID: LIGHT}, blocking=True
    )

    fake_client.set_power.assert_called_once_with(True)
    fake_client.set_levels.assert_not_called()
    fake_client.set_effect.assert_not_called()


async def test_bare_turn_on_with_brightness_does_not_paint_a_cold_strip(
    hass: HomeAssistant, entry, fake_client
) -> None:
    """Brightness on a never-driven strip powers on without inventing white."""
    fake_client.get_state = Mock(side_effect=lambda: _state(power=False))
    await hass.data[DOMAIN][entry.entry_id].async_refresh()
    fake_client.set_levels.reset_mock()
    fake_client.set_effect.reset_mock()
    fake_client.set_warm_white.reset_mock()
    fake_client.set_power.reset_mock()

    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_BRIGHTNESS: 100},
        blocking=True,
    )

    fake_client.set_power.assert_called_once_with(True)
    fake_client.set_levels.assert_not_called()
    fake_client.set_warm_white.assert_not_called()


async def test_bare_turn_on_with_brightness_dims_a_known_colour(
    hass: HomeAssistant, entry, fake_client
) -> None:
    """An explicit brightness is honoured once a real colour is known."""
    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_RGB_COLOR: (255, 0, 0)},
        blocking=True,
    )
    await hass.services.async_call(
        "light", "turn_off", {ATTR_ENTITY_ID: LIGHT}, blocking=True
    )
    fake_client.set_levels.reset_mock()
    fake_client.set_effect.reset_mock()
    fake_client.set_power.reset_mock()

    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_BRIGHTNESS: 100},
        blocking=True,
    )

    # The colour is re-issued at the new level, so no white flash occurs.
    assert fake_client.set_levels.called
    kwargs = fake_client.set_levels.call_args.kwargs
    assert kwargs["red"] == 100
    assert kwargs["white"] == 0
    fake_client.set_power.assert_called_once_with(True)


async def test_white_mode_clears_the_colour(
    hass: HomeAssistant, entry
) -> None:
    """White-only mode reports no colour, and the frontend must agree.

    ``rgbw_color`` is ``None`` here on purpose: the W channel is the light
    source, so there is no colour to show. Home Assistant requires this to be
    consistent with ``color_mode``, and it offers the white slider instead.
    """
    await hass.services.async_call(
        "light", "turn_on", {ATTR_ENTITY_ID: LIGHT, ATTR_WHITE: 200}, blocking=True
    )

    state = hass.states.get(LIGHT)
    assert state.attributes["color_mode"] == ColorMode.WHITE
    assert state.attributes["rgbw_color"] is None
    assert state.attributes["rgb_color"] is None


async def test_white_is_the_w_channel_not_an_rgb_mix(
    hass: HomeAssistant, entry, fake_client
) -> None:
    """``rgbw_color=(0, 0, 0, 255)`` must light the white LED alone.

    This is the whole point of the RGBW model. Emulating white with three
    colour LEDs wastes them, looks different, and is dimmer.
    """
    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_RGBW_COLOR: (0, 0, 0, 255)},
        blocking=True,
    )
    fake_client.set_levels.assert_called_once_with(
        red=0, green=0, blue=0, white=100, write_mode=0x00
    )
    fake_client.set_color.assert_not_called()

    state = hass.states.get(LIGHT)
    assert state.attributes["rgbw_color"] == (0, 0, 0, 255)
    assert state.attributes["color_mode"] == ColorMode.RGBW


async def test_rgbw_mix_uses_both_channels(
    hass: HomeAssistant, entry, fake_client
) -> None:
    """A partial mix writes colour and white together."""
    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_RGBW_COLOR: (255, 0, 0, 128), ATTR_BRIGHTNESS: 255},
        blocking=True,
    )
    fake_client.set_levels.assert_called_once_with(
        red=255, green=0, blue=0, white=50, write_mode=0x00
    )
    state = hass.states.get(LIGHT)
    assert state.attributes["rgbw_color"] == (255, 0, 0, 128)


async def test_effect_can_be_set(hass: HomeAssistant, entry, fake_client) -> None:
    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_EFFECT: "Meteor"},
        blocking=True,
    )
    fake_client.set_effect.assert_called()
    assert hass.states.get(LIGHT).attributes["effect"] == "Meteor"


async def test_white_mode_is_tracked(hass: HomeAssistant, entry, fake_client) -> None:
    """Setting warm white switches the reported colour mode."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    await coordinator.async_set_white(200)
    fake_client.set_warm_white.assert_called_once_with(78)  # 200/255 -> 78%
    assert hass.states.get(LIGHT).attributes["color_mode"] == ColorMode.WHITE


async def test_scribble_service(hass: HomeAssistant, entry, fake_client) -> None:
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_SCRIBBLE,
        {ATTR_ENTITY_ID: LIGHT, "pattern": "20xred 15xblue"},
        blocking=True,
    )
    fake_client.set_scribble.assert_called()
    leds = fake_client.set_scribble.call_args.args[0]
    assert len(leds) == 35
    assert leds[0].rgb == (255, 0, 0)
    assert leds[34].rgb == (0, 0, 255)


async def test_scribble_service_pads_short_pattern(
    hass: HomeAssistant, entry, fake_client
) -> None:
    """A short pattern is padded with dark LEDs so rendering is deterministic."""
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_SCRIBBLE,
        {ATTR_ENTITY_ID: LIGHT, "pattern": "5xred"},
        blocking=True,
    )
    leds = fake_client.set_scribble.call_args.args[0]
    assert len(leds) == 35
    assert all(led.is_off for led in leds[5:])


async def test_scribble_rejects_overflow(hass: HomeAssistant, entry) -> None:
    from homeassistant.exceptions import HomeAssistantError

    with pytest.raises(HomeAssistantError, match="35"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_SCRIBBLE,
            {ATTR_ENTITY_ID: LIGHT, "pattern": "40xred"},
            blocking=True,
        )


async def test_segments_service(hass: HomeAssistant, entry, fake_client) -> None:
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_SEGMENTS,
        {ATTR_ENTITY_ID: LIGHT, "colors": ["#ff0000", "green", [0, 0, 255]]},
        blocking=True,
    )
    colors = fake_client.set_segments.call_args.args[0]
    assert colors[0] == (255, 0, 0)
    assert colors[1] == (0, 255, 0)
    assert colors[2] == (0, 0, 255)


async def test_set_timer_service(hass: HomeAssistant, entry, fake_client) -> None:
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_TIMER,
        {
            ATTR_ENTITY_ID: LIGHT,
            "slot": 3,
            "time": dt.time(18, 30),
            "action": "on",
            "repeat": "weekdays",
        },
        blocking=True,
    )
    kwargs = fake_client.set_timer.call_args.kwargs
    assert kwargs["slot"] == 3
    assert kwargs["hour"] == 18
    assert kwargs["minute"] == 30
    assert kwargs["repeat_mask"] == 0x3E


async def test_clear_timer_service(hass: HomeAssistant, entry, fake_client) -> None:
    await hass.services.async_call(
        DOMAIN, SERVICE_CLEAR_TIMER, {ATTR_ENTITY_ID: LIGHT, "slot": 2}, blocking=True
    )
    fake_client.clear_timer.assert_called_once_with(2)


async def test_apply_preset_service(hass: HomeAssistant, entry, fake_client) -> None:
    await hass.services.async_call(
        DOMAIN,
        SERVICE_APPLY_PRESET,
        {ATTR_ENTITY_ID: LIGHT, "preset": "christmas"},
        blocking=True,
    )
    fake_client.set_effect.assert_called()


async def test_led_count_sensor(hass: HomeAssistant, entry) -> None:
    state = hass.states.get("sensor.soffit_west_led_count")
    assert state is not None
    assert state.state == "35"


async def test_mode_sensor(hass: HomeAssistant, entry) -> None:
    state = hass.states.get("sensor.soffit_west_mode")
    assert state is not None
    assert state.state == "static"


async def test_effect_select(hass: HomeAssistant, entry, fake_client) -> None:
    state = hass.states.get("select.soffit_west_effect")
    assert state is not None
    assert "Wave" in state.attributes["options"]
    await hass.services.async_call(
        "select",
        "select_option",
        {ATTR_ENTITY_ID: "select.soffit_west_effect", "option": "Strobe"},
        blocking=True,
    )
    fake_client.set_effect.assert_called()


async def test_unload(hass: HomeAssistant, entry) -> None:
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    # An unloaded entity's state lingers as ``unavailable`` with the restored
    # flag set, which is normal Home Assistant behaviour; what matters is that
    # it is no longer live.
    state = hass.states.get(LIGHT)
    assert state is None or state.state == STATE_UNAVAILABLE


# -- poll failure tolerance ------------------------------------------------


async def test_single_poll_failure_keeps_entities_available(
    hass: HomeAssistant, entry, fake_client
) -> None:
    """One missed poll must not mark the strip unavailable.

    The controllers stop answering for a couple of seconds after a multi-paint
    scribble render, which can span a whole poll at the default interval.
    """
    from custom_components.surplife.protocol import SurplifeConnectionError

    fake_client.get_state.side_effect = SurplifeConnectionError("no reply")
    await hass.data[DOMAIN][entry.entry_id].async_refresh()
    await hass.async_block_till_done()

    state = hass.states.get(LIGHT)
    assert state is not None
    assert state.state == STATE_ON


async def test_repeated_poll_failures_mark_unavailable(
    hass: HomeAssistant, entry, fake_client
) -> None:
    """A run of failures is a real outage and must be reported."""
    from custom_components.surplife.protocol import SurplifeConnectionError

    fake_client.get_state.side_effect = SurplifeConnectionError("no reply")
    for _ in range(3):
        await hass.data[DOMAIN][entry.entry_id].async_refresh()
        await hass.async_block_till_done()

    state = hass.states.get(LIGHT)
    assert state is not None
    assert state.state == STATE_UNAVAILABLE


async def test_poll_recovers_after_transient_failure(
    hass: HomeAssistant, entry, fake_client
) -> None:
    """A good poll clears the failure count."""
    from custom_components.surplife.protocol import SurplifeConnectionError

    fake_client.get_state.side_effect = SurplifeConnectionError("no reply")
    await hass.data[DOMAIN][entry.entry_id].async_refresh()
    await hass.async_block_till_done()

    fake_client.get_state.side_effect = None
    fake_client.get_state.return_value = _state()
    await hass.data[DOMAIN][entry.entry_id].async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get(LIGHT).state == STATE_ON
    assert hass.data[DOMAIN][entry.entry_id]._failures == 0


async def test_white_selects_the_warm_white_channel(
    hass: HomeAssistant, entry, fake_client
) -> None:
    """``light.turn_on`` with ``white`` must use the white channel, not RGB.

    The controller has a separate warm-white channel. Falling through to the
    brightness branch would send grey RGB instead, which looks different and
    wastes the strip's white LED.
    """
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": LIGHT, "white": 180},
        blocking=True,
    )
    fake_client.set_warm_white.assert_called_once_with(71)  # 180/255 -> 71%
    fake_client.set_color.assert_not_called()

    state = hass.states.get(LIGHT)
    assert state.attributes["color_mode"] == "white"


async def test_white_then_brightness_stays_on_the_white_channel(
    hass: HomeAssistant, entry, fake_client
) -> None:
    """A later brightness change must not silently switch back to RGB."""
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": LIGHT, "white": 255}, blocking=True
    )
    fake_client.set_warm_white.reset_mock()
    fake_client.set_color.reset_mock()

    await hass.services.async_call(
        "light", "turn_on", {"entity_id": LIGHT, "brightness": 100}, blocking=True
    )
    fake_client.set_color.assert_not_called()
    fake_client.set_warm_white.assert_called_once()


# -- timer sensor ----------------------------------------------------------


async def test_timer_sensor_reports_device_timers(hass: HomeAssistant, entry) -> None:
    """The timers sensor must reflect the hardware, not an empty cache.

    It previously reported 0 forever: the sensor reads ``runtime.timers``, but
    nothing ever populated it. The device in fact has one timer configured.
    """
    state = hass.states.get("sensor.soffit_west_timers")
    assert state is not None
    assert state.state == "1"
    assert state.attributes["slot_1"].startswith("20:00")
    assert state.attributes["slot_2"] == "unset"


async def test_writing_a_timer_refreshes_the_sensor(
    hass: HomeAssistant, entry, fake_client
) -> None:
    """After a timer write the sensor must show the new list immediately."""
    fake_client.get_timers.return_value = [
        Timer(slot=1, active=True, hour=20, minute=0, action=0x23, repeat_mask=0xFE),
        Timer(slot=5, active=True, hour=6, minute=30, action=0x23, repeat_mask=0x3E),
    ]

    await hass.services.async_call(
        "surplife",
        "set_timer",
        {
            "entity_id": LIGHT,
            "slot": 5,
            "time": "06:30:00",
            "action": "on",
            "repeat": "weekdays",
        },
        blocking=True,
    )

    state = hass.states.get("sensor.soffit_west_timers")
    assert state.state == "2"
    assert state.attributes["slot_5"].startswith("06:30")


async def test_timer_read_failure_does_not_block_setup(
    hass: HomeAssistant, entry, fake_client
) -> None:
    """A controller that will not answer a timer query is still usable.

    Timers are diagnostic; the light itself works without them.
    """
    from custom_components.surplife.protocol import SurplifeConnectionError

    fake_client.get_timers.side_effect = SurplifeConnectionError("no reply")
    await hass.data[DOMAIN][entry.entry_id].async_load_timers()

    assert hass.states.get(LIGHT).state == STATE_ON
    # The last known timers are kept rather than wiped, so the sensor still
    # describes the controller instead of claiming it has none.
    assert hass.states.get("sensor.soffit_west_timers").state == "1"


# -- recolouring a running pattern -----------------------------------------


async def test_colour_recolours_the_running_pattern(
    hass: HomeAssistant, entry, fake_client
) -> None:
    """The colour wheel recolours the pattern instead of cancelling it.

    This is the whole point of putting colour on the light card: with a pattern
    showing, moving the wheel changes that pattern's palette. It must not fall
    through to a flat ``set_levels`` colour, which would silently stop the
    animation the user was trying to recolour.
    """
    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_EFFECT: "Wave"},
        blocking=True,
    )
    fake_client.set_effect.reset_mock()
    fake_client.set_levels.reset_mock()

    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_RGB_COLOR: (0, 128, 255)},
        blocking=True,
    )

    # Re-sent as an effect with the new palette, not as a flat colour.
    assert fake_client.set_effect.called
    fake_client.set_levels.assert_not_called()
    assert hass.states.get(LIGHT).attributes["effect"] == "Wave"
    assert "#0080ff" in hass.states.get(LIGHT).attributes["palette"]


async def test_recolour_keeps_the_effect_running(
    hass: HomeAssistant, entry, fake_client
) -> None:
    """The reported effect survives a recolour, so the card stays in step."""
    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_EFFECT: "Breathe"},
        blocking=True,
    )
    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_RGB_COLOR: (255, 0, 128)},
        blocking=True,
    )

    state = hass.states.get(LIGHT)
    assert state.attributes["effect"] == "Breathe"
    # Still a live colour for the wheel, so the controls do not disappear.
    assert state.attributes["rgbw_color"] is not None


async def test_recolour_is_remembered_for_next_time(
    hass: HomeAssistant, entry
) -> None:
    """A recolour is saved, so re-picking the effect keeps the new colour."""
    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_EFFECT: "Chase"},
        blocking=True,
    )
    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_RGB_COLOR: (10, 20, 30)},
        blocking=True,
    )

    saved = entry.options.get("effects", {}).get("Chase")
    assert saved is not None, "the recoloured palette was not persisted"
    assert saved["colors"], "the saved palette is empty"

    # The real invariant: what was saved is exactly what the card reports, so
    # re-selecting the effect restores the colour the user just chose rather
    # than the palette it had before.
    reported = hass.states.get(LIGHT).attributes["palette"]
    assert reported, "the card shows no palette for the recoloured effect"
    from custom_components.surplife.light import _hexw

    assert reported[0] == _hexw(tuple(saved["colors"][0])), (
        f"{reported[0]} != {_hexw(tuple(saved['colors'][0]))}"
    )


async def test_static_effect_leaves_pattern_mode(
    hass: HomeAssistant, entry, fake_client
) -> None:
    """Choosing ``Static`` returns to a flat colour, so the wheel works again.

    Without this escape hatch, recolouring a pattern would trap the user in
    pattern mode with no way back to a plain colour from the card.
    """
    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_EFFECT: "Wave"},
        blocking=True,
    )
    fake_client.set_levels.reset_mock()

    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_EFFECT: "Static"},
        blocking=True,
    )

    assert hass.states.get(LIGHT).attributes["effect"] == "Static"
    assert fake_client.set_levels.called


async def test_stale_pattern_byte_does_not_resurrect_an_effect(
    hass: HomeAssistant, entry, fake_client
) -> None:
    """A plain colour must not be undone by the poll reading a stale byte.

    Verified on hardware: after an ``E0 01`` colour command the controller keeps
    reporting the *previous* effect id in the pattern byte. Believing it would
    bring back a pattern the user just left.
    """
    # Drive a real pattern, then leave it with a flat colour.
    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_EFFECT: "Wave"},
        blocking=True,
    )
    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_EFFECT: "Static"},
        blocking=True,
    )
    # The device now keeps reporting "Wave" in the sticky pattern byte.
    fake_client.get_state = Mock(side_effect=lambda: _state(pattern=1))

    await hass.data[DOMAIN][entry.entry_id].async_refresh()

    assert hass.states.get(LIGHT).attributes["effect"] == "Static"


async def test_wheel_touch_keeps_the_rest_of_the_palette(
    hass: HomeAssistant, entry, fake_client
) -> None:
    """One colour from the wheel replaces slot one, not the whole palette.

    The card can only express a single colour, so treating its request as the
    palette meant that touching the wheel once collapsed a three-colour
    ``Chase`` to one colour and destroyed the palette the user had just built
    in Configure. That is a data-loss bug, not a preference.
    """
    from custom_components.surplife.settings import EFFECTS_KEY

    # A three-colour palette, as the Configure panel would save it.
    options = dict(entry.options)
    options[EFFECTS_KEY] = {
        "Chase": {
            "colors": [[255, 0, 0, 0], [0, 255, 0, 0], [0, 0, 255, 0]],
            "speed": 50,
            "density": 50,
            "direction": 1,
        }
    }
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.async_block_till_done()

    await hass.services.async_call(
        "light", "turn_on", {ATTR_ENTITY_ID: LIGHT, ATTR_EFFECT: "Chase"}, blocking=True
    )
    await hass.services.async_call(
        "light",
        "turn_on",
        {ATTR_ENTITY_ID: LIGHT, ATTR_RGB_COLOR: (255, 0, 255)},
        blocking=True,
    )

    palette = hass.states.get(LIGHT).attributes["palette"]
    assert len(palette) == 3, f"the palette was collapsed to {palette}"
    # Slot one took the new colour; the other two are untouched.
    assert palette[0].startswith("#ff00ff")
    assert palette[1].startswith("#00ff00")
    assert palette[2].startswith("#0000ff")

    # And the same is true of what was persisted.
    saved = entry.options[EFFECTS_KEY]["Chase"]["colors"]
    assert [tuple(c) for c in saved] == [
        (255, 0, 255, 0),
        (0, 255, 0, 0),
        (0, 0, 255, 0),
    ]


async def test_the_wheel_shows_the_effects_first_colour(
    hass: HomeAssistant, entry
) -> None:
    """The wheel sits on the colour the effect starts with, not a stale one.

    If the wheel disagreed with the strip, the first touch would jump the
    colour somewhere unrelated -- and before the palette fix, it also replaced
    every other colour.
    """
    from custom_components.surplife.settings import EFFECTS_KEY

    options = dict(entry.options)
    options[EFFECTS_KEY] = {
        "Chase": {
            "colors": [[10, 20, 30, 0], [0, 255, 0, 0]],
            "speed": 50,
            "density": 50,
            "direction": 1,
        }
    }
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.async_block_till_done()

    await hass.services.async_call(
        "light", "turn_on", {ATTR_ENTITY_ID: LIGHT, ATTR_EFFECT: "Chase"}, blocking=True
    )

    rgbw = hass.states.get(LIGHT).attributes["rgbw_color"]
    assert tuple(rgbw[:3]) == (10, 20, 30)
