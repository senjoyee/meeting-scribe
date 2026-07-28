"""Hotkey parsing tests. Pure — no Windows API calls."""

from __future__ import annotations

import pytest

from scribe.hotkey import (
    MOD_ALT,
    MOD_CONTROL,
    MOD_NOREPEAT,
    MOD_SHIFT,
    HotkeyError,
    parse_hotkey,
)


def test_the_default_hotkey_parses():
    mods, vk = parse_hotkey("ctrl+alt+r")
    assert mods & MOD_CONTROL and mods & MOD_ALT
    assert vk == ord("R")


def test_parsing_is_case_insensitive_and_ignores_spacing():
    assert parse_hotkey("Ctrl + Alt + R") == parse_hotkey("ctrl+alt+r")


def test_norepeat_is_always_set():
    """Without it, holding the combo fires the callback hundreds of times."""
    mods, _ = parse_hotkey("ctrl+alt+r")
    assert mods & MOD_NOREPEAT


def test_function_keys_are_supported():
    _, vk = parse_hotkey("ctrl+f9")
    assert vk == 0x70 + 8


def test_digits_are_supported():
    _, vk = parse_hotkey("ctrl+shift+1")
    assert vk == ord("1")


def test_shift_modifier_is_recognised():
    mods, _ = parse_hotkey("ctrl+shift+r")
    assert mods & MOD_SHIFT


def test_control_alias_is_accepted():
    assert parse_hotkey("control+alt+r") == parse_hotkey("ctrl+alt+r")


def test_a_bare_key_is_rejected():
    """Binding 'r' alone would fire every time the user typed the letter."""
    with pytest.raises(HotkeyError, match="no modifier"):
        parse_hotkey("r")


def test_modifiers_with_no_key_are_rejected():
    with pytest.raises(HotkeyError, match="No key"):
        parse_hotkey("ctrl+alt")


def test_unknown_key_is_rejected():
    with pytest.raises(HotkeyError, match="Unrecognised"):
        parse_hotkey("ctrl+alt+banana")


def test_two_non_modifier_keys_are_rejected():
    with pytest.raises(HotkeyError, match="More than one"):
        parse_hotkey("ctrl+r+t")


def test_empty_hotkey_is_rejected():
    with pytest.raises(HotkeyError, match="Empty"):
        parse_hotkey("   ")
