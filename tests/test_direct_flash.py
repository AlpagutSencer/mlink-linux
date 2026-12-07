"""The MG32F003 direct flash method end to end on the simulated flash controller (no target code runs)."""
import contextlib
import io
import os
import tempfile
import unittest

import sim
from mlink_swd import cli

TMP = tempfile.mkdtemp()
IMAGE = bytes((i * 91 + 5) & 0xFF for i in range(3001))
BIN = os.path.join(TMP, "direct.bin")
with open(BIN, "wb") as _f:
    _f.write(IMAGE)


def run(argv, s=None, **over):
    if s is None:
        s = sim.SimProbe(**over)
        s.fill_flash()
    out = io.StringIO()
    msg = None
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            cli.run_command(sim.attach(s, cli), cli.build_parser().parse_args(argv))
    except cli.MLinkError as e:
        msg = str(e)
    return s, out.getvalue(), msg


class SimulatedController(unittest.TestCase):
    def test_half_word_takes_the_low_lane(self):
        """The model programs HWDATA[15:0], as the real part does: a half word sent only on its own (upper)
        lane is programmed as 0x0000. The direct method puts it on both lanes, so this cannot happen to it."""
        s = sim.SimProbe()
        c = s.bus.ctrl
        c.write(0x04, sim.KEY1)
        c.write(0x04, sim.KEY2)
        c.write(0x10, sim.CR_PG)
        s.bus.write(0x08000002, 2, 0xABCD0000)
        s.bus.write(0x08000004, 2, 0x1234 * 0x00010001)
        self.assertEqual(bytes(s.bus.flash[:8]), bytes.fromhex("ffff0000" "3412ffff"))

    def test_wrong_key_locks_until_reset(self):
        s = sim.SimProbe()
        c = s.bus.ctrl
        c.write(0x04, sim.KEY2)
        c.write(0x04, sim.KEY1)
        c.write(0x04, sim.KEY2)
        self.assertTrue(c.cr & sim.CR_LOCK)
        s.system_reset()
        c.write(0x04, sim.KEY1)
        c.write(0x04, sim.KEY2)
        self.assertFalse(c.cr & sim.CR_LOCK)


class DirectMethod(unittest.TestCase):
    def test_flash_verify_and_state_left_behind(self):
        s, out, msg = run(["flash", BIN, "--addr", "0x08000800", "--verify"])
        self.assertIsNone(msg)
        self.assertIn("verify ok", out)
        self.assertEqual(bytes(s.bus.flash[0x800:0x800 + len(IMAGE)]), IMAGE)
        self.assertEqual(bytes(s.bus.flash[0x800 + len(IMAGE):0x1400]), b"\xff" * (0x1400 - 0x800 - len(IMAGE)))
        self.assertEqual(s.bus.ctrl.erases, [0x08000800, 0x08000C00, 0x08001000])
        self.assertTrue(s.bus.ctrl.cr & sim.CR_LOCK)
        self.assertEqual((s.bus.ctrl.optkeyr, s.bus.ctrl.option_ops), ([], 0))
        self.assertEqual(s.bus.dbg_cr, 0)
        self.assertFalse(s.core.halted or s.core.debugen)
        self.assertEqual(s.violations, [])

    def test_write_protected_page_is_reported(self):
        s, out, msg = run(["flash", BIN], wrpr=0x0000FFFE)
        self.assertRegex(msg, r"^erase 0x08000000 failed \(SR 0x000000[13]0\)$")
        self.assertTrue(s.bus.ctrl.cr & sim.CR_LOCK)

    def test_flashtest_finds_the_page_size_and_leaves_the_flash_blank(self):
        s, out, msg = run(["flashtest"])
        self.assertIsNone(msg)
        self.assertIn("PAGE_SIZE = 1024", out)
        self.assertEqual(bytes(s.bus.flash[-0x1000:]), b"\xff" * 0x1000)
        self.assertEqual(s.violations, [])

    def test_read_protection(self):
        s, out, msg = run(["erase", "0x08000000", "0x400"], rdp=True)
        self.assertIn("read protection is set", msg)
        self.assertEqual(s.bus.ctrl.erases, [])


if __name__ == "__main__":
    unittest.main()
