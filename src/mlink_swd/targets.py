"""Target descriptions.

One entry per part: what the probe's target check needs (voltage window and family code), the chip ID and where
to read it, the flash and RAM layout, and which flash method the tool has for it.

- MG32F003F4U7 is the part this tool was developed and tested on. Its values were measured on real hardware.
- The other named entries come from the device list in the vendor's Windows driver package (OCD32 M-Link
  v3.0.0.1). They are untested: no such chip has been connected to this tool. Fields the device list does not
  give (RAM, flash base address for most parts) are None: unknown, not guessed.
- The Cortex-M0+ and Cortex-M3 entries are listed for reference only: their family codes are unknown to probe
  firmware 1.24, so the tool refuses to send them (see PROBE_FAMILIES).
- "cortex-m" is a generic target: the user gives the target-check bytes and the RAM on the command line.

See docs/TARGETS.md for the list, how the values were established and how to add a part.
"""

from dataclasses import dataclass, replace
from typing import Optional, Tuple

# Flash methods
DIRECT_MG32F003 = "mg32f003"      # the MG32F003 flash controller driven over SWD (see docs/PROTOCOL.md section 5)

# ---- MG32F003 (measured on an MG32F003F4U7) ------------------------------------------------------------------
MG32F003_FLASH_BASE, MG32F003_FLASH_SIZE = 0x08000000, 0x4000
MG32F003_RAM_BASE, MG32F003_RAM_SIZE = 0x20000000, 0x800
MG32F003_PAGE_SIZE = 1024                 # measured with `flashtest`
MG32F003_ID_ADDR, MG32F003_ID = 0x40013400, 0x4C505F00
MG32F003_DBG_CR = 0x40013404              # bit 8: independent watchdog stopped while the core is halted
DBG_CR_IWDG_STOP = 1 << 8
MG32F003_UID = 0x1FFFF7E8                 # 12 bytes
# MG32F003 flash controller (STM32F1-style layout)
FLASH_R = 0x40022000
F_KEYR, F_SR, F_CR, F_AR, F_OBR, F_WRPR = 0x04, 0x0C, 0x10, 0x14, 0x1C, 0x20
KEY1, KEY2 = 0x45670123, 0xCDEF89AB
SR_BSY, SR_PGERR, SR_WRPRTERR, SR_EOP = 0x01, 0x04, 0x10, 0x20
CR_PG, CR_PER, CR_STRT, CR_LOCK = 0x01, 0x02, 0x40, 0x80
OBR_RDPRT = 0x02                          # read protection active
# MG32F003F4U7: VDD window 2.0..5.5 V, family code 0x11 (what the vendor driver sends for this part)
MG32F003_VMIN, MG32F003_VMAX, MG32F003_FAMILY = 0x14, 0x37, 0x11

# ID registers the vendor's probe firmware reads, by family code (see docs/TARGETS.md)
ID_LP = 0x40013400       # families 0x11, 0x12: 32-bit word, low 24 bits compared
ID_F02 = 0x4C03000C      # MG32F02 families (0x01, 0x04, 0x13): low 24 bits, plain or complemented
ID_F241 = 0x1FFFFA0C     # family 0x16: bits 0..11 of the half word

GENERIC = "cortex-m"

# ---- the family code and the probe firmware (see docs/TARGETS.md, "Family codes") ------------------------------
# Each build of the vendor's driver installs its own probe firmware: 1.24 with the Cortex-M0 build (the firmware
# this tool is tested with), 1.07 with the Cortex-M0+ build, 1.14 with the Cortex-M3 build. Firmware version
# (USB bcdDevice) -> the driver build that installs it.
PROBE_BUILDS = {0x0124: "Cortex-M0", 0x0107: "Cortex-M0+", 0x0114: "Cortex-M3"}
PROBE_FW_TESTED = 0x0124
# The family codes the Cortex-M0 build sends to firmware 1.24. Any other code is unknown to that firmware.
PROBE_FAMILIES = frozenset((0x01, 0x04, 0x11, 0x12, 0x13, 0x16))
# With these the target check only measures VDD. With any other code firmware 1.24 drives its RST output at the
# target check and at every SWD line reset (01 01) and lets go after the next memory read (04 03); and when the DP
# IDCODE is not 0x0BB11477 its target check also sends a key sequence that is not SWD on SWCLK / SWDIO.
QUIET_FAMILIES = frozenset((0x11, 0x12, 0x13, 0x16))


def holds_reset(family):
    """True if probe firmware 1.24 drives its RST output during connect for this family code."""
    return family not in QUIET_FAMILIES


@dataclass(frozen=True)
class TargetInfo:
    name: str
    core: Optional[str] = None
    tested: bool = False
    vmin: Optional[int] = None            # target-check window, 0.1 V units
    vmax: Optional[int] = None
    family: Optional[int] = None          # target-check family code
    flash_base: Optional[int] = None
    flash_size: Optional[int] = None
    page_size: Optional[int] = None
    ram_base: Optional[int] = None
    ram_size: Optional[int] = None
    id_addr: Optional[int] = None         # chip ID register
    id_value: Optional[int] = None
    id_mask: int = 0xFFFFFFFF
    id_alt: Optional[int] = None          # second accepted ID value (complemented form), under the same mask
    flash: Optional[str] = None           # built-in flash method, or None (only --flm)
    flash_ctrl: Optional[Tuple[int, int]] = None   # flash controller window kept away from write32
    uid_addr: Optional[int] = None
    dbg_cr: Optional[int] = None          # register with the "watchdog stopped while halted" bit
    source: str = ""

    @property
    def generic(self):
        return self.name == GENERIC

    @property
    def probe_supported(self):
        """The family code is one probe firmware 1.24 knows (False for the Cortex-M0+ / Cortex-M3 entries)."""
        return self.family in PROBE_FAMILIES

    def check_bytes(self):
        return self.vmin, self.vmax, self.family

    def id_matches(self, value):
        if self.id_addr is None or self.id_value is None:
            return False
        v = value & self.id_mask
        return v == self.id_value & self.id_mask or (self.id_alt is not None and v == self.id_alt & self.id_mask)

    def window(self):
        return "%.1f..%.1f V" % (self.vmin / 10.0, self.vmax / 10.0)


MG32F003F4U7 = TargetInfo(
    name="MG32F003F4U7", core="Cortex-M0", tested=True,
    vmin=MG32F003_VMIN, vmax=MG32F003_VMAX, family=MG32F003_FAMILY,
    flash_base=MG32F003_FLASH_BASE, flash_size=MG32F003_FLASH_SIZE, page_size=MG32F003_PAGE_SIZE,
    ram_base=MG32F003_RAM_BASE, ram_size=MG32F003_RAM_SIZE,
    id_addr=MG32F003_ID_ADDR, id_value=MG32F003_ID, id_mask=0x00FFFFFF,
    flash=DIRECT_MG32F003, flash_ctrl=(FLASH_R, 0x400), uid_addr=MG32F003_UID, dbg_cr=MG32F003_DBG_CR,
    source="measured on hardware (MG32F003F4U7)")

# The vendor driver's device list, untested. Columns: name, core, family, Vmin, Vmax (0.1 V), flash size,
# page size, ID register, ID value, ID mask, alternative ID value. Core: the build of the driver the entry is in.
_K = 1024
_VENDOR_LIST = (
    # Cortex-M0 build
    ("MG32F02A072", "Cortex-M0", 0x01, 18, 55, 72 * _K, 1024, ID_F02, 0x05C008, 0xFFFFFF, 0xFA3FF7),
    ("MG32F02A132", "Cortex-M0", 0x01, 18, 55, 132 * _K, 1024, ID_F02, 0x05C000, 0xFFFFFF, 0xFA3FFF),
    ("MG32F02A032", "Cortex-M0", 0x01, 18, 55, 32 * _K, 1024, ID_F02, 0x05C010, 0xFFFFFF, 0xFA3FEF),
    ("MG32F02A128", "Cortex-M0", 0x04, 18, 55, 128 * _K, 512, ID_F02, 0x05C021, 0xFFFFFF, 0xFA3FDE),
    ("MG32F02A064", "Cortex-M0", 0x04, 18, 55, 64 * _K, 512, ID_F02, 0x05C029, 0xFFFFFF, 0xFA3FD6),
    ("MG32F02U128", "Cortex-M0", 0x04, 18, 55, 128 * _K, 512, ID_F02, 0x05C020, 0xFFFFFF, 0xFA3FDF),
    ("MG32F02U064", "Cortex-M0", 0x04, 18, 55, 64 * _K, 512, ID_F02, 0x05C028, 0xFFFFFF, 0xFA3FD7),
    ("MG32F02V032", "Cortex-M0", 0x04, 18, 55, 32 * _K, 512, ID_F02, 0x05C017, 0xFFFFFF, 0xFA3FE8),
    ("MG32F02N128", "Cortex-M0", 0x13, 18, 55, 128 * _K, 512, ID_F02, 0x05C032, 0xFFFFFF, 0xFA3FCD),
    ("MG32F04A016", "Cortex-M0", 0x11, 20, 55, 16 * _K, 1024, ID_LP, 0x4C505F00, 0xFFFFFF, None),
    ("MG32F04P032", "Cortex-M0", 0x12, 25, 55, 32 * _K, 1024, ID_LP, 0x4C513000, 0xFFFFFF, None),
    ("MG32F003F4P7", "Cortex-M0", 0x11, 20, 55, 16 * _K, 1024, ID_LP, 0x4C505F00, 0xFFFFFF, None),
    ("MG32F005K6U7", "Cortex-M0", 0x12, 25, 55, 32 * _K, 1024, ID_LP, 0x4C513000, 0xFFFFFF, None),
    ("MG32F005G6P7", "Cortex-M0", 0x12, 25, 55, 32 * _K, 1024, ID_LP, 0x4C513000, 0xFFFFFF, None),
    ("MDF100A", "Cortex-M0", 0x12, 25, 55, 32 * _K, 1024, ID_LP, 0x4C513000, 0xFFFFFF, None),
    ("MDF101A", "Cortex-M0", 0x12, 25, 55, 32 * _K, 1024, ID_LP, 0x4C513000, 0xFFFFFF, None),
    ("MDF121A", "Cortex-M0", 0x12, 25, 55, 32 * _K, 1024, ID_LP, 0x4C513000, 0xFFFFFF, None),
    ("MG32F241", "Cortex-M0", 0x16, 25, 55, 32 * _K, 512, ID_F241, 0x9B5, 0xFFF, None),
    # Cortex-M0+ build (its driver installs probe firmware 1.07, families unknown to 1.24): no chip ID in the list
    ("MG32L003F8U6", "Cortex-M0+", 0x10, 25, 55, 64 * _K, 512, None, None, 0xFFFFFFFF, None),
    ("MG32L003K8U6", "Cortex-M0+", 0x10, 25, 55, 64 * _K, 512, None, None, 0xFFFFFFFF, None),
    ("MG32L003F8P6", "Cortex-M0+", 0x10, 25, 55, 64 * _K, 512, None, None, 0xFFFFFFFF, None),
    ("MG32L003K8T6", "Cortex-M0+", 0x10, 25, 55, 64 * _K, 512, None, None, 0xFFFFFFFF, None),
    # Cortex-M3 build (its driver installs probe firmware 1.14, families unknown to 1.24). That firmware builds
    # the MG32F103 / F104 chip ID from two registers and has none for the MG32F157 (docs/TARGETS.md); no ID here
    ("MG32F103C9T6", "Cortex-M3", 0x0D, 20, 36, 96 * _K, 256, None, None, 0xFFFFFFFF, None),
    ("MG32F103CBT6", "Cortex-M3", 0x0D, 20, 36, 128 * _K, 256, None, None, 0xFFFFFFFF, None),
    ("MG32F103RBT6", "Cortex-M3", 0x0D, 20, 36, 128 * _K, 256, None, None, 0xFFFFFFFF, None),
    ("MG32F104RCT6", "Cortex-M3", 0x0D, 20, 36, 256 * _K, 256, None, None, 0xFFFFFFFF, None),
    ("MG32F157RCT6", "Cortex-M3", 0x0E, 20, 36, 256 * _K, 1024, None, None, 0xFFFFFFFF, None),
    ("MG32F157VCT6", "Cortex-M3", 0x0E, 20, 36, 256 * _K, 1024, None, None, 0xFFFFFFFF, None),
    ("MG32F157CCT7", "Cortex-M3", 0x0E, 20, 36, 256 * _K, 1024, None, None, 0xFFFFFFFF, None),
    ("MG32F157CCU7", "Cortex-M3", 0x0E, 20, 36, 256 * _K, 1024, None, None, 0xFFFFFFFF, None),
    ("MG32F157RCT7", "Cortex-M3", 0x0E, 20, 36, 256 * _K, 1024, None, None, 0xFFFFFFFF, None),
    ("MG32F157VCT7", "Cortex-M3", 0x0E, 20, 36, 256 * _K, 1024, None, None, 0xFFFFFFFF, None),
)

VENDOR_SOURCE = "vendor driver device list (untested)"

TARGETS = (MG32F003F4U7,) + tuple(
    TargetInfo(name=n, core=c, tested=False, vmin=lo, vmax=hi, family=fam, flash_size=fs, page_size=ps,
               id_addr=ia, id_value=iv, id_mask=im, id_alt=alt, source=VENDOR_SOURCE)
    for n, c, fam, lo, hi, fs, ps, ia, iv, im, alt in _VENDOR_LIST)

DEFAULT = MG32F003F4U7

# The order the ID registers are tried in when no --target is given: the tested part's register first.
ID_REGISTERS = (ID_LP, ID_F02, ID_F241)


class TargetError(Exception):
    pass


def generic(vmin=None, vmax=None, family=None, ram_base=None, ram_size=None):
    return TargetInfo(name=GENERIC, core=None, tested=False, vmin=vmin, vmax=vmax, family=family,
                      ram_base=ram_base, ram_size=ram_size, source="given on the command line")


def find(name):
    """Look a target up by name: exact (any case), else a unique prefix."""
    key = name.strip().upper()
    if key == GENERIC.upper():
        return generic()
    for t in TARGETS:
        if t.name.upper() == key:
            return t
    hits = [t for t in TARGETS if t.name.upper().startswith(key)]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise TargetError("target %r is ambiguous: %s" % (name, ", ".join(t.name for t in hits)))
    raise TargetError("unknown target %r (`mlink targets` lists them; `--target cortex-m` is the generic one)"
                      % name)


def matches(addr, value):
    """Entries whose chip ID is read at addr and matches value; the tested entry first."""
    return [t for t in TARGETS if t.id_addr == addr and t.id_matches(value)]


def with_options(t, vmin=None, vmax=None, family=None, ram_base=None, ram_size=None):
    """Apply command-line overrides (target-check bytes, RAM) to a description."""
    changes = {}
    if vmin is not None:
        changes["vmin"] = vmin
    if vmax is not None:
        changes["vmax"] = vmax
    if family is not None:
        changes["family"] = family
    if ram_size is not None:
        changes["ram_size"] = ram_size
        changes["ram_base"] = ram_base if ram_base is not None else (t.ram_base if t.ram_base is not None
                                                                   else 0x20000000)
    elif ram_base is not None:
        changes["ram_base"] = ram_base
    return replace(t, **changes) if changes else t


def describe_size(n):
    if n is None:
        return "?"
    return "%d KB" % (n // 1024) if n % 1024 == 0 else "%d B" % n
