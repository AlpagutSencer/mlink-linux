"""The MG32F003 behaviour is unchanged: the current code and the frozen 0.1.0 code (tests/legacy_v010/cli.py) run
the same commands against identical simulated targets, and the USB transfers are compared byte for byte.

- With --target MG32F003F4U7 every command sends and receives exactly what 0.1.0 did.
- Without --target (the part is found from its chip ID) the only difference is one 4-byte memory read of the
  chip-ID register 0x40013400 right after connecting; `connect` itself is unchanged, because 0.1.0 already
  read that register there.
"""
import contextlib
import io
import os
import struct
import sys
import tempfile
import types
import unittest
from types import SimpleNamespace as NS

import sim
from mlink_swd import cli

try:
    import fcntl  # noqa: F401  (Linux)
except ImportError:                   # the frozen 0.1.0 module imports fcntl at the top; it is never used here
    sys.modules["fcntl"] = types.ModuleType("fcntl")
from legacy_v010 import cli as old    # noqa: E402

TMP = tempfile.mkdtemp()
IMAGE = bytes((i * 37 + 11) & 0xFF for i in range(2600))


def _file(name, data):
    path = os.path.join(TMP, name)
    with open(path, "wb") as f:
        f.write(data)
    return path


def _hex(addr, data):
    lines = [":02000004%04X%02X" % (addr >> 16, (-(6 + (addr >> 24) + (addr >> 16 & 0xFF))) & 0xFF)]
    for i in range(0, len(data), 16):
        chunk = data[i:i + 16]
        off = (addr + i) & 0xFFFF
        rec = bytes((len(chunk), off >> 8, off & 0xFF, 0)) + chunk
        lines.append(":" + (rec + bytes(((-sum(rec)) & 0xFF,))).hex().upper())
    lines.append(":00000001FF")
    path = os.path.join(TMP, "image_%08x.hex" % addr)
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    return path


BIN = _file("image.bin", IMAGE)
HEX = _hex(0x08000A10, IMAGE[:1500])


def _halted(s):
    s.core.halted = s.core.debugen = s.core.c_halt = True


# name, prepare(sim), legacy namespace, current argv
CASES = [
    ("connect", None, NS(), ["connect"]),
    ("read32", None, NS(addr=0x08000000, n=9), ["read32", "0x08000000", "9"]),
    ("read32 across 1 KB", None, NS(addr=0x200003F0, n=8), ["read32", "0x200003F0", "8"]),
    ("write32 RAM", None, NS(addr=0x20000100, value=0x12345678), ["write32", "0x20000100", "0x12345678"]),
    ("write32 DBG_CR", None, NS(addr=0x40013404, value=0x100), ["write32", "0x40013404", "0x100"]),
    ("halt", None, NS(), ["halt"]),
    ("reg", _halted, NS(), ["reg"]),
    ("resume", _halted, NS(keep_debug=False), ["resume"]),
    ("resume --keep-debug", _halted, NS(keep_debug=True), ["resume", "--keep-debug"]),
    ("reset", None, NS(halt=False, hw=False), ["reset"]),
    ("reset --halt", None, NS(halt=True, hw=False), ["reset", "--halt"]),
    ("reset --hw", None, NS(halt=False, hw=True), ["reset", "--hw"]),
    ("dump", None, NS(file=os.path.join(TMP, "d1.bin"), addr=0x08000300, len=0x600),
     ["dump", os.path.join(TMP, "d2.bin"), "0x08000300", "0x600"]),
    ("flash hex --verify", None,
     NS(file=HEX, addr=0x08000000, verify=True, no_reset=False, page_size=None, dry_run=False),
     ["flash", HEX, "--verify"]),
    ("flash bin --no-reset", None,
     NS(file=BIN, addr=0x08001000, verify=False, no_reset=True, page_size=None, dry_run=False),
     ["flash", BIN, "--addr", "0x08001000", "--no-reset"]),
    ("flash bin default address", None,
     NS(file=BIN, addr=0x08000000, verify=True, no_reset=False, page_size=None, dry_run=False),
     ["flash", BIN, "--verify"]),
    ("flash --dry-run", None,
     NS(file=BIN, addr=0x08000000, verify=False, no_reset=False, page_size=None, dry_run=True),
     ["flash", BIN, "--dry-run"]),
    ("erase", None, NS(addr=0x08000400, len=0x800, page_size=None, stay_halted=False),
     ["erase", "0x08000400", "0x800"]),
    ("erase --stay-halted", None, NS(addr=0x08002000, len=0x400, page_size=None, stay_halted=True),
     ["erase", "0x08002000", "0x400", "--stay-halted"]),
    ("flashtest", None, NS(), ["flashtest"]),
    ("info", None, NS(), ["info"]),
]


def run_legacy(cmd, prepare, ns, kind="mg32f003", **over):
    s = sim.SimProbe(kind, **over)
    s.fill_flash()
    if prepare:
        prepare(s)
    err = _run(lambda: getattr(old, "cmd_" + cmd)(sim.attach(s, old), ns))
    return s, err


def run_current(prepare, argv, kind="mg32f003", **over):
    s = sim.SimProbe(kind, **over)
    s.fill_flash()
    if prepare:
        prepare(s)
    a = cli.build_parser().parse_args(argv)
    err = _run(lambda: cli.run_command(sim.attach(s, cli), a))
    return s, err


def _run(fn):
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            fn()
    except (old.MLinkError, cli.MLinkError) as e:
        return str(e)
    except SystemExit as e:
        return "exit %s" % e.code
    return None


def state(s):
    return (bytes(s.bus.flash), bytes(s.bus.ram), s.bus.dbg_cr, s.bus.ctrl.cr, s.core.halted, s.core.debugen,
            s.core.demcr)


def normalised(log):
    """The transfers with the host-chosen tag taken out (it moves by one when a command is added)."""
    out = []
    for kind, *rest in log:
        if kind == "out":
            p = bytearray(rest[0])
            p[1] = 0
            out.append((kind, bytes(p)))
        elif kind == "int":
            p = bytearray(rest[0])
            p[0] = 0
            out.append((kind, bytes(p)))
        else:
            out.append((kind,) + tuple(rest))
    return out


def without_id_read(log):
    """Drop the first 4-byte memory read of 0x40013400 and its reply."""
    for i, (kind, *rest) in enumerate(log):
        if kind == "out" and rest[0][2:4] == b"\x04\x03" and struct.unpack_from("<II", rest[0], 4) == (0x40013400, 4):
            assert log[i + 1][0] == "in"
            return log[:i] + log[i + 2:]
    raise AssertionError("no chip-ID read in the log")


class SamePackets(unittest.TestCase):
    def check(self, name, prepare, ns, argv):
        ref, ref_err = run_legacy(argv[0], prepare, ns)
        self.assertEqual(ref.violations, [], name)
        self.assertGreater(len(ref.log), 0)

        cur, err = run_current(prepare, ["--target", "MG32F003F4U7"] + argv)
        self.assertEqual(err, ref_err, name)
        self.assertEqual(cur.log, ref.log, "%s: USB transfers differ with --target MG32F003F4U7" % name)
        self.assertEqual(state(cur), state(ref), name)

        auto, err = run_current(prepare, argv)
        self.assertEqual(err, ref_err, name)
        self.assertEqual(auto.violations, [], name)
        got = normalised(auto.log)
        if argv[0] not in ("connect", "info"):
            got = without_id_read(got)
        self.assertEqual(got, normalised(ref.log), "%s: USB transfers differ without --target" % name)
        self.assertEqual(state(auto), state(ref), name)

    def test_every_command(self):
        for name, prepare, ns, argv in CASES:
            with self.subTest(name):
                self.check(name, prepare, ns, argv)

    def test_verify(self):
        for match in (True, False):
            with self.subTest(match=match):
                def prepare(s, match=match):
                    if not match:
                        s.bus.flash[0x123] ^= 0xFF
                content = sim.SimProbe()
                content.fill_flash()
                path = _file("flash_copy.bin", bytes(content.bus.flash[:0x2400]))
                self.check("verify", prepare, NS(file=path, addr=0x08000000), ["verify", path])

    def test_read_protected_target_is_refused_the_same_way(self):
        ns = NS(file=BIN, addr=0x08000000, verify=False, no_reset=False, page_size=None, dry_run=False)
        ref, ref_err = run_legacy("flash", None, ns, rdp=True)
        cur, err = run_current(None, ["--target", "MG32F003F4U7", "flash", BIN], rdp=True)
        self.assertIn("read protection", err)
        self.assertEqual((err, cur.log), (ref_err, ref.log))
        self.assertEqual(state(cur), state(ref))

    def test_allow_list_unchanged(self):
        self.assertEqual(cli.ALLOWED, old.ALLOWED)
        self.assertEqual(cli.BLOCKED, old.BLOCKED)
        self.assertEqual(cli.BLOCKED_GROUPS, old.BLOCKED_GROUPS)
        self.assertEqual(set(cli.ALLOWED), sim.ALLOWED)

    def test_mg32f003_constants_unchanged(self):
        t = cli.tg.MG32F003F4U7
        self.assertEqual((t.flash_base, t.flash_size, t.page_size, t.ram_base, t.ram_size),
                         (old.FLASH_BASE, old.FLASH_SIZE, old.PAGE_SIZE, old.RAM_BASE, old.RAM_SIZE))
        self.assertEqual(t.check_bytes(), (old.MG32F003_VMIN, old.MG32F003_VMAX, old.MG32F003_FAMILY))
        self.assertEqual((t.id_addr, t.uid_addr, t.dbg_cr), (old.DBG_IDCODE, old.UID_BASE, old.DBG_CR))
        for name in ("FLASH_R", "F_KEYR", "F_SR", "F_CR", "F_AR", "F_OBR", "F_WRPR", "KEY1", "KEY2", "SR_BSY",
                     "SR_PGERR", "SR_WRPRTERR", "SR_EOP", "CR_PG", "CR_PER", "CR_STRT", "CR_LOCK",
                     "DBG_CR_IWDG_STOP"):
            self.assertEqual(getattr(cli, name), getattr(old, name), name)


if __name__ == "__main__":
    unittest.main()
