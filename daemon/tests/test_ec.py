"""EC access layer — the ec_sys backend and the flock transaction are TDD'd here
against a temp file. The /dev/port backend is driven against an emulated EC
port file below; its real-hardware timing remains unverified."""
import fcntl
from unittest.mock import patch

import pytest

from gigactld.ec import (AcpiEcBackend, DevPortBackend, EcError, EcNotWritable,
                         EcSysBackend, EmbeddedController, default_backend)


class FakePortFile:
    """Emulates /dev/port + an ACPI EC (CMD=0x66, DATA=0x62).

    After RD_EC + address the EC puts the register value on DATA and sets
    OBF; after WR_EC + address + value it stores the register.
    """

    def __init__(self, regs=None):
        self.regs = regs if regs is not None else {0x07: 0x55, 0xCE: 0x99}
        self.pos = 0
        self.status = 0x00
        self.cmd = None
        self.stage = 0  # 0 idle, 1 awaiting address, 2 write awaiting value
        self.addr = None

    def seek(self, pos):
        self.pos = pos

    def flush(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def read(self, n=1):
        if self.pos == DevPortBackend.CMD:
            return bytes([self.status])
        if self.pos == DevPortBackend.DATA:
            value = self.regs.get(self.addr, 0) if self.cmd == 0x80 else 0
            self.status &= ~DevPortBackend.OBF
            self.cmd = None
            self.stage = 0
            return bytes([value])
        return bytes([0])

    def write(self, data):
        value = data[0]
        if self.pos == DevPortBackend.CMD:
            self.cmd = value
            self.stage = 1
        elif self.pos == DevPortBackend.DATA:
            if self.stage == 1:
                self.addr = value
                self.stage = 2
                if self.cmd == 0x80:
                    self.status |= DevPortBackend.OBF
            elif self.stage == 2 and self.cmd == 0x81:
                self.regs[self.addr] = value
                self.stage = 0
                self.cmd = None
        return len(data)


_REAL_OPEN = open


def _port_only(fake):
    """Patch open() for /dev/port alone. Anything else, such as the lockdown
    file the backend consults first, opens for real."""
    return patch("builtins.open", side_effect=lambda path, *a, **k:
                 fake if path == "/dev/port" else _REAL_OPEN(path, *a, **k))


def _devport(tmp_path):
    return DevPortBackend("/dev/port", str(tmp_path / "no-lockdown-file"))


def test_devport_reads_a_register_through_the_handshake(tmp_path):
    fake = FakePortFile()
    with _port_only(fake):
        assert _devport(tmp_path).read(0x07) == 0x55


def test_devport_writes_a_register_through_the_handshake(tmp_path):
    fake = FakePortFile()
    with _port_only(fake):
        _devport(tmp_path).write(0xCE, 0xAB)
    assert fake.regs[0xCE] == 0xAB


def test_devport_times_out_when_the_ec_never_clears_ibf(tmp_path):
    class StuckFile(FakePortFile):
        def read(self, n=1):
            if self.pos == DevPortBackend.CMD:
                return bytes([DevPortBackend.IBF])
            return super().read(n)

    backend = _devport(tmp_path)
    backend._SPINS = 100
    with _port_only(StuckFile()):
        with pytest.raises(EcError, match="timeout"):
            backend.read(0x07)


def _fill(path, mutate=None):
    data = bytearray(range(256))  # register N holds value N by default
    if mutate:
        mutate(data)
    path.write_bytes(bytes(data))
    return path


def _ecsys(io, tmp_path):
    """An ec_sys backend that reads nothing from the real machine: on a host
    whose own ec_sys is read-only, or locked down, a test that consulted the
    real /sys files would fail for reasons that have nothing to do with it."""
    return EcSysBackend(str(io), str(tmp_path / "no-write-support-param"),
                        str(tmp_path / "no-lockdown-file"))


def test_ecsys_reads_byte_at_offset(tmp_path):
    io = _fill(tmp_path / "io")
    b = _ecsys(io, tmp_path)
    assert b.read(0x07) == 0x07
    assert b.read(0xCE) == 0xCE


def test_ecsys_writes_only_target_byte(tmp_path):
    io = _fill(tmp_path / "io")
    b = _ecsys(io, tmp_path)
    b.write(0x10, 0xAB)
    raw = (tmp_path / "io").read_bytes()
    assert raw[0x10] == 0xAB
    assert raw[0x11] == 0x11  # neighbour untouched


def test_ecsys_available_reflects_path(tmp_path):
    io = _fill(tmp_path / "io")
    assert EcSysBackend.available(str(io)) is True
    assert EcSysBackend.available(str(tmp_path / "nope")) is False


def test_acpi_ec_reads_byte_at_offset(tmp_path):
    io = _fill(tmp_path / "ec")
    b = AcpiEcBackend(str(io))
    assert b.read(0x07) == 0x07
    assert b.read(0xCE) == 0xCE


def test_acpi_ec_writes_only_target_byte(tmp_path):
    io = _fill(tmp_path / "ec")
    b = AcpiEcBackend(str(io))
    b.write(0x10, 0xAB)
    raw = (tmp_path / "ec").read_bytes()
    assert raw[0x10] == 0xAB
    assert raw[0x11] == 0x11  # neighbour untouched


def test_acpi_ec_available_reflects_path(tmp_path):
    io = _fill(tmp_path / "ec")
    assert AcpiEcBackend.available(str(io)) is True
    assert AcpiEcBackend.available(str(tmp_path / "nope")) is False


def test_acpi_ec_is_always_writable(tmp_path):
    assert AcpiEcBackend(str(tmp_path / "ec")).unwritable_reason() is None


def test_default_backend_prefers_acpi_ec(tmp_path, monkeypatch):
    io = _fill(tmp_path / "ec")
    monkeypatch.setattr("gigactld.ec.EC_ACPI_DEV", str(io))
    assert default_backend().name == "acpi_ec"


def test_default_backend_falls_back_to_ec_sys(tmp_path, monkeypatch):
    io = _fill(tmp_path / "io")
    monkeypatch.setattr("gigactld.ec.EC_ACPI_DEV", str(tmp_path / "no-ec"))
    monkeypatch.setattr("gigactld.ec.EC_SYS_IO", str(io))
    assert default_backend().name == "ec_sys"


def test_controller_read_u8_via_backend(tmp_path):
    io = _fill(tmp_path / "io")
    ec = EmbeddedController(backend=_ecsys(io, tmp_path),
                            lock_path=str(tmp_path / "lock"))
    with ec.transaction():
        assert ec.read_u8(0x0A) == 0x0A


def test_controller_read_u16_be_is_high_byte_first(tmp_path):
    def setup(d):
        d[0xD0], d[0xD1] = 0x03, 0x6C  # 0x036C = 876

    io = _fill(tmp_path / "io", setup)
    ec = EmbeddedController(backend=_ecsys(io, tmp_path),
                            lock_path=str(tmp_path / "lock"))
    assert ec.read_u16_be(0xD0, 0xD1) == 0x036C


def test_transaction_takes_an_exclusive_lock(tmp_path):
    io = _fill(tmp_path / "io")
    lock = tmp_path / "lock"
    ec = EmbeddedController(backend=_ecsys(io, tmp_path), lock_path=str(lock))
    with ec.transaction():
        # while the transaction holds LOCK_EX, a non-blocking grab must fail
        with open(lock) as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
                fcntl.flock(probe, fcntl.LOCK_UN)
            except BlockingIOError:
                got = False
    assert got is False


# --- a read-only ec_sys (#25) -----------------------------------------------
#
# The module exposes the debugfs file whether or not it was loaded with
# write_support=1; the kernel gates writes alone, returning EINVAL before it
# looks at anything else. That is why the machine in #25 reported perfect
# temperatures and RPM while every command failed with "[Errno 22] Invalid
# argument" — a message that blames the daemon for a kernel refusal.

def _backend(tmp_path, write_support):
    io = _fill(tmp_path / "io")
    param = tmp_path / "write_support"
    param.write_text(write_support)
    return EcSysBackend(str(io), str(param), str(tmp_path / "no-lockdown-file")), io


def test_ecsys_still_reads_when_the_module_is_read_only(tmp_path):
    """Telemetry must survive: reads are never gated, and a daemon that gave up
    here would lose the temperatures it can still report perfectly well."""
    b, _io = _backend(tmp_path, "N\n")
    assert b.read(0x07) == 0x07


def test_ecsys_refuses_to_write_when_the_module_is_read_only(tmp_path):
    b, io = _backend(tmp_path, "N\n")
    with pytest.raises(EcNotWritable) as exc:
        b.write(0x10, 0xAB)
    assert io.read_bytes()[0x10] == 0x10, "must not have written"
    assert "modprobe" in str(exc.value), "the message has to say how to fix it"


def test_ecsys_writes_when_the_module_has_write_support(tmp_path):
    b, io = _backend(tmp_path, "Y\n")
    b.write(0x10, 0xAB)
    assert io.read_bytes()[0x10] == 0xAB


def test_ecsys_reports_why_it_cannot_write_without_attempting_one(tmp_path):
    """The daemon states the problem at startup, so it must be able to ask
    without poking the Embedded Controller to find out."""
    readonly, io = _backend(tmp_path, "N\n")
    assert "modprobe" in (readonly.unwritable_reason() or "")
    assert io.read_bytes() == bytes(range(256)), "asking must not write"
    writable, _ = _backend(tmp_path, "Y\n")
    assert writable.unwritable_reason() is None


def test_ecsys_notices_write_support_arriving_without_a_restart(tmp_path):
    """Reloading the module fixes the machine; the daemon should agree without
    being restarted, so the status can clear on its own."""
    b, _io = _backend(tmp_path, "N\n")
    assert b.unwritable_reason() is not None
    (tmp_path / "write_support").write_text("Y\n")
    assert b.unwritable_reason() is None


def test_ecsys_assumes_writable_when_the_parameter_is_missing(tmp_path):
    """No parameter file means this is not a kernel whose gate we understand;
    guessing 'broken' would refuse writes that would have worked."""
    io = _fill(tmp_path / "io")
    b = EcSysBackend(str(io), str(tmp_path / "absent"), str(tmp_path / "no-lockdown-file"))
    assert b.unwritable_reason() is None
    b.write(0x10, 0xAB)
    assert io.read_bytes()[0x10] == 0xAB


def test_default_backend_falls_back_to_dev_port(tmp_path, monkeypatch):
    monkeypatch.setattr("gigactld.ec.EC_ACPI_DEV", str(tmp_path / "no-ec"))
    monkeypatch.setattr("gigactld.ec.EC_SYS_IO", str(tmp_path / "no-io"))
    assert default_backend().name == "dev_port"


# --- Secure Boot ---------------------------------------------------------------
#
# With Secure Boot on, the kernel runs in lockdown. ec_sys can then only load
# read-only (write_support is a hardware parameter, which lockdown refuses) and
# /dev/port is blocked. "Reload the module" is useless advice there (#47); the
# only fix is the acpi_ec module, so that is what the status has to say.

def _lockdown(tmp_path, active):
    f = tmp_path / "lockdown"
    f.write_text("none [integrity] confidentiality\n" if active
                 else "[none] integrity confidentiality\n")
    return str(f)


def test_a_read_only_ec_sys_under_secure_boot_points_to_acpi_ec(tmp_path):
    io = _fill(tmp_path / "io")
    param = tmp_path / "write_support"
    param.write_text("N\n")
    b = EcSysBackend(str(io), str(param), _lockdown(tmp_path, active=True))
    reason = b.unwritable_reason() or ""
    assert "Secure Boot" in reason and "acpi_ec" in reason, reason
    assert "modprobe" not in reason, "reloading cannot help under lockdown"


def test_a_read_only_ec_sys_without_secure_boot_still_says_reload(tmp_path):
    io = _fill(tmp_path / "io")
    param = tmp_path / "write_support"
    param.write_text("N\n")
    b = EcSysBackend(str(io), str(param), _lockdown(tmp_path, active=False))
    assert "modprobe" in (b.unwritable_reason() or "")


def test_dev_port_under_secure_boot_says_why_instead_of_failing_on_open(tmp_path):
    b = DevPortBackend(str(tmp_path / "port"), _lockdown(tmp_path, active=True))
    reason = b.unwritable_reason() or ""
    assert "Secure Boot" in reason and "acpi_ec" in reason, reason


def test_dev_port_under_secure_boot_does_not_claim_reads_still_work(tmp_path):
    """Lockdown blocks /dev/port completely, reads included. The ec_sys
    sentence ("the EC can only be read") would tell a Fedora user that
    temperatures work while none ever arrive."""
    b = DevPortBackend(str(tmp_path / "port"), _lockdown(tmp_path, active=True))
    assert "only be read" not in (b.unwritable_reason() or "")


def test_dev_port_under_secure_boot_refuses_in_words_not_errno(tmp_path):
    """Fail with the sentence before opening /dev/port, instead of handing the
    kernel's "[Errno 1] Operation not permitted" to the user."""
    port = tmp_path / "port"
    port.write_bytes(bytes(256))
    b = DevPortBackend(str(port), _lockdown(tmp_path, active=True))
    with pytest.raises(EcNotWritable, match="Secure Boot"):
        b.write(0x10, 0xAB)
    with pytest.raises(EcError, match="Secure Boot"):
        b.read(0x07)
