"""Range, stale-reading, MAC, and backoff checks. No Bluetooth and no CraftBeerPi."""

from cbpi4_BrewVision.logic import (
    BACKOFF_MAX,
    BACKOFF_MIN,
    PLACEHOLDER_MAC,
    TEMP_MAX_C,
    TEMP_MIN_C,
    BatteryState,
    ReadingState,
    decode_temp_c,
    ingest_temp,
    macs_match,
    plan_retry,
    temp_in_range,
    validate_mac,
)


def test_temperature_bounds_and_decode():
    assert temp_in_range(TEMP_MIN_C)
    assert temp_in_range(TEMP_MAX_C)
    assert not temp_in_range(TEMP_MIN_C - 0.01)
    assert not temp_in_range(TEMP_MAX_C + 0.01)
    assert not temp_in_range(float("nan"))
    assert decode_temp_c(bytes([25, 4])) == 25.4
    assert decode_temp_c(bytes([111, 0])) is None


def test_corrupt_sample_does_not_refresh_the_stale_timer():
    state = ReadingState()
    temp, publish, last = ingest_temp(state, 111, 0, 2, 0)
    assert temp is None and publish is False and state.last_reading is None
    temp, publish, last = ingest_temp(state, 20, 0, 2, 0)
    assert (temp, publish) == (20.0, True)
    assert ingest_temp(state, 21, 1, 2, last)[1] is False
    assert state.clear_if_stale(21.0, 20) is True
    assert ingest_temp(state, 22, 21.5, 30, last)[1] is True


def test_placeholder_mac_is_rejected_and_real_mac_normalizes():
    assert validate_mac("aa-bb-cc-dd-ee-ff") == "AA:BB:CC:DD:EE:FF"
    for bad in ("", None, PLACEHOLDER_MAC, "##-##-##-##-##-##"):
        try:
            validate_mac(bad)
        except ValueError as exc:
            assert "placeholder" in str(exc).lower()
        else:
            raise AssertionError("expected ValueError for %r" % (bad,))
    assert macs_match("aa-bb-cc-dd-ee-ff", "AA:BB:CC:DD:EE:FF")
    assert not macs_match(PLACEHOLDER_MAC, PLACEHOLDER_MAC)


def test_backoff_caps_and_resets():
    assert plan_retry(BACKOFF_MIN, False) == (2.0, 4.0)
    assert plan_retry(16, False) == (16.0, BACKOFF_MAX)
    assert plan_retry(BACKOFF_MAX, False) == (BACKOFF_MAX, BACKOFF_MAX)
    assert plan_retry(16, True) == (BACKOFF_MIN, BACKOFF_MIN)


def test_battery_starts_unknown_and_zero_is_a_real_reading():
    state = BatteryState()
    assert state.value is None
    assert state.consider(0, 0, 30) == "push"
    assert state.value == 0
    assert state.consider(0, 1, 30) == "throttled"
    assert state.consider(101, 100, 30) == "invalid"
    assert state.value == 0
