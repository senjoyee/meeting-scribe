"""Tray state-machine tests.

The important property: recording and processing are independent. Blocking a
new recording while the previous one is still transcribing would lose the start
of a back-to-back meeting, and processing a long call takes minutes.

Only state derivation is tested — no pystray icon is constructed, so this runs
headless.
"""

from __future__ import annotations

import threading

import pytest

from scribe.tray import State, TrayApp, make_icon


class FakeApp:
    """TrayApp's state logic without pystray."""

    def __init__(self):
        self.recording = None
        self._jobs = 0
        self._error = False
        self._lock = threading.Lock()
        self._recording_flag = False

    _is_recording = lambda self: self._recording_flag  # noqa: E731
    _derive_state = TrayApp._derive_state


@pytest.fixture
def app():
    return FakeApp()


def test_fresh_app_is_idle(app):
    assert app._derive_state() is State.IDLE


def test_recording_shows_recording(app):
    app._recording_flag = True
    assert app._derive_state() is State.RECORDING


def test_processing_shows_processing(app):
    app._jobs = 1
    assert app._derive_state() is State.PROCESSING


def test_recording_outranks_processing(app):
    """Recording is the state you must not miss, so it wins the icon."""
    app._recording_flag = True
    app._jobs = 2
    assert app._derive_state() is State.RECORDING


def test_error_shows_only_when_otherwise_idle(app):
    app._error = True
    assert app._derive_state() is State.ERROR
    app._jobs = 1
    assert app._derive_state() is State.PROCESSING


def test_returns_to_idle_once_jobs_finish(app):
    app._jobs = 2
    app._jobs -= 1
    assert app._derive_state() is State.PROCESSING
    app._jobs -= 1
    assert app._derive_state() is State.IDLE


def test_several_jobs_can_be_in_flight(app):
    """Back-to-back meetings can queue more than one recording to process."""
    app._jobs = 3
    assert app._derive_state() is State.PROCESSING
    app._recording_flag = True
    assert app._derive_state() is State.RECORDING


# -- icons ---------------------------------------------------------------


def test_every_state_renders_a_distinct_icon():
    icons = {s: make_icon(s).tobytes() for s in State}
    assert len(set(icons.values())) == len(State)


def test_icons_are_non_empty_rgba():
    for state in State:
        icon = make_icon(state)
        assert icon.mode == "RGBA"
        assert icon.getbbox() is not None


def test_recording_icon_differs_in_shape_not_only_colour():
    """Shape carries the state too, for colour-blindness and busy backgrounds.

    The red square covers more pixels than any of the circles.
    """
    def opaque(state):
        alpha = make_icon(state).getchannel("A")
        return sum(1 for a in alpha.tobytes() if a > 0)

    assert opaque(State.RECORDING) > opaque(State.IDLE)
