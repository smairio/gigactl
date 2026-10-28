"""What the daemon says when the fans are not doing as they are told.

The failure this covers is the quiet one from #25: the curve engine tried to
drive the fans every two seconds, every attempt raised, the tick caught it and
printed to the journal — and `gfan status` went on announcing "profile max" on
a machine holding 27% duty. The user was told something was happening that had
entirely failed to happen.

Fakes come from ``daemon/conftest.py``.
"""
from conftest import Invocation  # noqa: F401  (kept for symmetry with siblings)

from gigactld import ec  # noqa: E402
from gigactld.service import INTERFACE  # noqa: E402


def _get(daemon, prop):
    return daemon._get_property(None, None, None, INTERFACE, prop)


def _driving(make_daemon, profile="max"):
    """A daemon whose engine is actually trying to drive the fans."""
    d = make_daemon()
    d.engine.set_profile(profile)
    return d


def test_a_failing_engine_says_the_profile_is_not_being_applied(make_daemon):
    d = _driving(make_daemon)
    d.ec.write_error = OSError("EC busy")
    d._tick()
    status = _get(d, "EcStatus").get_string()
    assert status, "a profile that cannot be applied must not look healthy"
    assert "max" in status, f"say which profile is not happening: {status!r}"


def test_the_chosen_profile_is_still_reported_while_it_fails(make_daemon):
    """The profile is what the user asked for; whether it is happening is a
    separate question, and collapsing the two would lose one of them."""
    d = _driving(make_daemon)
    d.ec.write_error = OSError("EC busy")
    d._tick()
    assert _get(d, "ActiveProfile").get_string() == "max"


def test_status_clears_once_the_fans_accept_writes_again(make_daemon):
    d = _driving(make_daemon)
    d.ec.write_error = OSError("EC busy")
    d._tick()
    assert _get(d, "EcStatus").get_string() != ""
    d.ec.write_error = None
    d._tick()
    assert _get(d, "EcStatus").get_string() == ""


def test_a_sustained_fault_is_logged_once_not_every_tick(make_daemon, capsys):
    """The tick runs every two seconds; a persistent fault that logged each time
    would bury the journal and tell the reader nothing new."""
    d = _driving(make_daemon)
    d.ec.write_error = OSError("EC busy")
    for _ in range(5):
        d._tick()
    assert capsys.readouterr().out.count("EC busy") == 1


def test_recovery_is_logged_too(make_daemon, capsys):
    """A warning that never retracts is worthless once the machine is fixed."""
    d = _driving(make_daemon)
    d.ec.write_error = OSError("EC busy")
    d._tick()
    d.ec.write_error = None
    capsys.readouterr()
    d._tick()
    assert capsys.readouterr().out.strip(), "recovery should say so"


def test_telemetry_keeps_flowing_while_writes_fail(make_daemon):
    """Reads and writes fail independently — losing the temperatures as well
    would take away the one thing still working."""
    d = _driving(make_daemon)
    d.ec.write_error = OSError("EC busy")
    d.ec.regs.update({0x07: 88, 0x0A: 70})
    d._tick()
    signals = [e for e in d._conn.emissions if e[1] == "Telemetry"]
    assert signals and signals[-1][2][:2] == (88, 70)


def test_a_status_change_is_announced_so_a_running_client_notices(make_daemon):
    """The window is open while this happens; it must not need a restart."""
    d = _driving(make_daemon)
    d.ec.write_error = OSError("EC busy")
    d._tick()
    changed = d._conn.properties_changed()
    assert changed is not None and "EcStatus" in changed[1]


def test_sustained_tick_failure_hands_fans_back_to_firmware(make_daemon):
    """If telemetry reads keep failing, the fans may be stuck
    at the last manual duty with nothing driving them. After the threshold
    the daemon must hand both fans back to firmware and stop claiming the
    profile."""
    d = _driving(make_daemon)

    def dead_read(off):
        raise OSError("EC gone")
    d.ec.read_u8 = dead_read
    for _ in range(d.FAILSAFE_AFTER_TICKS - 1):
        d._tick()
    assert d.engine.profile == "max", "one or two bad ticks must not trip the failsafe"
    d._tick()
    assert d.engine.profile == "firmware"
    auto = [w for w in d.ec.writes if w == (0xF9, 0xFF)]
    assert len(auto) == 2, f"both fans handed back, writes were {d.ec.writes}"
    assert "firmware" in _get(d, "EcStatus").get_string()


def test_sustained_write_failure_trips_failsafe_without_spamming(make_daemon):
    """The write-failure path reaches the watchdog through EcStatus, and a
    restore attempt that also fails must not stop the profile being dropped."""
    d = _driving(make_daemon)
    d.ec.write_error = OSError("EC busy")
    for _ in range(d.FAILSAFE_AFTER_TICKS):
        d._tick()
    assert d.engine.profile == "firmware"
    writes_after_trip = len(d.ec.writes)
    d._tick()
    assert len(d.ec.writes) == writes_after_trip, "failsafe trips once, not every tick"


def test_failsafe_retries_the_handback_until_the_ec_accepts_it(make_daemon):
    """Tripping while the EC refuses writes must not strand the fans at a
    manual duty forever: once writes land again, a later tick retries the
    firmware handback — and then stops retrying."""
    d = _driving(make_daemon)
    d.ec.write_error = OSError("EC busy")
    for _ in range(d.FAILSAFE_AFTER_TICKS):
        d._tick()
    assert d.engine.profile == "firmware"
    assert not [w for w in d.ec.writes if w == (0xF9, 0xFF)]
    d.ec.write_error = None
    d._tick()
    auto = [w for w in d.ec.writes if w == (0xF9, 0xFF)]
    assert len(auto) == 2, f"handback retried once the EC recovered: {d.ec.writes}"
    writes = len(d.ec.writes)
    d._tick()
    assert len(d.ec.writes) == writes, "landed handback is not repeated"


def test_a_read_only_ec_outranks_a_generic_write_failure(make_daemon):
    """Both are true at once, and only one of them tells the user what to do."""
    d = _driving(make_daemon)
    d.ec.unwritable = ec.READ_ONLY_REASON
    d._tick()
    assert "modprobe" in _get(d, "EcStatus").get_string()


# --- an EC lock the daemon cannot take ----------------------------------------
#
# A transaction no longer waits for ever on a lock someone else holds
# (gigactld/ec.py): it gives up after a short wait, so the daemon keeps
# answering and keeps trying. EcStatus is where it says what is in the way.

HELD = ("another program is holding the EC lock /run/gigactl/ec.lock. "
        "Run 'sudo lslocks' to see which one.")


def test_a_held_lock_is_named_in_ec_status(make_daemon):
    """Even with the fans on firmware, where a failed read alone is not
    announced: this failure has a cause the user can look up, and without it
    the window would show frozen numbers and no reason."""
    d = make_daemon()  # a fresh daemon is on firmware
    d.ec.locked_out = HELD
    d._tick()
    assert _get(d, "EcStatus").get_string() == HELD
    assert _announced(d, "EcStatus") == HELD


def test_ec_status_clears_once_the_lock_is_free(make_daemon):
    d = make_daemon()
    d.ec.locked_out = HELD
    d._tick()
    d.ec.locked_out = None
    d._tick()
    assert _get(d, "EcStatus").get_string() == ""
    assert _announced(d, "EcStatus") == ""


def test_a_held_lock_outranks_the_failsafe_story(make_daemon):
    """The failsafe still trips, and still cannot hand the fans back while the
    lock is held. The lock is the reason, and the thing a user can act on."""
    d = _driving(make_daemon)
    d.ec.locked_out = HELD
    for _ in range(d.FAILSAFE_AFTER_TICKS):
        d._tick()
    assert d.engine.profile == "firmware", "the failsafe trips all the same"
    assert _get(d, "EcStatus").get_string() == HELD


def test_a_held_lock_outranks_a_read_only_ec(make_daemon):
    """While the lock is held nothing reaches the EC at all, reads included,
    so it is the first thing to fix; the read-only advice follows once it is."""
    d = make_daemon()
    d.ec.unwritable = ec.READ_ONLY_REASON
    d.ec.locked_out = HELD
    assert _get(d, "EcStatus").get_string() == HELD


def test_a_held_lock_is_logged_once_not_every_tick(make_daemon, capsys):
    """It is in EcStatus, which is logged when it changes. A line per tick on
    top would bury the journal and say nothing new."""
    d = _driving(make_daemon)
    d.ec.locked_out = HELD
    for _ in range(5):
        d._tick()
    assert capsys.readouterr().out.count("lslocks") == 1


def test_a_request_made_while_the_lock_is_held_says_why(make_daemon):
    d = make_daemon()
    d.ec.locked_out = HELD
    inv = _call(d, "SetFanDuty", "(uu)", (0, 70))
    assert inv.error is not None and HELD in inv.error[1], inv.error


def test_choosing_a_profile_fails_out_loud_when_it_cannot_be_applied(make_daemon):
    """The periodic tick swallows a write failure on purpose, because it will
    meet the same one in two seconds. A user's own request must not: reporting
    success for a profile that never reached the hardware is the #25 bug in a
    different place."""
    from conftest import Invocation

    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import GLib

    d = make_daemon()
    d.ec.unwritable = ec.READ_ONLY_REASON
    inv = Invocation()
    d._method_call(None, ":1.5", None, INTERFACE, "SetProfile",
                   GLib.Variant("(s)", ("performance",)), inv)
    assert inv.error is not None, "SetProfile must not claim success"
    assert inv.error[0].endswith("EcNotWritable")


# --- the failsafe gives way to a user taking control back ---------------------

_CURVE = [(40, 30), (55, 40), (70, 60), (85, 80), (95, 100)]


def _call(d, method, signature=None, args=()):
    """Invoke a control method the way the bus does; returns the invocation."""
    from conftest import Invocation

    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import GLib

    params = GLib.Variant(signature, args) if signature else None
    inv = Invocation()
    d._method_call(None, ":1.5", None, INTERFACE, method, params, inv)
    return inv


def _tripped_with_refused_handback(make_daemon):
    """A daemon whose failsafe tripped while the EC refused every write, so its
    own handback to firmware never landed; the EC then recovers."""
    d = _driving(make_daemon)
    d.ec.write_error = OSError("EC busy")
    for _ in range(d.FAILSAFE_AFTER_TICKS):
        d._tick()
    assert d.engine.profile == "firmware"
    d.ec.write_error = None
    return d


def test_a_curve_set_after_a_trip_takes_control_back(make_daemon):
    """The curve editor is a way to take control back. Once its curve drives the
    fans, the banner must stop calling them abandoned — and the trip's pending
    handback must not quietly give the fans to firmware behind the curve."""
    d = _tripped_with_refused_handback(make_daemon)
    inv = _call(d, "SetCurve", "(sa(uu)b)", ("cpu", _CURVE, True))
    assert inv.error is None
    writes = len(d.ec.writes)
    d._tick()
    assert _get(d, "EcStatus").get_string() == ""
    handbacks = [w for w in d.ec.writes[writes:] if w == (0xF9, 0xFF)]
    assert not handbacks, f"fans were handed to firmware under the curve: {d.ec.writes[writes:]}"


def test_choosing_firmware_auto_after_a_trip_clears_the_warning(make_daemon):
    """Firmware auto chosen on purpose is a state, not a fault (DESIGN.md): once
    the fans are where the user asked, there is nothing left to warn about."""
    d = _tripped_with_refused_handback(make_daemon)
    inv = _call(d, "RestoreFirmware")
    assert inv.error is None
    d._tick()
    assert _get(d, "EcStatus").get_string() == ""


def _announced(d, prop):
    """The last value of ``prop`` the daemon announced via PropertiesChanged."""
    for _iface, signal, params in reversed(d._conn.emissions):
        if signal == "PropertiesChanged" and prop in params[1]:
            return params[1][prop]
    return None


def test_a_trip_is_announced_so_the_profile_row_follows(make_daemon):
    """The window and tray show the daemon's profile, not their own. A trip that
    moves it to firmware without saying so leaves them highlighting 'Max'."""
    d = _driving(make_daemon)
    d.ec.write_error = OSError("EC busy")
    for _ in range(d.FAILSAFE_AFTER_TICKS):
        d._tick()
    assert _announced(d, "ActiveProfile") == "firmware"


def test_a_refused_handback_is_not_reported_as_done(make_daemon):
    """The handback is itself an EC write, so the failure that trips the
    failsafe usually refuses it too. Claiming the fans are on firmware auto
    then would be the #25 lie pointing the other way."""
    d = _driving(make_daemon)
    d.ec.write_error = OSError("EC busy")
    for _ in range(d.FAILSAFE_AFTER_TICKS):
        d._tick()
    status = _get(d, "EcStatus").get_string()
    assert "keeps trying" in status, status


def test_once_the_ec_recovers_the_warning_clears_and_firmware_stays(make_daemon):
    """EcStatus is empty whenever the EC does as it is told (the CLI and the
    banner both rely on that). Once the retried handback lands and the EC
    answers again, nothing is wrong any more: the warning clears — announced,
    so an open window notices — and the profile stays 'firmware' until the
    user picks one, which is what tells the story."""
    d = _tripped_with_refused_handback(make_daemon)
    d._tick()
    assert _get(d, "EcStatus").get_string() == ""
    assert _announced(d, "EcStatus") == ""
    assert _get(d, "ActiveProfile").get_string() == "firmware"


def test_a_handback_that_landed_while_reads_still_fail_says_both(make_daemon):
    """Reads failing while writes still land: the handback goes through at
    once, but the daemon still cannot see the temperatures — that is still a
    problem, and the status should say where the fans are and that it is not
    over."""
    d = _driving(make_daemon)

    def dead_read(off):
        raise OSError("EC gone")
    d.ec.read_u8 = dead_read
    for _ in range(d.FAILSAFE_AFTER_TICKS):
        d._tick()
    status = _get(d, "EcStatus").get_string()
    assert "handed back to firmware auto" in status and "keeps trying" in status, status


def test_choosing_firmware_while_the_ec_still_refuses_keeps_the_handback_pending(make_daemon):
    """The app's Firmware button, the curve page and the tray all ask for
    SetProfile('firmware'). If the EC still refuses writes, that request fails,
    and the failsafe must go on trying to hand the fans back: otherwise they
    could stay at a stale duty after the EC recovers."""
    d = _driving(make_daemon)
    d.ec.write_error = OSError("EC busy")
    for _ in range(d.FAILSAFE_AFTER_TICKS):
        d._tick()
    assert _call(d, "SetProfile", "(s)", ("firmware",)).error is not None
    d.ec.write_error = None
    d._tick()
    handbacks = [w for w in d.ec.writes if w == (0xF9, 0xFF)]
    assert len(handbacks) == 2, d.ec.writes


def _trip_after_custom_curve(d):
    """A custom curve is driving the fans; then the EC stops answering (reads
    fail) long enough to trip the failsafe, and comes back."""
    assert _call(d, "SetCurve", "(sa(uu)b)", ("cpu", _CURVE, True)).error is None

    def dead_read(off):
        raise OSError("EC gone")
    d.ec.read_u8 = dead_read
    for _ in range(d.FAILSAFE_AFTER_TICKS):
        d._tick()
    assert _get(d, "ActiveProfile").get_string() == "firmware"
    del d.ec.read_u8  # the EC answers again


def test_a_trip_does_not_overwrite_the_saved_choice(make_daemon):
    """A trip is a temporary handback, not the user's decision. Whatever is
    saved next — a keyboard change, say — must keep the profile and curve the
    user chose, so a restart tries them again, as gigactld(8) promises."""
    import json
    d = make_daemon()
    _trip_after_custom_curve(d)
    assert _call(d, "SetKeyboardBrightness", "(u)", (40,)).error is None
    saved = json.load(open(d.state_path))
    assert saved["profile"] == "custom"
    assert saved["cpu"] == [list(p) for p in _CURVE]


def test_the_custom_curve_survives_a_trip(make_daemon):
    """The trip left the engine driving nothing; choosing 'custom' afterwards
    must bring back the user's curve, not fail with 'no custom curve set'."""
    d = make_daemon()
    _trip_after_custom_curve(d)
    assert _call(d, "SetProfile", "(s)", ("custom",)).error is None
    assert _get(d, "ActiveProfile").get_string() == "custom"


def test_nothing_trips_when_the_fans_are_already_on_firmware(make_daemon):
    """With firmware auto chosen there is no profile to drop and nothing to
    hand back: failing reads are logged, and nothing is written or announced."""
    d = make_daemon()  # a fresh daemon is on firmware

    def dead_read(off):
        raise OSError("EC gone")
    d.ec.read_u8 = dead_read
    for _ in range(d.FAILSAFE_AFTER_TICKS + 2):
        d._tick()
    assert not [w for w in d.ec.writes if w == (0xF9, 0xFF)], d.ec.writes
    assert _get(d, "EcStatus").get_string() == ""
