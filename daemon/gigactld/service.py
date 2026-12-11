"""D-Bus system-bus service.

The daemon owns its well-known name, broadcasts a ``Telemetry`` signal every
poll interval, runs the automatic fan-curve engine on that same tick, and
exposes fan-control methods (all gated by polkit).
"""
from __future__ import annotations

import copy
import signal
import time

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

from . import __version__  # noqa: E402
from . import authz, curve, ec as ec_mod, fans, keyboard, mailbox, state, turbo  # noqa: E402
from .telemetry import read_telemetry  # noqa: E402

_ERR = "io.github.smairio.gigactl.Error"

# What EcStatus says while a tripped failsafe's trouble lasts. The app shows
# these after "Nothing is reaching the hardware: ", hence the lower-case start.
# The two must stay distinct: the handback is an EC write too, and the failure
# that trips the failsafe usually refuses it as well. Once the EC answers again
# and the fans are on firmware, EcStatus is empty — nothing is wrong any more,
# and the profile reading 'firmware' is what tells the story.
_FAILSAFE_LANDED = (
    "the fans could not be controlled for several seconds, so they were "
    "handed back to firmware auto. The daemon keeps trying to reach them.")
_FAILSAFE_PENDING = (
    "the fans could not be controlled for several seconds, and handing them "
    "back to firmware auto failed too. The daemon keeps trying.")

BUS_NAME = "io.github.smairio.gigactl"
OBJECT_PATH = "/io/github/smairio/gigactl"
INTERFACE = "io.github.smairio.gigactl.Control"

INTROSPECTION_XML = f"""
<node>
  <interface name="{INTERFACE}">
    <method name="SetFanDuty">
      <arg name="fan"     type="u" direction="in"/>
      <arg name="percent" type="u" direction="in"/>
    </method>
    <method name="RestoreFirmware"/>
    <method name="SetProfile">
      <arg name="name" type="s" direction="in"/>
    </method>
    <method name="SetCurve">
      <arg name="which"  type="s"     direction="in"/>
      <arg name="points" type="a(uu)" direction="in"/>
      <arg name="linked" type="b"     direction="in"/>
    </method>
    <method name="SetKeyboardColor">
      <arg name="r" type="u" direction="in"/>
      <arg name="g" type="u" direction="in"/>
      <arg name="b" type="u" direction="in"/>
    </method>
    <method name="SetKeyboardBrightness">
      <arg name="percent" type="u" direction="in"/>
    </method>
    <method name="SetKeyboardEnabled">
      <arg name="on" type="b" direction="in"/>
    </method>
    <method name="SetTurboBoost">
      <arg name="enabled" type="b" direction="in"/>
    </method>
    <signal name="Telemetry">
      <arg name="cpu_temp"  type="u"/>
      <arg name="gpu_temp"  type="u"/>
      <arg name="fan1_rpm"      type="u"/>
      <arg name="fan2_rpm"      type="u"/>
      <arg name="fan1_duty_pct" type="u"/>
      <arg name="fan2_duty_pct" type="u"/>
    </signal>
    <property name="DaemonVersion" type="s" access="read"/>
    <!-- Empty when the Embedded Controller is doing what it is told. Otherwise
         one plain sentence naming what is wrong and what to do about it, so a
         client can show it without having to attempt a write to find out. A
         machine whose EC refuses writes still reports temperatures perfectly
         (#25), and nothing else on this interface reveals the difference. -->
    <property name="EcStatus" type="s" access="read"/>
    <property name="ActiveProfile" type="s" access="read"/>
    <!-- The same six numbers as the Telemetry signal, read on demand. The signal
         is for anything that stays running; this is for one-shot readers such as
         `gfan status`, which cannot wait out a poll interval. Deliberately never
         announced via PropertiesChanged — a client that wants a stream wants the
         signal, not a property notification every two seconds. -->
    <property name="Telemetry" type="(uuuuuu)" access="read"/>
    <!-- (enabled, r, g, b, brightness_pct) — what the GUI shows as selected -->
    <property name="KeyboardState" type="(buuuu)" access="read"/>
    <!-- (linked, cpu_points, gpu_points) — the shape the curve editor loads.
         Empty point lists mean the engine is driving nothing (firmware/manual). -->
    <property name="Curves" type="(ba(uu)a(uu))" access="read"/>
    <!-- Live intel_pstate state: TurboBoost reads the sysfs knob every
         time (tuned/PowerDevil can move it behind us); TurboAvailable is
         False where the knob does not exist at all. -->
    <property name="TurboBoost" type="b" access="read"/>
    <property name="TurboAvailable" type="b" access="read"/>
  </interface>
</node>
"""


def _keyboard_variant(kbd: keyboard.KeyboardState | None) -> GLib.Variant:
    """Wire shape for the ``KeyboardState`` property. The D-Bus adapter lives
    here rather than on ``KeyboardState`` so the hardware module stays free of
    GLib; when nothing has been set yet we report the firmware default the EC
    itself boots with, which is honest rather than a guess."""
    k = kbd or keyboard.KeyboardState()
    return GLib.Variant("(buuuu)", (k.enabled, k.r, k.g, k.b, k.brightness_pct))


def _curves_variant(engine: curve.ProfileEngine) -> GLib.Variant:
    """Wire shape for the ``Curves`` property: the curves the engine is actually
    driving, so opening the editor on a named profile shows that profile's shape
    rather than an invented one. Firmware/manual report empty lists, because in
    those states the engine drives nothing."""
    cpu = [tuple(p) for p in engine.curve_for(curve.CPU_FAN)]
    gpu = [tuple(p) for p in engine.curve_for(curve.GPU_FAN)]
    return GLib.Variant("(ba(uu)a(uu))", (engine.linked, cpu, gpu))


class Daemon:
    # Ticks are 2s apart; 3 consecutive failures (~6s) with no successful
    # drive means the fans may be stranded at a manual duty — trip the
    # failsafe and hand them back to firmware.
    FAILSAFE_AFTER_TICKS = 3

    def __init__(self, ec, interval_s: int = 2,
                 authorizer: authz.Authorizer | None = None) -> None:
        self.ec = ec
        self.interval_s = interval_s
        self.authorizer = authorizer or authz.Authorizer()
        self._conn: Gio.DBusConnection | None = None
        self._node = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION_XML)
        self._loop = GLib.MainLoop()
        self.engine = curve.ProfileEngine(hysteresis=curve.HYSTERESIS_C)
        # Lazily created on first keyboard set (see _remember_keyboard): while
        # it's None the daemon writes no keyboard section and re-applies nothing,
        # so a fan-only user's backlight is never touched.
        self.keyboard: keyboard.KeyboardState | None = None
        self.turbo = turbo.TurboControl()
        # The turbo choice the user made through us (None = never): only a
        # made choice is persisted and re-applied at boot, so a machine
        # managed by tuned/systemd alone is never fought by the daemon.
        self._turbo_choice: bool | None = None
        # (available, enabled) as last announced; see _sync_turbo.
        self._last_turbo: tuple[bool, bool] | None = None
        self.state_path = state.DEFAULT_PATH
        # Why the engine's last attempt to drive the fans came to nothing, and
        # the status last announced — kept so a condition repeating every two
        # seconds is reported once rather than every tick.
        self._engine_fault: str | None = None
        self._last_ec_status = ""
        self._tick_failures = 0
        self._failsafe_tripped = False
        self._failsafe_restored = False
        # The user's fan choice (state.snapshot's fan part), set aside while a
        # manual duty or a failsafe trip has the fans. Neither is the user's
        # decision to restore after a restart: saves keep this instead, and
        # the user's next fan choice starts from it.
        self._kept_choice: dict | None = None

    # --- lifecycle -----------------------------------------------------------
    def run(self) -> None:
        Gio.bus_own_name(
            Gio.BusType.SYSTEM,
            BUS_NAME,
            Gio.BusNameOwnerFlags.NONE,
            self._on_bus_acquired,
            self._on_name_acquired,
            self._on_name_lost,
        )
        # GLib-level signal handling so systemd's SIGTERM (and Ctrl-C) quit the
        # loop promptly — Python's own signal handlers can stall under GLib.
        for sig in (signal.SIGINT, signal.SIGTERM):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self._on_signal)
        self._loop.run()

    def _on_signal(self) -> bool:
        # Clean-stop failsafe: hand the fans back to firmware so a stop never
        # leaves them frozen. (Crash is covered by `gigactld --restore-firmware`
        # in the unit's ExecStopPost.)
        print("gigactld: shutting down; handing fans back to firmware", flush=True)
        try:
            for f in fans.FANS:
                fans.restore_auto(self.ec, f)
        except Exception as exc:
            print(f"gigactld: firmware restore on shutdown failed: {exc}", flush=True)
        self._loop.quit()
        return GLib.SOURCE_REMOVE

    def _on_bus_acquired(self, conn: Gio.DBusConnection, name: str) -> None:
        self._conn = conn
        # introspection/property registration is best-effort: even if a
        # PyGObject quirk rejects it, the Telemetry broadcast below still works.
        try:
            conn.register_object(
                OBJECT_PATH,
                self._node.interfaces[0],
                self._method_call,   # method_call
                self._get_property,  # get_property
                None,                # set_property
            )
        except Exception as exc:  # pragma: no cover - environment dependent
            print(f"gigactld: object registration skipped ({exc})", flush=True)
        self._restore_saved_state()
        self._subscribe_sleep(conn)
        GLib.timeout_add_seconds(self.interval_s, self._tick)
        self._tick()  # emit + apply immediately, don't wait a full interval

    def _restore_saved_state(self) -> None:
        data = state.load(self.state_path)
        if not data:
            return
        try:
            state.restore(self.engine, data)
            print(f"gigactld: restored profile '{self.engine.profile}'", flush=True)
        except Exception as exc:
            print(f"gigactld: could not restore saved profile: {exc}", flush=True)
        # Keyboard is optional: only re-apply if we actually saved one, so a
        # fresh install doesn't force the firmware default onto the backlight.
        kd = data.get("keyboard")
        if kd:
            self.keyboard = keyboard.KeyboardState.from_dict(kd)
            self._apply_keyboard("boot")
        # Turbo likewise: only re-apply a choice made through the daemon.
        if "turbo_enabled" in data:
            self._turbo_choice = bool(data["turbo_enabled"])
            try:
                self.turbo.set_enabled(self._turbo_choice)
                print(f"gigactld: turbo {'enabled' if self._turbo_choice else 'disabled'} (restored)", flush=True)
            except Exception as exc:
                print(f"gigactld: could not restore turbo choice: {exc}", flush=True)

    def _apply_keyboard(self, why: str) -> None:
        """Re-drive the backlight to the remembered state, if the user has set
        one. Best-effort and self-contained — it runs from a signal callback, so
        an exception must not escape into the GLib loop."""
        if self.keyboard is None:
            return
        try:
            self.keyboard.apply(self.ec)
            print(f"gigactld: keyboard re-applied ({why})", flush=True)
        except Exception as exc:
            print(f"gigactld: keyboard apply failed ({why}): {exc}", flush=True)

    def _subscribe_sleep(self, conn: Gio.DBusConnection) -> None:
        """Listen for logind's PrepareForSleep so we can re-apply the backlight
        on resume (the EC drops it across suspend). Receiving a broadcast signal
        needs no extra D-Bus policy."""
        try:
            conn.signal_subscribe(
                "org.freedesktop.login1",           # sender
                "org.freedesktop.login1.Manager",   # interface
                "PrepareForSleep",                  # signal
                "/org/freedesktop/login1",          # path
                None,                               # arg0 filter
                Gio.DBusSignalFlags.NONE,
                self._on_prepare_for_sleep,
            )
        except Exception as exc:  # pragma: no cover - environment dependent
            print(f"gigactld: could not subscribe to logind sleep signal ({exc})", flush=True)

    def _on_prepare_for_sleep(self, conn, sender, path, iface, signal_name, params):
        # PrepareForSleep(true) fires before sleep, (false) after resume; the
        # backlight only needs re-driving on the resume edge.
        (going_to_sleep,) = params.unpack()
        if not going_to_sleep:
            self._apply_keyboard("resume")

    def _on_name_acquired(self, conn, name: str) -> None:
        print(f"gigactld: owning {name} (EC backend: {self.ec.backend.name})", flush=True)
        # Say it here as well as on the property: a user asking "why is nothing
        # happening" reaches for systemctl status long before they think to
        # inspect a D-Bus property.
        status = self.ec_status()
        if status:
            print(f"gigactld: {status}", flush=True)

    def _on_name_lost(self, conn, name: str) -> None:
        print(f"gigactld: lost name {name}; is another instance running?", flush=True)
        self._loop.quit()

    # --- D-Bus surface -------------------------------------------------------
    def _get_property(self, conn, sender, path, iface, prop):
        if prop == "DaemonVersion":
            return GLib.Variant("s", __version__)
        if prop == "ActiveProfile":
            return GLib.Variant("s", self.engine.profile)
        if prop == "EcStatus":
            return GLib.Variant("s", self.ec_status())
        if prop == "Telemetry":
            try:
                t = read_telemetry(self.ec)
            except Exception as exc:  # reached from the GLib dispatcher
                print(f"gigactld: telemetry read failed: {exc}", flush=True)
                return None
            return GLib.Variant("(uuuuuu)",
                                (t.cpu_temp, t.gpu_temp, t.fan1_rpm, t.fan2_rpm,
                                 t.fan1_duty_pct, t.fan2_duty_pct))
        if prop == "KeyboardState":
            return _keyboard_variant(self.keyboard)
        if prop == "Curves":
            return _curves_variant(self.engine)
        if prop == "TurboAvailable":
            return GLib.Variant("b", self.turbo.state()[0])
        if prop == "TurboBoost":
            return GLib.Variant("b", self.turbo.state()[1])
        return None

    def ec_status(self) -> str:
        """Why the EC is not doing as it is told, or "" when it is.

        Asked fresh rather than remembered, so a machine that is fixed while the
        daemon runs stops complaining on its own.
        """
        # An EC lock we cannot take outranks the rest: while it lasts nothing
        # reaches the EC at all, reads included, so it is the first thing to
        # fix. A read-only EC outranks a generic write failure: both are true
        # at once when the module lacks write support, and only one of them
        # tells the user what to do about it.
        return (self.ec.lock_fault() or self.ec.unwritable_reason()
                or self._engine_fault or "")

    def _sync_ec_status(self) -> None:
        """Log and announce the EC status, but only when it changes.

        A fault that persists is not news on every tick; a transition is. The
        announcement matters as much as the log — a window is often open while
        this happens, and should not need restarting to notice.
        """
        status = self.ec_status()
        if status == self._last_ec_status:
            return
        self._last_ec_status = status
        print(f"gigactld: {status}" if status
              else "gigactld: the EC is accepting writes again", flush=True)
        self._notify_properties(EcStatus=GLib.Variant("s", status))

    def _notify_properties(self, **changed: GLib.Variant) -> None:
        """Emit ``PropertiesChanged`` so a running GUI or tray reflects state it
        did not set itself — another client, or a manual duty override flipping
        the profile to 'manual'. (The boot restore needs no emit: it runs before
        the bus name is acquired, so nobody is listening yet.) Best-effort: a
        failed emit must never break the call that triggered it."""
        if self._conn is None:
            return
        try:
            self._conn.emit_signal(
                None, OBJECT_PATH,
                "org.freedesktop.DBus.Properties", "PropertiesChanged",
                GLib.Variant("(sa{sv}as)", (INTERFACE, changed, [])),
            )
        except Exception as exc:
            print(f"gigactld: could not emit PropertiesChanged: {exc}", flush=True)

    def _notify_fan_state(self) -> None:
        """Profile and curves always change together — one emission covers both."""
        self._notify_properties(
            ActiveProfile=GLib.Variant("s", self.engine.profile),
            Curves=_curves_variant(self.engine))

    def _notify_keyboard(self) -> None:
        self._notify_properties(KeyboardState=_keyboard_variant(self.keyboard))

    def _method_call(self, conn, sender, path, iface, method, params, invocation):
        try:
            if method == "SetFanDuty":
                self._set_fan_duty(sender, params, invocation)
            elif method == "RestoreFirmware":
                self._restore_firmware(sender, invocation)
            elif method == "SetProfile":
                self._set_profile(sender, params, invocation)
            elif method == "SetCurve":
                self._set_curve(sender, params, invocation)
            elif method == "SetKeyboardColor":
                self._set_keyboard_color(sender, params, invocation)
            elif method == "SetKeyboardBrightness":
                self._set_keyboard_brightness(sender, params, invocation)
            elif method == "SetKeyboardEnabled":
                self._set_keyboard_enabled(sender, params, invocation)
            elif method == "SetTurboBoost":
                self._set_turbo_boost(sender, params, invocation)
            else:
                invocation.return_dbus_error(f"{_ERR}.UnknownMethod", method)
        except ec_mod.EcNotWritable as exc:
            # A known cause with a known remedy — worth its own error name so a
            # client can recognise it, and its own message so the user is not
            # handed a bare errno as they were in #25.
            invocation.return_dbus_error(f"{_ERR}.EcNotWritable", str(exc))
        except Exception as exc:  # never let an exception escape into GLib
            invocation.return_dbus_error(f"{_ERR}.Failed", str(exc))

    def _authorized(self, sender, invocation,
                    action: str = authz.ACTION_CONTROL_FANS,
                    what: str = "the fans") -> bool:
        if self.authorizer.check(sender, action):
            return True
        invocation.return_dbus_error(
            f"{_ERR}.NotAuthorized", f"not authorized to control {what}")
        return False

    def _set_fan_duty(self, sender, params, invocation) -> None:
        fan, percent = params.unpack()
        try:
            targets = fans.expand(fan)
        except ValueError as exc:
            invocation.return_dbus_error(f"{_ERR}.InvalidArgs", str(exc))
            return
        if not 0 <= percent <= 100:
            invocation.return_dbus_error(f"{_ERR}.InvalidArgs", f"bad percent {percent}")
            return
        if not self._authorized(sender, invocation):
            return

        target_raw = mailbox.pct_to_byte(percent)
        for f in targets:
            fans.set_duty(self.ec, f, percent)
        rejected = self._verify(targets, target_raw)
        if rejected:
            # any rejection reverts EVERY fan we touched, not just the bad one,
            # so a partial failure can't strand a sibling in manual mode.
            for f in targets:
                fans.restore_auto(self.ec, f)
            invocation.return_dbus_error(
                f"{_ERR}.WriteRejected",
                f"fan(s) {rejected} did not accept the duty; all reverted to firmware auto")
            return
        # manual is a transient override — stop the engine fighting it, but do
        # NOT persist it: the user's choice is kept aside, so it stays saved and
        # is restored on the next start/reboot.
        self._keep_choice()
        self.engine.set_manual()
        self._rearm_failsafe()
        self._notify_fan_state()
        invocation.return_value(None)

    def _restore_firmware(self, sender, invocation) -> None:
        if not self._authorized(sender, invocation):
            return
        self._choose(lambda engine: engine.set_profile(curve.FIRMWARE))
        for f in fans.FANS:
            fans.restore_auto(self.ec, f)
        # Only once the handback has landed: if the EC refused it, the error
        # goes back to the caller and a tripped failsafe keeps retrying.
        self._rearm_failsafe()
        self._persist()
        self._notify_fan_state()
        invocation.return_value(None)

    def _verify(self, targets, target_raw: int) -> list:
        """Return the fans that never took the write. The duty register snaps
        to the commanded value, so a short settle suffices — no long ramp poll,
        keeping the main loop responsive."""
        rejected = list(targets)
        for _ in range(3):  # ~0.6s total, shared across all fans
            time.sleep(0.2)
            rejected = [f for f in rejected
                        if not fans.duty_matches(target_raw, fans.read_duty(self.ec, f))]
            if not rejected:
                return []
        return rejected

    # --- telemetry loop ------------------------------------------------------
    def _tick(self) -> bool:
        reached = False  # did this tick read the EC and drive what it had to?
        try:
            t = read_telemetry(self.ec)
            self._conn.emit_signal(
                None, OBJECT_PATH, INTERFACE, "Telemetry",
                GLib.Variant(
                    "(uuuuuu)",
                    (t.cpu_temp, t.gpu_temp, t.fan1_rpm, t.fan2_rpm,
                     t.fan1_duty_pct, t.fan2_duty_pct),
                ),
            )
            self._run_engine(t.cpu_temp, t.gpu_temp, quiet=True)
            if self._engine_fault and not self._failsafe_tripped:
                self._note_tick_failure()
            else:
                self._tick_failures = 0
                reached = True
        except ec_mod.EcLockUnavailable:
            # Already EcStatus, which _sync_ec_status logs when it changes; a
            # line per tick on top would bury the journal and say nothing new.
            self._note_tick_failure()
        except Exception as exc:
            print(f"gigactld: tick failed: {exc}", flush=True)
            self._note_tick_failure()
        if self._failsafe_tripped:
            if not self._failsafe_restored:
                # Refused by the same failure that tripped us, most likely; so
                # keep trying every tick until the EC takes the fans back.
                self._failsafe_restored = self._try_restore_fans()
            self._engine_fault = self._failsafe_status(reached)
        self._sync_turbo()
        self._sync_ec_status()
        return True  # keep the timeout running

    def _try_restore_fans(self) -> bool:
        """Best-effort firmware handback of both fans; True iff both landed."""
        landed = True
        for f in fans.FANS:
            try:
                fans.restore_auto(self.ec, f)
            except Exception:
                landed = False
        return landed

    def _rearm_failsafe(self) -> None:
        """The user has taken control again. Forget the trip — including a
        handback still waiting to be retried, which would otherwise land on the
        next tick and hand the fans to firmware underneath the user's choice —
        and count failures from zero."""
        self._failsafe_tripped = False
        self._failsafe_restored = False
        self._tick_failures = 0
        self._engine_fault = None

    def _keep_choice(self) -> None:
        """Set the user's fan choice aside before a manual duty or a trip
        empties the engine. Only the first of them does: by the second, the
        engine holds the manual duty or the trip's handback, not a choice."""
        if self._kept_choice is None:
            self._kept_choice = state.snapshot(self.engine)

    def _choose(self, change) -> None:
        """Make the user's next fan choice: ``change`` applied to the engine.
        After a manual duty or a trip it starts from the choice kept aside, so
        a custom curve, or the other fan's half of a split one, is not lost.
        That happens on a copy, which becomes the engine only if the change is
        accepted: a refused one leaves the manual duty or the trip in charge.
        The new choice then replaces the kept one."""
        engine = self.engine
        if self._kept_choice:
            engine = copy.deepcopy(engine)
            state.restore(engine, self._kept_choice)
        change(engine)
        self.engine = engine
        self._kept_choice = None

    def _note_tick_failure(self) -> None:
        """Count a failed tick; on the threshold, trip the failsafe.

        Tripping drops the profile to firmware at once, whether or not the
        handback can land — claiming 'max' while nothing drives the fans is the
        #25 failure this watchdog exists to end. The tick then hands the fans
        back (best-effort per fan) and keeps retrying until it lands.
        """
        if self.engine.profile == curve.FIRMWARE and not self._failsafe_tripped:
            return  # firmware already has the fans: no profile to drop
        self._tick_failures += 1
        if self._tick_failures < self.FAILSAFE_AFTER_TICKS or self._failsafe_tripped:
            return
        self._failsafe_tripped = True
        self._failsafe_restored = False
        self._keep_choice()
        self.engine.set_profile(curve.FIRMWARE)
        self._notify_fan_state()

    def _failsafe_status(self, reached: bool) -> str | None:
        """EcStatus while tripped: what is still wrong, or nothing at all once
        the EC answers again and the fans are on firmware."""
        if not self._failsafe_restored:
            return _FAILSAFE_PENDING
        return None if reached else _FAILSAFE_LANDED

    def _sync_turbo(self) -> None:
        """Announce the live turbo state. The knob has other writers —
        power-profiles-daemon turns turbo off in Power Saver — and clients
        read a cached copy of the property, so without this the switch in the
        window would keep showing whatever it saw last."""
        current = self.turbo.state()
        if current == self._last_turbo:
            return  # unchanged: re-announcing would wake every client for nothing
        self._last_turbo = current
        self._notify_properties(
            TurboAvailable=GLib.Variant("b", current[0]),
            TurboBoost=GLib.Variant("b", current[1]))

    def _run_engine(self, cpu_temp: int, gpu_temp: int, *,
                    quiet: bool = False) -> None:
        """Drive each fan the engine has an opinion about.

        ``quiet`` is for the periodic tick, which must not die on a failure it
        will meet again in two seconds — the fault is recorded and reported
        through ``EcStatus`` instead. A caller acting on a user's request wants
        the exception, so that the request can fail out loud rather than report
        success it did not achieve.
        """
        for fan in fans.FANS:
            src = cpu_temp if fan == fans.CPU_FAN else gpu_temp
            duty = self.engine.decide(fan, src, cpu_temp)
            if duty is None:
                continue
            try:
                fans.set_duty(self.ec, fan, duty)
            except Exception as exc:
                self._engine_fault = (
                    f"the fan profile '{self.engine.profile}' is not being "
                    f"applied: {exc}")
                self.engine.retry_next_tick()
                if not quiet:
                    raise
                return
        if not self._failsafe_tripped:
            self._engine_fault = None

    def _apply_now(self) -> None:
        t = read_telemetry(self.ec)
        self._run_engine(t.cpu_temp, t.gpu_temp)

    def _persist(self) -> None:
        try:
            data = state.snapshot(self.engine, self.keyboard, self._turbo_choice)
            if self._kept_choice:  # manual or a trip is not a choice; keep theirs
                data.update(self._kept_choice)
            state.save(self.state_path, data)
        except Exception as exc:
            print(f"gigactld: could not persist state: {exc}", flush=True)

    # --- profile / curve methods --------------------------------------------
    def _set_profile(self, sender, params, invocation) -> None:
        (name,) = params.unpack()
        if not self._authorized(sender, invocation):
            return
        try:
            self._choose(lambda engine: engine.set_profile(name))
        except ValueError as exc:
            invocation.return_dbus_error(f"{_ERR}.InvalidArgs", str(exc))
            return
        if name == curve.FIRMWARE:
            for f in fans.FANS:
                fans.restore_auto(self.ec, f)
            # Only once the handback has landed, as RestoreFirmware does: if
            # the EC refused it, a tripped failsafe keeps retrying.
            self._rearm_failsafe()
        else:
            self._rearm_failsafe()
            self._apply_now()  # take effect immediately, not on the next tick
        self._persist()
        self._notify_fan_state()
        invocation.return_value(None)

    def _set_curve(self, sender, params, invocation) -> None:
        which, points, linked = params.unpack()
        if not self._authorized(sender, invocation):
            return
        try:
            self._choose(lambda engine: engine.set_one_curve(which, points, linked))
        except ValueError as exc:
            invocation.return_dbus_error(f"{_ERR}.InvalidArgs", str(exc))
            return
        self._rearm_failsafe()
        self._apply_now()
        self._persist()
        self._notify_fan_state()
        invocation.return_value(None)

    # --- CPU methods ---------------------------------------------------------
    def _set_turbo_boost(self, sender, params, invocation) -> None:
        (enabled,) = params.unpack()
        if not self._authorized(sender, invocation,
                                authz.ACTION_CONTROL_CPU, "the CPU turbo"):
            return
        try:
            self.turbo.set_enabled(enabled)
        except turbo.TurboUnavailable as exc:
            invocation.return_dbus_error(f"{_ERR}.TurboUnavailable", str(exc))
            return
        self._turbo_choice = enabled
        self._persist()
        self._sync_turbo()  # announce what the knob says now, not what was asked
        invocation.return_value(None)

    # --- keyboard methods ----------------------------------------------------
    def _kbd_authorized(self, sender, invocation) -> bool:
        return self._authorized(sender, invocation,
                                authz.ACTION_CONTROL_KEYBOARD, "the keyboard")

    def _remember_keyboard(self) -> keyboard.KeyboardState:
        """Keyboard state is created lazily on first use, so a user who only
        ever touches the fans never gets a keyboard section written — and thus
        never has the firmware default re-applied at boot."""
        if self.keyboard is None:
            self.keyboard = keyboard.KeyboardState()
        return self.keyboard

    def _set_keyboard_color(self, sender, params, invocation) -> None:
        r, g, b = params.unpack()
        if not all(0 <= c <= 255 for c in (r, g, b)):
            invocation.return_dbus_error(f"{_ERR}.InvalidArgs",
                                         f"colour components must be 0-255: {(r, g, b)}")
            return
        if not self._kbd_authorized(sender, invocation):
            return
        keyboard.set_color(self.ec, r, g, b)
        self._remember_keyboard().record_colour(r, g, b)
        self._persist()
        self._notify_keyboard()
        invocation.return_value(None)

    def _set_keyboard_brightness(self, sender, params, invocation) -> None:
        (percent,) = params.unpack()
        if not 0 <= percent <= 100:
            invocation.return_dbus_error(f"{_ERR}.InvalidArgs", f"bad percent {percent}")
            return
        if not self._kbd_authorized(sender, invocation):
            return
        keyboard.set_brightness(self.ec, percent)
        self._remember_keyboard().record_brightness(percent)
        self._persist()
        self._notify_keyboard()
        invocation.return_value(None)

    def _set_keyboard_enabled(self, sender, params, invocation) -> None:
        (on,) = params.unpack()
        if not self._kbd_authorized(sender, invocation):
            return
        keyboard.set_enabled(self.ec, on)
        self._remember_keyboard().record_enabled(on)
        self._persist()
        self._notify_keyboard()
        invocation.return_value(None)

    def stop(self) -> None:
        self._loop.quit()
