"""Device list, target selection, chip-ID detection and the generic Cortex-M target, on the simulated probe."""
import contextlib
import io
import os
import struct
import tempfile
import unittest

import sim
from mlink_swd import cli
from mlink_swd import targets as tg

FLM = os.path.join(os.path.dirname(os.path.abspath(__file__)), "flm", "mlink_test_algo.FLM")
TMP = tempfile.mkdtemp()
BIN = os.path.join(TMP, "t.bin")
with open(BIN, "wb") as _f:
    _f.write(bytes(range(256)) * 4)


def run(argv, kind="mg32f003", s=None, **over):
    """Run one command on a simulated target; returns (sim, stdout, stderr, error message or None)."""
    if s is None:
        s = sim.SimProbe(kind, **over)
        s.fill_flash()
    out, err = io.StringIO(), io.StringIO()
    a = cli.build_parser().parse_args(argv)
    msg = None
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            cli.run_command(sim.attach(s, cli), a)
    except cli.MLinkError as e:
        msg = str(e)
    return s, out.getvalue(), err.getvalue(), msg


def flash_writes(s):
    """Memory writes that reach flash or the flash controller."""
    return [(a, n) for a, n in s.mem_writes() if a < 0x20000000 or 0x40022000 <= a < 0x40022400]


class DeviceList(unittest.TestCase):
    def test_counts_and_names(self):
        names = [t.name for t in tg.TARGETS]
        self.assertEqual(len(names), 33)
        self.assertEqual(len(set(names)), 33)
        self.assertEqual(names[0], "MG32F003F4U7")
        self.assertEqual(sum(t.core == "Cortex-M0" for t in tg.TARGETS), 19)
        self.assertEqual(sum(t.core == "Cortex-M0+" for t in tg.TARGETS), 4)
        self.assertEqual(sum(t.core == "Cortex-M3" for t in tg.TARGETS), 10)

    def test_only_the_tested_part_is_tested_and_flashes_directly(self):
        for t in tg.TARGETS:
            self.assertEqual(t.tested, t.name == "MG32F003F4U7", t.name)
            self.assertEqual(t.flash == tg.DIRECT_MG32F003, t.name == "MG32F003F4U7", t.name)

    def test_unknown_fields_stay_unknown(self):
        for t in tg.TARGETS[1:]:
            self.assertIsNone(t.ram_base, t.name)
            self.assertIsNone(t.ram_size, t.name)
            self.assertIsNone(t.flash_base, t.name)
            self.assertIsNone(t.uid_addr, t.name)
            self.assertIsNone(t.flash_ctrl, t.name)
            self.assertTrue(t.vmin and t.vmax and t.family is not None and t.flash_size and t.page_size, t.name)
        for t in tg.TARGETS:
            if t.core != "Cortex-M0":
                self.assertIsNone(t.id_addr, t.name)

    def test_examples(self):
        f02 = tg.find("MG32F02A072")
        self.assertEqual((f02.vmin, f02.vmax, f02.family, f02.flash_size, f02.page_size), (18, 55, 1, 72 * 1024, 1024))
        self.assertTrue(f02.id_matches(0x0005C008) and f02.id_matches(0xFFFA3FF7) and not f02.id_matches(0x0005C000))
        f005 = tg.find("mg32f005k6u7")
        self.assertEqual((f005.check_bytes(), f005.flash_size), ((25, 55, 0x12), 32 * 1024))
        self.assertTrue(f005.id_matches(0x4C513000) and not f005.id_matches(0x4C505F00))
        f241 = tg.find("MG32F241")
        self.assertTrue(f241.id_matches(0xF9B5) and not f241.id_matches(0x09B6))
        m3 = tg.find("MG32F103CBT6")
        self.assertEqual((m3.check_bytes(), m3.flash_size, m3.page_size), ((20, 36, 0x0D), 128 * 1024, 256))

    def test_find(self):
        self.assertEqual(tg.find("mg32f003f4u7").name, "MG32F003F4U7")
        self.assertEqual(tg.find("MG32F241").name, "MG32F241")
        self.assertEqual(tg.find("MDF121").name, "MDF121A")                 # unique prefix
        self.assertTrue(tg.find("Cortex-M").generic)
        with self.assertRaisesRegex(tg.TargetError, "ambiguous"):
            tg.find("MG32F003")
        with self.assertRaisesRegex(tg.TargetError, "unknown"):
            tg.find("STM32F103")

    def test_parts_sharing_an_id_list_the_tested_one_first(self):
        hits = tg.matches(0x40013400, 0x4C505F00)
        self.assertEqual([h.name for h in hits], ["MG32F003F4U7", "MG32F04A016", "MG32F003F4P7"])
        self.assertEqual(tg.matches(0x40013400, 0x12345678), [])

    def test_targets_command_needs_no_probe(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_targets(None)
        text = out.getvalue()
        for t in tg.TARGETS:
            self.assertIn(t.name, text)
        self.assertIn("cortex-m", text)


class Detection(unittest.TestCase):
    def test_mg32f003(self):
        s, out, err, msg = run(["connect"])
        self.assertIsNone(msg)
        self.assertEqual(s.checks, [(0x14, 0x37, 0x11)])
        self.assertIn("MG32F003F4U7  (tested; found from the chip ID; the same ID is listed for MG32F04A016, "
                      "MG32F003F4P7)", out)
        self.assertIn("FLASH OBR", out)
        self.assertEqual(err, "")

    def test_untested_part_with_another_family_code_is_checked_again(self):
        s, out, err, msg = run(["connect"], "mg32f005")
        self.assertIsNone(msg)
        self.assertEqual(s.checks, [(0x14, 0x37, 0x11), (25, 55, 0x12)])
        self.assertIn("MG32F04P032  (untested: vendor driver's device list; found from the chip ID", out)
        self.assertNotIn("FLASH OBR", out)                      # no known flash controller for it

    def test_mg32f02_after_a_bus_fault(self):
        for kind in ("mg32f02a072", "mg32f02a072-complement"):
            with self.subTest(kind):
                s, out, err, msg = run(["read32", "0x20000000"], kind)
                self.assertIsNone(msg)
                self.assertEqual(s.checks, [(0x14, 0x37, 0x11), (18, 55, 0x01)])
                self.assertIn("found MG32F02A072 from its chip ID (untested", err)
                self.assertEqual(s.violations, [])

    def test_no_match_carries_on_as_generic(self):
        s, out, err, msg = run(["read32", "0x20000000", "2"], "unknown")
        self.assertIsNone(msg)
        self.assertIn("no part in the device list has this chip ID (0x12345678 at 0x40013400, bus fault at "
                      "0x4C03000C, bus fault at 0x1FFFFA0C)", err)
        self.assertIn("20000000:", out)
        self.assertEqual(s.checks, [(0x14, 0x37, 0x11)])

    def test_explicit_target_reads_no_id_and_sends_its_bytes(self):
        s, out, err, msg = run(["--target", "MG32F005K6U7", "read32", "0x20000000"], "mg32f005")
        self.assertIsNone(msg)
        self.assertEqual(s.checks, [(25, 55, 0x12)])
        reads = [p for p in s.out_packets() if p[2:4] == b"\x04\x03"]
        self.assertEqual(len(reads), 1)

    def test_explicit_target_on_the_wrong_chip_warns_in_connect(self):
        s, out, err, msg = run(["connect", "--target", "MG32F005K6U7"], "mg32f003")
        self.assertIn("WARNING: chip ID does not match", out)


class Generic(unittest.TestCase):
    def test_needs_the_check_bytes(self):
        s, out, err, msg = run(["--target", "cortex-m", "read32", "0x20000000"])
        self.assertIn("--vmin, --vmax, --family", msg)
        self.assertEqual(s.log, [])

    def test_basic_commands(self):
        opts = ["--target", "cortex-m", "--vmin", "1.8", "--vmax", "3.6", "--family", "0x12"]
        s = sim.SimProbe("unknown")
        for argv in (["connect"], ["read32", "0x20000000", "4"], ["write32", "0x20000900", "0x55"], ["halt"],
                     ["reg"], ["resume"], ["reset", "--halt"], ["dump", os.path.join(TMP, "g.bin"), "0x20000000", "16"]):
            with self.subTest(argv[0]):
                s, out, err, msg = run(opts + argv, s=s)
                self.assertIsNone(msg)
        self.assertTrue(all(c == (18, 36, 0x12) for c in s.checks))
        self.assertEqual(s.violations, [])

    def test_flash_and_erase_refused_without_flm(self):
        opts = ["--target", "cortex-m", "--vmin", "2", "--vmax", "5.5", "--family", "0x11"]
        for argv in (["flash", BIN], ["erase", "0x08000000", "0x400"], ["flashtest"]):
            with self.subTest(argv[0]):
                s, out, err, msg = run(opts + argv)
                self.assertIn("generic Cortex-M target has no built-in flash method", msg)
                self.assertIn("--flm", msg)
                self.assertEqual(s.log, [])                        # refused before talking to the probe

    def test_untested_parts_need_flm(self):
        s, out, err, msg = run(["flash", BIN, "--target", "MG32F003F4P7"])
        self.assertIn("MG32F003F4P7 has no built-in flash method", msg)
        s, out, err, msg = run(["flash", BIN], "mg32f005")         # found from the ID, then refused
        self.assertIn("MG32F04P032 has no built-in flash method", msg)
        self.assertEqual(s.mem_writes(), [])

    def test_write32_guard(self):
        for kind, addr, ok in (("mg32f003", 0x20000100, True), ("mg32f003", 0x20000900, False),
                               ("unknown", 0x20000900, True), ("mg32f005", 0x20000900, True),
                               ("unknown", 0x40022010, False), ("unknown", 0x08000000, False),
                               ("unknown", 0x1FFFF800, False), ("mg32f005", 0x40022004, False)):
            with self.subTest(kind=kind, addr=hex(addr)):
                s, out, err, msg = run(["write32", hex(addr), "0x1"], kind)
                self.assertEqual(msg is None, ok, msg)
                if not ok:
                    self.assertTrue(msg.startswith("refused"))
                    self.assertFalse(any(a == addr for a, n in s.mem_writes()))

    def test_options_before_or_after_the_command(self):
        a = cli.build_parser().parse_args(["--target", "MG32F241", "connect"])
        b = cli.build_parser().parse_args(["connect", "--target", "MG32F241", "--ram-size", "0x1000"])
        self.assertEqual((a.target, b.target, a.ram_size, b.ram_size), ("MG32F241", "MG32F241", None, 0x1000))
        self.assertEqual(cli.target_from_args(b)[0].ram_base, 0x20000000)


class FamilyCodes(unittest.TestCase):
    """Probe firmware 1.24 knows six family codes; any other one is never sent (docs/TARGETS.md)."""

    def test_the_known_codes(self):
        self.assertEqual(tg.PROBE_FAMILIES, {0x01, 0x04, 0x11, 0x12, 0x13, 0x16})
        self.assertEqual(tg.PROBE_FAMILIES, sim.PROBE_FAMILIES)
        self.assertEqual(tg.QUIET_FAMILIES, sim.QUIET_FAMILIES)
        self.assertEqual({t.family for t in tg.TARGETS if t.core == "Cortex-M0"}, tg.PROBE_FAMILIES)
        for t in tg.TARGETS:
            self.assertEqual(t.probe_supported, t.core == "Cortex-M0", t.name)
        self.assertEqual([f for f in range(256) if tg.holds_reset(f) and f in tg.PROBE_FAMILIES], [0x01, 0x04])

    def test_unknown_codes_are_refused_before_anything_is_sent(self):
        for fam in ("0x00", "0x0D", "0x0E", "0x10", "0x14", "0x20", "0xFF"):
            with self.subTest(fam):
                s, out, err, msg = run(["--target", "cortex-m", "--vmin", "1.8", "--vmax", "3.6", "--family", fam,
                                        "read32", "0x20000000"], "unknown")
                self.assertTrue(msg.startswith("refused: family code %s is unknown to probe firmware 1.24"
                                               % fam.upper().replace("0X", "0x")), msg)
                self.assertIn("--family 0x11 or 0x12", msg)
                self.assertEqual(s.log, [])

    def test_cortex_m3_and_m0plus_entries_are_refused(self):
        for t in tg.TARGETS:
            if t.core == "Cortex-M0":
                continue
            with self.subTest(t.name):
                s, out, err, msg = run(["--target", t.name, "connect"], "unknown")
                fw = "1.14" if t.core == "Cortex-M3" else "1.07"
                self.assertIn("refused: %s comes from the vendor's %s driver, which first installs its own probe "
                              "firmware (%s); family code 0x%02X" % (t.name, t.core, fw, t.family), msg)
                self.assertEqual(s.log, [])

    def test_a_family_override_is_checked_too(self):
        s, out, err, msg = run(["--target", "MG32F003F4U7", "--family", "0x0D", "connect"])
        self.assertTrue(msg.startswith("refused: family code 0x0D"), msg)
        self.assertEqual(s.log, [])
        ml = sim.attach(sim.SimProbe(), cli)
        with self.assertRaisesRegex(cli.MLinkError, "unknown to probe firmware"):
            ml.target_check(0x14, 0x37, 0x0D)                    # the probe layer refuses it as well
        self.assertEqual((ml.dev.log, ml.swd_used), ([], False))

    def test_every_known_code_works_with_the_generic_target(self):
        for fam in sorted(tg.PROBE_FAMILIES):
            with self.subTest(hex(fam)):
                s, out, err, msg = run(["--target", "cortex-m", "--vmin", "1.8", "--vmax", "3.6", "--family", hex(fam),
                                        "read32", "0x20000000"], "unknown")
                self.assertIsNone(msg)
                self.assertEqual((s.checks, s.violations), ([(18, 36, fam)], []))

    def test_targets_command_marks_the_refused_entries(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_targets(None)
        lines = {ln.split()[0]: ln for ln in out.getvalue().splitlines() if ln.strip()}
        self.assertTrue(lines["MG32F103CBT6"].endswith("refused *"))
        self.assertTrue(lines["MG32L003F8U6"].endswith("refused *"))
        self.assertTrue(lines["MG32F02A072"].endswith("--flm"))
        self.assertIn("unknown to probe firmware 1.24", out.getvalue())


class ResetHeldByTheProbe(unittest.TestCase):
    """With family codes 0x01 / 0x04 (MG32F02) firmware 1.24 holds RST from the target check until the next memory
    read; connect makes that read CPUID, so no read the user asked for runs with the part in reset."""

    def test_explicit_target(self):
        s, out, err, msg = run(["--target", "MG32F02A072", "read32", "0x20000000"], "mg32f02a072")
        self.assertIsNone(msg)
        self.assertEqual(s.reads_in_reset, [0xE000ED00])
        self.assertFalse(s.rst_held)
        reads = [struct.unpack_from("<I", p, 4)[0] for p in s.out_packets() if p[2:4] == b"\x04\x03"]
        self.assertEqual(reads, [0xE000ED00, 0x20000000])

    def test_found_from_the_chip_id(self):
        for argv in (["read32", "0x20000000"], ["connect"]):
            with self.subTest(argv[0]):
                s, out, err, msg = run(argv, "mg32f02a072")
                self.assertIsNone(msg)
                self.assertEqual(s.checks, [(0x14, 0x37, 0x11), (18, 55, 0x01)])
                self.assertEqual(s.reads_in_reset, [0xE000ED00])
                self.assertEqual(s.violations, [])

    def test_with_rst_wired_connecting_restarts_the_part(self):
        for kind, target, pc in (("mg32f02a072", "MG32F02A072", 0x08000100), ("mg32f003", "MG32F003F4U7", sim.APP_PC)):
            with self.subTest(target):
                s = sim.SimProbe(kind)
                s.fill_flash()                                   # reset vector 0x08000101
                s.rst_wired = True
                s, out, err, msg = run(["--target", target, "halt"], s=s)
                self.assertIsNone(msg)
                self.assertIn("halted, pc %08X" % pc, out)

    def test_quiet_families_leave_rst_alone(self):
        for argv, kind in ((["read32", "0x20000000"], "mg32f003"), (["--target", "MG32F005K6U7", "connect"], "mg32f005"),
                           (["connect"], "mg32f005")):
            with self.subTest(argv):
                s, out, err, msg = run(argv, kind)
                self.assertIsNone(msg)
                self.assertEqual(s.reads_in_reset, [])
                self.assertFalse(s.rst_held)


class ProbeFirmwareVersion(unittest.TestCase):
    """The firmware version comes from the USB descriptor in sysfs (bcdDevice): no transfer is made for it."""

    def run_with(self, bcd, argv, kind="mg32f003"):
        s = sim.SimProbe(kind)
        s.fill_flash()
        d = tempfile.mkdtemp()
        if bcd is not None:
            with open(os.path.join(d, "bcdDevice"), "w") as f:
                f.write("%04x\n" % bcd)
        ml = sim.attach(s, cli)
        ml.sysdir = d
        out, err = io.StringIO(), io.StringIO()
        msg = None
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                cli.run_command(ml, cli.build_parser().parse_args(argv))
        except cli.MLinkError as e:
            msg = str(e)
        return s, ml, err.getvalue(), msg

    def test_firmware_1_24_changes_nothing(self):
        argv = ["--target", "MG32F003F4U7", "read32", "0x08000000", "4"]
        ref, _out, _err, ref_msg = run(argv)
        for bcd in (0x0124, None):
            with self.subTest(bcd=bcd):
                s, ml, err, msg = self.run_with(bcd, argv)
                self.assertEqual((msg, err), (ref_msg, ""))
                self.assertEqual(s.log, ref.log)
        self.assertEqual(self.run_with(0x0124, ["info"])[1].firmware_version(), 0x0124)

    def test_the_other_builds_are_refused_before_anything_is_sent(self):
        for bcd, build in ((0x0114, "Cortex-M3"), (0x0107, "Cortex-M0+")):
            with self.subTest(build):
                s, ml, err, msg = self.run_with(bcd, ["connect"])
                self.assertIn("the probe holds firmware %x.%02x, the one the vendor's %s driver installs"
                              % (bcd >> 8, bcd & 0xFF, build), msg)
                self.assertEqual((s.log, ml.swd_used), ([], False))

    def test_an_unknown_version_is_warned_about_once(self):
        s, ml, err, msg = self.run_with(0x0125, ["connect"], "mg32f005")     # two target checks
        self.assertIsNone(msg)
        self.assertEqual(err.count("warning: probe firmware 1.25: mlink is tested with firmware 1.24 only"), 1)
        self.assertEqual(len(s.checks), 2)

    def test_info_names_the_build(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_info(sim.attach(sim.SimProbe(), cli), None)
        self.assertIn("1.24.00.00   (tested with 1.24.00.00, the vendor's Cortex-M0 build)", out.getvalue())


class ProbelessCommands(unittest.TestCase):
    def test_main_does_not_open_the_probe(self):
        def no_probe():
            raise AssertionError("the probe was opened")
        saved = cli.MLink
        cli.MLink = no_probe
        try:
            for argv in (["targets"], ["flm-info", FLM], ["udev-rule"]):
                with self.subTest(argv[0]), contextlib.redirect_stdout(io.StringIO()):
                    cli.main(argv)
        finally:
            cli.MLink = saved


if __name__ == "__main__":
    unittest.main()
