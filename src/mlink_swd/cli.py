#!/usr/bin/env python3
"""mlink - Megawin M-Link (USB 0e6a:0325) as an SWD probe on Linux, for the MG32F003.

Talks to the probe through usbfs (/dev/bus/usb/BBB/DDD) with plain ioctl calls: standard library only.
Needs access to the probe's USB node: install the udev rule (see README) or run as root.

The command set and the packet layout are described in docs/PROTOCOL.md. Only the commands listed in ALLOWED
can be sent; the probe's firmware-update, boot-loader, offline-image and probe-run programming commands are
refused by MLink.command().

Commands:
  info                         probe firmware / hardware info
  connect                      target voltage check, SWD connect, IDCODE, CPUID, chip ID
  read32 ADDR [N]              read N words
  write32 ADDR VALUE           write one word (RAM, peripheral or debug registers)
  reg                          halt state and core registers (core must be halted)
  halt | resume | reset [--halt] [--hw]
  dump FILE ADDR LEN           save memory to a binary file
  flash FILE [--addr A] [--verify] [--no-reset]  erase + program (+ verify) flash (.bin or .hex), then reset
  flash FILE --dry-run         show the pages that would be erased and the bytes that would change
  erase ADDR LEN               erase whole pages (1 KB) of flash
  verify FILE [--addr A]       compare flash with a file
  flashtest                    erase / program / verify / restore test on the last flash page (blank only)
  udev-rule                    print a udev rule for access without sudo
"""

import argparse
import ctypes
import errno
import fcntl
import glob
import os
import struct
import sys
import time

from . import __version__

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
            fcntl.ioctl(self.fd, USBDEVFS_GETDRIVER, drv)
            name = drv.driver.decode(errors="replace")
        except OSError as e:
            if e.errno != errno.ENODATA:
                raise
            name = None
        if name and name != "usbfs":
            trace("detaching kernel driver %s from interface %d" % (name, ifno))
            cmd = _UsbIoctl(ifno=ifno, ioctl_code=USBDEVFS_DISCONNECT, data=None)
            fcntl.ioctl(self.fd, USBDEVFS_IOCTL, cmd)
            self.detached = True
        fcntl.ioctl(self.fd, USBDEVFS_CLAIMINTERFACE, ctypes.c_uint(ifno))

    def close(self):
        if self.fd is None:
            return
        try:
            fcntl.ioctl(self.fd, USBDEVFS_RELEASEINTERFACE, ctypes.c_uint(self.ifno))
        except OSError:
            pass
        if self.detached:
            try:
                cmd = _UsbIoctl(ifno=self.ifno, ioctl_code=USBDEVFS_CONNECT, data=None)
                fcntl.ioctl(self.fd, USBDEVFS_IOCTL, cmd)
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
        n = fcntl.ioctl(self.fd, USBDEVFS_CONTROL, ct)
        return buf.raw[:n]

    def read_ep(self, ep, length, timeout_ms=2000):
        buf = ctypes.create_string_buffer(length)
        bt = _BulkTransfer(ep, length, timeout_ms, ctypes.addressof(buf))
        n = fcntl.ioctl(self.fd, USBDEVFS_BULK, bt)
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

    def target_check(self, vmin, vmax, family):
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

def swd_request(apndp, rnw, addr):
    a2, a3 = (addr >> 2) & 1, (addr >> 3) & 1
    par = (apndp + rnw + a2 + a3) & 1
    return 0x81 | (apndp << 1) | (rnw << 2) | (a2 << 3) | (a3 << 4) | (par << 5)


DP_IDCODE, DP_ABORT, DP_CTRLSTAT, DP_SELECT, DP_RDBUFF = 0x0, 0x0, 0x4, 0x8, 0xC
AP_CSW, AP_TAR, AP_DRW, AP_BASE, AP_IDR = 0x00, 0x04, 0x0C, 0xF8, 0xFC
CSW_SIZE = {1: 0, 2: 1, 4: 2}

DHCSR, DCRSR, DCRDR, DEMCR, AIRCR, CPUID = 0xE000EDF0, 0xE000EDF4, 0xE000EDF8, 0xE000EDFC, 0xE000ED0C, 0xE000ED00
DBGKEY = 0xA05F0000

# MG32F003 memory map
FLASH_BASE = 0x08000000
FLASH_SIZE = 0x4000
RAM_BASE, RAM_SIZE = 0x20000000, 0x800
FLASH_R = 0x40022000
F_KEYR, F_SR, F_CR, F_AR, F_OBR, F_WRPR = 0x04, 0x0C, 0x10, 0x14, 0x1C, 0x20
KEY1, KEY2 = 0x45670123, 0xCDEF89AB
SR_BSY, SR_PGERR, SR_WRPRTERR, SR_EOP = 0x01, 0x04, 0x10, 0x20
CR_PG, CR_PER, CR_STRT, CR_LOCK = 0x01, 0x02, 0x40, 0x80
DBG_IDCODE, DBG_CR = 0x40013400, 0x40013404
DBG_CR_IWDG_STOP = 1 << 8
UID_BASE = 0x1FFFF7E8
# MG32F003F4U7: VDD window 2.0..5.5 V, family code 0x11 (what the vendor driver sends for this part)
MG32F003_VMIN, MG32F003_VMAX, MG32F003_FAMILY = 0x14, 0x37, 0x11
# Flash page size: measured on a real MG32F003F4U7 with `flashtest` (see docs/PROTOCOL.md).
PAGE_SIZE = 1024


class Target:
    def __init__(self, ml):
        self.ml = ml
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
        st, mv1, mv2, raw = self.ml.target_check(MG32F003_VMIN, MG32F003_VMAX, MG32F003_FAMILY)
        if verbose:
            print("target check: status %d, VDD %d mV (%d mV)" % (st, mv1, mv2))
        if st == 2:
            raise MLinkError("target voltage %d mV out of 2.0..5.5 V: is the target powered and VCC wired to the probe?"
                             % mv1)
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


# --------------------------------------------------------------------------------------------------------------
# MG32F003 flash (controller at 0x40022000, half-word programming)
# --------------------------------------------------------------------------------------------------------------

class Flash:
    def __init__(self, t, page_size):
        self.t = t
        self.page = page_size

    def reg(self, off):
        return self.t.read32(FLASH_R + off)

    def setreg(self, off, v):
        self.t.write32(FLASH_R + off, v)

    def check_target(self):
        obr = self.reg(F_OBR)
        if obr & 0x2:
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
        if not (FLASH_BASE <= addr < FLASH_BASE + FLASH_SIZE) or addr % self.page:
            raise MLinkError("bad page address 0x%08X" % addr)
        self.erase_at(addr)

    def erase_at(self, addr):
        """Page erase of the page holding addr (PER, AR, STRT)."""
        if not (FLASH_BASE <= addr < FLASH_BASE + FLASH_SIZE):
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
        if not (FLASH_BASE <= addr and addr + len(data) <= FLASH_BASE + FLASH_SIZE) or addr & 1:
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
    return base, open(path, "rb").read()


# --------------------------------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------------------------------

def num(s):
    return int(s, 0)


def cmd_info(ml, a):
    r = ml.probe_info()
    ver = "%d.%02x.%02x.%02x" % (r[0], r[1], r[2], r[3])
    print("probe        Megawin M-Link, USB %04x:%04x" % (VID, ml.pid))
    print("firmware     %s   (tested with 1.24.00.00)" % ver)
    print("hardware     type %d (raw 0x%02x)%s" % (r[4] & 7, r[4], "" if r[4] & 7 in (5, 6) else "  [untested hardware type]"))
    print("offline      %s (byte 6 = 0x%02x)" % ("image present" if r[6] & 1 else "none", r[6]))
    print("mode byte    0x%02x %s" % (r[7], "(application)" if r[7] == 1 else ""))
    print("raw          %s" % r.hex(" "))
    for i, label in ((1, "manufacturer"), (2, "product"), (16, "string 16")):
        s = ml.string(i)
        if s is not None:
            print("%-12s %s" % (label, s))


def cmd_connect(ml, a):
    t = Target(ml)
    t.connect()
    cpuid = t.read32(CPUID)
    print("CPUID      0x%08X  (%s)" % (cpuid, "Cortex-M0" if cpuid & 0xFFF0 == 0xC200 else "?"))
    print("DBG IDCODE 0x%08X" % t.read32(DBG_IDCODE))
    uid = t.read(UID_BASE, 12)
    print("UID        %s" % uid.hex(" "))
    d = t.dhcsr()
    print("DHCSR      0x%08X  (%s)" % (d, "halted" if d & (1 << 17) else "running"))
    obr = t.read32(FLASH_R + F_OBR)
    print("FLASH OBR  0x%08X  WRPR 0x%08X  (read protection %s)" % (obr, t.read32(FLASH_R + F_WRPR),
                                                                    "ON" if obr & 2 else "off"))
    return t


def cmd_read32(ml, a):
    t = Target(ml)
    t.connect(verbose=False)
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
    ok = (RAM_BASE <= a.addr < RAM_BASE + RAM_SIZE or
          (0x40000000 <= a.addr < 0x60000000 and not FLASH_R <= a.addr < FLASH_R + 0x400) or
          a.addr >= 0xE0000000)
    if not ok:
        raise MLinkError("refused: write32 writes RAM, peripherals (not the flash controller) and debug registers")
    t = Target(ml)
    t.connect(verbose=False)
    t.write32(a.addr, a.value)
    print("%08X <- %08X, reads back %08X" % (a.addr, a.value, t.read32(a.addr)))


REGNAMES = ["r0", "r1", "r2", "r3", "r4", "r5", "r6", "r7", "r8", "r9", "r10", "r11", "r12", "sp", "lr", "pc",
            "xpsr", "msp", "psp"]


def cmd_reg(ml, a):
    t = Target(ml)
    t.connect(verbose=False)
    d = t.dhcsr()
    if not d & (1 << 17):
        print("core is running (DHCSR 0x%08X); halt it first" % d)
        return
    for i, nm in enumerate(REGNAMES):
        print("%-5s %08X" % (nm, t.read_reg(i)))
    v = t.read_reg(20)
    print("primask %d control %d" % (v & 1, (v >> 24) & 3))


def cmd_halt(ml, a):
    t = Target(ml)
    t.connect(verbose=False)
    t.halt()
    print("halted, pc %08X" % t.read_reg(15))


def cmd_resume(ml, a):
    t = Target(ml)
    t.connect(verbose=False)
    if a.keep_debug:
        t.resume()
    else:
        t.release()
    print("running (DHCSR 0x%08X)" % t.dhcsr())


def cmd_reset(ml, a):
    t = Target(ml)
    t.connect(verbose=False)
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
    t = Target(ml)
    t.connect(verbose=False)
    t0 = time.time()
    data = t.read(a.addr, a.len)
    open(a.file, "wb").write(data)
    print("%d bytes from 0x%08X to %s in %.1f s" % (len(data), a.addr, a.file, time.time() - t0))


def _need_page():
    page = PAGE_SIZE
    if page is None:
        raise MLinkError("flash page size not established yet (run flashtest on a blank last page, or pass "
                         "--page-size)")
    return page


def cmd_flash(ml, a):
    page = a.page_size or _need_page()
    addr, img = load_image(a.file, a.addr)
    if not (FLASH_BASE <= addr and addr + len(img) <= FLASH_BASE + FLASH_SIZE):
        raise MLinkError("image 0x%08X..0x%08X is outside the flash" % (addr, addr + len(img)))
    first = addr - (addr % page)
    last = addr + len(img)
    t = Target(ml)
    t.connect(verbose=False)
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
    dbgcr = t.read32(DBG_CR)
    t.halt()
    t.write32(DBG_CR, dbgcr | DBG_CR_IWDG_STOP)          # keep the independent watchdog still while halted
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
        back = t.read(addr & ~3, (len(img) + (addr & 3) + 3) & ~3)[addr & 3:][:len(img)]
        bad = [i for i in range(len(img)) if back[i] != img[i]]
        if bad:
            raise MLinkError("verify failed: %d bytes differ, first at 0x%08X" % (len(bad), addr + bad[0]))
        print("verify ok")
    t.write32(DBG_CR, dbgcr)
    if a.no_reset:
        print("core left halted (run `mlink reset` to start the new code)")
    else:
        t.reset(halt=False)
        t.release()
        print("target reset and running")


def cmd_erase(ml, a):
    page = a.page_size or _need_page()
    if a.addr % page or a.len % page or a.len <= 0 or not (
            FLASH_BASE <= a.addr and a.addr + a.len <= FLASH_BASE + FLASH_SIZE):
        raise MLinkError("erase needs whole %d-byte pages inside 0x%08X..0x%08X" %
                         (page, FLASH_BASE, FLASH_BASE + FLASH_SIZE))
    t = Target(ml)
    t.connect(verbose=False)
    was_running = not t.dhcsr() & (1 << 17)
    dbgcr = t.read32(DBG_CR)
    t.halt()
    t.write32(DBG_CR, dbgcr | DBG_CR_IWDG_STOP)
    f = Flash(t, page)
    f.check_target()
    f.unlock()
    try:
        for p in range(a.addr, a.addr + a.len, page):
            f.erase_page(p)
    finally:
        f.lock()
        t.write32(DBG_CR, dbgcr)
    blank = t.read(a.addr, a.len) == b"\xff" * a.len
    print("erased 0x%08X..0x%08X (%d pages), blank: %s" % (a.addr, a.addr + a.len, a.len // page, blank))
    if was_running and not a.stay_halted:
        t.resume()
        t.release()
        print("core running again")
    if not blank:
        raise MLinkError("erase check failed")


def cmd_verify(ml, a):
    addr, img = load_image(a.file, a.addr)
    t = Target(ml)
    t.connect(verbose=False)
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
    t = Target(ml)
    t.connect(verbose=False)
    region = FLASH_BASE + FLASH_SIZE - FLASHTEST_SPAN
    blank = b"\xff" * FLASHTEST_SPAN
    # The test erases inside the last 2 KB. Ask for the last 4 KB blank so that even a 4 KB page (the
    # write-protection granule of this part) holds nothing but erased flash.
    if t.read(FLASH_BASE + FLASH_SIZE - 0x1000, 0x1000) != b"\xff" * 0x1000:
        raise MLinkError("last 4 KB (0x%08X..) are not blank: test not run" % (FLASH_BASE + FLASH_SIZE - 0x1000))
    was_running = not t.dhcsr() & (1 << 17)
    dbgcr = t.read32(DBG_CR)
    t.halt()
    t.write32(DBG_CR, dbgcr | DBG_CR_IWDG_STOP)
    try:
        page = _flashtest(t, region, blank)
    finally:
        t.write32(DBG_CR, dbgcr)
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


def main():
    global TRACE
    ap = argparse.ArgumentParser(prog="mlink", description="Megawin M-Link SWD tool for Linux (MG32F003)")
    ap.add_argument("--version", action="version", version="mlink " + __version__)
    ap.add_argument("-v", "--trace", action="store_true", help="print every packet")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("info")
    sub.add_parser("connect")
    p = sub.add_parser("read32"); p.add_argument("addr", type=num); p.add_argument("n", type=num, nargs="?", default=1)
    p = sub.add_parser("write32"); p.add_argument("addr", type=num); p.add_argument("value", type=num)
    sub.add_parser("reg")
    sub.add_parser("halt")
    p = sub.add_parser("resume"); p.add_argument("--keep-debug", action="store_true",
                                                 help="leave C_DEBUGEN set (default: debug released)")
    p = sub.add_parser("reset"); p.add_argument("--halt", action="store_true"); p.add_argument("--hw", action="store_true")
    p = sub.add_parser("dump"); p.add_argument("file"); p.add_argument("addr", type=num); p.add_argument("len", type=num)
    p = sub.add_parser("flash"); p.add_argument("file"); p.add_argument("--addr", type=num, default=FLASH_BASE)
    p.add_argument("--verify", action="store_true"); p.add_argument("--no-reset", action="store_true")
    p.add_argument("--page-size", type=num, default=None)
    p.add_argument("--dry-run", action="store_true", help="show what would be erased and changed, write nothing")
    p = sub.add_parser("erase"); p.add_argument("addr", type=num); p.add_argument("len", type=num)
    p.add_argument("--page-size", type=num, default=None); p.add_argument("--stay-halted", action="store_true")
    p = sub.add_parser("verify"); p.add_argument("file"); p.add_argument("--addr", type=num, default=FLASH_BASE)
    sub.add_parser("flashtest")
    sub.add_parser("udev-rule", help="print a udev rule that lets users reach the probe without sudo")
    a = ap.parse_args()
    TRACE = a.trace
    if a.cmd == "udev-rule":
        print(UDEV_RULE, end="")
        return
    ml = None
    try:
        ml = MLink()
        globals()["cmd_" + a.cmd](ml, a)
    except MLinkError as e:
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
