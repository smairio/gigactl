"""What the daemon keeps as the user's fan choice.

A manual duty (``gfan 70``) or a failsafe trip takes the fans for a while, but
neither is a choice the user wants back after a restart. Whatever is saved
meanwhile — a keyboard change, a turbo toggle — must keep the profile or curve
they chose, because that is what the next start restores.

Fakes come from ``daemon/conftest.py``.
"""
import json

from conftest import Invocation

import gi
import pytest

gi.require_version("Gio", "2.0")
from gi.repository import GLib  # noqa: E402

from gigactld.service import INTERFACE  # noqa: E402

_CURVE = [(40, 30), (55, 40), (70, 60), (85, 80), (95, 100)]


def _call(d, method, signature=None, args=()):
    """Invoke a control method the way the bus does; returns the invocation."""
    params = GLib.Variant(signature, args) if signature else None
    inv = Invocation()
    d._method_call(None, ":1.5", None, INTERFACE, method, params, inv)
    return inv


def _get(d, prop):
    return d._get_property(None, None, None, INTERFACE, prop)


def _saved(d):
    with open(d.state_path) as f:
        return json.load(f)


def _manual_duty_over_a_curve(d):
    """The user draws a custom curve, then sets a manual duty over it."""
    assert _call(d, "SetCurve", "(sa(uu)b)", ("cpu", _CURVE, True)).error is None
    assert _call(d, "SetFanDuty", "(uu)", (0, 70)).error is None


def _trip(d):
    """The EC stops answering long enough to trip the failsafe, then answers
    again."""
    def dead_read(off):
        raise OSError("EC gone")
    d.ec.read_u8 = dead_read
    for _ in range(d.FAILSAFE_AFTER_TICKS):
        d._tick()
    assert _get(d, "ActiveProfile").get_string() == "firmware"
    del d.ec.read_u8  # the EC answers again


def _trip_over_a_curve(d):
    """The user draws a custom curve, then the failsafe trips."""
    assert _call(d, "SetCurve", "(sa(uu)b)", ("cpu", _CURVE, True)).error is None
    _trip(d)


def test_a_manual_duty_does_not_overwrite_the_saved_choice(make_daemon):
    """The next save after a manual duty — a keyboard change, say — must keep
    the curve the user chose. Saving 'manual' instead loses it: a start
    restores 'manual' as firmware auto."""
    d = make_daemon()
    _manual_duty_over_a_curve(d)
    assert _call(d, "SetKeyboardBrightness", "(u)", (40,)).error is None
    saved = _saved(d)
    assert saved["profile"] == "custom"
    assert saved["cpu"] == [list(p) for p in _CURVE]


@pytest.mark.parametrize("method, signature, args, profile", [
    ("SetProfile", "(s)", ("quiet",), "quiet"),
    ("SetCurve", "(sa(uu)b)", ("cpu", _CURVE, True), "custom"),
    ("RestoreFirmware", None, (), "firmware"),
], ids=["profile", "curve", "firmware"])
def test_the_next_fan_choice_replaces_the_kept_one(make_daemon, method,
                                                    signature, args, profile):
    """The choice kept through a manual duty is kept only until the user makes
    a new one. From then on the new one is saved."""
    d = make_daemon()
    assert _call(d, "SetProfile", "(s)", ("max",)).error is None
    assert _call(d, "SetFanDuty", "(uu)", (0, 70)).error is None
    assert _call(d, method, signature, args).error is None
    assert _saved(d)["profile"] == profile


def test_a_split_curve_keeps_its_other_half_after_a_manual_duty(make_daemon):
    """With the curves split, the curve editor sends only the fan being edited,
    and through a manual duty it keeps showing the user's curves. The other
    fan must keep its own curve then, not take a copy of the one just drawn."""
    d = make_daemon()
    gpu = [(40, 50), (55, 60), (70, 70), (85, 90), (95, 100)]
    assert _call(d, "SetCurve", "(sa(uu)b)", ("cpu", _CURVE, False)).error is None
    assert _call(d, "SetFanDuty", "(uu)", (0, 70)).error is None
    assert _call(d, "SetCurve", "(sa(uu)b)", ("gpu", gpu, False)).error is None
    saved = _saved(d)
    assert saved["cpu"] == [list(p) for p in _CURVE]
    assert saved["gpu"] == [list(p) for p in gpu]


def test_a_trip_during_a_manual_duty_keeps_the_users_curve(make_daemon):
    """The failsafe exists for a manual duty the daemon can no longer watch, so
    it may well trip during one. What it sets aside must be the user's curve,
    not the manual duty."""
    d = make_daemon()
    _manual_duty_over_a_curve(d)
    _trip(d)
    assert _call(d, "SetKeyboardBrightness", "(u)", (40,)).error is None
    saved = _saved(d)
    assert saved["profile"] == "custom"
    assert saved["cpu"] == [list(p) for p in _CURVE]


@pytest.mark.parametrize("take_fans", [_manual_duty_over_a_curve, _trip_over_a_curve],
                         ids=["manual-duty", "trip"])
def test_a_refused_fan_choice_leaves_the_fans_where_they_are(make_daemon, take_fans):
    """A choice the daemon refuses, such as a profile name it does not know,
    changes nothing. The kept curve must not quietly take the fans back from
    a manual duty, or from the failsafe."""
    d = make_daemon()
    take_fans(d)
    profile = _get(d, "ActiveProfile").get_string()
    assert _call(d, "SetProfile", "(s)", ("silent",)).error is not None
    writes = len(d.ec.writes)
    d._tick()
    assert _get(d, "ActiveProfile").get_string() == profile
    assert d.ec.writes[writes:] == [], "the kept curve drove the fans"
