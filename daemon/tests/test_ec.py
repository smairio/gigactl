"""EC access layer — the ec_sys backend and the flock transaction are TDD'd here
against a temp file. The /dev/port backend is driven against an emulated EC
port file below; its real-hardware timing remains unverified."""
import fcntl
import os
import stat
import threading
import time
from unittest.mock import patch

import pytest

from gigactld.ec import (AcpiEcBackend, DevPortBackend, EcError,
                         EcLockUnavailable, EcNotWritable, EcSysBackend,
                         EmbeddedController, default_backend)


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


def _lock(tmp_path):
    """Where a test's lock goes: a directory of its own, the way the real one
    has /run/gigactl to itself. Not created here — taking the lock does that."""
    return tmp_path / "run" / "ec.lock"


def test_controller_read_u8_via_backend(tmp_path):
    io = _fill(tmp_path / "io")
    ec = EmbeddedController(backend=_ecsys(io, tmp_path),
                            lock_path=str(_lock(tmp_path)))
    with ec.transaction():
        assert ec.read_u8(0x0A) == 0x0A


def test_controller_read_u16_be_is_high_byte_first(tmp_path):
    def setup(d):
        d[0xD0], d[0xD1] = 0x03, 0x6C  # 0x036C = 876

    io = _fill(tmp_path / "io", setup)
    ec = EmbeddedController(backend=_ecsys(io, tmp_path),
                            lock_path=str(_lock(tmp_path)))
    assert ec.read_u16_be(0xD0, 0xD1) == 0x036C


def test_transaction_takes_an_exclusive_lock(tmp_path):
    io = _fill(tmp_path / "io")
    lock = _lock(tmp_path)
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


# --- only root may hold the lock ----------------------------------------------
#
# flock needs nothing but an open file, and a file opened read-only will do. The
# lock used to be /run/lock/gigactl-ec.lock, which any user could open, so any
# user could hold it for ever: `flock /run/lock/gigactl-ec.lock sleep infinity`.
# The daemon's next transaction then waited on it with the fans wherever they
# were: no telemetry, no fan curve, no failsafe, no D-Bus answers. Now the lock
# lives in a directory only its owner can enter, and every transaction checks
# that before trusting it. These tests run as an ordinary user, who stands in
# for root: the rule is "owned by whoever we run as, and closed to everybody
# else", and in production whoever we run as is root.

def _controller(tmp_path, **kw):
    """A controller on a register file in tmp_path, with no write_support
    parameter to consult (so it writes on any machine)."""
    io = _fill(tmp_path / "io")
    backend = _ecsys(io, tmp_path)
    return EmbeddedController(backend=backend, lock_path=str(_lock(tmp_path)), **kw)


def _hold(lock):
    """Hold the lock the way another program would: its own open file and its
    own flock. Opened read-only, because that is all flock needs."""
    holder = open(lock)
    fcntl.flock(holder, fcntl.LOCK_EX)
    return holder


def _attempt(ec):
    """One transaction: None if its body ran, else the EcError it raised."""
    try:
        with ec.transaction():
            return None
    except EcError as exc:
        return exc


def _within(seconds, fn):
    """fn()'s result, or a failure if it is still running after ``seconds``.
    A transaction that would wait for ever then fails the test instead of
    hanging the suite: the caller lets go of the lock, and the thread ends."""
    result = []
    worker = threading.Thread(target=lambda: result.append(fn()), daemon=True)
    worker.start()
    worker.join(seconds)
    assert not worker.is_alive(), f"still waiting for the lock after {seconds}s"
    return result[0]


def test_the_lock_directory_is_made_for_its_owner_alone(tmp_path):
    """Made with no access for anyone else, the way the unit's
    RuntimeDirectoryMode=0700 makes /run/gigactl."""
    ec = _controller(tmp_path)
    with ec.transaction():
        pass
    lock = _lock(tmp_path)
    folder = os.lstat(lock.parent)
    assert stat.S_ISDIR(folder.st_mode) and folder.st_uid == os.geteuid()
    assert stat.S_IMODE(folder.st_mode) & 0o077 == 0, oct(folder.st_mode)
    made = os.lstat(lock)
    assert stat.S_ISREG(made.st_mode) and made.st_uid == os.geteuid()
    assert stat.S_IMODE(made.st_mode) == 0o600, oct(made.st_mode)


@pytest.mark.parametrize("mode", [0o1777, 0o755, 0o711, 0o770], ids=oct)
def test_a_lock_directory_other_users_can_reach_is_refused(tmp_path, mode):
    """1777 is /run/lock itself. Any group or other bit is enough to refuse:
    search alone lets a user open a lock file whose own mode allows it."""
    lock = _lock(tmp_path)
    lock.parent.mkdir()
    lock.parent.chmod(mode)
    ec = _controller(tmp_path)
    with pytest.raises(EcLockUnavailable) as refused:
        with ec.transaction():
            pytest.fail("the EC was reached under a lock others can hold")
    message = str(refused.value)
    assert str(lock.parent) in message
    assert f"sudo rm -r {lock.parent}" in message, "say how to fix it"
    assert not lock.exists(), "nothing may be made in a directory others can reach"


def test_a_lock_that_is_a_symbolic_link_is_refused(tmp_path):
    """Opened with O_NOFOLLOW: following a link would let it aim a root
    process at any file on the system."""
    lock = _lock(tmp_path)
    lock.parent.mkdir(mode=0o700)
    victim = tmp_path / "victim"
    lock.symlink_to(victim)
    ec = _controller(tmp_path)
    with pytest.raises(EcLockUnavailable, match="symbolic link"):
        with ec.transaction():
            pytest.fail("the EC was reached through a linked lock")
    assert not victim.exists(), "the link was followed"


def test_a_lock_directory_that_is_a_symbolic_link_is_refused(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    _lock(tmp_path).parent.symlink_to(elsewhere)
    ec = _controller(tmp_path)
    with pytest.raises(EcLockUnavailable, match="is not a plain folder"):
        with ec.transaction():
            pytest.fail("the EC was reached through a linked lock directory")
    assert not (elsewhere / "ec.lock").exists(), "the link was followed"


# A folder that is really someone else's: root's, seen by the ordinary user
# these tests run as. Nothing is made in it; the lock is refused first.
SOMEONE_ELSES = "/usr"


@pytest.mark.skipif(os.stat(SOMEONE_ELSES).st_uid == os.geteuid(),
                    reason=f"needs {SOMEONE_ELSES} to belong to another user")
def test_a_lock_directory_that_belongs_to_another_user_is_refused(tmp_path):
    """Its owner could open the lock, and hold it."""
    ec = EmbeddedController(backend=_ecsys(_fill(tmp_path / "io"), tmp_path),
                            lock_path=f"{SOMEONE_ELSES}/ec.lock")
    with pytest.raises(EcLockUnavailable, match="belongs to another user"):
        with ec.transaction():
            pytest.fail("the EC was reached under a lock another user owns")


@pytest.mark.parametrize("make", [os.mkdir, os.mkfifo], ids=["folder", "fifo"])
def test_a_lock_that_is_not_a_plain_file_is_refused(tmp_path, make):
    lock = _lock(tmp_path)
    lock.parent.mkdir(mode=0o700)
    make(lock)
    ec = _controller(tmp_path)
    with pytest.raises(EcLockUnavailable, match="is not a plain file"):
        with ec.transaction():
            pytest.fail("the EC was reached under a lock that is not a file")


def test_a_lock_file_that_belongs_to_another_user_is_refused(tmp_path, monkeypatch):
    """Only the directory's owner can put a file in it, so a lock file owned by
    anyone else means something is wrong, and trusting it would let that user
    hold the lock. Changing a file's owner needs root, so the test fakes the
    owner the lock file reports; the directory is real."""
    lock = _lock(tmp_path)
    lock.parent.mkdir(mode=0o700)
    lock.touch(mode=0o600)
    lock_inode = lock.stat().st_ino
    real_fstat = os.fstat

    def fstat(fd):
        st = real_fstat(fd)
        if st.st_ino != lock_inode:
            return st
        fields = list(st)
        fields[stat.ST_UID] = os.geteuid() + 1
        return os.stat_result(fields)

    monkeypatch.setattr(os, "fstat", fstat)
    ec = _controller(tmp_path)
    with pytest.raises(EcLockUnavailable, match="another user"):
        with ec.transaction():
            pytest.fail("the EC was reached under a lock another user owns")


def test_a_held_lock_is_given_up_on_not_waited_for_for_ever(tmp_path):
    """The daemon has one thread. An endless wait stops the telemetry, the fan
    curve, the failsafe and every D-Bus answer at once."""
    ec = _controller(tmp_path)
    assert _attempt(ec) is None
    holder = _hold(_lock(tmp_path))
    try:
        outcome = _within(15, lambda: _attempt(ec))
    finally:
        holder.close()
    assert isinstance(outcome, EcLockUnavailable), outcome
    assert "sudo lslocks" in str(outcome), "say how to find who holds it"


def test_the_wait_for_a_held_lock_is_as_long_as_asked(tmp_path):
    ec = _controller(tmp_path, lock_wait_s=0.2)
    assert _attempt(ec) is None
    holder = _hold(_lock(tmp_path))
    try:
        start = time.monotonic()
        outcome = _attempt(ec)
        waited = time.monotonic() - start
    finally:
        holder.close()
    assert isinstance(outcome, EcLockUnavailable), outcome
    assert 0.2 <= waited < 2, waited


def test_a_holder_that_lets_go_in_time_is_waited_for(tmp_path):
    """A wait, not a refusal: two root writers taking turns is what the lock
    is for."""
    ec = _controller(tmp_path, lock_wait_s=10)
    assert _attempt(ec) is None
    holder = _hold(_lock(tmp_path))
    threading.Timer(0.3, holder.close).start()
    assert _within(15, lambda: _attempt(ec)) is None


def test_a_lock_fault_is_remembered_until_the_lock_is_taken_again(tmp_path):
    """The daemon reports it in EcStatus, which must clear by itself once the
    other program lets go, with no restart."""
    ec = _controller(tmp_path, lock_wait_s=0.2)
    assert _attempt(ec) is None
    assert ec.lock_fault() is None
    holder = _hold(_lock(tmp_path))
    try:
        outcome = _attempt(ec)
        assert ec.lock_fault() == str(outcome)
    finally:
        holder.close()
    assert _attempt(ec) is None
    assert ec.lock_fault() is None


def test_a_refused_lock_is_remembered_too(tmp_path):
    lock = _lock(tmp_path)
    lock.parent.mkdir()
    lock.parent.chmod(0o755)
    ec = _controller(tmp_path)
    outcome = _attempt(ec)
    assert isinstance(outcome, EcLockUnavailable)
    assert ec.lock_fault() == str(outcome)


def test_the_lock_is_let_go_after_a_transaction(tmp_path):
    ec = _controller(tmp_path)
    assert _attempt(ec) is None
    with open(_lock(tmp_path)) as probe:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises if still held


def test_the_lock_is_let_go_when_a_transaction_fails(tmp_path):
    ec = _controller(tmp_path)
    with pytest.raises(RuntimeError):
        with ec.transaction():
            raise RuntimeError("an EC command failed half way")
    with open(_lock(tmp_path)) as probe:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises if still held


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


def test_once_a_lock_is_known_held_the_next_tries_do_not_wait_again(tmp_path):
    """A tick makes several transactions: telemetry, then, once the failsafe
    has tripped, a handback for each fan. If each waited the full time for a
    holder already known to be there, the waits would add up, and the
    one-thread daemon would answer nobody for most of every poll."""
    ec = _controller(tmp_path, lock_wait_s=0.5)
    assert _attempt(ec) is None
    holder = _hold(_lock(tmp_path))
    try:
        _attempt(ec)  # waits once, then gives up
        start = time.monotonic()
        outcome = _attempt(ec)
        second = time.monotonic() - start
    finally:
        holder.close()
    assert isinstance(outcome, EcLockUnavailable), outcome
    assert second < 0.25, second
