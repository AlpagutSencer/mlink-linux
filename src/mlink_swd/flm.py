"""CMSIS flash algorithms (.FLM files): read the file, and run its functions on the target over SWD.

A .FLM file is an ELF file holding position-independent code for the target's own CPU:

- section PrgCode: code and constants; PrgData: initialised and zeroed data; DevDscr: a FlashDevice structure
  (device name, address, size, programming page size, erased value, time-outs, sector table);
- functions Init, UnInit, EraseSector, ProgramPage, and optionally EraseChip, Verify, BlankCheck;
- optionally a symbol STACK_SIZE whose value is the stack the algorithm needs (the loader never gives it less).

To run a function the loader puts the code and data into the target's RAM, sets r0..r3 to the arguments, r9 to
the static base (the address of PrgData), sp to a stack in RAM, lr to a BKPT instruction and pc to the function,
lets the core run, waits until it halts on the BKPT and reads the result from r0. Core registers are written
through DCRDR / DCRSR, so only memory reads and writes go to the probe.

Standard library only.
"""

import struct
import time

FUNCTIONS = ("Init", "UnInit", "EraseSector", "ProgramPage", "EraseChip", "Verify", "BlankCheck")
REQUIRED = ("Init", "UnInit", "EraseSector", "ProgramPage")
DEV_TYPES = {0: "unknown", 1: "on-chip", 2: "external 8-bit", 3: "external 16-bit", 4: "external 32-bit",
             5: "external SPI"}
ONCHIP = 1
FNC_ERASE, FNC_PROGRAM, FNC_VERIFY = 1, 2, 3

SHT_SYMTAB, SHT_NOBITS = 2, 8
SHF_ALLOC = 0x2
STT_FUNC, STT_OBJECT = 2, 1
EM_ARM = 40
DEVDSCR = "DevDscr"
_DEV = struct.Struct("<H128sHIIIIB3xII")      # FlashDevice up to the sector table (160 bytes)
SECTOR_END = 0xFFFFFFFF

HEADER = struct.pack("<HH", 0xBE00, 0xBE00)   # BKPT #0 twice: every call returns here
DEFAULT_STACK = 256
STACK_SYMBOL = "STACK_SIZE"                   # optional symbol: the stack the algorithm needs, in bytes
MAX_STACK = 0x10000
INIT_TIMEOUT_MS = 3000                        # Init / UnInit: the file gives no time-out for them
CALL_MARGIN_S = 0.5                           # added to every time-out for the USB round trips while polling

# ARMv6-M / ARMv7-M debug registers and core register numbers (DCRSR REGSEL)
DHCSR, DCRSR, DCRDR, DEMCR, DFSR = 0xE000EDF0, 0xE000EDF4, 0xE000EDF8, 0xE000EDFC, 0xE000ED30
S_HALT, S_LOCKUP = 1 << 17, 1 << 19
VC_HARDERR = 1 << 10
R_SB, R_SP, R_LR, R_PC, R_XPSR = 9, 13, 14, 15, 16
XPSR_T = 1 << 24


class FlmError(Exception):
    pass


def _align(v, a):
    return (v + a - 1) // a * a


def _cstr(b):
    return b.split(b"\0", 1)[0].decode("latin-1")


class _Section:
    __slots__ = ("name", "type", "flags", "addr", "offset", "size", "link", "align", "data")


def parse_elf(data):
    """Sections and symbols of a 32-bit little-endian ARM ELF file. Returns (sections, symbols) where symbols
    maps a name to (value, size, type, binding)."""
    if len(data) < 52 or data[:4] != b"\x7fELF":
        raise FlmError("not an ELF file")
    if data[4] != 1 or data[5] != 1:
        raise FlmError("not a 32-bit little-endian ELF file")
    machine = struct.unpack_from("<H", data, 18)[0]
    if machine != EM_ARM:
        raise FlmError("ELF machine %d is not ARM" % machine)
    shoff, = struct.unpack_from("<I", data, 32)
    shentsize, shnum, shstrndx = struct.unpack_from("<HHH", data, 46)
    if shoff == 0 or shnum == 0 or shentsize < 40 or shoff + shnum * shentsize > len(data):
        raise FlmError("ELF file has no usable section table")
    secs = []
    for i in range(shnum):
        s = _Section()
        (nm, s.type, s.flags, s.addr, s.offset, s.size, s.link, _info, s.align,
         _ent) = struct.unpack_from("<IIIIIIIIII", data, shoff + i * shentsize)
        s.name = nm
        if s.type != SHT_NOBITS and s.offset + s.size > len(data):
            raise FlmError("ELF section %d runs past the end of the file" % i)
        s.data = b"" if s.type == SHT_NOBITS else data[s.offset:s.offset + s.size]
        secs.append(s)
    if shstrndx >= shnum:
        raise FlmError("ELF section name table missing")
    names = secs[shstrndx].data
    for s in secs:
        s.name = _cstr(names[s.name:])
    syms = {}
    for s in secs:
        if s.type != SHT_SYMTAB or s.link >= shnum:
            continue
        strtab = secs[s.link].data
        for off in range(0, len(s.data) - 15, 16):
            nm, value, size, info, _other, _shndx = struct.unpack_from("<IIIBBH", s.data, off)
            name = _cstr(strtab[nm:])
            if not name:
                continue
            typ, bind = info & 0xF, info >> 4
            old = syms.get(name)
            if old is None or (old[3] == 0 and bind != 0):        # a global symbol wins over a local one
                syms[name] = (value, size, typ, bind)
    return secs, syms


class FlashAlgo:
    """A parsed .FLM file."""

    def __init__(self, data, path=""):
        self.path = path
        secs, syms = parse_elf(data)
        load = [s for s in secs if s.flags & SHF_ALLOC and s.name != DEVDSCR and s.size]
        if not any(s.name == "PrgCode" for s in load):
            raise FlmError("no PrgCode section: not a flash algorithm")
        load.sort(key=lambda s: s.addr)
        start = load[0].addr
        end = max(s.addr + s.size for s in load)
        if end - start > 0x100000:
            raise FlmError("code and data span %d bytes: not a flash algorithm" % (end - start))
        img = bytearray(end - start)
        for s in load:
            if s.type != SHT_NOBITS:
                img[s.addr - start:s.addr - start + s.size] = s.data
        self.image = bytes(img)
        self.sections = [(s.name, s.addr - start, s.size, s.type == SHT_NOBITS) for s in load]
        self.align = max([4] + [s.align for s in load if s.align and s.align & (s.align - 1) == 0])
        data_secs = [s for s in load if s.name == "PrgData"]
        self.static_base = (data_secs[0].addr if data_secs else end) - start
        self.code_size = sum(s.size for s in load if s.name == "PrgCode")
        self.data_size = sum(s.size for s in load if s.name == "PrgData")

        self.functions = {}
        for f in FUNCTIONS:
            if f in syms:
                value = syms[f][0] & ~1
                if not start <= value < end:
                    raise FlmError("function %s at 0x%X lies outside the code" % (f, value))
                self.functions[f] = value - start
        missing = [f for f in REQUIRED if f not in self.functions]
        if missing:
            raise FlmError("missing function%s %s" % ("s" if len(missing) > 1 else "", ", ".join(missing)))
        # The stack the algorithm asks for (the symbol's value), if it gives one: the stack is never made smaller.
        st = syms.get(STACK_SYMBOL)
        self.stack_size = _align(st[0], 8) if st and 0 < st[0] <= MAX_STACK else None

        dev = [s for s in secs if s.name == DEVDSCR]
        if not dev:
            raise FlmError("no DevDscr section (FlashDevice description)")
        dev = dev[0]
        off = 0
        if "FlashDevice" in syms and dev.addr <= syms["FlashDevice"][0] < dev.addr + dev.size:
            off = syms["FlashDevice"][0] - dev.addr
        raw = dev.data[off:]
        if len(raw) < _DEV.size:
            raise FlmError("FlashDevice description too short (%d bytes)" % len(raw))
        (self.version, name, self.dev_type, self.dev_addr, self.dev_size, self.page_size, _res, self.empty,
         self.to_prog, self.to_erase) = _DEV.unpack_from(raw)
        self.dev_name = _cstr(name)
        table = []
        pos = _DEV.size
        while pos + 8 <= len(raw):
            size, addr = struct.unpack_from("<II", raw, pos)
            if size == SECTOR_END and addr == SECTOR_END:
                break
            table.append((addr, size))
            pos += 8
            if len(table) > 512:
                raise FlmError("sector table has no end mark")
        self.sector_table = table
        self._check()
        self.sectors = self._expand()

    @classmethod
    def load(cls, path):
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError as e:
            raise FlmError("cannot read %s: %s" % (path, e.strerror or e))
        try:
            return cls(data, path)
        except FlmError as e:
            raise FlmError("%s: %s" % (path, e))

    def _check(self):
        if self.dev_size == 0 or self.page_size == 0:
            raise FlmError("FlashDevice gives a zero device or page size")
        if self.page_size > 0x10000:
            raise FlmError("programming page of %d bytes is too large" % self.page_size)
        if not self.sector_table:
            raise FlmError("empty sector table")
        last = -1
        for addr, size in self.sector_table:
            if size == 0 or addr <= last or addr >= self.dev_size:
                raise FlmError("bad sector table entry (size 0x%X at +0x%X)" % (size, addr))
            last = addr
        if self.sector_table[0][0] != 0:
            raise FlmError("sector table does not start at the device address")

    def _expand(self):
        out = []
        t = self.sector_table
        for i, (addr, size) in enumerate(t):
            end = t[i + 1][0] if i + 1 < len(t) else self.dev_size
            a = addr
            while a < end:
                out.append((self.dev_addr + a, min(size, end - a)))
                a += size
        return out

    # -- planning
    def contains(self, addr, length):
        return self.dev_addr <= addr and addr + length <= self.dev_addr + self.dev_size

    def sectors_for(self, start, end):
        """Sectors overlapping [start, end)."""
        return [(a, s) for a, s in self.sectors if a < end and a + s > start]

    def pages_for(self, addr, img):
        """(page address, page bytes) for every programming page the image touches, filled with the erased
        value outside the image; pages holding nothing but the erased value are left out."""
        page = self.page_size
        first = self.dev_addr + (addr - self.dev_addr) // page * page
        end = addr + len(img)
        out = []
        empty = bytes((self.empty,)) * page
        p = first
        while p < end:
            buf = bytearray(empty)
            lo, hi = max(p, addr), min(p + page, end)
            buf[lo - p:hi - p] = img[lo - addr:hi - addr]
            if bytes(buf) != empty:
                out.append((p, bytes(buf)))
            p += page
        return out

    # -- text
    def sector_summary(self):
        runs = []
        for addr, size in self.sectors:
            if runs and runs[-1][1] == size and runs[-1][0] + runs[-1][1] * runs[-1][2] == addr:
                runs[-1][2] += 1
            else:
                runs.append([addr, size, 1])
        return ["%d x %s from 0x%08X" % (n, _size(s), a) for a, s, n in runs]

    def describe(self, stack=DEFAULT_STACK):
        need = ram_needed(self, stack)
        used = _align(max(stack, self.stack_size or 0), 8)
        lines = [
            ("device", self.dev_name),
            ("version", "0x%04X" % self.version),
            ("type", "%s (%d)" % (DEV_TYPES.get(self.dev_type, "?"), self.dev_type)),
            ("address", "0x%08X" % self.dev_addr),
            ("size", "%s (0x%X)" % (_size(self.dev_size), self.dev_size)),
            ("page size", "%d bytes (ProgramPage buffer)" % self.page_size),
            ("empty value", "0x%02X" % self.empty),
            ("time-outs", "program page %d ms, erase sector %d ms" % (self.to_prog, self.to_erase)),
            ("sectors", "; ".join(self.sector_summary())),
            ("functions", ", ".join("%s +0x%X" % (f, self.functions[f]) for f in FUNCTIONS if f in self.functions)),
            ("not present", ", ".join(f for f in FUNCTIONS if f not in self.functions) or "-"),
            ("code + data", "%d bytes (PrgCode %d, PrgData %d), static base +0x%X" %
             (len(self.image), self.code_size, self.data_size, self.static_base)),
            ("stack", "%s; %d bytes used" % ("%s %d bytes" % (STACK_SYMBOL, self.stack_size) if self.stack_size
                                             else "no %s symbol" % STACK_SYMBOL, used)),
            ("RAM needed", "%d bytes with a %d-byte stack (header %d, code and data %d, page buffer %d, stack %d)"
             % (need, used, len(HEADER), _align(len(self.image), 4), _align(self.page_size, 4), used)),
        ]
        return "\n".join("%-12s %s" % kv for kv in lines)


def _size(n):
    if n % 1024 == 0:
        return "%d KB" % (n // 1024) if n < 1 << 20 or n % (1 << 20) else "%d MB" % (n >> 20)
    return "%d B" % n


# --------------------------------------------------------------------------------------------------------------
# RAM layout
# --------------------------------------------------------------------------------------------------------------

class Layout:
    """Where the algorithm goes in RAM: [BKPT header][code + data][page buffer][stack]."""

    def __init__(self, algo, ram_base, ram_size, stack=DEFAULT_STACK):
        if ram_base & 3:
            raise FlmError("RAM base 0x%08X is not word aligned" % ram_base)
        if stack < 64:
            raise FlmError("a stack of %d bytes is too small (at least 64)" % stack)
        stack = max(stack, algo.stack_size or 0)            # at least what the algorithm's STACK_SIZE asks for
        self.ram_base, self.ram_size, self.stack_size = ram_base, ram_size, _align(stack, 8)
        self.header = ram_base
        self.load = _align(ram_base + len(HEADER), max(4, algo.align))
        self.image_size = _align(len(algo.image), 4)
        self.static_base = self.load + algo.static_base
        self.buffer = _align(self.load + self.image_size, 4)
        self.buffer_size = _align(algo.page_size, 4)
        self.stack_bottom = _align(self.buffer + self.buffer_size, 8)
        self.stack_top = self.stack_bottom + self.stack_size
        self.needed = self.stack_top - ram_base
        if self.needed > ram_size:
            raise FlmError(
                "the flash algorithm does not fit in the target's RAM: it needs %d bytes (header %d, code and "
                "data %d, page buffer %d, stack %d) and the RAM is %d bytes at 0x%08X; nothing was written"
                % (self.needed, len(HEADER), self.image_size, self.buffer_size, self.stack_size, ram_size,
                   ram_base))

    def describe(self):
        return ("RAM 0x%08X..0x%08X (%d of %d bytes): code+data at 0x%08X, static base 0x%08X, page buffer "
                "0x%08X (%d bytes), stack 0x%08X..0x%08X" %
                (self.ram_base, self.stack_top, self.needed, self.ram_size, self.load, self.static_base,
                 self.buffer, self.buffer_size, self.stack_bottom, self.stack_top))


def ram_needed(algo, stack=DEFAULT_STACK):
    return Layout(algo, 0, 1 << 30, stack).needed


# --------------------------------------------------------------------------------------------------------------
# running the algorithm
# --------------------------------------------------------------------------------------------------------------

class Runner:
    """Calls the algorithm's functions on a halted core. `t` is the debug connection (cli.Target): read, write,
    read32, write32, read_reg, write_reg, dhcsr, resume, halt."""

    def __init__(self, t, algo, layout):
        self.t, self.algo, self.layout = t, algo, layout
        self.demcr = None

    def load(self):
        """Put the header, code and data into RAM and read them back. The core must be halted."""
        if not self.t.dhcsr() & S_HALT:
            raise FlmError("the core must be halted to load the flash algorithm")
        lay = self.layout
        blob = self.algo.image + b"\0" * (lay.image_size - len(self.algo.image))
        self.t.write(lay.header, HEADER)
        self.t.write(lay.load, blob)
        if self.t.read(lay.header, len(HEADER)) != HEADER or self.t.read(lay.load, len(blob)) != blob:
            raise FlmError("the algorithm did not read back from RAM at 0x%08X: is the RAM base / size right?"
                           % lay.ram_base)
        self.demcr = self.t.read32(DEMCR)
        self.t.write32(DEMCR, self.demcr | VC_HARDERR)          # a fault halts the core instead of locking it

    def finish(self):
        """Put DEMCR back as it was before load()."""
        if self.demcr is not None:
            self.t.write32(DEMCR, self.demcr)
            self.demcr = None

    def call(self, name, args=(), timeout_ms=INIT_TIMEOUT_MS):
        if name not in self.algo.functions:
            raise FlmError("the algorithm has no %s function" % name)
        lay = self.layout
        regs = list(enumerate((list(args) + [0, 0, 0, 0])[:4]))
        regs += [(R_SB, lay.static_base), (R_SP, lay.stack_top), (R_LR, lay.header | 1),
                 (R_PC, lay.load + self.algo.functions[name]), (R_XPSR, XPSR_T)]
        for n, v in regs:
            self.t.write_reg(n, v & 0xFFFFFFFF)
        self.t.write32(DFSR, 0x1F)                               # clear the halt reasons
        self.t.resume()
        deadline = time.time() + timeout_ms / 1000.0 + CALL_MARGIN_S
        while True:
            d = self.t.dhcsr()
            if d & S_HALT:
                break
            if d & S_LOCKUP or time.time() > deadline:
                self.t.halt()
                pc = self.t.read_reg(R_PC)
                if d & S_LOCKUP:
                    raise FlmError("%s locked up the core (pc 0x%08X)" % (name, pc))
                raise FlmError("%s did not return within %d ms (core halted at pc 0x%08X)" % (name, timeout_ms, pc))
        pc = self.t.read_reg(R_PC)
        if pc != lay.header:
            dfsr = self.t.read32(DFSR)
            raise FlmError("%s stopped at pc 0x%08X instead of returning (DFSR 0x%08X%s)" %
                           (name, pc, dfsr, ": fault" if dfsr & 0x8 else ""))
        return self.t.read_reg(0)

    def _ok(self, name, r, what):
        if r != 0:
            e = FlmError("%s failed: %s returned %d" % (what, name, r))
            e.returned = True             # the function came back normally, so UnInit can still be called
            raise e

    def init(self, fnc):
        self._ok("Init", self.call("Init", (self.algo.dev_addr, 0, fnc)), "Init(%d)" % fnc)

    def uninit(self, fnc):
        self._ok("UnInit", self.call("UnInit", (fnc,)), "UnInit(%d)" % fnc)

    def erase_sector(self, addr):
        self._ok("EraseSector", self.call("EraseSector", (addr,), self.algo.to_erase), "erase 0x%08X" % addr)

    def program_page(self, addr, data):
        lay = self.layout
        if len(data) > lay.buffer_size:
            raise FlmError("page of %d bytes does not fit the %d-byte buffer" % (len(data), lay.buffer_size))
        self.t.write(lay.buffer, data + b"\xff" * (-len(data) % 4))
        r = self.call("ProgramPage", (addr, len(data), lay.buffer), self.algo.to_prog)
        self._ok("ProgramPage", r, "program 0x%08X" % addr)
