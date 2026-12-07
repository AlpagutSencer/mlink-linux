"""CMSIS flash algorithms: the .FLM reader, the RAM layout, and the loader running the test algorithm
(tests/flm/mlink_test_algo.FLM, built from tests/flm/algo.c) on the simulated target.

The tests that execute target code need the unicorn package (pip install ".[test]"); without it they are
skipped and the rest still runs.
"""
import contextlib
import io
import os
import struct
import tempfile
import unittest

import sim
from mlink_swd import cli
from mlink_swd import flm as flmlib
from mlink_swd import targets as tg

HERE = os.path.dirname(os.path.abspath(__file__))
FLM = os.path.join(HERE, "flm", "mlink_test_algo.FLM")
TMP = tempfile.mkdtemp()
needs_cpu = unittest.skipIf(sim.unicorn is None, "unicorn is not installed: target code cannot run")


def _file(name, data, mode="wb"):
    path = os.path.join(TMP, name)
    with open(path, mode) as f:
        f.write(data)
    return path


IMAGE = bytes((i * 53 + 7) & 0xFF for i in range(2601))           # odd length, 3 pages
BIN = _file("image.bin", IMAGE)


def _hex(addr, data, name):
    lines = [":02000004%04X%02X" % (addr >> 16, (-(6 + (addr >> 24) + (addr >> 16 & 0xFF))) & 0xFF)]
    for i in range(0, len(data), 16):
        chunk = data[i:i + 16]
        off = (addr + i) & 0xFFFF
        rec = bytes((len(chunk), off >> 8, off & 0xFF, 0)) + chunk
        lines.append(":" + (rec + bytes(((-sum(rec)) & 0xFF,))).hex().upper())
    lines.append(":00000001FF")
    return _file(name, "\n".join(lines) + "\n", "w")


HEX = _hex(0x08000A10, IMAGE[:1500], "image.hex")                   # starts and ends inside a page


# ------------------------------------------------------------------------------------------------------------
# a small ELF writer for the reader tests
# ------------------------------------------------------------------------------------------------------------

PROGBITS, SYMTAB, STRTAB, NOBITS = 1, 2, 3, 8
AX, WA, A = 0x6, 0x3, 0x2
GLOBAL_FUNC, LOCAL_FUNC, GLOBAL_OBJECT = 0x12, 0x02, 0x11


def device(name=b"synthetic", dev_type=1, addr=0x08000000, size=0x4000, page=0x100, empty=0xFF,
           to_prog=100, to_erase=500, sectors=((0x400, 0),), end=True, version=0x0101):
    raw = flmlib._DEV.pack(version, name, dev_type, addr, size, page, 0, empty, to_prog, to_erase)
    raw += b"".join(struct.pack("<II", s, a) for s, a in sectors)
    if end:
        raw += struct.pack("<II", 0xFFFFFFFF, 0xFFFFFFFF)
    return raw


FUNCS = {"Init": 0x01, "UnInit": 0x11, "EraseSector": 0x21, "ProgramPage": 0x31}


def elf(sections=None, symbols=None, machine=40, klass=1, dev=None, dev_pad=0):
    """sections: [(name, type, flags, addr, data or size for NOBITS, align)];
    symbols: [(name, value, info, section index)]. A DevDscr section is added unless dev is False."""
    if sections is None:
        sections = [("PrgCode", PROGBITS, AX, 0, bytes(range(64)), 4),
                    ("PrgData", PROGBITS, WA, 0x40, b"\x11" * 8, 4)]
    sections = list(sections)
    if dev is not False:
        sections.append(("DevDscr", PROGBITS, A, 0x1000, b"\0" * dev_pad + (dev or device()), 4))
    if symbols is None:
        symbols = [(n, v, GLOBAL_FUNC, 1) for n, v in FUNCS.items()]
        if dev is not False:
            symbols.append(("FlashDevice", 0x1000 + dev_pad, GLOBAL_OBJECT, len(sections)))
    strtab = b"\0"
    syms = b"\0" * 16
    for name, value, info, shndx in symbols:
        syms += struct.pack("<IIIBBH", len(strtab), value, 4, info, 0, shndx)
        strtab += name.encode() + b"\0"
    names = [s[0] for s in sections] + [".symtab", ".strtab", ".shstrtab"]
    shstr = b"\0"
    name_off = []
    for n in names:
        name_off.append(len(shstr))
        shstr += n.encode() + b"\0"
    body = bytearray(52)
    headers = [bytes(40)]
    nsec = len(sections)
    for i, (name, typ, flags, addr, data, align) in enumerate(sections):
        size = data if typ == NOBITS else len(data)
        off = len(body)
        if typ != NOBITS:
            body += data
        headers.append(struct.pack("<IIIIIIIIII", name_off[i], typ, flags, addr, off, size, 0, 0, align, 0))
    for i, (typ, data, link, ent) in enumerate(((SYMTAB, syms, nsec + 2, 16), (STRTAB, strtab, 0, 0),
                                                (STRTAB, shstr, 0, 0))):
        off = len(body)
        body += data
        headers.append(struct.pack("<IIIIIIIIII", name_off[nsec + i], typ, 0, 0, off, len(data), link, 1, 4, ent))
    shoff = len(body)
    body += b"".join(headers)
    ident = b"\x7fELF" + bytes((klass, 1, 1)) + bytes(9)
    body[:52] = ident + struct.pack("<HHIIIIIHHHHHH", 2, machine, 1, 0, 0, shoff, 0x05000000, 52, 0, 0, 40,
                                    len(headers), len(headers) - 1)
    return bytes(body)


class Reader(unittest.TestCase):
    def test_the_test_algorithm(self):
        a = flmlib.FlashAlgo.load(FLM)
        self.assertEqual(a.dev_name, "mlink test algorithm (simulated MG32F003 flash controller)")
        self.assertEqual((a.version, a.dev_type, a.dev_addr, a.dev_size, a.page_size, a.empty, a.to_prog, a.to_erase),
                         (0x0101, 1, 0x08000000, 0x4000, 0x400, 0xFF, 100, 500))
        self.assertEqual(a.sector_table, [(0, 0x400)])
        self.assertEqual(len(a.sectors), 16)
        self.assertEqual(a.sectors[3], (0x08000C00, 0x400))
        self.assertEqual(sorted(a.functions), sorted(flmlib.FUNCTIONS))
        self.assertEqual(a.functions["Init"], 0)
        self.assertEqual([s[0] for s in a.sections], ["PrgCode", "PrgData"])
        self.assertEqual(a.static_base, a.sections[1][1])
        self.assertEqual(len(a.image), a.static_base + a.data_size)
        self.assertEqual(struct.unpack_from("<I", a.image, a.static_base)[0], 0x4B4E4C4D)   # struct state magic
        self.assertTrue(all(a.functions[f] % 2 == 0 for f in a.functions))               # Thumb bit taken off

    def test_describe(self):
        text = flmlib.FlashAlgo.load(FLM).describe()
        for line in ("address      0x08000000", "size         16 KB (0x4000)",
                     "page size    1024 bytes (ProgramPage buffer)", "sectors      16 x 1 KB from 0x08000000",
                     "time-outs    program page 100 ms, erase sector 500 ms", "not present  -",
                     "RAM needed   1672 bytes with a 256-byte stack (header 4, code and data 388, page buffer 1024, "
                     "stack 256)"):
            self.assertIn(line, text)

    def test_synthetic_file(self):
        a = flmlib.FlashAlgo(elf())
        self.assertEqual(a.functions, {"Init": 0, "UnInit": 0x10, "EraseSector": 0x20, "ProgramPage": 0x30})
        self.assertEqual((a.static_base, len(a.image), a.page_size), (0x40, 0x48, 0x100))
        self.assertEqual(a.image[:64], bytes(range(64)))

    def test_zero_initialised_data_is_loaded_as_zeros(self):
        secs = [("PrgCode", PROGBITS, AX, 0, b"\xaa" * 0x40, 4), ("PrgData", PROGBITS, WA, 0x40, b"\x11" * 8, 4),
                ("PrgData", NOBITS, WA, 0x48, 0x20, 8)]
        a = flmlib.FlashAlgo(elf(secs))
        self.assertEqual(len(a.image), 0x68)
        self.assertEqual(a.image[0x40:], b"\x11" * 8 + bytes(0x20))
        self.assertEqual((a.static_base, a.data_size, a.align), (0x40, 0x28, 8))
        self.assertEqual(a.sections[-1], ("PrgData", 0x48, 0x20, True))

    def test_flash_device_found_by_its_symbol(self):
        a = flmlib.FlashAlgo(elf(dev_pad=8, dev=device(b"after padding")))
        self.assertEqual(a.dev_name, "after padding")

    def test_stack_size_symbol(self):
        def with_stack(value):
            syms = [(n, v, GLOBAL_FUNC, 1) for n, v in FUNCS.items()] + [("FlashDevice", 0x1000, GLOBAL_OBJECT, 3)]
            if value is not None:
                syms.append(("STACK_SIZE", value, 0x10, 0xFFF1))     # absolute symbol: the value is the size
            return flmlib.FlashAlgo(elf(symbols=syms))
        self.assertIsNone(with_stack(None).stack_size)
        self.assertEqual(with_stack(0x2FC).stack_size, 0x300)          # rounded up to 8
        for bad in (0, 0x20000):
            self.assertIsNone(with_stack(bad).stack_size)
        a = with_stack(0x300)
        self.assertEqual(flmlib.Layout(a, 0x20000000, 0x1000).stack_size, 0x300)           # more than the default
        self.assertEqual(flmlib.Layout(a, 0x20000000, 0x1000, stack=0x400).stack_size, 0x400)  # never less
        self.assertEqual(flmlib.Layout(with_stack(0x40), 0x20000000, 0x1000).stack_size, flmlib.DEFAULT_STACK)
        self.assertIn("stack        STACK_SIZE 768 bytes; 768 bytes used", a.describe())
        self.assertIn("stack        no STACK_SIZE symbol; 256 bytes used", with_stack(None).describe())
        with self.assertRaisesRegex(flmlib.FlmError, r"it needs 1104 bytes .* stack 768\)"):
            flmlib.Layout(a, 0x20000000, 0x400)

    def test_global_symbol_wins_over_a_local_one(self):
        syms = [("Init", 0x09, LOCAL_FUNC, 1)] + [(n, v, GLOBAL_FUNC, 1) for n, v in FUNCS.items()]
        syms.append(("FlashDevice", 0x1000, GLOBAL_OBJECT, 3))
        self.assertEqual(flmlib.FlashAlgo(elf(symbols=syms)).functions["Init"], 0)

    def test_sector_table_with_several_sizes(self):
        a = flmlib.FlashAlgo(elf(dev=device(size=0x100000, sectors=((0x4000, 0), (0x10000, 0x10000),
                                                                     (0x20000, 0x20000)))))
        self.assertEqual(len(a.sectors), 4 + 1 + 7)
        self.assertEqual(a.sector_summary(), ["4 x 16 KB from 0x08000000", "1 x 64 KB from 0x08010000",
                                              "7 x 128 KB from 0x08020000"])
        self.assertEqual(a.sectors_for(0x0800C000, 0x08010004), [(0x0800C000, 0x4000), (0x08010000, 0x10000)])
        self.assertEqual(a.sectors[-1], (0x080E0000, 0x20000))

    def test_bad_files(self):
        def without(name):
            return [(n, v, GLOBAL_FUNC, 1) for n, v in FUNCS.items() if n != name] + [
                ("FlashDevice", 0x1000, GLOBAL_OBJECT, 3)]
        cases = [
            (b"MZ" + bytes(100), "not an ELF file"),
            (elf(klass=2), "not a 32-bit little-endian"),
            (elf(machine=62), "ELF machine 62 is not ARM"),
            (elf(symbols=without("ProgramPage")), "missing function ProgramPage"),
            (elf([("Code", PROGBITS, AX, 0, bytes(64), 4)]), "no PrgCode section"),
            (elf(dev=False), "no DevDscr section"),
            (elf(dev=device()[:100]), "too short"),
            (elf(dev=device(sectors=())), "empty sector table"),
            (elf(dev=device(sectors=((0x400, 0x400),))), "does not start at the device address"),
            (elf(dev=device(sectors=((0x400, 0), (0x400, 0)))), "bad sector table entry"),
            (elf(dev=device(page=0)), "zero device or page size"),
            (elf(dev=device(sectors=tuple((0x10, a * 0x10) for a in range(600)), end=False)), "no end mark"),
            (elf(symbols=[(n, 0x900 if n == "Init" else v, GLOBAL_FUNC, 1) for n, v in FUNCS.items()]),
             "lies outside the code"),
        ]
        for data, text in cases:
            with self.subTest(text):
                with self.assertRaisesRegex(flmlib.FlmError, text):
                    flmlib.FlashAlgo(data)

    def test_load_names_the_file(self):
        path = _file("broken.FLM", b"not an elf")
        with self.assertRaisesRegex(flmlib.FlmError, "broken.FLM: not an ELF file"):
            flmlib.FlashAlgo.load(path)
        with self.assertRaisesRegex(flmlib.FlmError, "cannot read"):
            flmlib.FlashAlgo.load(os.path.join(TMP, "missing.FLM"))


class Planning(unittest.TestCase):
    algo = flmlib.FlashAlgo.load(FLM)

    def test_pages_for(self):
        img = bytes(range(256)) * 5                                 # 0x500 bytes at 0x08000A10
        pages = self.algo.pages_for(0x08000A10, img)
        self.assertEqual([p for p, _d in pages], [0x08000800, 0x08000C00])
        self.assertEqual(pages[0][1][:0x210], b"\xff" * 0x210)
        self.assertEqual(pages[0][1][0x210:], img[:0x1F0])
        self.assertEqual(pages[1][1][:0x310], img[0x1F0:])
        self.assertEqual(pages[1][1][0x310:], b"\xff" * 0xF0)
        self.assertTrue(all(len(d) == 0x400 for _p, d in pages))

    def test_pages_holding_only_the_erased_value_are_skipped(self):
        img = b"\xff" * 0x400 + b"\x00" * 4
        self.assertEqual([p for p, _d in self.algo.pages_for(0x08000000, img)], [0x08000400])

    def test_contains_and_sectors(self):
        self.assertTrue(self.algo.contains(0x08000000, 0x4000))
        self.assertFalse(self.algo.contains(0x08003F00, 0x101))
        self.assertFalse(self.algo.contains(0x07FFFFFC, 8))
        self.assertEqual(self.algo.sectors_for(0x08000A10, 0x08000F10), [(0x08000800, 0x400), (0x08000C00, 0x400)])

    def test_layout(self):
        lay = flmlib.Layout(self.algo, 0x20000000, 0x800)
        self.assertEqual((lay.header, lay.load, lay.static_base, lay.buffer, lay.stack_bottom, lay.stack_top),
                         (0x20000000, 0x20000004, 0x2000017C, 0x20000188, 0x20000588, 0x20000688))
        self.assertEqual((lay.needed, lay.buffer_size, lay.stack_size), (1672, 1024, 256))
        self.assertEqual(flmlib.ram_needed(self.algo, 0x200), 1928)
        self.assertIn("RAM 0x20000000..0x20000688 (1672 of 2048 bytes)", lay.describe())

    def test_layout_refuses_a_ram_that_is_too_small(self):
        with self.assertRaises(flmlib.FlmError) as cm:
            flmlib.Layout(self.algo, 0x20000000, 0x400)
        self.assertEqual(str(cm.exception), "the flash algorithm does not fit in the target's RAM: it needs 1672 "
                         "bytes (header 4, code and data 388, page buffer 1024, stack 256) and the RAM is 1024 "
                         "bytes at 0x20000000; nothing was written")
        with self.assertRaisesRegex(flmlib.FlmError, "needs 2440 bytes"):
            flmlib.Layout(self.algo, 0x20000000, 0x800, stack=0x400)
        with self.assertRaisesRegex(flmlib.FlmError, "not word aligned"):
            flmlib.Layout(self.algo, 0x20000002, 0x800)
        with self.assertRaisesRegex(flmlib.FlmError, "too small"):
            flmlib.Layout(self.algo, 0x20000000, 0x800, stack=32)


# ------------------------------------------------------------------------------------------------------------
# on the simulated target
# ------------------------------------------------------------------------------------------------------------

def run(argv, kind="mg32f003", s=None, prepare=None, **over):
    """One command on a simulated target: (sim, stdout, stderr, error text or None)."""
    if s is None:
        s = sim.SimProbe(kind, **over)
        s.fill_flash()
    if prepare:
        prepare(s)
    out, err = io.StringIO(), io.StringIO()
    a = cli.build_parser().parse_args(argv)
    msg = None
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            cli.run_command(sim.attach(s, cli), a)
    except (cli.MLinkError, flmlib.FlmError) as e:
        msg = str(e)
    return s, out.getvalue(), err.getvalue(), msg


def clean(test, s):
    """Every transfer on the allow-list, no option-byte access, every run of target code ended on a BKPT."""
    test.assertEqual(s.violations, [])
    test.assertTrue(set(s.commands) <= sim.ALLOWED)
    if s.bus.ctrl:
        test.assertEqual((s.bus.ctrl.optkeyr, s.bus.ctrl.option_ops), ([], 0))
    test.assertNotIn(0x1FFFF800, [a & ~0xF for a, _n in s.mem_writes()])


class Runner(unittest.TestCase):
    """The loader's calls, one by one, on a halted MG32F003 model."""

    def setUp(self):
        self.s = sim.SimProbe()
        self.s.fill_flash()
        self.t = cli.Target(sim.attach(self.s, cli), tg.MG32F003F4U7)
        self.t.connect(verbose=False)
        self.algo = flmlib.FlashAlgo.load(FLM)
        self.lay = flmlib.Layout(self.algo, 0x20000000, 0x800)

    def loaded(self):
        self.t.reset(halt=True)
        run = flmlib.Runner(self.t, self.algo, self.lay)
        run.load()
        return run

    def test_load_needs_a_halted_core(self):
        with self.assertRaisesRegex(flmlib.FlmError, "must be halted"):
            flmlib.Runner(self.t, self.algo, self.lay).load()
        self.assertEqual(self.s.mem_writes(), [])

    def test_load_puts_header_and_image_into_ram(self):
        self.loaded()
        ram = self.s.bus.ram
        self.assertEqual(bytes(ram[0:4]), flmlib.HEADER)
        self.assertEqual(bytes(ram[4:4 + len(self.algo.image)]), self.algo.image)
        self.assertTrue(self.s.core.demcr & flmlib.VC_HARDERR)

    @needs_cpu
    def test_registers_of_a_call(self):
        run = self.loaded()
        self.s.core.regs_written.clear()
        self.assertEqual(run.call("Init", (0x08000000, 0, 2)), 0)
        self.assertEqual(self.s.core.regs_written, [
            (0, 0x08000000), (1, 0), (2, 2), (3, 0), (9, 0x2000017C), (13, 0x20000688), (14, 0x20000001),
            (15, 0x20000004), (16, 1 << 24)])
        self.assertEqual(self.s.core.runs, [(0x20000004, "bkpt")])
        self.assertEqual(self.t.read_reg(15), 0x20000000)            # halted on the header's BKPT
        self.assertTrue(self.t.dhcsr() & (1 << 17))

    @needs_cpu
    def test_static_base_reaches_the_algorithm_data(self):
        run = self.loaded()
        run.init(flmlib.FNC_PROGRAM)
        run.uninit(flmlib.FNC_PROGRAM)
        run.init(flmlib.FNC_ERASE)
        magic, fnc, calls = struct.unpack("<III", self.t.read(self.lay.static_base, 12))
        self.assertEqual((magic, fnc, calls), (0x4B4E4C4D, 1, 2))         # Init stored fnc and counted through r9

    @needs_cpu
    def test_a_wrong_static_base_is_seen_by_the_algorithm(self):
        self.lay.static_base += 4
        run = self.loaded()
        with self.assertRaises(flmlib.FlmError) as cm:
            run.init(flmlib.FNC_ERASE)
        self.assertEqual(str(cm.exception), "Init(1) failed: Init returned 2")
        self.assertTrue(cm.exception.returned)

    @needs_cpu
    def test_erase_program_verify_blankcheck(self):
        run = self.loaded()
        run.init(flmlib.FNC_ERASE)
        run.erase_sector(0x08000400)
        run.uninit(flmlib.FNC_ERASE)
        self.assertEqual(bytes(self.s.bus.flash[0x400:0x800]), b"\xff" * 0x400)
        self.assertEqual(run.call("BlankCheck", (0x08000400, 0x400, 0xFF)), 0)
        page = bytes((i * 7 + 1) & 0xFF for i in range(0x400))
        run.init(flmlib.FNC_PROGRAM)
        run.program_page(0x08000400, page)
        run.uninit(flmlib.FNC_PROGRAM)
        self.assertEqual(bytes(self.s.bus.flash[0x400:0x800]), page)
        self.assertEqual(run.call("Verify", (0x08000400, 0x400, self.lay.buffer)), 0x08000800)
        self.assertEqual(run.call("BlankCheck", (0x08000400, 0x400, 0xFF)), 1)
        self.assertTrue(self.s.bus.ctrl.cr & sim.CR_LOCK)                  # UnInit locked the controller
        clean(self, self.s)

    @needs_cpu
    def test_a_fault_halts_the_core_and_is_reported(self):
        run = self.loaded()
        run.init(flmlib.FNC_PROGRAM)
        with self.assertRaisesRegex(flmlib.FlmError, r"ProgramPage stopped at pc 0x[0-9A-F]{8} instead of returning "
                                                     r"\(DFSR 0x0000000[89A-F]: fault\)"):
            run.program_page(0x30000000, b"\x00" * 16)                # no memory there
        self.assertTrue(self.s.core.halted)
        self.assertTrue(self.s.core.runs[-1][1].startswith("fault"))

    @needs_cpu
    def test_a_function_that_never_returns_times_out(self):
        saved = flmlib.CALL_MARGIN_S
        flmlib.CALL_MARGIN_S = 0.05
        try:
            run = self.loaded()
            run.init(flmlib.FNC_ERASE)
            self.s.bus.ctrl.stuck = True
            with self.assertRaisesRegex(flmlib.FlmError, r"EraseSector did not return within 500 ms \(core halted at "
                                                         r"pc 0x200000[0-9A-F]{2}\)"):
                run.erase_sector(0x08000000)
        finally:
            flmlib.CALL_MARGIN_S = saved
        self.assertTrue(self.s.core.halted)
        self.assertEqual(self.s.core.runs[-1][1], "running")

    def test_init_and_uninit_get_three_seconds(self):
        class NeverHalts:                                      # a core that never comes back, on a fast clock
            def write_reg(self, n, v): pass
            def write32(self, a, v): pass
            def resume(self): pass
            def halt(self): pass
            def dhcsr(self): return 0
            def read_reg(self, n): return 0x20000010
        clock = iter(range(0, 100, 1))
        saved = flmlib.time
        flmlib.time = type("T", (), {"time": staticmethod(lambda: next(clock))})
        try:
            run = flmlib.Runner(NeverHalts(), self.algo, self.lay)
            for name in ("init", "uninit"):
                with self.assertRaisesRegex(flmlib.FlmError, r"(Un)?Init did not return within 3000 ms"):
                    getattr(run, name)(flmlib.FNC_ERASE)
        finally:
            flmlib.time = saved
        self.assertEqual(flmlib.INIT_TIMEOUT_MS, 3000)

    def test_finish_puts_demcr_back(self):
        run = self.loaded()
        before = run.demcr
        run.finish()
        self.assertEqual(self.s.core.demcr, before)
        self.assertFalse(self.s.core.demcr & flmlib.VC_HARDERR)


@needs_cpu
class FlashCommand(unittest.TestCase):
    """mlink flash / erase --flm end to end."""

    def test_same_flash_content_as_the_direct_method(self):
        for image in (HEX, BIN):
            with self.subTest(os.path.basename(image)):
                direct, out1, _e, msg1 = run(["flash", image, "--verify"])
                algo, out2, _e, msg2 = run(["flash", image, "--verify", "--flm", FLM])
                self.assertIsNone(msg1)
                self.assertIsNone(msg2)
                self.assertIn("verify ok", out2)
                self.assertEqual(bytes(algo.bus.flash), bytes(direct.bus.flash))
                self.assertEqual(algo.bus.ctrl.erases, direct.bus.ctrl.erases)
                self.assertNotEqual(bytes(algo.bus.flash), bytes(sim.SimProbe().bus.flash))
                clean(self, algo)
                self.assertTrue(all(outcome == "bkpt" for _pc, outcome in algo.core.runs))

    def test_output_and_the_state_left_behind(self):
        s, out, err, msg = run(["flash", BIN, "--verify", "--flm", FLM])
        self.assertIsNone(msg)
        self.assertIn("erased 0x08000000..0x08000C00 (3 sectors)", out)
        self.assertIn("(3 pages through mlink_test_algo.FLM)", out)
        self.assertIn("target reset and running", out)
        self.assertEqual(err, "")
        self.assertFalse(s.core.halted or s.core.debugen)                # released, as after the direct method
        self.assertFalse(s.core.demcr & flmlib.VC_HARDERR)
        self.assertEqual(s.bus.dbg_cr, 0)                                 # watchdog freeze taken off again
        self.assertIn((0x40013404, 4), s.mem_writes())                    # ... after it was set for the run
        self.assertTrue(s.bus.ctrl.cr & sim.CR_LOCK)
        # 1 x (Init, 3 x EraseSector, UnInit) + 1 x (Init, 3 x ProgramPage, UnInit)
        self.assertEqual(len(s.core.runs), 10)

    def test_no_reset(self):
        s, out, err, msg = run(["flash", BIN, "--flm", FLM, "--no-reset"])
        self.assertIsNone(msg)
        self.assertTrue(s.core.halted)
        self.assertFalse(s.core.demcr & flmlib.VC_HARDERR)
        self.assertEqual(s.bus.dbg_cr, 0)

    def test_dry_run_writes_nothing(self):
        s, out, err, msg = run(["flash", HEX, "--flm", FLM, "--dry-run"])
        self.assertIsNone(msg)
        self.assertEqual(s.mem_writes(), [])
        self.assertEqual(s.core.runs, [])
        self.assertIn("would erase 2 sector(s): 0x08000800..0x08001000 and program 2 page(s) of 1024 bytes", out)
        self.assertIn("RAM 0x20000000..0x20000688 (1672 of 2048 bytes)", out)
        self.assertIn("dry run: nothing written", out)
        fresh = sim.SimProbe()
        fresh.fill_flash()
        self.assertEqual(bytes(s.bus.flash), bytes(fresh.bus.flash))

    def test_ram_too_small_is_refused_before_anything_is_written(self):
        for argv, kind, over in (
                (["flash", BIN, "--flm", FLM, "--flm-stack", "0x400"], "mg32f003", {}),
                (["--target", "cortex-m", "--vmin", "2", "--vmax", "5.5", "--family", "0x11", "--ram-size", "0x400",
                  "flash", BIN, "--flm", FLM], "unknown", dict(ram_size=0x400))):
            with self.subTest(kind):
                s, out, err, msg = run(argv, kind, **over)
                self.assertIn("does not fit in the target's RAM", msg)
                self.assertIn("nothing was written", msg)
                self.assertEqual(s.mem_writes(), [])
                self.assertEqual(s.core.runs, [])

    def test_an_error_from_the_algorithm_stops_and_still_calls_uninit(self):
        s, out, err, msg = run(["flash", BIN, "--flm", FLM], wrpr=0x0000FFFE)     # first 4 KB write protected
        self.assertEqual(msg, "erase 0x08000000 failed: EraseSector returned 1")
        self.assertEqual(len(s.core.runs), 3)                             # Init, EraseSector, UnInit
        self.assertTrue(s.bus.ctrl.cr & sim.CR_LOCK)                      # UnInit ran
        self.assertFalse(s.core.demcr & flmlib.VC_HARDERR)                # DEMCR put back
        self.assertNotIn("programmed", out)
        clean(self, s)

    def test_timeout(self):
        saved = flmlib.CALL_MARGIN_S
        flmlib.CALL_MARGIN_S = 0.05
        try:
            s, out, err, msg = run(["flash", BIN, "--flm", FLM], prepare=lambda s: setattr(s.bus.ctrl, "stuck", True))
        finally:
            flmlib.CALL_MARGIN_S = saved
        self.assertRegex(msg, r"^EraseSector did not return within 500 ms")
        self.assertTrue(s.core.halted)
        clean(self, s)

    def test_read_protected_part_is_left_alone(self):
        s, out, err, msg = run(["flash", BIN, "--flm", FLM], rdp=True)
        self.assertIn("read protection is set", msg)
        self.assertEqual(s.mem_writes(), [])
        self.assertEqual(s.core.runs, [])

    def test_untested_part_found_from_its_id(self):
        s, out, err, msg = run(["flash", BIN, "--flm", FLM, "--verify"], "mg32f005")
        self.assertIn("the RAM of MG32F04P032 is not known: pass --ram-size", msg)
        self.assertEqual(s.mem_writes(), [])
        s, out, err, msg = run(["flash", BIN, "--flm", FLM, "--verify", "--ram-size", "0x1000"], "mg32f005")
        self.assertIsNone(msg)
        self.assertIn("found MG32F04P032 from its chip ID (untested", err)
        self.assertIn("the algorithm's device (16 KB at 0x08000000) is not the flash of MG32F04P032 (32 KB)", err)
        self.assertEqual(bytes(s.bus.flash[:len(IMAGE)]), IMAGE)
        self.assertEqual(s.checks, [(0x14, 0x37, 0x11), (25, 55, 0x12)])
        clean(self, s)

    def test_generic_target_with_another_ram_base(self):
        opts = ["--target", "cortex-m", "--vmin", "1.8", "--vmax", "3.6", "--family", "0x12",
                "--ram-base", "0x10000000", "--ram-size", "0x1000"]
        s, out, err, msg = run(opts + ["flash", BIN, "--flm", FLM, "--verify"], "unknown",
                               ram_base=0x10000000, ram_size=0x1000)
        self.assertIsNone(msg)
        self.assertEqual(bytes(s.bus.flash[:len(IMAGE)]), IMAGE)
        self.assertTrue(all(pc >= 0x10000004 and outcome == "bkpt" for pc, outcome in s.core.runs))
        self.assertEqual(s.bus.ram[:4], flmlib.HEADER)
        self.assertEqual(s.checks, [(18, 36, 0x12)])
        clean(self, s)

    def test_image_outside_the_algorithm_device_or_bad_file(self):
        big = _file("big.bin", b"\x00" * 0x4001)
        s, out, err, msg = run(["flash", big, "--flm", FLM])
        self.assertIn("is outside the algorithm's device 0x08000000..0x08004000", msg)
        self.assertEqual(s.log, [])
        ext = _file("spi.FLM", elf(dev=device(dev_type=5)))
        s, out, err, msg = run(["flash", BIN, "--flm", ext])
        self.assertIn("only on-chip flash algorithms are supported", msg)
        self.assertEqual(s.log, [])
        s, out, err, msg = run(["flash", BIN, "--flm", BIN])
        self.assertIn("not an ELF file", msg)
        self.assertEqual(s.log, [])

    def test_option_byte_algorithms_are_refused(self):
        for name, dev in (("opt1.FLM", device(b"MG32F0xx Option Bytes", addr=0x1FFFF800, size=0x10,
                                              sectors=((0x10, 0),))),
                          ("opt2.FLM", device(b"Flash Options", addr=0x08000000, size=0x4000)),
                          ("sys.FLM", device(b"system memory", addr=0x1FFFF000, size=0x800))):
            with self.subTest(name):
                path = _file(name, elf(dev=dev))
                for argv in (["flash", BIN, "--addr", "0x1FFFF800"], ["erase", "0x1FFFF800", "0x10"]):
                    s, out, err, msg = run(argv + ["--flm", path])
                    self.assertIn("mlink does not write option bytes or system memory", msg)
                    self.assertEqual(s.log, [])

    def test_erase(self):
        def dirty(s):
            s.bus.flash[:] = bytes((i * 3) & 0xFF for i in range(len(s.bus.flash)))
        s, out, err, msg = run(["erase", "0x08000400", "0x800", "--flm", FLM], prepare=dirty)
        self.assertIsNone(msg)
        self.assertIn("erased 0x08000400..0x08000C00 (2 sectors), blank: True", out)
        self.assertIn("target reset and running", out)
        self.assertEqual(bytes(s.bus.flash[0x400:0xC00]), b"\xff" * 0x800)
        self.assertEqual(bytes(s.bus.flash[0xC00:0x1000]), bytes((i * 3) & 0xFF for i in range(0xC00, 0x1000)))
        self.assertEqual(s.bus.ctrl.erases, [0x08000400, 0x08000800])
        clean(self, s)
        s, out, err, msg = run(["erase", "0x08002000", "0x400", "--flm", FLM, "--stay-halted"])
        self.assertIsNone(msg)
        self.assertTrue(s.core.halted)

    def test_erase_needs_whole_sectors(self):
        for addr, n in (("0x08000100", "0x400"), ("0x08000000", "0x500"), ("0x08003C00", "0x800"),
                        ("0x08000000", "0")):
            with self.subTest(addr=addr, n=n):
                s, out, err, msg = run(["erase", addr, n, "--flm", FLM])
                self.assertIn("needs whole sectors", msg)
                self.assertIn("16 x 1 KB from 0x08000000", msg)
                self.assertEqual(s.log, [])


class FlmInfo(unittest.TestCase):
    def info(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_flm_info(cli.build_parser().parse_args(["flm-info", FLM] + list(extra)))
        return out.getvalue()

    def test_output(self):
        text = self.info()
        self.assertIn("file         " + FLM, text)
        self.assertIn("device       mlink test algorithm (simulated MG32F003 flash controller)", text)
        self.assertIn("functions    Init +0x0, UnInit +0x", text)
        self.assertNotIn("fit", text)

    def test_fit(self):
        self.assertIn("fit          fits the RAM of MG32F003F4U7: RAM 0x20000000..0x20000688 (1672 of 2048 bytes)",
                      self.info("--target", "MG32F003F4U7"))
        self.assertIn("fit          the flash algorithm does not fit in the target's RAM: it needs 2440 bytes",
                      self.info("--target", "MG32F003F4U7", "--flm-stack", "0x400"))
        self.assertIn("fit          RAM of MG32F241 not known (pass --ram-size)", self.info("--target", "MG32F241"))
        self.assertIn("fits the RAM of MG32F241", self.info("--target", "MG32F241", "--ram-size", "0x1000"))
        self.assertIn("fits the RAM of cortex-m: RAM 0x10000000..", self.info("--ram-base", "0x10000000",
                                                                            "--ram-size", "0x800"))

    def test_main_reports_a_bad_file(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            cli.main(["flm-info", BIN])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("error: %s: not an ELF file" % BIN, err.getvalue())


if __name__ == "__main__":
    unittest.main()
