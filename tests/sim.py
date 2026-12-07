"""A simulated M-Link with a target behind it, for the tests. No hardware is involved.

USB: control() / read_ep() / close() as cli.UsbDevice has them, so MLink.command() runs unchanged and every
transfer is logged (SimProbe.log) and checked against the probe-command allow-list.

Probe: the commands of docs/PROTOCOL.md section 3: target check with its status report, SWD line reset and
JTAG-to-SWD, raw SWD DP / AP reads and writes, memory read / write through the AHB-AP with the CSW size and TAR
auto-increment (which wraps inside 1 KB), probe information, release pins, end debug, reset pin; and the RST output
as probe firmware 1.24 drives it for the family code of the target check (held from the check and every line
reset until the next memory read). A family code that firmware does not know is logged as a violation.

Target: an SW-DP and an AHB-AP (sticky errors, ABORT); memory: flash, RAM, the vector-table alias at 0, system
memory (UID, option bytes), chip-ID registers; a model of the MG32F003 flash controller (unlock keys, PER / PG /
STRT, BSY for a few status reads, PGERR / WRPRTERR, write protection, read protection, and half-word programming
that takes the low 16 bits of the data bus whatever address bit 1 is, as seen on the real chip); and a
Cortex-M0 core with DHCSR, DCRSR, DCRDR, DEMCR, DFSR and AIRCR: halt, run, core registers, reset with vector
catch. Code in RAM really runs (Thumb, through the unicorn package when it is installed) until a BKPT halts it.
"""

import errno
import struct

try:
    import unicorn
    from unicorn import arm_const as UA
except ImportError:                       # the tests that need execution are skipped
    unicorn = None

ALLOWED = {(1, 0x01), (1, 0x02), (1, 0x04), (1, 0x08), (1, 0x0D), (1, 0x0E), (1, 0x0F), (4, 0x01), (4, 0x03),
           (4, 0x0A), (3, 0x02)}
# Probe firmware 1.24 and the family code (docs/TARGETS.md): the codes it knows, and the ones for which it leaves
# its RST output alone. With the others it holds RST from the target check and every SWD line reset on, and lets
# go after the next memory read or when the pins are released.
PROBE_FAMILIES = {0x01, 0x04, 0x11, 0x12, 0x13, 0x16}
QUIET_FAMILIES = {0x11, 0x12, 0x13, 0x16}

FLASH_R = 0x40022000
KEY1, KEY2 = 0x45670123, 0xCDEF89AB
SR_BSY, SR_PGERR, SR_WRPRTERR, SR_EOP = 0x01, 0x04, 0x10, 0x20
CR_PG, CR_PER, CR_MER, CR_OPTPG, CR_OPTER, CR_STRT, CR_LOCK = 0x01, 0x02, 0x04, 0x10, 0x20, 0x40, 0x80
STICKYORUN, STICKYCMP, STICKYERR, WDATAERR = 1 << 1, 1 << 4, 1 << 5, 1 << 7
DHCSR, DCRSR, DCRDR, DEMCR, AIRCR, CPUID, DFSR = (0xE000EDF0, 0xE000EDF4, 0xE000EDF8, 0xE000EDFC, 0xE000ED0C,
                                                  0xE000ED00, 0xE000ED30)
VC_CORERESET, VC_HARDERR = 1, 1 << 10

APP_PC = 0x08000186                        # where the simulated application "runs" (nothing executes there)


class BusFault(Exception):
    pass


class Chip:
    """What is simulated. Values for other parts are only for the tests, not claims about real chips."""

    def __init__(self, name="mg32f003", flash_base=0x08000000, flash_size=0x4000, ram_base=0x20000000,
                 ram_size=0x800, id_regs=None, controller=True, page=1024, rdp=False, wrpr=0x0000FFFF,
                 cpuid=0x410CC200, vdd_mv=3300):
        self.name, self.flash_base, self.flash_size = name, flash_base, flash_size
        self.ram_base, self.ram_size, self.page = ram_base, ram_size, page
        self.id_regs = {0x40013400: 0x4C505F00} if id_regs is None else dict(id_regs)
        self.controller, self.rdp, self.wrpr, self.cpuid, self.vdd_mv = controller, rdp, wrpr, cpuid, vdd_mv


CHIPS = {
    "mg32f003": {},
    "mg32f005": dict(flash_size=0x8000, ram_size=0x1000, id_regs={0x40013400: 0x4C513000}),
    "mg32f02a072": dict(id_regs={0x4C03000C: 0x0005C008}),
    "mg32f02a072-complement": dict(id_regs={0x4C03000C: 0x00FA3FF7}),
    "unknown": dict(ram_size=0x1000, id_regs={0x40013400: 0x12345678}),
}


def chip(kind="mg32f003", **over):
    kw = dict(CHIPS[kind])
    kw.update(over)
    return Chip(name=kind, **kw)


class FlashCtrl:
    """MG32F003 flash controller (STM32F1-style registers at 0x40022000)."""

    def __init__(self, sim):
        self.sim = sim
        self.busy_reads = 2                # SR reads that still show BSY after an operation starts
        self.stuck = False                 # BSY never clears (time-out tests)
        self.optkeyr = []                  # writes to the option-byte key register: must stay empty
        self.option_ops = 0                # OPTPG / OPTER set in CR: must stay 0
        self.erases, self.programs = [], 0
        self.reset()

    def reset(self):
        self.cr, self.sr, self.ar = CR_LOCK, 0, 0
        self.key_stage, self.key_fail, self.busy = 0, False, 0

    def _start(self):
        self.busy = 1 if self.stuck else self.busy_reads

    def protected(self, addr):
        group = (addr - self.sim.chip.flash_base) // 4096
        return group < 32 and not self.sim.chip.wrpr >> group & 1

    def read(self, off):
        if off == 0x0C:
            v = self.sr | (SR_BSY if self.busy else 0)
            if self.busy and not self.stuck:
                self.busy -= 1
                if not self.busy:
                    self.sr |= SR_EOP
            return v
        if off == 0x10:
            return self.cr
        if off == 0x14:
            return self.ar
        if off == 0x1C:
            return 0x03FFFC1C | (0x2 if self.sim.chip.rdp else 0)
        if off == 0x20:
            return self.sim.chip.wrpr
        return 0

    def write(self, off, v):
        if off == 0x04:
            if self.key_fail:
                return
            if self.key_stage == 0 and v == KEY1:
                self.key_stage = 1
            elif self.key_stage == 1 and v == KEY2:
                self.cr &= ~CR_LOCK
                self.key_stage = 0
            else:
                self.key_fail = True                  # wrong sequence: locked until reset
        elif off == 0x08:
            self.optkeyr.append(v)
        elif off == 0x0C:
            self.sr &= ~(v & (SR_PGERR | SR_WRPRTERR | SR_EOP))
        elif off == 0x10:
            if self.cr & CR_LOCK:
                return
            if v & (CR_OPTPG | CR_OPTER):
                self.option_ops += 1
                v &= ~(CR_OPTPG | CR_OPTER)
            if v & CR_STRT and v & CR_PER:
                self._erase(self.ar)
            elif v & CR_STRT and v & CR_MER:
                for a in range(0, self.sim.chip.flash_size, self.sim.chip.page):
                    self._erase(self.sim.chip.flash_base + a)
            self.cr = v & ~CR_STRT
        elif off == 0x14:
            self.ar = v

    def _erase(self, addr):
        c = self.sim.chip
        if not c.flash_base <= addr < c.flash_base + c.flash_size:
            self.sr |= SR_PGERR
            return
        self._start()
        if self.protected(addr):
            self.sr |= SR_WRPRTERR
            return
        start = (addr - c.flash_base) // c.page * c.page
        self.sim.bus.flash[start:start + c.page] = b"\xff" * c.page
        self.erases.append(c.flash_base + start)

    def program(self, addr, size, lanes):
        """A write to the flash. Only half words with PG set; the controller takes HWDATA[15:0]."""
        if not self.cr & CR_PG or self.cr & CR_LOCK or size != 2:
            raise BusFault("flash write without PG or not a half word")
        hw = lanes & 0xFFFF
        self._start()
        if self.protected(addr):
            self.sr |= SR_WRPRTERR
            return
        off = addr - self.sim.chip.flash_base
        old = struct.unpack_from("<H", self.sim.bus.flash, off)[0]
        if old != 0xFFFF and hw != 0:
            self.sr |= SR_PGERR
            return
        struct.pack_into("<H", self.sim.bus.flash, off, hw)
        self.programs += 1


class Bus:
    def __init__(self, sim):
        self.sim = sim
        c = sim.chip
        self.flash = bytearray(b"\xff" * c.flash_size)
        self.ram = bytearray(c.ram_size)
        self.uid = bytes(range(0xA0, 0xAC))                  # synthetic, not a real chip's
        self.optbytes = bytes.fromhex("a55aff00ff00ff00ff00ff00ff00ff00")
        self.dbg_cr = 0
        self.ctrl = FlashCtrl(sim) if c.controller else None

    def _word(self, addr, cpu):
        c = self.sim.chip
        if c.flash_base <= addr < c.flash_base + c.flash_size or addr < c.flash_size:
            if c.rdp and not cpu:
                raise BusFault("flash read with read protection")
            off = addr - c.flash_base if addr >= c.flash_base else addr
            return struct.unpack_from("<I", self.flash, off)[0]
        if c.ram_base <= addr < c.ram_base + c.ram_size:
            return struct.unpack_from("<I", self.ram, addr - c.ram_base)[0]
        if 0x1FFFF7E8 <= addr < 0x1FFFF7F4:
            return struct.unpack_from("<I", self.uid, addr - 0x1FFFF7E8)[0]
        if 0x1FFFF800 <= addr < 0x1FFFF810:
            return struct.unpack_from("<I", self.optbytes, addr - 0x1FFFF800)[0]
        if addr in c.id_regs:
            return c.id_regs[addr]
        if addr == 0x40013404 and 0x40013400 in c.id_regs:
            return self.dbg_cr
        if self.ctrl and FLASH_R <= addr < FLASH_R + 0x400:
            return self.ctrl.read(addr - FLASH_R)
        if 0xE000E000 <= addr < 0xE000F000:
            return self.sim.core.scs_read(addr)
        if 0xE00FF000 <= addr < 0xE0100000:
            return 0
        raise BusFault("read 0x%08X" % addr)

    def read(self, addr, size, cpu=False):
        w = self._word(addr & ~3, cpu)
        return (w >> (8 * (addr & 3))) & ((1 << (8 * size)) - 1)

    def write(self, addr, size, lanes, cpu=False):
        """lanes: the 32-bit data bus. The CPU copies sub-word store data onto every lane; the AHB-AP puts DRW
        on the bus as it is."""
        c = self.sim.chip
        if c.flash_base <= addr < c.flash_base + c.flash_size:
            if not self.ctrl:
                raise BusFault("flash write")
            return self.ctrl.program(addr, size, lanes)
        if c.ram_base <= addr < c.ram_base + c.ram_size:
            off = addr - c.ram_base
            v = (lanes >> (8 * (addr & 3))) & ((1 << (8 * size)) - 1)
            self.ram[off:off + size] = v.to_bytes(size, "little")
            return
        if size != 4:
            raise BusFault("sub-word write to 0x%08X" % addr)
        if addr == 0x40013404 and 0x40013400 in c.id_regs:
            self.dbg_cr = lanes
        elif self.ctrl and FLASH_R <= addr < FLASH_R + 0x400:
            self.ctrl.write(addr - FLASH_R, lanes)
        elif 0xE000E000 <= addr < 0xE000F000:
            self.sim.core.scs_write(addr, lanes)
        else:
            raise BusFault("write 0x%08X" % addr)


def _lanes(value, size):
    return {1: (value & 0xFF) * 0x01010101, 2: (value & 0xFFFF) * 0x00010001}.get(size, value & 0xFFFFFFFF)


class Core:
    """Cortex-M0 core state and the debug registers in the system control space."""

    def __init__(self, sim):
        self.sim = sim
        self.r = [0] * 21                  # DCRSR numbering: 0-15, 16 xPSR, 17 MSP, 18 PSP, 20 CONTROL/PRIMASK
        self.r[13] = self.r[17] = 0x20000700
        self.r[15], self.r[16] = APP_PC, 0x01000000
        self.debugen = self.c_halt = self.maskints = False
        self.halted = self.lockup = self.reset_st = False
        self.demcr = self.dfsr = self.dcrdr = 0
        self.budget = 300000               # instructions per run before the core counts as "still running"
        self.runs = []                     # (entry pc, outcome) of every run of code in RAM
        self.regs_written = []

    # -- registers
    def get_reg(self, n):
        if n == 13 or n == 17:
            return self.r[17]
        return self.r[n] if n < len(self.r) else 0

    def set_reg(self, n, v):
        if not self.halted:
            self.sim.violations.append("core register %d written while the core runs" % n)
            return
        self.regs_written.append((n, v))
        if n in (13, 17):
            self.r[13] = self.r[17] = v & ~3
        elif n < len(self.r):
            self.r[n] = v

    # -- debug registers
    def dhcsr(self):
        v = (1 << 16) | (self.halted << 17) | (self.lockup << 19) | (self.reset_st << 25)
        v |= self.debugen | (self.c_halt << 1) | (self.maskints << 3)
        self.reset_st = False
        return v

    def scs_read(self, addr):
        return {CPUID: self.sim.chip.cpuid, DHCSR: None, DCRDR: self.dcrdr, DEMCR: self.demcr,
                AIRCR: 0xFA050000, DFSR: self.dfsr}.get(addr, 0) if addr != DHCSR else self.dhcsr()

    def scs_write(self, addr, v):
        if addr == DHCSR:
            if v >> 16 != 0xA05F:
                return
            self.debugen, self.c_halt, self.maskints = bool(v & 1), bool(v & 2), bool(v & 8)
            if not self.debugen or not self.c_halt:
                if self.halted:
                    self.halted = False
                    self._run()
            elif not self.halted:
                self.halted = True
                self.dfsr |= 1                          # HALTED
        elif addr == DCRSR:
            n = v & 0x7F
            if v & (1 << 16):
                self.set_reg(n, self.dcrdr)
            else:
                self.dcrdr = self.get_reg(n)
        elif addr == DCRDR:
            self.dcrdr = v
        elif addr == DEMCR:
            self.demcr = v & 0x01000401
        elif addr == AIRCR:
            if v >> 16 == 0x05FA and v & 4:
                self.sim.system_reset()
        elif addr == DFSR:
            self.dfsr &= ~v

    def reset(self):
        flash = self.sim.bus.flash
        sp, pc = struct.unpack_from("<II", flash, 0)
        self.r = [0] * 21
        self.r[13] = self.r[17] = sp & ~3
        self.r[14], self.r[15], self.r[16] = 0xFFFFFFFF, pc & ~1, 0x01000000 if pc & 1 else 0
        self.lockup, self.reset_st = False, True
        self.halted = self.debugen and bool(self.demcr & VC_CORERESET)
        if self.halted:
            self.dfsr |= 8                              # VCATCH

    # -- execution
    def _run(self):
        c = self.sim.chip
        pc = self.r[15]
        if self.sim.execute and unicorn is not None and c.ram_base <= pc < c.ram_base + c.ram_size:
            self._emulate()

    def _emulate(self):
        sim, bus, c = self.sim, self.sim.bus, self.sim.chip
        uc = unicorn.Uc(unicorn.UC_ARCH_ARM, unicorn.UC_MODE_THUMB | unicorn.UC_MODE_MCLASS)
        uc.ctl_set_cpu_model(UA.UC_CPU_ARM_CORTEX_M0)
        ram_map = (c.ram_size + 0xFFF) & ~0xFFF
        uc.mem_map(c.ram_base, ram_map)
        uc.mem_write(c.ram_base, bytes(bus.ram))
        fault, bkpt = [], []

        def stop(uc, why):
            fault.append(why)
            uc.emu_stop()

        def mmio_read(uc, off, size, base):
            try:
                return bus.read(base + off, size, cpu=True)
            except BusFault as e:
                stop(uc, str(e))
                return 0

        def mmio_write(uc, off, size, value, base):
            try:
                bus.write(base + off, size, _lanes(value, size), cpu=True)
            except BusFault as e:
                stop(uc, str(e))

        for base, size in ((c.flash_base, (c.flash_size + 0xFFF) & ~0xFFF), (FLASH_R, 0x1000), (0x40013000, 0x1000)):
            uc.mmio_map(base, size, mmio_read, base, mmio_write, base)
        if ram_map > c.ram_size:
            uc.hook_add(unicorn.UC_HOOK_MEM_READ | unicorn.UC_HOOK_MEM_WRITE | unicorn.UC_HOOK_MEM_FETCH,
                        lambda uc, *a: stop(uc, "access beyond the RAM"),
                        begin=c.ram_base + c.ram_size, end=c.ram_base + ram_map - 1)

        def intr(uc, intno, _ud):
            if intno == 7:
                bkpt.append(uc.reg_read(UA.UC_ARM_REG_PC))
                uc.emu_stop()
            else:
                stop(uc, "exception %d" % intno)

        uc.hook_add(unicorn.UC_HOOK_INTR, intr)
        regs = [getattr(UA, "UC_ARM_REG_R%d" % i) for i in range(13)]
        for i, rr in enumerate(regs):
            uc.reg_write(rr, self.r[i])
        uc.reg_write(UA.UC_ARM_REG_SP, self.r[13])
        uc.reg_write(UA.UC_ARM_REG_LR, self.r[14])
        entry = self.r[15]
        if not self.r[16] & (1 << 24):
            fault.append("INVSTATE: xPSR T bit clear")      # a Cortex-M faults on the first instruction
        else:
            try:
                uc.emu_start(entry | 1, 0, count=self.budget)
            except unicorn.UcError as e:
                fault.append(str(e))
        for i, rr in enumerate(regs):
            self.r[i] = uc.reg_read(rr)
        self.r[13] = self.r[17] = uc.reg_read(UA.UC_ARM_REG_SP)
        self.r[14] = uc.reg_read(UA.UC_ARM_REG_LR)
        pc = uc.reg_read(UA.UC_ARM_REG_PC) & ~1
        bus.ram[:] = uc.mem_read(c.ram_base, c.ram_size)
        if fault:
            outcome = "fault: " + fault[0]
            if self.debugen and self.demcr & VC_HARDERR:
                self.halted = True
                self.dfsr |= 8                              # VCATCH: halted on HardFault entry
                self.r[15] = struct.unpack_from("<I", bus.flash, 12)[0] & ~1
            else:
                self.lockup = True
                self.r[15] = 0xFFFFFFFE
        elif bkpt:
            outcome = "bkpt"
            self.r[15] = bkpt[0]
            if self.debugen:
                self.halted = True
                self.dfsr |= 2                              # BKPT
            else:
                self.lockup = True
        else:
            outcome = "running"                             # the budget ran out: still running
            self.r[15] = pc
        self.runs.append((entry, outcome))


class SimProbe:
    """The USB device: give it to MLink as its .dev (see attach())."""

    def __init__(self, chip_or_kind="mg32f003", execute=True, **over):
        self.chip = chip(chip_or_kind, **over) if isinstance(chip_or_kind, str) else chip_or_kind
        self.execute = execute
        self.bus = Bus(self)
        self.core = Core(self)
        self.log, self.commands, self.violations, self.checks = [], [], [], []
        self.pending, self.status = b"", None
        self.select, self.csw, self.tar = 0, 0x03000052, 0
        self.ctrlstat = 0
        self.rst_wired = False
        self.family = None                 # family code of the last target check
        self.rst_held = False              # the probe's RST output, as probe firmware 1.24 drives it
        self.reads_in_reset = []           # addresses of memory reads made while RST was held
        self.closed = False

    # -- content helpers
    def fill_flash(self, used=0x2400, seed=7):
        """A synthetic application: vector table, then a byte pattern, then erased flash."""
        f = self.bus.flash
        for i in range(used):
            f[i] = (i * seed + (i >> 8) * 13 + 5) & 0xFF
        struct.pack_into("<II", f, 0, self.chip.ram_base + self.chip.ram_size, self.chip.flash_base + 0x101)

    def system_reset(self):
        if self.bus.ctrl:
            self.bus.ctrl.reset()
        self.core.reset()

    def out_packets(self):
        return [e[1] for e in self.log if e[0] == "out"]

    def mem_writes(self):
        """(address, length) of every memory-write command (03 02)."""
        return [struct.unpack_from("<II", p, 4) for p in self.out_packets() if p[2:4] == b"\x03\x02"]

    # -- USB
    def control(self, req_type, req, value, index, data_or_len, timeout_ms=3000):
        if (req_type, req, value) == (0x21, 0x09, 0x0300):
            pkt = bytes(data_or_len)
            self.log.append(("out", pkt))
            self._packet(pkt)
            return b""
        if (req_type, req, value) == (0xA1, 0x01, 0x0300):
            if not self.pending:
                raise OSError(errno.ETIMEDOUT, "GET_REPORT with no reply pending")
            chunk, self.pending = self.pending[:min(data_or_len, 128)], self.pending[min(data_or_len, 128):]
            self.log.append(("in", chunk))
            return chunk
        if (req_type, req) == (0x80, 0x06) and value >> 8 == 3:
            s = {1: "Megawin", 2: "M-Link", 16: "SIMULATED"}.get(value & 0xFF)
            self.log.append(("string", value & 0xFF))
            if s is None:
                raise OSError(errno.EPIPE, "no such string")
            b = s.encode("utf-16-le")
            return bytes((len(b) + 2, 3)) + b
        self.violations.append("unexpected control transfer %02x %02x %04x" % (req_type, req, value))
        raise OSError(errno.EPIPE, "stall")

    def read_ep(self, ep, length, timeout_ms=2000):
        if ep != 0x81 or self.status is None:
            raise OSError(errno.ETIMEDOUT, "no status report")
        s, self.status = self.status, None
        self.log.append(("int", s))
        return s[:length]

    def close(self):
        self.closed = True

    # -- probe commands
    def _packet(self, pkt):
        if len(pkt) != 128 or pkt[0] != 0x55:
            self.violations.append("bad packet %s" % pkt[:4].hex())
            return
        tag, group, cmd = pkt[1], pkt[2], pkt[3]
        a1, a2, a3 = struct.unpack_from("<III", pkt, 4)
        self.commands.append((group, cmd))
        if (group, cmd) not in ALLOWED:
            self.violations.append("command %02x %02x is not on the allow-list" % (group, cmd))
            return
        if (group, cmd) == (1, 0x0D):
            vmin, vmax, fam = a1 & 0xFF, a1 >> 8 & 0xFF, a1 >> 16 & 0xFF
            self.checks.append((vmin, vmax, fam))
            if fam not in PROBE_FAMILIES:
                self.violations.append("family code 0x%02X is unknown to probe firmware 1.24" % fam)
            self.family = fam
            if fam not in QUIET_FAMILIES:
                self.rst_held = True
            vdd = self.chip.vdd_mv
            st = 0 if vmin * 100 <= vdd <= vmax * 100 else 2
            self.status = bytes((tag, 0)) + struct.pack("<HHH", st, vdd, vdd + 50) + bytes(56)
        elif (group, cmd) == (1, 0x01):
            if self.family is not None and self.family not in QUIET_FAMILIES:
                self.rst_held = True
        elif (group, cmd) == (1, 0x0F):
            apndp, rnw, addr = self._request(a1)
            if rnw or a2 != 4:
                self.violations.append("bad SWD write request %02x" % a1)
            elif apndp:
                self._ap_write(addr, a3)
            else:
                self._dp_write(addr, a3)
        elif (group, cmd) == (4, 0x01):
            apndp, rnw, addr = self._request(a1)
            if not rnw:
                self.violations.append("bad SWD read request %02x" % a1)
            v = self._ap_read(addr) if apndp else self._dp_read(addr)
            self.pending = struct.pack("<I", v)
        elif (group, cmd) == (4, 0x03):
            if a1 & 3 or a2 & 3 or (a1 & 0x3FF) + a2 > 0x400:
                self.violations.append("memory read 0x%08X+%d is not word aligned or crosses 1 KB" % (a1, a2))
            self.tar = a1
            self.pending = b"".join(struct.pack("<I", self._drw_read()) for _ in range(a2 // 4))
            if self.rst_held:                            # the probe lets RST go after this read
                self.reads_in_reset.append(a1)
                self._release_rst()
        elif (group, cmd) == (3, 0x02):
            if a2 > 112 or a2 & 3 or (a1 & 0x3FF) + a2 * self._step() // 4 > 0x400:
                self.violations.append("memory write 0x%08X+%d too long or crosses 1 KB" % (a1, a2))
            self.tar = a1
            for i in range(0, a2, 4):
                self._drw_write(struct.unpack_from("<I", pkt, 16 + i)[0])
        elif (group, cmd) == (4, 0x0A):
            self.pending = bytes.fromhex("012400000d000101")
        elif (group, cmd) == (1, 0x04):
            self.core.scs_write(DHCSR, 0xA05F0000)
            self.core.demcr = 0
        elif (group, cmd) == (1, 0x08):
            if self.rst_wired:
                self.system_reset()
        elif (group, cmd) == (1, 0x0E):
            if self.rst_held:
                self._release_rst()
        # (1, 0x02): a line sequence, nothing to model

    def _release_rst(self):
        self.rst_held = False
        if self.rst_wired:                               # the part comes out of reset
            self.system_reset()

    def _request(self, req):
        req &= 0xFF
        apndp, rnw, a2, a3 = req >> 1 & 1, req >> 2 & 1, req >> 3 & 1, req >> 4 & 1
        par = req >> 5 & 1
        if req & 0xC1 != 0x81 or par != (apndp + rnw + a2 + a3) & 1:
            self.violations.append("bad SWD request byte %02x" % req)
        return apndp, rnw, (a3 << 3) | (a2 << 2)

    # -- SW-DP / AHB-AP
    def _dp_read(self, addr):
        if addr == 0x0:
            return 0x0BB11477
        if addr == 0x4:
            v = self.ctrlstat
            if v & (1 << 28):
                v |= 1 << 29
            if v & (1 << 30):
                v |= 1 << 31
            return v
        if addr == 0xC:
            return 0
        self.violations.append("DP read of register %X" % addr)
        return 0

    def _dp_write(self, addr, v):
        if addr == 0x0:
            if v & 0x04:
                self.ctrlstat &= ~STICKYERR
            if v & 0x08:
                self.ctrlstat &= ~WDATAERR
            if v & 0x10:
                self.ctrlstat &= ~STICKYORUN
            if v & 0x02:
                self.ctrlstat &= ~STICKYCMP
        elif addr == 0x4:
            sticky = self.ctrlstat & (STICKYERR | STICKYORUN | STICKYCMP | WDATAERR)
            self.ctrlstat = (v & ~(0xA0000000 | STICKYERR | STICKYORUN | STICKYCMP | WDATAERR)) | sticky
        elif addr == 0x8:
            self.select = v
        else:
            self.violations.append("DP write of register %X" % addr)

    def _step(self):
        return {0: 1, 1: 2, 2: 4}.get(self.csw & 7, 4)

    def _ap_read(self, a):
        if self.select >> 24:
            self.violations.append("access to AP %d" % (self.select >> 24))
        reg = (self.select & 0xF0) | a
        if reg == 0x00:
            return self.csw | 0x40
        if reg == 0x04:
            return self.tar
        if reg == 0x0C:
            return self._drw_read()
        if reg == 0xF8:
            return 0xE00FF003
        if reg == 0xFC:
            return 0x04770021
        return 0

    def _ap_write(self, a, v):
        reg = (self.select & 0xF0) | a
        if reg == 0x00:
            self.csw = v & ~0x40
        elif reg == 0x04:
            self.tar = v
        elif reg == 0x0C:
            self._drw_write(v)

    def _advance(self):
        if self.csw >> 4 & 3 == 1:
            self.tar = (self.tar & ~0x3FF) | ((self.tar + self._step()) & 0x3FF)

    def _drw_read(self):
        if self.ctrlstat & STICKYERR:
            return 0
        size, addr = self._step(), self.tar
        try:
            v = self.bus.read(addr, size) << (8 * (addr & 3))
        except BusFault:
            self.ctrlstat |= STICKYERR
            v = 0
        self._advance()
        return v & 0xFFFFFFFF

    def _drw_write(self, v):
        if self.ctrlstat & STICKYERR:
            return
        try:
            self.bus.write(self.tar, self._step(), v)
        except BusFault:
            self.ctrlstat |= STICKYERR
        self._advance()


def attach(sim, module):
    """An MLink object of module (mlink_swd.cli, or the frozen 0.1.0 copy) that talks to sim."""
    ml = module.MLink.__new__(module.MLink)
    ml.dev, ml.tag, ml.swd_used, ml.pid, ml.sysdir = sim, 0, False, 0x0325, None
    return ml
