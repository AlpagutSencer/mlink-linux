# M-Link USB protocol

What `mlink` sends to the probe and what comes back. Worked out by studying how the vendor's Windows driver
talks to the probe, then confirmed command by command on a real probe (firmware 1.24.00.00) and an
MG32F003F4U7. Values marked "seen" are replies from that hardware.

## 1. USB transport

The probe is a HID device, VID `0x0E6A`, PID `0x0325` (PID `0x0331` is the same probe with a virtual COM port;
interface 0 is the HID interface).

| What | How |
|---|---|
| Command out | SET_REPORT (feature, report ID 0): bmRequestType `0x21`, bRequest `0x09`, wValue `0x0300`, wIndex 0, 128 bytes |
| Data in | GET_REPORT (feature): `0xA1`, `0x01`, `0x0300`, wIndex 0, wLength 128, repeated until the asked length is in; the probe answers with only as many bytes as asked for |
| Status in | 64-byte input report on interrupt IN endpoint `0x81`, only after the target-check command |
| Interrupt OUT | not used |
| String descriptor 16 | firmware build string |
| Device descriptor `bcdDevice` | firmware version: `0x0124` = 1.24. `mlink` reads it from sysfs (no transfer) before the first target check; see [TARGETS.md](TARGETS.md#family-codes-and-the-probe-firmware) |

A command that returns data is executed only when the host's GET_REPORT arrives. A GET_REPORT with no command
pending is never answered (it times out), and every data-returning command must be followed by its GET_REPORTs.
This is why generic HID or CMSIS-DAP tools get nothing from the probe.

## 2. Packet layout

Every command is one 128-byte feature report:

| Offset | Size | Meaning |
|---|---|---|
| 0 | 1 | `0x55`; anything else is dropped |
| 1 | 1 | tag, chosen by the host; echoed in the status report |
| 2 | 1 | group (1 to 6) |
| 3 | 1 | command within the group |
| 4 | 4 | argument 1, little endian (address, SWD request byte, ...) |
| 8 | 4 | argument 2, little endian (length) |
| 12 | 4 | argument 3 (SWD write data) |
| 16 | 112 | data (memory write) |

Status report (64 bytes):

| Offset | Meaning |
|---|---|
| 0 | tag echoed |
| 1 | 0 |
| 2..3 | status, little endian: 0 ok, 1 checksum mismatch, 2 target voltage out of range, 3 target does not answer |
| 4..5 | target VDD in mV, little endian |
| 6..7 | second voltage reading in mV |

Seen: `55 03 01 0d 14 37 11 00 ...` answered with `03 00 00 00 f3 0b fa 0c ...`: tag 3, status 0, VDD 3059 mV,
second reading 3322 mV.

## 3. Commands

### Used by mlink (the allow-list)

| Cmd | Purpose | Arguments | Reply |
|---|---|---|---|
| `04 0A` | probe information | arg1 0, arg2 8 | 8 bytes: firmware version (`01 24 00 00` = 1.24.00.00); byte 4 bits 0..2 = hardware type; byte 6 bit 0 = offline-image flag; byte 7 = 1 in application mode. Seen: `01 24 00 00 0d 00 01 01` |
| `01 0D` | target check: measures target VDD against a window and sets the chip family; must come first. With family codes other than `0x11`, `0x12`, `0x13`, `0x16` it also drives RST and may send a key sequence (see [TARGETS.md](TARGETS.md#family-codes-and-the-probe-firmware)); `mlink` sends only the six codes firmware 1.24 knows | byte 4 = Vmin in 0.1 V, byte 5 = Vmax in 0.1 V, byte 6 = family. MG32F003: `14 37 11` | status report |
| `01 01` | SWD line reset; with the family codes that drive RST it drives RST and waits 2 ms first | none | none |
| `01 02` | JTAG-to-SWD switch sequence | none | none |
| `01 0F` | raw SWD write; the probe retries WAIT itself and does not report the ACK | arg1 = SWD request byte with parity, arg2 = 4, arg3 = data | none |
| `04 01` | raw SWD read; for an AP read the probe fetches RDBUFF itself and returns the AP value | arg1 = request byte, arg2 = 4 | 4 bytes, little endian. Seen: request `A5` -> `77 14 b1 0b` (IDCODE `0x0BB11477`) |
| `04 03` | memory read through the AHB-AP with the CSW the host set; do not cross a 1 KB boundary in one command. Afterwards the probe lets go of RST if it was driving it | arg1 = address, arg2 = length | length bytes, 128 per GET_REPORT |
| `03 02` | memory write through the AHB-AP: one DRW write per 4 data bytes; at most 112 bytes; do not cross 1 KB | arg1 = address, arg2 = length, data at offset 16 | none |
| `01 0E` | release the SWD pins (and RST) | none | none |
| `01 08` | pulse the probe's RST output; byte 4 bits 0..1 = 50 / 100 / 150 / 200 ms | byte 4 | none |
| `01 04` | end debug: DHCSR = `0xA05F0000`, DEMCR = 0, DP CTRL/STAT = 0 (debug power-down request), then the pins are released (not for family `0x13`). Allowed, but not sent by `mlink`, see section 6 | none | none |

Halt, run, core registers and reset are done with the standard ARMv6-M debug registers (DHCSR, DCRSR, DCRDR,
DEMCR, AIRCR) through `04 03` / `03 02`, so no further probe commands are needed.

### Understood, not used by mlink

Read from the probe firmware and the vendor's driver; never sent to a real probe. They are not on the allow-list:
`mlink` gets the same effect with memory accesses.

| Cmd | What the probe does |
|---|---|
| `01 05` | halt: DHCSR = `0xA05F0003`, then waits (1 ms steps, no time-out) until DHCSR shows S_REGRDY or S_HALT |
| `01 06` | single step: DHCSR = `0xA05F000B`, then `0xA05F000D` (interrupts masked during the step), wait as above, then `0xA05F0003` |
| `01 07` | run: DHCSR = `0xA05F0001` |
| `03 01` | core register write: arg2 = byte count, 8 bytes per register at offset 16 (value, u32; register number at +4; 1 at +6 = write). For each: DCRDR = value, DCRSR = number with REGWnR, then up to 800 DHCSR reads until S_REGRDY or S_HALT; a time-out is not reported. Registers are reached through the AP's banked data registers (TAR = DHCSR) |
| `04 02` | core register read: DCRSR = arg1, wait as above, read DCRDR; arg2 / 4 registers from arg1 on |
| `01 12` | a chip-specific reset for MG32F02 parts: connect and halt, DEMCR = VC_CORERESET, key `0xA217` to `0x4C00000C` and a write to `0x4C000014`, SYSRESETREQ, 40 ms, connect and halt again. The vendor's driver sends it at the end of a session for one MG32F02 part |

### Refused by mlink

| Cmd | Why |
|---|---|
| `01 09` | restarts the probe into its USB firmware-update boot loader (it then shows up as PID `0x030B`) |
| packets not starting `0x55` | the boot loader's own protocol |
| group 5 | probe-run programming and offline-image download; writes the probe's own storage |
| group 6 | offline image and in-circuit programming sequences |
| group 2 | in-circuit programming sequence |
| every other code | not on the allow-list: purpose not established, or not needed (above) |

These are refused in `MLink.command()` before anything is sent.

## 4. SWD on top of the probe

Request byte = `0x81 | APnDP<<1 | RnW<<2 | A2<<3 | A3<<4 | parity<<5`, parity over APnDP, RnW, A2, A3.
Examples: DP IDCODE read `A5`, DP ABORT write `81`, DP SELECT write `B1`, DP CTRL/STAT write `A9` / read `8D`,
AP CSW read `87` / write `A3`, AP DRW read `9F`.

Connect sequence:

1. `01 0D` with the voltage window and family; status must be 0.
2. `01 01`, `01 02`, `01 01`.
3. `04 01` with `A5`: DP IDCODE.
4. DP ABORT = `0x1E`, SELECT = 0, CTRL/STAT = `0x50000000`; poll CTRL/STAT until bits 31 and 29 are set;
   CTRL/STAT = `0x50000F00`; ABORT = `0x1E`.
5. AP IDR (bank `0xF`, register `0xC`), BASE, CSW; CSW = `(csw & ~0x37) | 0x12` for 32-bit access with single
   increment.
6. With the family codes that make the probe drive RST (`0x01`, `0x04`): a read of CPUID (`0xE000ED00`), after
   which the probe lets go of RST. The vendor's driver also reads CPUID first. Not done for the other codes, so
   the MG32F003 sequence is that of 0.1.0.
7. Memory through `04 03` / `03 02` with SELECT bank 0.

The vendor's driver connects the same way (steps 1 to 5, the same values), then always halts the core, sets
DEMCR.TRCENA, turns the breakpoint unit off and clears the watchpoint functions. `mlink` changes the core state
only when a command asks for it.

Seen on an MG32F003F4U7:

| Item | Value |
|---|---|
| DP IDCODE | `0x0BB11477` (SW-DP of a Cortex-M0) |
| AP IDR / BASE / CSW | `0x04770021` (AHB-AP) / `0xE00FF003` / `0x03000052` |
| CPUID (`0xE000ED00`) | `0x410CC200` (Cortex-M0 r0p0) |
| DBG IDCODE (`0x40013400`) | `0x4C505F00` |
| FLASH OBR / WRPR, unprotected part | `0x03FFFC1C` / `0x0000FFFF` |

For other parts the target check takes their own window and family code, and the part is found from a chip-ID
register read after connecting; see [TARGETS.md](TARGETS.md). Reading an ID register that a chip does not have
ends in a bus fault: STICKYERR is set in CTRL/STAT, cleared with ABORT = `0x1E`, and the next register is tried.

## 5. MG32F003 flash

The flash controller is at `0x40022000`: KEYR +0x04, SR +0x0C (BSY bit 0, PGERR 2, WRPRTERR 4, EOP 5),
CR +0x10 (PG bit 0, PER 1, STRT 6, LOCK 7), AR +0x14, OBR +0x1C, WRPR +0x20. Unlock keys `0x45670123`,
`0xCDEF89AB`. The core is halted, and bit 8 of DBG_CR (`0x40013404`, watchdog stopped while halted) is set
during erase and program, then DBG_CR is put back.

- **Page size: 1024 bytes.** Measured by `flashtest`: marks programmed at falling distances from the end of the
  flash; one page erase at the last half word cleared exactly the marks in the last 1 KB.
- **Page erase:** CR = PER; AR = address; CR = PER | STRT; poll SR.BSY; CR = 0; check PGERR / WRPRTERR.
- **Program:** CR = PG; CSW size = half word; `03 02` with one DRW write per half word (TAR auto-increments by
  2); up to 28 half words per packet; poll SR.BSY and check SR after each packet; CR = 0; check DP CTRL/STAT
  for sticky errors at the end. The probe's own WAIT retry covers the bus stall while a half word programs.
- **Half-word lane quirk:** the half word must be on both 16-bit halves of DRW (`value * 0x00010001`). The
  debug-port specification puts a half word on the half that address bit 1 selects, but this flash controller
  always takes the lower 16 bits: a half word at an address with bit 1 set, sent on the upper half only, was
  programmed as `0x0000`. Code running on the chip never sees this, because the core copies sub-word store data
  onto all byte lanes.
- **Lock:** CR = LOCK after every operation.
- **Never touched:** the option-byte key register (+0x08), the option bytes (`0x1FFFF800`) and read protection.

## 6. Core registers

Everything here is a 32-bit memory access through `04 03` / `03 02` to the ARMv6-M / ARMv7-M debug registers;
no other probe command is involved.

| Register | Address | Use |
|---|---|---|
| DHCSR | `0xE000EDF0` | write `0xA05F0003` halt, `0xA05F0001` run with debug on, `0xA05F0000` debug off; read: S_REGRDY bit 16, S_HALT 17, S_LOCKUP 19, S_RESET_ST 25 |
| DCRSR | `0xE000EDF4` | register select (bits 0..6) and REGWnR (bit 16, 1 = write) |
| DCRDR | `0xE000EDF8` | register value |
| DEMCR | `0xE000EDFC` | VC_CORERESET (bit 0): halt on reset; VC_HARDERR (bit 10): halt on a HardFault |
| DFSR | `0xE000ED30` | why the core halted: HALTED 0, BKPT 1, VCATCH 3; write 1s to clear |
| AIRCR | `0xE000ED0C` | `0x05FA0004` = SYSRESETREQ |

Register numbers (DCRSR bits 0..6): 0-12 r0-r12, 13 sp, 14 lr, 15 pc (the address the core resumes at), 16 xPSR,
17 MSP, 18 PSP, 20 CONTROL / PRIMASK.

- **Read** (`mlink reg`; seen on the MG32F003F4U7): DCRSR = n; poll DHCSR until S_REGRDY; read DCRDR.
- **Write** (used only by the flash-algorithm loader; so far run on the simulator only): the core must be
  halted; DCRDR = value; DCRSR = `0x10000 | n`; poll DHCSR until S_REGRDY (time-out 0.5 s).
- **Reset and halt:** DHCSR = `0xA05F0001`; DEMCR |= VC_CORERESET; AIRCR = `0x05FA0004` (the write may not be
  acknowledged); ABORT = `0x1E`; poll DHCSR until S_HALT; DEMCR &= ~VC_CORERESET.
- **End of a command:** a command that lets the core run writes DHCSR = `0xA05F0000` (halting debug off), then
  `01 0E` releases the pins when the probe is closed.

Compared with the vendor's driver (read from its code, not measured):

| Step | Vendor's driver | mlink |
|---|---|---|
| Halt / run / step | `0xA05F0003` / `0xA05F0001` / `0xA05F000B` then `0xA05F000D` | the same values (no step command) |
| Register write | DCRDR, then DCRSR with REGWnR, then wait for S_REGRDY (the probe also accepts S_HALT) | the same order; waits for S_REGRDY only |
| Reset | DEMCR = VC_CORERESET, then SYSRESETREQ (or VECTRESET, or for MG32F02 a chip register write first, by option); waits up to 300 ms for S_RESET_ST to clear, then up to 50 ms for S_HALT | SYSRESETREQ, 50 ms, then up to 1 s for S_HALT |
| End of session | `01 0E`; DHCSR = `0xA05F0000`, DEMCR = 0; `01 04` (debug power-down request) | DHCSR = `0xA05F0000` where the command lets the core run, then `01 0E`. DEMCR and the debug power-up request are left as they are, as in 0.1.0: the target's debug domain stays powered until its next power cycle |

## 7. Running a CMSIS flash algorithm (`--flm`)

**Run on the simulator only** (`tests/sim.py`, with the test algorithm in `tests/flm`). None of this section has
been run on a real chip yet.

A `.FLM` file is an ELF file for the target's own CPU, built position independent:

| Section | Content |
|---|---|
| `PrgCode` | code and constants, linked at address 0 |
| `PrgData` | initialised data, then zero-initialised data (that part may be a separate `NOBITS` section of the same name); reached through r9 |
| `DevDscr` | the `FlashDevice` structure, not loaded into the target |

`FlashDevice` (little endian): `+0` version (u16), `+2` device name (128 bytes), `+130` type (u16, 1 = on-chip
flash), `+132` device address, `+136` device size, `+140` programming page size, `+144` reserved, `+148` erased
value (u8), `+152` page program time-out in ms, `+156` sector erase time-out in ms, `+160` sector table: pairs
(sector size, offset from the device address), each size used up to the next pair's offset, ended by
`0xFFFFFFFF, 0xFFFFFFFF`.

Functions, found by symbol name: `Init(adr, clk, fnc)`, `UnInit(fnc)`, `EraseSector(adr)`,
`ProgramPage(adr, sz, buf)`, and optionally `EraseChip()`, `Verify(adr, sz, buf)`, `BlankCheck(adr, sz, pat)`.
`fnc` is 1 for erase, 2 for program, 3 for verify. They return 0 for success (`Verify` returns `adr + sz`).
`mlink` calls only `Init`, `UnInit`, `EraseSector` and `ProgramPage`; `EraseChip` is never called, and
`--verify` reads the flash back through the debug port.

**RAM layout**, from the RAM base:

```
+0     BKPT #0, BKPT #0        (0xBE00 0xBE00) every call returns here
+4     PrgCode + PrgData       the static base (r9) is where PrgData starts
       page buffer             page-size bytes
       stack                   256 bytes by default (--flm-stack), sp = its top, 8-byte aligned
```

If the file has a `STACK_SIZE` symbol, its value is the stack the algorithm needs: the stack is made at least that
large.

Before anything is written, the total is compared with the target's RAM; if it does not fit, the command stops
and says how many bytes each part needs. The MG32F003F4U7 has 2 KB; the test algorithm needs 1672 bytes there
(4 + 388 + 1024 + 256). `mlink flm-info ALGO.FLM --target NAME` shows the same calculation without a probe.

**Sequence for `mlink flash FILE --flm ALGO.FLM`:**

1. Connect and find the part (or take `--target`); the RAM size must be known.
2. On the MG32F003F4U7: read OBR and stop if read protection is set.
3. Reset and halt (as in section 6), so the algorithm starts from a core in reset state. Where the part has the
   "watchdog stopped while halted" bit (DBG_CR on the MG32F003F4U7), set it.
4. Write the BKPT header and the code + data image to RAM and read them back. DEMCR |= VC_HARDERR, so a fault
   in the algorithm halts the core instead of locking it up.
5. Each call: r0..r3 = arguments, r9 = static base, sp = stack top, lr = RAM base + 1 (the BKPT, Thumb),
   pc = function, xPSR = `0x01000000` (Thumb bit), all through DCRDR / DCRSR; DFSR = `0x1F`; DHCSR =
   `0xA05F0001`. Then poll DHCSR until S_HALT. The time-out is the one in the file for `EraseSector` and
   `ProgramPage`, 3000 ms for `Init` and `UnInit` (as in the vendor's driver), plus 0.5 s for the USB round trips. On a time-out or lock-up
   the core is halted and pc is reported. When the core halts, pc must be the RAM base (the BKPT); anything else
   is reported with DFSR (VCATCH = a fault). The result is r0.
6. `Init(device address, 0, 1)`, `EraseSector` for every sector the image touches, `UnInit(1)`;
   `Init(device address, 0, 2)`, `ProgramPage` for every page the image touches (filled with the erased value
   outside the image; a page holding only the erased value is skipped), `UnInit(2)`. If a function returns an
   error, `UnInit` is still called before stopping. The `clk` argument is 0.
7. DEMCR and DBG_CR are put back; `--verify` reads the image back; then reset and release (or, with
   `--no-reset`, the core stays halted).

`mlink erase ADDR LEN --flm ALGO.FLM` runs `Init(1)`, `EraseSector` for whole sectors only, `UnInit(1)`, checks
that the range reads as the erased value, and resets the target if it was running before (its RAM held the
algorithm, so it cannot simply resume).

Algorithms for option bytes or system memory (device name containing "option", or a device range inside
`0x1FFF0000..0x1FFFFFFF`) and algorithms for external memory (type other than 1) are refused.

**The vendor's driver** (read from its code, not measured) runs algorithms the same way: the same registers for
a call, `Init` / `UnInit` around each of erase, program and verify with `fnc` 1 / 2 / 3, the stop on a BKPT
(its own two-byte header, or the file's `BreakPoint` symbol), and the result in r0. Differences: it puts the stack
at the top of RAM (`STACK_SIZE`, else 64 bytes); passes a value from the project settings (the clock) as `clk`;
checks each sector with `BlankCheck` first and erases only sectors that are not blank; gives `EraseChip` the
erase time-out times the number of sectors; verifies with the file's `Verify`, or a CRC-32 (polynomial
`0x04C11DB7`, start `0xFFFFFFFF`, no final inversion) computed on the target, before reading back; and does not
check pc, DFSR or lock-up when a call ends (only S_HALT, and a time-out). `mlink` passes 0 as `clk`.

## 8. Speed

| Operation | Time |
|---|---|
| Read 16 KB of flash | 0.3 s |
| Erase + program + verify 1 KB | 0.2 s |
| Program 1 KB | 0.15 s |
