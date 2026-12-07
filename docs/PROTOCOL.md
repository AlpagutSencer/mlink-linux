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
| `01 0D` | target check: measures target VDD against a window and sets the chip family; must come first | byte 4 = Vmin in 0.1 V, byte 5 = Vmax in 0.1 V, byte 6 = family. MG32F003: `14 37 11` | status report |
| `01 01` | SWD line reset | none | none |
| `01 02` | JTAG-to-SWD switch sequence | none | none |
| `01 0F` | raw SWD write; the probe retries WAIT itself and does not report the ACK | arg1 = SWD request byte with parity, arg2 = 4, arg3 = data | none |
| `04 01` | raw SWD read; for an AP read the probe fetches RDBUFF itself and returns the AP value | arg1 = request byte, arg2 = 4 | 4 bytes, little endian. Seen: request `A5` -> `77 14 b1 0b` (IDCODE `0x0BB11477`) |
| `04 03` | memory read through the AHB-AP with the CSW the host set; do not cross a 1 KB boundary in one command | arg1 = address, arg2 = length | length bytes, 128 per GET_REPORT |
| `03 02` | memory write through the AHB-AP: one DRW write per 4 data bytes; at most 112 bytes; do not cross 1 KB | arg1 = address, arg2 = length, data at offset 16 | none |
| `01 0E` | release the SWD pins | none | none |
| `01 08` | pulse the probe's RST output; byte 4 bits 0..1 = 50 / 100 / 150 / 200 ms | byte 4 | none |
| `01 04` | end debug (allowed, but mlink does the same with memory writes) | none | none |

Halt, run, core registers and reset are done with the standard ARMv6-M debug registers (DHCSR, DCRSR, DCRDR,
DEMCR, AIRCR) through `04 03` / `03 02`, so no further probe commands are needed.

### Refused by mlink

| Cmd | Why |
|---|---|
| `01 09` | restarts the probe into its USB firmware-update boot loader (it then shows up as PID `0x030B`) |
| packets not starting `0x55` | the boot loader's own protocol |
| group 5 | probe-run programming and offline-image download; writes the probe's own storage |
| group 6 | offline image and in-circuit programming sequences |
| group 2 | in-circuit programming sequence |
| every other code | purpose not established |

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
6. Memory through `04 03` / `03 02` with SELECT bank 0.

Seen on an MG32F003F4U7:

| Item | Value |
|---|---|
| DP IDCODE | `0x0BB11477` (SW-DP of a Cortex-M0) |
| AP IDR / BASE / CSW | `0x04770021` (AHB-AP) / `0xE00FF003` / `0x03000052` |
| CPUID (`0xE000ED00`) | `0x410CC200` (Cortex-M0 r0p0) |
| DBG IDCODE (`0x40013400`) | `0x4C505F00` |
| FLASH OBR / WRPR, unprotected part | `0x03FFFC1C` / `0x0000FFFF` |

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

## 6. Speed

| Operation | Time |
|---|---|
| Read 16 KB of flash | 0.3 s |
| Erase + program + verify 1 KB | 0.2 s |
| Program 1 KB | 0.15 s |
