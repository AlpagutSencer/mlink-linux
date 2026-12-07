#!/usr/bin/env python3
"""mlink - Megawin M-Link (USB 0e6a:0325) as an SWD probe on Linux.

Talks to the probe through usbfs (/dev/bus/usb/BBB/DDD) with plain ioctl calls: standard library only.
Needs access to the probe's USB node: install the udev rule (see README) or run as root.

The command set and the packet layout are described in docs/PROTOCOL.md. Only the commands listed in ALLOWED
can be sent; the probe's firmware-update, boot-loader, offline-image and probe-run programming commands are
refused by MLink.command().

Targets: the MG32F003F4U7 (tested on hardware, built-in flash method), the untested entries of the vendor
driver's device list, and a generic Cortex-M target (see targets.py and docs/TARGETS.md). Without --target the
part is found from its chip ID after connecting. Other parts are flashed with a CMSIS flash algorithm (--flm).

Commands:
  info                         probe firmware / hardware info
  targets                      list the known targets
  connect                      target voltage check, SWD connect, IDCODE, CPUID, chip ID
  read32 ADDR [N]              read N words
  write32 ADDR VALUE           write one word (RAM, peripheral or debug registers)
  reg                          halt state and core registers (core must be halted)
  halt | resume | reset [--halt] [--hw]
  dump FILE ADDR LEN           save memory to a binary file
  flash FILE [--addr A] [--verify] [--no-reset]  erase + program (+ verify) flash (.bin or .hex), then reset
  flash FILE --dry-run         show the pages that would be erased and the bytes that would change
  flash FILE --flm ALGO.FLM    the same through a CMSIS flash algorithm
  erase ADDR LEN [--flm ALGO]  erase whole pages / sectors of flash
  verify FILE [--addr A]       compare flash with a file
  flashtest                    erase / program / verify / restore test on the last flash page (blank only)
  flm-info ALGO.FLM            show a flash algorithm's device description and sectors (no probe needed)
  udev-rule                    print a udev rule for access without sudo
"""

import argparse
import ctypes
import errno
import glob
import os
import struct
import sys
import time

from . import __version__
from . import flm as flmlib
from . import targets as tg
from .targets import (FLASH_R, F_KEYR, F_SR, F_CR, F_AR, F_OBR, F_WRPR, KEY1, KEY2, SR_BSY, SR_PGERR, SR_WRPRTERR,
                      SR_EOP, CR_PG, CR_PER, CR_STRT, CR_LOCK, DBG_CR_IWDG_STOP)

VID = 0x0E6A
PIDS = (0x0325, 0x0331)          # 0x0331: the same probe with a virtual COM port (composite), interface 0 = HID

TRACE = False


def trace(msg):
    if TRACE:
        print(msg, file=sys.stderr)


class MLinkError(Exception):
    pass


# --------------------------------------------------------------------------------------------------------------
# usbfs
# --------------------------------------------------------------------------------------------------------------

def _ioc(direction, nr, size):
    return (direction << 30) | (size << 16) | (ord('U') << 8) | nr


def _ioctl(fd, request, arg):
    import fcntl              # Linux only; imported here so that the module (and its tests) load anywhere
    return fcntl.ioctl(fd, request, arg)


class _CtrlTransfer(ctypes.Structure):
    _fields_ = [("bRequestType", ctypes.c_uint8), ("bRequest", ctypes.c_uint8), ("wValue", ctypes.c_uint16),
                ("wIndex", ctypes.c_uint16), ("wLength", ctypes.c_uint16), ("timeout", ctypes.c_uint32),
                ("data", ctypes.c_void_p)]


class _BulkTransfer(ctypes.Structure):
    _fields_ = [("ep", ctypes.c_uint), ("len", ctypes.c_uint), ("timeout", ctypes.c_uint), ("data", ctypes.c_void_p)]


class _UsbIoctl(ctypes.Structure):
    _fields_ = [("ifno", ctypes.c_int), ("ioctl_code", ctypes.c_int), ("data", ctypes.c_void_p)]


class _GetDriver(ctypes.Structure):
    _fields_ = [("interface", ctypes.c_uint), ("driver", ctypes.c_char * 256)]


USBDEVFS_CONTROL = _ioc(3, 0, ctypes.sizeof(_CtrlTransfer))
USBDEVFS_BULK = _ioc(3, 2, ctypes.sizeof(_BulkTransfer))
USBDEVFS_GETDRIVER = _ioc(1, 8, ctypes.sizeof(_GetDriver))
USBDEVFS_CLAIMINTERFACE = _ioc(2, 15, ctypes.sizeof(ctypes.c_uint))
USBDEVFS_RELEASEINTERFACE = _ioc(2, 16, ctypes.sizeof(ctypes.c_uint))
USBDEVFS_IOCTL = _ioc(3, 18, ctypes.sizeof(_UsbIoctl))
USBDEVFS_DISCONNECT = (ord('U') << 8) | 22
USBDEVFS_CONNECT = (ord('U') << 8) | 23


def find_probe():
    for d in sorted(glob.glob("/sys/bus/usb/devices/*")):
        try:
            vid = int(open(d + "/idVendor").read(), 16)
            pid = int(open(d + "/idProduct").read(), 16)
        except (OSError, ValueError):
            continue
        if vid == VID and pid in PIDS:
            bus = int(open(d + "/busnum").read())
            dev = int(open(d + "/devnum").read())
            return "/dev/bus/usb/%03d/%03d" % (bus, dev), pid, d
    if any(int(open(d + "/idVendor").read(), 16) == VID and int(open(d + "/idProduct").read(), 16) == 0x030B
           for d in glob.glob("/sys/bus/usb/devices/*") if os.path.exists(d + "/idProduct")):
        raise MLinkError("an M-Link is in its update boot loader (0e6a:030b); this tool does not talk to it")
    raise MLinkError("no M-Link (0e6a:0325) found")


class UsbDevice:
    def __init__(self, path, ifno=0):
        self.path = path
        self.ifno = ifno
        self.detached = False
        try:
            self.fd = os.open(path, os.O_RDWR)
        except PermissionError:
            raise MLinkError("no permission to open %s: install the udev rule (see README) or run with sudo"
                             % path)
        drv = _GetDriver(interface=ifno)
        try:
            _ioctl(self.fd, USBDEVFS_GETDRIVER, drv)
            name = drv.driver.decode(errors="replace")
        except OSError as e:
            if e.errno != errno.ENODATA:
                raise
            name = None
        if name and name != "usbfs":
            trace("detaching kernel driver %s from interface %d" % (name, ifno))
            cmd = _UsbIoctl(ifno=ifno, ioctl_code=USBDEVFS_DISCONNECT, data=None)
            _ioctl(self.fd, USBDEVFS_IOCTL, cmd)
            self.detached = True
        _ioctl(self.fd, USBDEVFS_CLAIMINTERFACE, ctypes.c_uint(ifno))

    def close(self):
        if self.fd is None:
            return
        try:
            _ioctl(self.fd, USBDEVFS_RELEASEINTERFACE, ctypes.c_uint(self.ifno))
        except OSError:
            pass
        if self.detached:
            try:
                cmd = _UsbIoctl(ifno=self.ifno, ioctl_code=USBDEVFS_CONNECT, data=None)
                _ioctl(self.fd, USBDEVFS_IOCTL, cmd)
            except OSError:
                pass
        os.close(self.fd)
        self.fd = None

    def control(self, req_type, req, value, index, data_or_len, timeout_ms=3000):
        if isinstance(data_or_len, int):
            buf = ctypes.create_string_buffer(data_or_len)
            length = data_or_len
        else:
            buf = ctypes.create_string_buffer(bytes(data_or_len), len(data_or_len))
            length = len(data_or_len)
        ct = _CtrlTransfer(req_type, req, value, index, length, timeout_ms, ctypes.addressof(buf))
        n = _ioctl(self.fd, USBDEVFS_CONTROL, ct)
        return buf.raw[:n]

    def read_ep(self, ep, length, timeout_ms=2000):
        buf = ctypes.create_string_buffer(length)
        bt = _BulkTransfer(ep, length, timeout_ms, ctypes.addressof(buf))
        n = _ioctl(self.fd, USBDEVFS_BULK, bt)
        return buf.raw[:n]


# --------------------------------------------------------------------------------------------------------------
# M-Link packet layer
# --------------------------------------------------------------------------------------------------------------

# (group, command): name. Anything else is refused. See docs/PROTOCOL.md section 3.
ALLOWED = {
    (1, 0x01): "swd_line_reset",
    (1, 0x02): "jtag_to_swd",
    (1, 0x04): "end_debug",
    (1, 0x08): "target_reset_pin",
    (1, 0x0D): "target_check",
    (1, 0x0E): "release_pins",
    (1, 0x0F): "swd_write",
    (4, 0x01): "swd_read",
    (4, 0x03): "mem_read",
    (4, 0x0A): "probe_info",
    (3, 0x02): "mem_write",
}
# Never sent, listed so that the refusal says why.
BLOCKED = {
    (1, 0x09): "resets the probe into its firmware-update boot loader",
}
BLOCKED_GROUPS = {2: "ICP sequence", 5: "probe-run programming / offline image", 6: "offline image / ICP"}

REPORT = 128
UDEV_RULE = "".join('SUBSYSTEM=="usb", ATTR{idVendor}=="0e6a", ATTR{idProduct}=="%04x", '
                    'MODE="0660", GROUP="plugdev", TAG+="uaccess"\n' % p for p in (0x0325, 0x0331))
HID_SET_REPORT, HID_GET_REPORT = 0x09, 0x01
FEATURE_ID0 = 0x0300


class MLink:
    def __init__(self):
        path, self.pid, self.sysdir = find_probe()
        self.dev = UsbDevice(path, 0)
        self.tag = (os.getpid() * 37) & 0xFF
        self.swd_used = False

    def close(self):
        try:
            if self.swd_used:
                self.release_pins()          # the vendor driver's close sequence starts with this (01 0E)
        except (MLinkError, OSError):
            pass
        self.dev.close()

    # -- raw HID feature reports
    def _set_feature(self, pkt):
        assert len(pkt) == REPORT and pkt[0] == 0x55
        trace("  > " + pkt[:32].hex(" ") + (" ..." if any(pkt[32:]) else ""))
        self.dev.control(0x21, HID_SET_REPORT, FEATURE_ID0, 0, pkt)

    def _get_feature(self):
        r = self.dev.control(0xA1, HID_GET_REPORT, FEATURE_ID0, 0, REPORT)
        trace("  < (%d) %s" % (len(r), r[:32].hex(" ")))
        return r

    def _read_status(self, tag, timeout_ms=3000):
        deadline = time.time() + timeout_ms / 1000.0
        while True:
            left = int(max(50, (deadline - time.time()) * 1000))
            try:
                r = self.dev.read_ep(0x81, 64, left)
            except OSError as e:
                if e.errno == errno.ETIMEDOUT:
                    raise MLinkError("no status report from the probe")
                raise
            trace("  < int %s" % r[:16].hex(" "))
            if len(r) >= 4 and r[0] == tag:
                return r
            if time.time() > deadline:
                raise MLinkError("status report tag mismatch")

    def command(self, group, cmd, arg1=0, arg2=0, arg3=0, data=b"", reply=0, status=False):
        key = (group, cmd)
        if group in BLOCKED_GROUPS:
            raise MLinkError("refused: group %d (%s)" % (group, BLOCKED_GROUPS[group]))
        if key in BLOCKED:
            raise MLinkError("refused: %02x %02x %s" % (group, cmd, BLOCKED[key]))
        if key not in ALLOWED:
            raise MLinkError("refused: %02x %02x is not an understood command" % key)
        if len(data) > REPORT - 16:
            raise MLinkError("data too long")
        self.tag = (self.tag + 1) & 0xFF
        pkt = bytearray(REPORT)
        pkt[0:4] = bytes((0x55, self.tag, group, cmd))
        struct.pack_into("<III", pkt, 4, arg1 & 0xFFFFFFFF, arg2 & 0xFFFFFFFF, arg3 & 0xFFFFFFFF)
        pkt[16:16 + len(data)] = data
        trace("%s" % ALLOWED[key])
        self._set_feature(bytes(pkt))
        out = None
        if reply:
            out = bytearray()
            while len(out) < reply:
                r = self._get_feature()
                if not r:
                    raise MLinkError("empty reply")
                out += r[:min(REPORT, reply - len(out))]
            out = bytes(out)
        if status:
            return self._read_status(self.tag)
        return out

    # -- commands
    def probe_info(self):
        return self.command(4, 0x0A, 0, 8, reply=8)

    def string(self, index):
        try:
            r = self.dev.control(0x80, 0x06, 0x0300 | index, 0x0409, 255, 1000)
        except OSError:
            return None
        if len(r) < 2:
            return None
        return r[2:r[0]].decode("utf-16-le", errors="replace")

    def firmware_version(self):
        """The probe firmware version as the USB device descriptor gives it (bcdDevice, 0x0124 = 1.24), read from
        sysfs: no USB transfer. None when it cannot be read."""
        sysdir = getattr(self, "sysdir", None)
        if not sysdir:
            return None
        try:
            with open(os.path.join(sysdir, "bcdDevice")) as f:
                return int(f.read().strip(), 16)
        except (OSError, ValueError):
            return None

    def check_firmware(self, family):
        """Before the first target check: refuse a family code that probe firmware 1.24 does not know, and a probe
        that carries the firmware of another build of the vendor's driver. Nothing is sent to the probe."""
        if family not in tg.PROBE_FAMILIES:
            raise MLinkError(family_refusal(family))
        ver = self.firmware_version()
        if ver is None or ver == tg.PROBE_FW_TESTED:
            return
        build = tg.PROBE_BUILDS.get(ver)
        if build:
            raise MLinkError("the probe holds firmware %s, the one the vendor's %s driver installs; mlink works with "
                             "firmware %s (installed by the vendor's Cortex-M0 driver) only: the builds differ in "
                             "family codes and target check. Nothing was sent." %
                             (fw_text(ver), build, fw_text(tg.PROBE_FW_TESTED)))
        if not getattr(self, "fw_warned", False):
            self.fw_warned = True
            print("warning: probe firmware %s: mlink is tested with firmware %s only" %
                  (fw_text(ver), fw_text(tg.PROBE_FW_TESTED)), file=sys.stderr)

    def target_check(self, vmin, vmax, family):
        self.check_firmware(family)
        self.swd_used = True
        r = self.command(1, 0x0D, arg1=vmin | (vmax << 8) | (family << 16), status=True)
        st = r[2] | (r[3] << 8)
        mv1 = r[4] | (r[5] << 8)
        mv2 = r[6] | (r[7] << 8)
        return st, mv1, mv2, r

    def swd_line_reset(self):
        self.command(1, 0x01)

    def jtag_to_swd(self):
        self.command(1, 0x02)

    def release_pins(self):
        self.command(1, 0x0E)

    def end_debug(self):
        self.command(1, 0x04)

    def target_reset_pin(self, length_code=0):
        self.command(1, 0x08, arg1=length_code & 3)

    def swd_write(self, request, value):
        self.command(1, 0x0F, arg1=request, arg2=4, arg3=value)

    def swd_read(self, request):
        return struct.unpack("<I", self.command(4, 0x01, arg1=request, arg2=4, reply=4))[0]

    def mem_read(self, addr, n):
        return self.command(4, 0x03, arg1=addr, arg2=n, reply=n)

    def mem_write(self, addr, data):
        self.command(3, 0x02, arg1=addr, arg2=len(data), data=data)


# --------------------------------------------------------------------------------------------------------------
# ADIv5 SWD and Cortex-M0 debug on top of the probe
# --------------------------------------------------------------------------------------------------------------

def fw_text(bcd):
    return "%x.%02x" % (bcd >> 8, bcd & 0xFF)


def family_refusal(family, info=None):
    """Why a family code is not sent to probe firmware 1.24."""
    who = ""
    if info is not None and not info.generic and info.core in ("Cortex-M0+", "Cortex-M3"):
        fw = [fw_text(v) for v, b in tg.PROBE_BUILDS.items() if b == info.core]
        who = ("%s comes from the vendor's %s driver, which first installs its own probe firmware (%s); " %
               (info.name, info.core, fw[0]))
    return ("refused: %sfamily code 0x%02X is unknown to probe firmware %s (it knows %s). With an unknown code the "
            "probe drives its RST output, and if the DP is not a Cortex-M0 one (IDCODE 0x0BB11477) it also sends a "
            "key sequence that is not SWD on SWCLK / SWDIO. Nothing was sent. For a part outside the device list use "
            "--target cortex-m with --family 0x11 or 0x12 (docs/TARGETS.md)." %
            (who, family, fw_text(tg.PROBE_FW_TESTED), ", ".join("0x%02X" % f for f in sorted(tg.PROBE_FAMILIES))))


def swd_request(apndp, rnw, addr):
    a2, a3 = (addr >> 2) & 1, (addr >> 3) & 1
    par = (apndp + rnw + a2 + a3) & 1
    return 0x81 | (apndp << 1) | (rnw << 2) | (a2 << 3) | (a3 << 4) | (par << 5)


DP_IDCODE, DP_ABORT, DP_CTRLSTAT, DP_SELECT, DP_RDBUFF = 0x0, 0x0, 0x4, 0x8, 0xC
AP_CSW, AP_TAR, AP_DRW, AP_BASE, AP_IDR = 0x00, 0x04, 0x0C, 0xF8, 0xFC
CSW_SIZE = {1: 0, 2: 1, 4: 2}

DHCSR, DCRSR, DCRDR, DEMCR, AIRCR, CPUID = 0xE000EDF0, 0xE000EDF4, 0xE000EDF8, 0xE000EDFC, 0xE000ED0C, 0xE000ED00
DBGKEY = 0xA05F0000
DCRSR_REGWNR = 1 << 16
S_REGRDY, S_HALT = 1 << 16, 1 << 17
# Memory-map regions (ARMv6-M / ARMv7-M): code below 0x20000000, SRAM, peripherals, system space from 0xE0000000
SRAM_REGION = (0x20000000, 0x20000000)
PERIPHERAL_REGION = (0x40000000, 0x20000000)


class Target:
    def __init__(self, ml, info=None):
        self.ml = ml
        self.info = info or tg.DEFAULT
        self.select = None
        self.csw_base = None
        self.csw = None
        self.idcode = None

    # -- DP / AP
    def dp_read(self, addr):
        return self.ml.swd_read(swd_request(0, 1, addr))

    def dp_write(self, addr, value):
        self.ml.swd_write(swd_request(0, 0, addr), value)

    def _bank(self, reg):
        bank = reg & 0xF0
        if self.select != bank:
            self.dp_write(DP_SELECT, bank)
            self.select = bank

    def ap_read(self, reg):
        self._bank(reg)
        return self.ml.swd_read(swd_request(1, 1, reg & 0xC))

    def ap_write(self, reg, value):
        self._bank(reg)
        self.ml.swd_write(swd_request(1, 0, reg & 0xC), value)

    def check_sticky(self, what=""):
        s = self.dp_read(DP_CTRLSTAT)
        if s & 0xA2:                       # STICKYORUN, STICKYERR, WDATAERR
            self.dp_write(DP_ABORT, 0x1E)
            raise MLinkError("SWD error %s (CTRL/STAT 0x%08X)" % (what, s))
        return s

    def set_size(self, size):
        csw = (self.csw_base & ~0x37) | 0x10 | CSW_SIZE[size]
        if csw != self.csw:
            self.ap_write(AP_CSW, csw)
            self.csw = csw

    # -- connect
    def connect(self, verbose=True):
        vmin, vmax, family = self.info.check_bytes()
        if not self.info.probe_supported:
            raise MLinkError(family_refusal(family, self.info))
        st, mv1, mv2, raw = self.ml.target_check(vmin, vmax, family)
        if verbose:
            print("target check: status %d, VDD %d mV (%d mV)" % (st, mv1, mv2))
        if st == 2:
            raise MLinkError("target voltage %d mV out of %s: is the target powered and VCC wired to the probe?"
                             % (mv1, self.info.window()))
        if st == 3:
            raise MLinkError("target does not answer")
        if st != 0:
            raise MLinkError("target check failed, status %d" % st)
        self.ml.swd_line_reset()
        self.ml.jtag_to_swd()
        self.ml.swd_line_reset()
        self.idcode = self.dp_read(DP_IDCODE)
        if verbose:
            print("DP IDCODE  0x%08X" % self.idcode)
        if self.idcode in (0, 0xFFFFFFFF):
            raise MLinkError("no SWD answer (IDCODE 0x%08X): check SWDIO / SWCLK / GND wiring" % self.idcode)
        self.dp_write(DP_ABORT, 0x1E)
        self.dp_write(DP_SELECT, 0)
        self.select = 0
        self.dp_write(DP_CTRLSTAT, 0x50000000)
        t0 = time.time()
        while True:
            s = self.dp_read(DP_CTRLSTAT)
            if s & 0xA0000000 == 0xA0000000:
                break
            if time.time() - t0 > 1.0:
                raise MLinkError("debug power-up not acknowledged (CTRL/STAT 0x%08X)" % s)
        self.dp_write(DP_CTRLSTAT, 0x50000F00)
        self.dp_write(DP_ABORT, 0x1E)
        idr = self.ap_read(AP_IDR)
        base = self.ap_read(AP_BASE)
        self.csw_base = self.ap_read(AP_CSW)
        self.csw = None
        self.set_size(4)
        if verbose:
            print("AP IDR     0x%08X  BASE 0x%08X  CSW 0x%08X" % (idr, base, self.csw_base))
        if tg.holds_reset(family):
            # With this family code the probe has held its RST output since the target check and lets go after
            # the next memory read. Make that read CPUID, as the vendor's driver does, so that no read the caller
            # asked for is made with the part in reset.
            self.read32(CPUID)
        return idr

    # -- memory
    def read(self, addr, n):
        if addr & 3 or n & 3:
            raise MLinkError("reads are word aligned")
        self._bank(0)
        self.set_size(4)
        out = bytearray()
        while n:
            chunk = min(n, 0x400 - (addr & 0x3FF))
            out += self.ml.mem_read(addr, chunk)
            addr += chunk
            n -= chunk
        return bytes(out)

    def write(self, addr, data):
        if addr & 3 or len(data) & 3:
            raise MLinkError("writes are word aligned")
        self._bank(0)
        self.set_size(4)
        pos = 0
        while pos < len(data):
            chunk = min(len(data) - pos, 112, 0x400 - (addr & 0x3FF))
            self.ml.mem_write(addr, data[pos:pos + chunk])
            addr += chunk
            pos += chunk
        self.check_sticky("after write")

    def read32(self, addr):
        return struct.unpack("<I", self.read(addr, 4))[0]

    def write32(self, addr, value):
        self.write(addr, struct.pack("<I", value & 0xFFFFFFFF))

    def write16s(self, addr, halfwords):
        """Half-word writes (flash programming): one DRW transfer per half word.

        The half word goes on both 16-bit lanes of DRW. ADIv5 puts it on the lane TAR[1] selects, but the
        MG32F003 flash takes HWDATA[15:0] for every half-word program (the Cortex-M0 core copies sub-word
        store data onto all lanes, so the CPU never notices). Seen on real hardware: a half word at an address
        with bit 1 set, sent on the upper lane only, was programmed as 0x0000."""
        if addr & 1:
            raise MLinkError("half-word writes need an even address")
        self._bank(0)
        self.set_size(2)
        try:
            data = b"".join(struct.pack("<I", (h & 0xFFFF) * 0x00010001) for h in halfwords)
            self.ml.mem_write(addr, bytes(data))
        finally:
            self.set_size(4)

    # -- core
    def dhcsr(self):
        return self.read32(DHCSR)

    def halt(self):
        self.write32(DHCSR, DBGKEY | 0x3)
        t0 = time.time()
        while not self.dhcsr() & (1 << 17):
            if time.time() - t0 > 1.0:
                raise MLinkError("core did not halt")
        return True

    def resume(self):
        self.write32(DHCSR, DBGKEY | 0x1)

    def release(self):
        """Run with halting debug switched off (C_DEBUGEN = 0), as the vendor driver does at the end of debug."""
        d = self.dhcsr()
        if d & (1 << 17):
            self.write32(DHCSR, DBGKEY | 0x1)
        self.write32(DHCSR, DBGKEY)

    def reset(self, halt=False):
        if halt:
            self.write32(DHCSR, DBGKEY | 0x1)
            self.write32(DEMCR, self.read32(DEMCR) | 1)          # VC_CORERESET
        else:
            self.write32(DEMCR, self.read32(DEMCR) & ~1)
        try:
            self.write32(AIRCR, 0x05FA0004)                      # SYSRESETREQ
        except MLinkError:
            pass                                                 # the reset can cut the transfer short
        time.sleep(0.05)
        self.dp_write(DP_ABORT, 0x1E)
        self.select = None
        self.csw = None
        self.set_size(4)
        if halt:
            t0 = time.time()
            while not self.dhcsr() & (1 << 17):
                if time.time() - t0 > 1.0:
                    raise MLinkError("core did not halt after reset")
            self.write32(DEMCR, self.read32(DEMCR) & ~1)
        else:
            self.release()

    def read_reg(self, n):
        self.write32(DCRSR, n)
        t0 = time.time()
        while not self.dhcsr() & (1 << 16):                     # S_REGRDY
            if time.time() - t0 > 0.5:
                raise MLinkError("register %d not ready" % n)
        return self.read32(DCRDR)

    def write_reg(self, n, value):
        """Write core register n (DCRSR numbering) of the halted core: value into DCRDR, then DCRSR with REGWnR
        set starts the transfer; S_REGRDY says it is done."""
        self.write32(DCRDR, value)
        self.write32(DCRSR, DCRSR_REGWNR | n)
        t0 = time.time()
        while not self.dhcsr() & S_REGRDY:
            if time.time() - t0 > 0.5:
                raise MLinkError("register %d write not acknowledged" % n)

    def bus_error_cleared(self):
        """True (and the error cleared) if the last access ended in a bus fault: used after reading an ID
        register that may not exist on this chip."""
        s = self.dp_read(DP_CTRLSTAT)
        if s & 0xA2:
            self.dp_write(DP_ABORT, 0x1E)
            return True
        return False


# --------------------------------------------------------------------------------------------------------------
# MG32F003 flash (controller at 0x40022000, half-word programming)
# --------------------------------------------------------------------------------------------------------------

class Flash:
    """The MG32F003 flash controller driven over SWD (flash method "mg32f003"); flash layout from t.info."""

    def __init__(self, t, page_size):
        self.t = t
        self.page = page_size
        self.base, self.size = t.info.flash_base, t.info.flash_size

    def reg(self, off):
        return self.t.read32(FLASH_R + off)

    def setreg(self, off, v):
        self.t.write32(FLASH_R + off, v)

    def check_target(self):
        obr = self.reg(F_OBR)
        if obr & tg.OBR_RDPRT:
            raise MLinkError("read protection is set (OBR 0x%08X); not touching the flash" % obr)
        return obr, self.reg(F_WRPR)

    def wait(self, timeout=0.5):
        t0 = time.time()
        while True:
            sr = self.reg(F_SR)
            if not sr & SR_BSY:
                return sr
            if time.time() - t0 > timeout:
                raise MLinkError("flash busy timeout (SR 0x%08X)" % sr)

    def unlock(self):
        if self.reg(F_CR) & CR_LOCK:
            self.setreg(F_KEYR, KEY1)
            self.setreg(F_KEYR, KEY2)
        cr = self.reg(F_CR)
        if cr & CR_LOCK:
            raise MLinkError("flash did not unlock (CR 0x%08X)" % cr)

    def lock(self):
        self.setreg(F_CR, CR_LOCK)

    def _clear(self):
        self.setreg(F_SR, SR_EOP | SR_PGERR | SR_WRPRTERR)

    def _check(self, sr, what):
        if sr & (SR_PGERR | SR_WRPRTERR):
            self._clear()
            raise MLinkError("%s failed (SR 0x%08X)" % (what, sr))

    def erase_page(self, addr):
        if not (self.base <= addr < self.base + self.size) or addr % self.page:
            raise MLinkError("bad page address 0x%08X" % addr)
        self.erase_at(addr)

    def erase_at(self, addr):
        """Page erase of the page holding addr (PER, AR, STRT)."""
        if not (self.base <= addr < self.base + self.size):
            raise MLinkError("bad flash address 0x%08X" % addr)
        self.wait()
        self._clear()
        self.setreg(F_CR, CR_PER)
        self.setreg(F_AR, addr)
        self.setreg(F_CR, CR_PER | CR_STRT)
        sr = self.wait(0.2)
        self.setreg(F_CR, 0)
        self._check(sr, "erase 0x%08X" % addr)

    def program(self, addr, data, progress=None):
        if len(data) & 1:
            data += b"\xff"
        if not (self.base <= addr and addr + len(data) <= self.base + self.size) or addr & 1:
            raise MLinkError("program range outside the flash")
        self.wait()
        self._clear()
        self.setreg(F_CR, CR_PG)
        try:
            pos = 0
            while pos < len(data):
                # 28 half words per packet, never across a 1 KB boundary (TAR auto-increment limit)
                n = min(len(data) - pos, 56, 0x400 - ((addr + pos) & 0x3FF))
                hw = struct.unpack("<%dH" % (n // 2), data[pos:pos + n])
                if any(h != 0xFFFF for h in hw):
                    self.t.write16s(addr + pos, hw)
                    sr = self.wait()
                    self._check(sr, "program 0x%08X" % (addr + pos))
                pos += n
                if progress:
                    progress(pos)
        finally:
            self.setreg(F_CR, 0)
        self.t.check_sticky("after program")


# --------------------------------------------------------------------------------------------------------------
# files
# --------------------------------------------------------------------------------------------------------------

def load_image(path, base):
    """Return (address, bytes). Intel HEX or raw binary (placed at base)."""
    if path.lower().endswith((".hex", ".ihx")):
        mem = {}
        upper = 0
        for ln, line in enumerate(open(path)):
            line = line.strip()
            if not line:
                continue
            if line[0] != ":":
                raise MLinkError("%s:%d: not Intel HEX" % (path, ln + 1))
            rec = bytes.fromhex(line[1:])
            if sum(rec) & 0xFF:
                raise MLinkError("%s:%d: checksum" % (path, ln + 1))
            n, off, typ = rec[0], (rec[1] << 8) | rec[2], rec[3]
            payload = rec[4:4 + n]
            if typ == 0:
                for i, b in enumerate(payload):
                    mem[upper + off + i] = b
            elif typ == 1:
                break
            elif typ == 2:
                upper = ((payload[0] << 8) | payload[1]) << 4
            elif typ == 4:
                upper = ((payload[0] << 8) | payload[1]) << 16
        if not mem:
            raise MLinkError("empty HEX file")
        lo, hi = min(mem), max(mem) + 1
        img = bytearray(b"\xff" * (hi - lo))
        for a, b in mem.items():
            img[a - lo] = b
        return lo, bytes(img)
    if base is None:
        raise MLinkError("%s is a binary file and the flash address of this target is not known: pass --addr" % path)
    return base, open(path, "rb").read()


# --------------------------------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------------------------------

def num(s):
    return int(s, 0)


def volts(s):
    try:
        v = int(round(float(s) * 10))
    except ValueError:
        raise argparse.ArgumentTypeError("%r is not a voltage in volts" % s)
    if not 0 < v <= 255:
        raise argparse.ArgumentTypeError("%s V is outside 0.1..25.5 V" % s)
    return v


def byte(s):
    v = int(s, 0)
    if not 0 <= v <= 255:
        raise argparse.ArgumentTypeError("%s is not a byte value" % s)
    return v


# -- target selection ------------------------------------------------------------------------------------------

def _opts(a):
    return dict(vmin=getattr(a, "vmin", None), vmax=getattr(a, "vmax", None), family=getattr(a, "family", None),
                ram_base=getattr(a, "ram_base", None), ram_size=getattr(a, "ram_size", None))


def target_from_args(a):
    """(description, auto) from the options, before connecting. auto: no --target was given; the part is found
    from its chip ID after connecting, and the first target check uses the tested MG32F003F4U7's window and
    family code unless --vmin / --vmax / --family say otherwise."""
    o = _opts(a)
    name = getattr(a, "target", None)
    if name is None:
        return tg.with_options(tg.DEFAULT, **o), True
    try:
        info = tg.find(name)
    except tg.TargetError as e:
        raise MLinkError(str(e))
    if info.generic:
        missing = [opt for opt, k in (("--vmin", "vmin"), ("--vmax", "vmax"), ("--family", "family"))
                   if o[k] is None]
        if missing:
            raise MLinkError("--target cortex-m needs %s: the voltage window and family code of the probe's target "
                             "check (see docs/TARGETS.md)" % ", ".join(missing))
    return tg.with_options(info, **o), False


def detect(t):
    """Read the chip-ID registers of the device list, the tested part's first. Returns (matching entries,
    [(address, value or None after a bus fault)])."""
    reads = []
    for addr in tg.ID_REGISTERS:
        v = t.read32(addr)
        hits = tg.matches(addr, v)
        if hits:
            reads.append((addr, v))
            return hits, reads
        reads.append((addr, None if t.bus_error_cleared() else v))
    return [], reads


def identify(t, a, quiet=False):
    """No --target: switch t.info to the part the chip ID names, and run the target check again if that part has
    another voltage window or family code. With no match, carry on as a generic Cortex-M target."""
    o = _opts(a)
    hits, reads = detect(t)
    if not hits:
        t.info = tg.with_options(tg.generic(*t.info.check_bytes()), ram_base=o["ram_base"], ram_size=o["ram_size"])
        if not quiet:
            print("note: no part in the device list has this chip ID (%s); carrying on as a generic Cortex-M "
                  "target. Name the part with --target (see `mlink targets`)." % _reads_text(reads), file=sys.stderr)
        return hits, reads
    info = tg.with_options(hits[0], **o)
    if not quiet and not info.tested:
        print("note: found %s from its chip ID (untested: values from the vendor driver's device list)%s"
              % (info.name, _same_id(hits)), file=sys.stderr)
    if info.check_bytes() != t.info.check_bytes():
        t.info = info
        t.connect(verbose=False)            # the target check again, with the part's own window and family
    else:
        t.info = info
    return hits, reads


def _reads_text(reads):
    return ", ".join(("0x%08X at 0x%08X" % (v, ad)) if v is not None else ("bus fault at 0x%08X" % ad)
                     for ad, v in reads)


def _same_id(hits):
    return "; the same ID is listed for %s" % ", ".join(h.name for h in hits[1:]) if len(hits) > 1 else ""


def open_target(ml, a, verbose=False):
    info, auto = target_from_args(a)
    t = Target(ml, info)
    t.connect(verbose=verbose)
    if auto:
        identify(t, a)
    return t


def _need_direct(info, what):
    if info.flash != tg.DIRECT_MG32F003:
        name = "a generic Cortex-M target" if info.generic else info.name
        raise MLinkError("%s: %s has no built-in flash method; use a CMSIS flash algorithm for it with --flm ALGO.FLM "
                         "(from the part's device pack, see README)" % (what, name))


def _need_page(info):
    if info.page_size is None:
        raise MLinkError("flash page size not established yet (run flashtest on a blank last page, or pass "
                         "--page-size)")
    return info.page_size


def _check_image(info, addr, img):
    if not (info.flash_base <= addr and addr + len(img) <= info.flash_base + info.flash_size):
        raise MLinkError("image 0x%08X..0x%08X is outside the flash" % (addr, addr + len(img)))


FLASH_CTRL_WINDOWS = tuple(x.flash_ctrl for x in tg.TARGETS if x.flash_ctrl)


def write32_allowed(info, addr):
    """RAM (the part's, or the whole SRAM region when its size is not known), peripherals except every flash
    controller the tool knows, and the system space. Never the code region: flash, system memory, option bytes."""
    base, size = (info.ram_base, info.ram_size) if info.ram_size else SRAM_REGION
    if base <= addr < base + size:
        return True
    if PERIPHERAL_REGION[0] <= addr < PERIPHERAL_REGION[0] + PERIPHERAL_REGION[1]:
        return not any(c <= addr < c + n for c, n in FLASH_CTRL_WINDOWS)
    return addr >= 0xE0000000


CORES = {0xC20: "Cortex-M0", 0xC60: "Cortex-M0+", 0xC21: "Cortex-M1", 0xC23: "Cortex-M3", 0xC24: "Cortex-M4",
         0xC27: "Cortex-M7", 0xD20: "Cortex-M23", 0xD21: "Cortex-M33"}


def core_name(cpuid):
    return CORES.get((cpuid >> 4) & 0xFFF, "?") if cpuid >> 24 == 0x41 else "?"


# -- commands --------------------------------------------------------------------------------------------------

def cmd_info(ml, a):
    r = ml.probe_info()
    ver = "%d.%02x.%02x.%02x" % (r[0], r[1], r[2], r[3])
    build = tg.PROBE_BUILDS.get(r[0] << 8 | r[1])
    print("probe        Megawin M-Link, USB %04x:%04x" % (VID, ml.pid))
    print("firmware     %s   (%stested with 1.24.00.00, the vendor's Cortex-M0 build)" %
          (ver, "the vendor's %s build; " % build if build and build != "Cortex-M0" else ""))
    print("hardware     type %d (raw 0x%02x)%s" % (r[4] & 7, r[4], "" if r[4] & 7 in (5, 6) else "  [untested hardware type]"))
    print("offline      %s (byte 6 = 0x%02x)" % ("image present" if r[6] & 1 else "none", r[6]))
    print("mode byte    0x%02x %s" % (r[7], "(application)" if r[7] == 1 else ""))
    print("raw          %s" % r.hex(" "))
    for i, label in ((1, "manufacturer"), (2, "product"), (16, "string 16")):
        s = ml.string(i)
        if s is not None:
            print("%-12s %s" % (label, s))


def cmd_connect(ml, a):
    info, auto = target_from_args(a)
    t = Target(ml, info)
    t.connect()
    cpuid = t.read32(CPUID)
    print("CPUID      0x%08X  (%s)" % (cpuid, core_name(cpuid)))
    if auto:
        hits, reads = identify(t, a, quiet=True)          # its first read is the MG32F003's DBG IDCODE
        info = t.info
        seen = dict(reads)
        if info.id_addr is not None:
            _print_id(info, seen[info.id_addr])
            print("target     %s  (%s; found from the chip ID%s)" % (info.name, _tested(info), _same_id(hits)))
        else:
            print("ID reads   %s" % _reads_text(reads))
            print("target     none in the device list matches: generic Cortex-M (name the part with --target)")
    else:
        if info.id_addr is not None:
            v = t.read32(info.id_addr)
            _print_id(info, v)
            if info.id_matches(v):
                verdict = "chip ID matches"
            elif t.bus_error_cleared():
                verdict = "WARNING: the ID register gave a bus fault: is this the right part?"
            else:
                verdict = "WARNING: chip ID does not match this part: is this the right part?"
            print("target     %s  (%s; %s)" % (info.name, _tested(info), verdict))
        else:
            print("target     %s  (%s; no chip ID to check)" % (info.name, _tested(info)))
    print("layout     %s" % _layout_text(info))
    if info.uid_addr is not None:
        uid = t.read(info.uid_addr, 12)
        print("UID        %s" % uid.hex(" "))
    d = t.dhcsr()
    print("DHCSR      0x%08X  (%s)" % (d, "halted" if d & (1 << 17) else "running"))
    if info.flash == tg.DIRECT_MG32F003:
        obr = t.read32(FLASH_R + F_OBR)
        print("FLASH OBR  0x%08X  WRPR 0x%08X  (read protection %s)" % (obr, t.read32(FLASH_R + F_WRPR),
                                                                        "ON" if obr & 2 else "off"))
    return t


def _print_id(info, v):
    if info.id_addr == tg.ID_LP:
        print("DBG IDCODE 0x%08X" % v)
    else:
        print("CHIP ID    0x%08X  (at 0x%08X)" % (v, info.id_addr))


def _tested(info):
    if info.tested:
        return "tested"
    if info.generic:
        return "generic, untested"
    return "untested: vendor driver's device list"


def _layout_text(info):
    flash = ("flash %s at %s" % (tg.describe_size(info.flash_size),
                                 "0x%08X" % info.flash_base if info.flash_base is not None else "?")
             if info.flash_size else "flash ?")
    if info.page_size:
        flash += ", %d-byte pages" % info.page_size
    ram = ("RAM %s at 0x%08X" % (tg.describe_size(info.ram_size), info.ram_base)) if info.ram_size else "RAM ?"
    method = "built-in flash method" if info.flash == tg.DIRECT_MG32F003 else "flashing with --flm only"
    return "%s; %s; %s" % (flash, ram, method)


def cmd_targets(a):
    rows = [("name", "core", "tested", "family", "VDD", "flash", "page", "RAM", "chip ID", "flashing")]
    for t in tg.TARGETS:
        flash = tg.describe_size(t.flash_size) + (" @ 0x%08X" % t.flash_base if t.flash_base is not None else "")
        ram = tg.describe_size(t.ram_size) + " @ 0x%08X" % t.ram_base if t.ram_size else "?"
        if t.id_addr is not None:
            digits = (t.id_mask.bit_length() + 3) // 4
            cid = "%0*X @ 0x%08X" % (digits, t.id_value & t.id_mask, t.id_addr)
        else:
            cid = "-"
        method = "built in" if t.flash == tg.DIRECT_MG32F003 else "--flm"
        rows.append((t.name, t.core or "?", "yes" if t.tested else "no", "0x%02X" % t.family,
                     "%.1f-%.1f V" % (t.vmin / 10.0, t.vmax / 10.0), flash, str(t.page_size or "?"), ram, cid,
                     method if t.probe_supported else "refused *"))
    rows.append((tg.GENERIC, "any", "no", "--family", "--vmin/--vmax", "from --flm", "-", "--ram-size", "-", "--flm"))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())
    print()
    print("tested: hardware-tested with this tool. Untested entries come from the vendor driver's device list;")
    print("\"?\" = not known (pass --ram-size / --addr). Without --target the part is found from its chip ID.")
    print("* listed for reference: the family code is unknown to probe firmware 1.24 (the vendor's Cortex-M0+ and")
    print("  Cortex-M3 drivers install their own probe firmware), so mlink does not send it. --family for the")
    print("  generic target takes 0x01, 0x04, 0x11, 0x12, 0x13 or 0x16; see docs/TARGETS.md.")


def cmd_read32(ml, a):
    t = open_target(ml, a)
    data = t.read(a.addr, 4 * a.n)
    for i in range(a.n):
        if i % 4 == 0:
            print("%08X:" % (a.addr + 4 * i), end="")
        print(" %08X" % struct.unpack_from("<I", data, 4 * i), end="")
        if i % 4 == 3 or i == a.n - 1:
            print()


def cmd_write32(ml, a):
    # RAM, peripherals except the flash controller, and the Cortex-M system space only. Flash, its aliases,
    # option bytes and the flash controller (keys, option-byte key) are reached through `flash` alone.
    info, auto = target_from_args(a)
    refusal = "refused: write32 writes RAM, peripherals (not the flash controller) and debug registers"
    if not write32_allowed(tg.generic() if auto else info, a.addr):
        raise MLinkError(refusal)
    t = Target(ml, info)
    t.connect(verbose=False)
    if auto:
        identify(t, a)
        if not write32_allowed(t.info, a.addr):
            raise MLinkError(refusal + " (RAM of %s: %s)" % (t.info.name, _layout_text(t.info).split("; ")[1]))
    t.write32(a.addr, a.value)
    print("%08X <- %08X, reads back %08X" % (a.addr, a.value, t.read32(a.addr)))


REGNAMES = ["r0", "r1", "r2", "r3", "r4", "r5", "r6", "r7", "r8", "r9", "r10", "r11", "r12", "sp", "lr", "pc",
            "xpsr", "msp", "psp"]


def cmd_reg(ml, a):
    t = open_target(ml, a)
    d = t.dhcsr()
    if not d & (1 << 17):
        print("core is running (DHCSR 0x%08X); halt it first" % d)
        return
    for i, nm in enumerate(REGNAMES):
        print("%-5s %08X" % (nm, t.read_reg(i)))
    v = t.read_reg(20)
    print("primask %d control %d" % (v & 1, (v >> 24) & 3))


def cmd_halt(ml, a):
    t = open_target(ml, a)
    t.halt()
    print("halted, pc %08X" % t.read_reg(15))


def cmd_resume(ml, a):
    t = open_target(ml, a)
    if a.keep_debug:
        t.resume()
    else:
        t.release()
    print("running (DHCSR 0x%08X)" % t.dhcsr())


def cmd_reset(ml, a):
    t = open_target(ml, a)
    if a.hw:
        ml.target_reset_pin(0)
        time.sleep(0.1)
        t.dp_write(DP_ABORT, 0x1E)
        t.select = t.csw = None
        t.set_size(4)
        d = t.dhcsr()
        print("reset pin pulsed (50 ms), DHCSR 0x%08X%s" % (d, "  S_RESET_ST: the core saw a reset" if d & (1 << 25) else ""))
        return
    t.reset(halt=a.halt)
    d = t.dhcsr()
    print("reset done, DHCSR 0x%08X (%s)" % (d, "halted" if d & (1 << 17) else "running"))
    if a.halt:
        print("pc %08X" % t.read_reg(15))


def cmd_dump(ml, a):
    t = open_target(ml, a)
    t0 = time.time()
    data = t.read(a.addr, a.len)
    open(a.file, "wb").write(data)
    print("%d bytes from 0x%08X to %s in %.1f s" % (len(data), a.addr, a.file, time.time() - t0))


def _verify_readback(t, addr, img):
    back = t.read(addr & ~3, (len(img) + (addr & 3) + 3) & ~3)[addr & 3:][:len(img)]
    bad = [i for i in range(len(img)) if back[i] != img[i]]
    if bad:
        raise MLinkError("verify failed: %d bytes differ, first at 0x%08X" % (len(bad), addr + bad[0]))
    print("verify ok")


def cmd_flash(ml, a):
    if getattr(a, "flm", None):
        return flash_flm(ml, a)
    info, auto = target_from_args(a)
    if not auto:
        _need_direct(info, "flash")
    page = a.page_size or _need_page(info)
    addr, img = load_image(a.file, a.addr if a.addr is not None else info.flash_base)
    if not auto:
        _check_image(info, addr, img)
    first = addr - (addr % page)
    last = addr + len(img)
    t = Target(ml, info)
    t.connect(verbose=False)
    if auto:
        identify(t, a)
        info = t.info
        _need_direct(info, "flash")
        page = a.page_size or _need_page(info)
        _check_image(info, addr, img)
        first = addr - (addr % page)
    if a.dry_run:
        end = -(-last // page) * page
        cur = t.read(first, end - first)
        new = bytearray(cur)
        new[addr - first:addr - first + len(img)] = img
        new[:addr - first] = b"\xff" * (addr - first)
        new[addr - first + len(img):] = b"\xff" * (end - last)
        diff = sum(1 for i in range(len(cur)) if cur[i] != new[i])
        print("image 0x%08X..0x%08X (%d bytes) from %s" % (addr, last, len(img), a.file))
        print("would erase %d page(s) of %d bytes: 0x%08X..0x%08X; %d bytes would change" %
              ((end - first) // page, page, first, end, diff))
        print("dry run: nothing written")
        return
    dbgcr = t.read32(info.dbg_cr)
    t.halt()
    t.write32(info.dbg_cr, dbgcr | DBG_CR_IWDG_STOP)     # keep the independent watchdog still while halted
    f = Flash(t, page)
    f.check_target()
    f.unlock()
    try:
        t0 = time.time()
        p = first
        while p < last:
            f.erase_page(p)
            p += page
        print("erased 0x%08X..0x%08X (%d pages)" % (first, p, (p - first) // page))
        f.program(addr, img)
        print("programmed %d bytes at 0x%08X in %.1f s" % (len(img), addr, time.time() - t0))
    finally:
        f.lock()
    if a.verify:
        _verify_readback(t, addr, img)
    t.write32(info.dbg_cr, dbgcr)
    if a.no_reset:
        print("core left halted (run `mlink reset` to start the new code)")
    else:
        t.reset(halt=False)
        t.release()
        print("target reset and running")


def cmd_erase(ml, a):
    if getattr(a, "flm", None):
        return erase_flm(ml, a)
    info, auto = target_from_args(a)

    def check(info):
        _need_direct(info, "erase")
        page = a.page_size or _need_page(info)
        if a.addr % page or a.len % page or a.len <= 0 or not (
                info.flash_base <= a.addr and a.addr + a.len <= info.flash_base + info.flash_size):
            raise MLinkError("erase needs whole %d-byte pages inside 0x%08X..0x%08X" %
                             (page, info.flash_base, info.flash_base + info.flash_size))
        return page

    if not auto:
        page = check(info)
    t = Target(ml, info)
    t.connect(verbose=False)
    if auto:
        identify(t, a)
        info = t.info
        page = check(info)
    was_running = not t.dhcsr() & (1 << 17)
    dbgcr = t.read32(info.dbg_cr)
    t.halt()
    t.write32(info.dbg_cr, dbgcr | DBG_CR_IWDG_STOP)
    f = Flash(t, page)
    f.check_target()
    f.unlock()
    try:
        for p in range(a.addr, a.addr + a.len, page):
            f.erase_page(p)
    finally:
        f.lock()
        t.write32(info.dbg_cr, dbgcr)
    blank = t.read(a.addr, a.len) == b"\xff" * a.len
    print("erased 0x%08X..0x%08X (%d pages), blank: %s" % (a.addr, a.addr + a.len, a.len // page, blank))
    if was_running and not a.stay_halted:
        t.resume()
        t.release()
        print("core running again")
    if not blank:
        raise MLinkError("erase check failed")


def cmd_verify(ml, a):
    info, auto = target_from_args(a)
    addr, img = load_image(a.file, a.addr if a.addr is not None else info.flash_base)
    t = Target(ml, info)
    t.connect(verbose=False)
    if auto:
        identify(t, a)
        if a.addr is None and t.info.flash_base != info.flash_base and not a.file.lower().endswith((".hex", ".ihx")):
            raise MLinkError("%s is a binary file and the flash address of %s is not known: pass --addr"
                             % (a.file, t.info.name))
    start = addr & ~3
    back = t.read(start, (addr - start + len(img) + 3) & ~3)[addr - start:][:len(img)]
    bad = [i for i in range(len(img)) if back[i] != img[i]]
    if bad:
        print("MISMATCH: %d bytes differ, first at 0x%08X (flash %02X, file %02X)" %
              (len(bad), addr + bad[0], back[bad[0]], img[bad[0]]))
        sys.exit(1)
    print("verify ok: %d bytes at 0x%08X" % (len(img), addr))


FLASHTEST_SPAN = 0x800       # the test needs the last 2 KB blank, so a page of up to 2 KB stays inside it


def cmd_flashtest(ml, a):
    """Prove erase / program / verify at the end of the flash, only if the last 2 KB are blank, and leave them
    blank. Marks are written at falling distances from the end; one page erase at the last half word clears
    the marks inside the last page, which gives the page size."""
    info, auto = target_from_args(a)
    if not auto:
        _need_direct(info, "flashtest")
    t = Target(ml, info)
    t.connect(verbose=False)
    if auto:
        identify(t, a)
        info = t.info
        _need_direct(info, "flashtest")
    flash_end = info.flash_base + info.flash_size
    region = flash_end - FLASHTEST_SPAN
    blank = b"\xff" * FLASHTEST_SPAN
    # The test erases inside the last 2 KB. Ask for the last 4 KB blank so that even a 4 KB page (the
    # write-protection granule of this part) holds nothing but erased flash.
    if t.read(flash_end - 0x1000, 0x1000) != b"\xff" * 0x1000:
        raise MLinkError("last 4 KB (0x%08X..) are not blank: test not run" % (flash_end - 0x1000))
    was_running = not t.dhcsr() & (1 << 17)
    dbgcr = t.read32(info.dbg_cr)
    t.halt()
    t.write32(info.dbg_cr, dbgcr | DBG_CR_IWDG_STOP)
    try:
        page = _flashtest(t, region, blank)
    finally:
        t.write32(info.dbg_cr, dbgcr)
        if was_running:
            t.resume()
            t.release()
            print("core running again (was running before the test)")
    print("PAGE_SIZE = %d" % page)


def _flashtest(t, region, blank):
    f = Flash(t, FLASHTEST_SPAN)
    obr, wrpr = f.check_target()
    print("OBR 0x%08X WRPR 0x%08X" % (obr, wrpr))
    offs = [0x000, 0x400, 0x600, 0x700, 0x780, 0x7C0, 0x7E0, 0x7F0, 0x7F8, 0x7FC, 0x7FE]
    marks = {o: 0x1000 * (i + 1) + o // 2 & 0xFFFF for i, o in enumerate(offs)}
    page = None
    f.unlock()
    try:
        t0 = time.time()
        for off in offs:
            f.program(region + off, struct.pack("<H", marks[off]))
        got = t.read(region, FLASHTEST_SPAN)
        for off in offs:
            r = struct.unpack_from("<H", got, off)[0]
            if r != marks[off]:
                raise MLinkError("program check failed at 0x%08X: %04X != %04X" % (region + off, r, marks[off]))
        rest = bytearray(got)
        for off in offs:
            rest[off:off + 2] = b"\xff\xff"
        if bytes(rest) != blank:
            raise MLinkError("bytes outside the marks changed")
        print("program ok: %d half words programmed and read back (%.2f s)" % (len(offs), time.time() - t0))
        f.erase_at(region + 0x7FE)
        got = t.read(region, FLASHTEST_SPAN)
        erased = [o for o in offs if struct.unpack_from("<H", got, o)[0] == 0xFFFF]
        kept = [o for o in offs if o not in erased]
        if not erased or (kept and max(kept) > min(erased)):
            raise MLinkError("erase result not a clean page: erased %s kept %s" % (erased, kept))
        page = FLASHTEST_SPAN - min(erased)
        print("erase at 0x%08X cleared the marks at %s, kept %s -> page size %d bytes" %
              (region + 0x7FE, ", ".join("+0x%03X" % o for o in erased),
               ", ".join("+0x%03X" % o for o in kept) or "none", page))
        if page == FLASHTEST_SPAN:
            print("note: the page may be larger than 2 KB; size is a lower bound")
        p = region
        while p < region + FLASHTEST_SPAN - page:
            f.erase_at(p)
            p += page
        if t.read(region, FLASHTEST_SPAN) != blank:
            raise MLinkError("region not blank after the page erases")
        print("page erases ok: region blank again")
        # burst programming as `flash` does it: 28 half words per packet, then verify and erase again
        burst = bytes((i * 29 + 3) & 0xFF for i in range(0x400))
        t0 = time.time()
        f.program(region + 0x200, burst)
        dt = time.time() - t0
        got = t.read(region, FLASHTEST_SPAN)
        if got[0x200:0x600] != burst or got[:0x200] != blank[:0x200] or got[0x600:] != blank[0x600:]:
            raise MLinkError("burst program verify failed")
        print("burst program ok: 1024 bytes in %.2f s, verified" % dt)
        p = region
        while p < region + FLASHTEST_SPAN:
            f.erase_at(p)
            p += page
    except Exception:
        # best effort: the region was blank before, so erasing every page in it restores it
        try:
            for p in range(region, region + FLASHTEST_SPAN, 0x80):
                f.erase_at(p)
            print("test failed; region erased back to blank: %s" % (t.read(region, FLASHTEST_SPAN) == blank),
                  file=sys.stderr)
        except Exception as e2:
            print("test failed and the restore erase failed too: %s" % e2, file=sys.stderr)
        raise
    finally:
        f.lock()
    after = t.read(region, FLASHTEST_SPAN)
    print("last 2 KB blank again: %s" % (after == blank))
    if after != blank:
        raise MLinkError("restore failed")
    return page


# -- CMSIS flash algorithms (--flm) ------------------------------------------------------------------------------

SYSTEM_AREA = (0x1FFF0000, 0x20000000)    # system memory and option bytes on the STM32-style memory maps


def _load_algo(path):
    algo = flmlib.FlashAlgo.load(path)
    if algo.dev_type != flmlib.ONCHIP:
        raise MLinkError("%s describes %s memory (type %d); only on-chip flash algorithms are supported"
                         % (path, flmlib.DEV_TYPES.get(algo.dev_type, "unknown"), algo.dev_type))
    end = algo.dev_addr + algo.dev_size
    if "option" in algo.dev_name.lower() or (algo.dev_addr < SYSTEM_AREA[1] and end > SYSTEM_AREA[0]):
        raise MLinkError("%s is for \"%s\" at 0x%08X..0x%08X: mlink does not write option bytes or system memory; "
                         "use the algorithm for the main flash" % (path, algo.dev_name, algo.dev_addr, end))
    return algo


def _flm_connect(ml, a, algo):
    """Connect, find the part, and place the algorithm in its RAM: refused here, before anything is written,
    if it does not fit."""
    t = open_target(ml, a)
    info = t.info
    if not info.ram_size:
        raise MLinkError("the RAM of %s is not known: pass --ram-size (and --ram-base if it does not start at "
                         "0x20000000)" % ("this target" if info.generic else info.name))
    layout = flmlib.Layout(algo, info.ram_base, info.ram_size, a.flm_stack)
    if info.flash_size and (info.flash_base not in (None, algo.dev_addr) or info.flash_size != algo.dev_size):
        print("note: the algorithm's device (%s at 0x%08X) is not the flash of %s (%s%s)" %
              (tg.describe_size(algo.dev_size), algo.dev_addr, info.name, tg.describe_size(info.flash_size),
               " at 0x%08X" % info.flash_base if info.flash_base is not None else ""), file=sys.stderr)
    return t, layout


def _flm_start(t, algo, layout):
    """Reset and halt (a clean core: no interrupts, peripherals in reset state), stop the watchdog while halted
    where the part has that switch, and load the algorithm. Read protection is checked where it is known."""
    if t.info.flash == tg.DIRECT_MG32F003:
        Flash(t, t.info.page_size).check_target()
    t.reset(halt=True)
    dbgcr = None
    if t.info.dbg_cr is not None:
        dbgcr = t.read32(t.info.dbg_cr)
        t.write32(t.info.dbg_cr, dbgcr | DBG_CR_IWDG_STOP)
    run = flmlib.Runner(t, algo, layout)
    run.load()
    return run, dbgcr


def _flm_steps(run, fnc, steps):
    """Init(fnc), the steps, UnInit(fnc). After a function returned an error, UnInit is still called."""
    run.init(fnc)
    try:
        for step in steps:
            step()
    except flmlib.FlmError as e:
        if getattr(e, "returned", False):
            try:
                run.uninit(fnc)
            except (flmlib.FlmError, MLinkError):
                pass
        raise
    run.uninit(fnc)


def flash_flm(ml, a):
    algo = _load_algo(a.flm)
    addr, img = load_image(a.file, a.addr if a.addr is not None else algo.dev_addr)
    if not img:
        raise MLinkError("%s is empty" % a.file)
    if not algo.contains(addr, len(img)):
        raise MLinkError("image 0x%08X..0x%08X is outside the algorithm's device 0x%08X..0x%08X" %
                         (addr, addr + len(img), algo.dev_addr, algo.dev_addr + algo.dev_size))
    sectors = algo.sectors_for(addr, addr + len(img))
    pages = algo.pages_for(addr, img)
    lo, hi = sectors[0][0], sectors[-1][0] + sectors[-1][1]
    t, layout = _flm_connect(ml, a, algo)
    if a.dry_run:
        cur = t.read(lo, hi - lo)
        new = bytearray(bytes((algo.empty,)) * (hi - lo))
        new[addr - lo:addr - lo + len(img)] = img
        diff = sum(1 for i in range(len(cur)) if cur[i] != new[i])
        print("image 0x%08X..0x%08X (%d bytes) from %s" % (addr, addr + len(img), len(img), a.file))
        print("algorithm %s (%s)" % (a.flm, algo.dev_name))
        print("would erase %d sector(s): 0x%08X..0x%08X and program %d page(s) of %d bytes; %d bytes would change" %
              (len(sectors), lo, hi, len(pages), algo.page_size, diff))
        print(layout.describe())
        print("dry run: nothing written")
        return
    run, dbgcr = _flm_start(t, algo, layout)
    try:
        t0 = time.time()
        _flm_steps(run, flmlib.FNC_ERASE, [lambda s=s: run.erase_sector(s) for s, _n in sectors])
        print("erased 0x%08X..0x%08X (%d sectors)" % (lo, hi, len(sectors)))
        _flm_steps(run, flmlib.FNC_PROGRAM, [lambda p=p, d=d: run.program_page(p, d) for p, d in pages])
        print("programmed %d bytes at 0x%08X in %.1f s (%d pages through %s)" %
              (len(img), addr, time.time() - t0, len(pages), os.path.basename(a.flm)))
    finally:
        try:
            run.finish()
        except (flmlib.FlmError, MLinkError, OSError):
            pass
    if a.verify:
        _verify_readback(t, addr, img)
    if dbgcr is not None:
        t.write32(t.info.dbg_cr, dbgcr)
    if a.no_reset:
        print("core left halted (run `mlink reset` to start the new code)")
    else:
        t.reset(halt=False)
        t.release()
        print("target reset and running")


def erase_flm(ml, a):
    algo = _load_algo(a.flm)
    sectors = algo.sectors_for(a.addr, a.addr + a.len) if a.len > 0 else []
    if (not sectors or not algo.contains(a.addr, a.len) or sectors[0][0] != a.addr
            or sectors[-1][0] + sectors[-1][1] != a.addr + a.len):
        raise MLinkError("erase with --flm needs whole sectors of the algorithm's device (%s); `mlink flm-info %s` "
                         "lists them" % ("; ".join(algo.sector_summary()), a.flm))
    t, layout = _flm_connect(ml, a, algo)
    was_running = not t.dhcsr() & (1 << 17)
    run, dbgcr = _flm_start(t, algo, layout)
    try:
        _flm_steps(run, flmlib.FNC_ERASE, [lambda s=s: run.erase_sector(s) for s, _n in sectors])
    finally:
        try:
            run.finish()
        except (flmlib.FlmError, MLinkError, OSError):
            pass
    if dbgcr is not None:
        t.write32(t.info.dbg_cr, dbgcr)
    blank = t.read(a.addr, a.len) == bytes((algo.empty,)) * a.len
    print("erased 0x%08X..0x%08X (%d sectors), blank: %s" % (a.addr, a.addr + a.len, len(sectors), blank))
    if was_running and not a.stay_halted:
        t.reset(halt=False)                 # its RAM held the algorithm, so start it from reset
        t.release()
        print("target reset and running")
    if not blank:
        raise MLinkError("erase check failed")


def cmd_flm_info(a):
    algo = flmlib.FlashAlgo.load(a.file)
    print("%-12s %s" % ("file", a.file))
    print(algo.describe(a.flm_stack))
    name = getattr(a, "target", None)
    info = None
    if name is not None:
        try:
            info = tg.find(name)
        except tg.TargetError as e:
            raise MLinkError(str(e))
    if getattr(a, "ram_size", None) is not None:
        info = tg.with_options(info or tg.generic(), ram_base=getattr(a, "ram_base", None), ram_size=a.ram_size)
    if info is not None:
        if not info.ram_size:
            print("%-12s RAM of %s not known (pass --ram-size)" % ("fit", info.name))
            return
        try:
            lay = flmlib.Layout(algo, info.ram_base, info.ram_size, a.flm_stack)
            print("%-12s fits the RAM of %s: %s" % ("fit", info.name, lay.describe()))
        except flmlib.FlmError as e:
            print("%-12s %s" % ("fit", e))


# -- parser ------------------------------------------------------------------------------------------------------

def _target_options(p, suppress):
    d = argparse.SUPPRESS if suppress else None
    g = p.add_argument_group("target")
    g.add_argument("--target", default=d, metavar="NAME",
                   help="part name from `mlink targets`, or cortex-m (default: found from the chip ID)")
    g.add_argument("--vmin", type=volts, default=d, metavar="V", help="target check: lowest VDD in volts")
    g.add_argument("--vmax", type=volts, default=d, metavar="V", help="target check: highest VDD in volts")
    g.add_argument("--family", type=byte, default=d, metavar="N", help="target check: family code, one of 0x01 0x04 0x11 0x12 0x13 0x16 (0x11 or "
                        "0x12 for a part outside the list)")
    g.add_argument("--ram-base", type=num, default=d, metavar="ADDR", help="RAM start (default 0x20000000)")
    g.add_argument("--ram-size", type=num, default=d, metavar="N", help="RAM size in bytes")


def _flm_options(p):
    p.add_argument("--flm", metavar="ALGO.FLM", help="use this CMSIS flash algorithm (from the part's device pack)")
    p.add_argument("--flm-stack", type=num, default=flmlib.DEFAULT_STACK, metavar="N",
                   help="stack for the flash algorithm in bytes (default %d)" % flmlib.DEFAULT_STACK)


def build_parser():
    ap = argparse.ArgumentParser(prog="mlink", description="Megawin M-Link SWD tool for Linux")
    ap.add_argument("--version", action="version", version="mlink " + __version__)
    ap.add_argument("-v", "--trace", action="store_true", help="print every packet")
    _target_options(ap, suppress=False)
    tgt = argparse.ArgumentParser(add_help=False)
    _target_options(tgt, suppress=True)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("info")
    sub.add_parser("targets", help="list the known targets (no probe needed)")
    sub.add_parser("connect", parents=[tgt])
    p = sub.add_parser("read32", parents=[tgt]); p.add_argument("addr", type=num); p.add_argument("n", type=num, nargs="?", default=1)
    p = sub.add_parser("write32", parents=[tgt]); p.add_argument("addr", type=num); p.add_argument("value", type=num)
    sub.add_parser("reg", parents=[tgt])
    sub.add_parser("halt", parents=[tgt])
    p = sub.add_parser("resume", parents=[tgt]); p.add_argument("--keep-debug", action="store_true",
                                                                help="leave C_DEBUGEN set (default: debug released)")
    p = sub.add_parser("reset", parents=[tgt]); p.add_argument("--halt", action="store_true"); p.add_argument("--hw", action="store_true")
    p = sub.add_parser("dump", parents=[tgt]); p.add_argument("file"); p.add_argument("addr", type=num); p.add_argument("len", type=num)
    p = sub.add_parser("flash", parents=[tgt]); p.add_argument("file")
    p.add_argument("--addr", type=num, default=None, help="where a .bin file goes (default: the flash start)")
    p.add_argument("--verify", action="store_true"); p.add_argument("--no-reset", action="store_true")
    p.add_argument("--page-size", type=num, default=None)
    p.add_argument("--dry-run", action="store_true", help="show what would be erased and changed, write nothing")
    _flm_options(p)
    p = sub.add_parser("erase", parents=[tgt]); p.add_argument("addr", type=num); p.add_argument("len", type=num)
    p.add_argument("--page-size", type=num, default=None); p.add_argument("--stay-halted", action="store_true")
    _flm_options(p)
    p = sub.add_parser("verify", parents=[tgt]); p.add_argument("file")
    p.add_argument("--addr", type=num, default=None, help="where a .bin file is compared (default: the flash start)")
    sub.add_parser("flashtest", parents=[tgt])
    p = sub.add_parser("flm-info", parents=[tgt], help="show a flash algorithm's description (no probe needed)")
    p.add_argument("file", metavar="ALGO.FLM")
    p.add_argument("--flm-stack", type=num, default=flmlib.DEFAULT_STACK, metavar="N",
                   help="stack size used for the RAM estimate (default %d)" % flmlib.DEFAULT_STACK)
    sub.add_parser("udev-rule", help="print a udev rule that lets users reach the probe without sudo")
    return ap


def run_command(ml, a):
    globals()["cmd_" + a.cmd.replace("-", "_")](ml, a)


def main(argv=None):
    global TRACE
    a = build_parser().parse_args(argv)
    TRACE = a.trace
    if a.cmd == "udev-rule":
        print(UDEV_RULE, end="")
        return
    ml = None
    try:
        if a.cmd == "targets":
            return cmd_targets(a)
        if a.cmd == "flm-info":
            return cmd_flm_info(a)
        ml = MLink()
        run_command(ml, a)
    except (MLinkError, flmlib.FlmError) as e:
        print("error: %s" % e, file=sys.stderr)
        sys.exit(2)
    except OSError as e:
        print("error: USB transfer failed: %s" % e, file=sys.stderr)
        sys.exit(2)
    finally:
        if ml is not None:
            ml.close()


if __name__ == "__main__":
    main()
