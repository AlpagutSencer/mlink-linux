# Targets

**Only the MG32F003F4U7 has been tested with this tool on real hardware.** Every other entry below was read from
the device list of the vendor's Windows driver package and has never been connected to `mlink`. Treat its values
as a starting point, not as a promise; reports from real chips are welcome.

`mlink targets` prints the same list.

## How a target is chosen

**`--target NAME`** names the part (any case; a unique prefix is enough, e.g. `--target MDF121`). The probe's
target check is sent with that part's voltage window and family code, and nothing is read to identify the chip.
`mlink connect` still reads the chip-ID register and prints a warning if it does not match.

**Without `--target`** the part is found after connecting:

1. The target check is sent with the MG32F003F4U7's window and family code (2.0 to 5.5 V, `0x11`), exactly as
   version 0.1.0 did, unless `--vmin`, `--vmax` or `--family` say otherwise.
2. The chip-ID registers below are read in this order: `0x40013400`, `0x4C03000C`, `0x1FFFFA0C`. A register that
   does not exist on the chip ends in a bus fault, which is cleared before the next read. The first value that
   matches an entry wins; when several entries share an ID, the tested one is taken and the others are named.
3. If the part found has another voltage window or family code, the target check is sent again with its own.
4. If nothing matches, `mlink` carries on as the generic `cortex-m` target with the bytes of step 1 and says so.
   Debug commands work; flashing needs `--flm`.

An untested part found this way is announced on stderr. On an MG32F003 this costs one extra 4-byte read of
`0x40013400` after connecting; nothing else in the USB traffic changes (`tests/test_regression.py` checks this
against the 0.1.0 code).

Detection is safe to run on an unknown chip: with family code `0x11` the probe's target check only measures VDD
(see [Family codes](#family-codes-and-the-probe-firmware)), and the chip-ID registers are only read, never
written. Only an MG32F02 found by its chip ID gets a second target check with `0x01` or `0x04`, and with those
codes the probe drives its RST output for a moment (the part restarts if RST is wired).

## Chip-ID registers

| Families (family code) | Register | Compared |
|---|---|---|
| MG32F003, MG32F04, MG32F005, MDF1xx (`0x11`, `0x12`) | `0x40013400`, 32 bits | low 24 bits |
| MG32F02 (`0x01`, `0x04`, `0x13`) | `0x4C03000C`, 32 bits | low 24 bits, the value or its complement |
| MG32F241 (`0x16`) | `0x1FFFFA0C`, 16 bits | bits 0 to 11 |
| MG32F103, MG32F104 (`0x0D`) | the vendor's Cortex-M3 probe firmware combines `0x40016404` (bits 0..5) and `0x40016400` | not used: refused, see below |
| MG32F157 (`0x0E`), MG32L003 (`0x10`) | none (the Cortex-M3 probe firmware returns zeros for `0x0E`; the device list holds zeros or nothing) | not used: refused, see below |

On the MG32F003F4U7 the register at `0x40013400` reads `0x4C505F00` (measured).

The probe firmware's own chip-ID command (not used by `mlink`, which reads the register itself) returns the
MG32F02 value complemented or not depending on bit 8 of `0x4FF00010`; this is why both forms are accepted.

## Family codes and the probe firmware

Each build of the vendor's driver carries its own probe firmware; the Cortex-M0 build checks the version when it
opens the probe and updates the probe unless it holds exactly 1.24.

| Driver build | Probe firmware (USB `bcdDevice`) | Family codes it sends |
|---|---|---|
| Cortex-M0 | 1.24 (`0x0124`) | `0x01`, `0x04`, `0x11`, `0x12`, `0x13`, `0x16` |
| Cortex-M0+ | 1.07 (`0x0107`) | `0x10` |
| Cortex-M3 | 1.14 (`0x0114`) | `0x0D`, `0x0E` |

`mlink` is tested with firmware 1.24 only. It reads the firmware version from the USB device descriptor in sysfs
(no USB transfer) before the first target check: firmware 1.07 or 1.14 is refused, any other version but 1.24 gets
a warning. To go back to 1.24, let the vendor's Cortex-M0 driver update the probe.

What firmware 1.24 does with the family code (read from the firmware, not measured):

| Family code | Target check (`01 0D`) | SWD line reset (`01 01`) |
|---|---|---|
| `0x11`, `0x12`, `0x13`, `0x16` | measures VDD, nothing else | line reset only |
| `0x01`, `0x04` (MG32F02) | measures VDD, drives RST, waits 2 ms, connects SWD and reads the DP IDCODE; if it is not `0x0BB11477`, sends a key sequence that is not SWD (two-wire, start / stop framed bytes) on SWCLK / SWDIO, up to 20 times | drives RST, waits 2 ms, then the line reset |
| anything else | as `0x01` / `0x04` | as `0x01` / `0x04` |

RST stays driven until the next memory read (`04 03`) has been answered, or the pins are released (`01 0E`).
So with `0x01` / `0x04` the connect sequence holds the part in reset; the vendor's driver then reads CPUID, which
lets it go. `mlink` does the same: with those codes the first memory read after connecting is always CPUID, so no
read you asked for is made with the part in reset.

Consequences in `mlink`:

- A family code outside the six of the Cortex-M0 build is never sent (`--family`, or a `--target` from the
  Cortex-M0+ / Cortex-M3 build): to a Cortex-M3 or Cortex-M0+ part, whose DP IDCODE is not `0x0BB11477`, the
  probe would send the key sequence every time, which the vendor never does with this firmware. Those entries
  stay in the list for reference and `mlink targets` marks them "refused".
- For a part outside the list use `--target cortex-m` with `--family 0x11` or `0x12`: the probe then only
  measures VDD and all the SWD work is `mlink`'s own.

## The list

| Name | Core | Tested | Family | VDD window | Flash | Page | Chip ID |
|---|---|---|---|---|---|---|---|
| MG32F003F4U7 | Cortex-M0 | **yes** | `0x11` | 2.0-5.5 V | 16 KB | 1024 | `0x505F00` at `0x40013400` |
| MG32F02A072 | Cortex-M0 | no | `0x01` | 1.8-5.5 V | 72 KB | 1024 | `0x05C008` (or `0xFA3FF7`) at `0x4C03000C` |
| MG32F02A132 | Cortex-M0 | no | `0x01` | 1.8-5.5 V | 132 KB | 1024 | `0x05C000` (or `0xFA3FFF`) at `0x4C03000C` |
| MG32F02A032 | Cortex-M0 | no | `0x01` | 1.8-5.5 V | 32 KB | 1024 | `0x05C010` (or `0xFA3FEF`) at `0x4C03000C` |
| MG32F02A128 | Cortex-M0 | no | `0x04` | 1.8-5.5 V | 128 KB | 512 | `0x05C021` (or `0xFA3FDE`) at `0x4C03000C` |
| MG32F02A064 | Cortex-M0 | no | `0x04` | 1.8-5.5 V | 64 KB | 512 | `0x05C029` (or `0xFA3FD6`) at `0x4C03000C` |
| MG32F02U128 | Cortex-M0 | no | `0x04` | 1.8-5.5 V | 128 KB | 512 | `0x05C020` (or `0xFA3FDF`) at `0x4C03000C` |
| MG32F02U064 | Cortex-M0 | no | `0x04` | 1.8-5.5 V | 64 KB | 512 | `0x05C028` (or `0xFA3FD7`) at `0x4C03000C` |
| MG32F02V032 | Cortex-M0 | no | `0x04` | 1.8-5.5 V | 32 KB | 512 | `0x05C017` (or `0xFA3FE8`) at `0x4C03000C` |
| MG32F02N128 | Cortex-M0 | no | `0x13` | 1.8-5.5 V | 128 KB | 512 | `0x05C032` (or `0xFA3FCD`) at `0x4C03000C` |
| MG32F04A016 | Cortex-M0 | no | `0x11` | 2.0-5.5 V | 16 KB | 1024 | `0x505F00` at `0x40013400` |
| MG32F04P032 | Cortex-M0 | no | `0x12` | 2.5-5.5 V | 32 KB | 1024 | `0x513000` at `0x40013400` |
| MG32F003F4P7 | Cortex-M0 | no | `0x11` | 2.0-5.5 V | 16 KB | 1024 | `0x505F00` at `0x40013400` |
| MG32F005K6U7 | Cortex-M0 | no | `0x12` | 2.5-5.5 V | 32 KB | 1024 | `0x513000` at `0x40013400` |
| MG32F005G6P7 | Cortex-M0 | no | `0x12` | 2.5-5.5 V | 32 KB | 1024 | `0x513000` at `0x40013400` |
| MDF100A | Cortex-M0 | no | `0x12` | 2.5-5.5 V | 32 KB | 1024 | `0x513000` at `0x40013400` |
| MDF101A | Cortex-M0 | no | `0x12` | 2.5-5.5 V | 32 KB | 1024 | `0x513000` at `0x40013400` |
| MDF121A | Cortex-M0 | no | `0x12` | 2.5-5.5 V | 32 KB | 1024 | `0x513000` at `0x40013400` |
| MG32F241 | Cortex-M0 | no | `0x16` | 2.5-5.5 V | 32 KB | 512 | `0x9B5` at `0x1FFFFA0C` |
| MG32L003F8U6 | Cortex-M0+ | no | `0x10` | 2.5-5.5 V | 64 KB | 512 | - |
| MG32L003K8U6 | Cortex-M0+ | no | `0x10` | 2.5-5.5 V | 64 KB | 512 | - |
| MG32L003F8P6 | Cortex-M0+ | no | `0x10` | 2.5-5.5 V | 64 KB | 512 | - |
| MG32L003K8T6 | Cortex-M0+ | no | `0x10` | 2.5-5.5 V | 64 KB | 512 | - |
| MG32F103C9T6 | Cortex-M3 | no | `0x0D` | 2.0-3.6 V | 96 KB | 256 | - |
| MG32F103CBT6 | Cortex-M3 | no | `0x0D` | 2.0-3.6 V | 128 KB | 256 | - |
| MG32F103RBT6 | Cortex-M3 | no | `0x0D` | 2.0-3.6 V | 128 KB | 256 | - |
| MG32F104RCT6 | Cortex-M3 | no | `0x0D` | 2.0-3.6 V | 256 KB | 256 | - |
| MG32F157RCT6 | Cortex-M3 | no | `0x0E` | 2.0-3.6 V | 256 KB | 1024 | - |
| MG32F157VCT6 | Cortex-M3 | no | `0x0E` | 2.0-3.6 V | 256 KB | 1024 | - |
| MG32F157CCT7 | Cortex-M3 | no | `0x0E` | 2.0-3.6 V | 256 KB | 1024 | - |
| MG32F157CCU7 | Cortex-M3 | no | `0x0E` | 2.0-3.6 V | 256 KB | 1024 | - |
| MG32F157RCT7 | Cortex-M3 | no | `0x0E` | 2.0-3.6 V | 256 KB | 1024 | - |
| MG32F157VCT7 | Cortex-M3 | no | `0x0E` | 2.0-3.6 V | 256 KB | 1024 | - |

What is **not** in the list, for any part but the MG32F003F4U7: RAM base and size, flash base address, the
unique-ID address and the flash controller. These are left unknown rather than guessed. Pass `--ram-size` (and
`--ram-base` if the RAM does not start at `0x20000000`) when a command needs the RAM, and `--addr` for a `.bin`
file.

## Where the values come from

- **MG32F003F4U7:** measured on a real chip with this tool (`connect`, `flashtest`; see
  [PROTOCOL.md](PROTOCOL.md)).
- **Everything else:** the device list in the vendor's Windows driver package for the M-Link (OCD32 M-Link,
  version 3.0.0.1), which comes in three builds: Cortex-M0 (19 parts, the MG32F003F4U7 among them), Cortex-M0+
  (4) and Cortex-M3 (10). The files were only read, never run, and nothing from them is in this repository. Taken
  from each entry: the part name; the voltage window and family code that the driver puts into the probe's
  target-check command; the flash size; the flash page size; and, for the Cortex-M0 parts, the chip-ID value. The
  register each family's ID is read from comes from the probe firmware that the same package carries.

How sure each field is:

| Field | Confidence |
|---|---|
| Voltage window, family code | Good: they are the bytes the driver sends in the target-check command, and the entry for the MG32F003F4U7 holds exactly the values measured on hardware (`14 37 11`). |
| Flash size, page size | Fair: plain numbers in each entry; for the MG32F003F4U7 they agree with the hardware (16 KB, 1024-byte pages measured by `flashtest`). |
| Chip-ID value and register | Fair: the MG32F003F4U7 entry matches the register value read on hardware; the other registers have never been read on a real chip. |
| Core | Good: which build of the driver the entry is in. |
| What the family code does in the probe | Fair: read from probe firmware 1.24 (section above); only `0x11` has been sent to a real probe. |

Other fields of each entry, not used by `mlink`: a device type that selects chip-specific steps in the driver
(for example the parts that share the MG32F003's flash controller get the same type, and one MG32F02 part ends
every session with a chip-specific reset), the erased value (`0xFF`), default option-byte values, and the page
size, which the driver also uses as the largest block of one memory read. The list has no RAM size, flash base or
flash-controller address: the driver takes RAM and flash layout from the development environment's own device
database.

**Flash method.** Only the MG32F003F4U7 has the built-in (direct) flash method. Some other parts share its family
code or chip ID, but nothing shows that they have the same flash controller at the same address, so they are not
given the direct method: flash them with `--flm`. Naming `--target MG32F003F4P7` therefore also needs `--flm`;
without `--target`, an MG32F003F4P7 reads the same chip ID as the tested part and is treated as an MG32F003F4U7,
as in version 0.1.0.

## The generic target

`--target cortex-m` is for any Cortex-M part behind the probe. The probe's target check needs three bytes the tool
cannot guess, so they must be given:

```sh
mlink --target cortex-m --vmin 2.0 --vmax 5.5 --family 0x11 connect
mlink --target cortex-m --vmin 2.0 --vmax 3.6 --family 0x12 --ram-size 0x5000 flash app.hex --flm ALGO.FLM
```

`--vmin` / `--vmax` are volts (the probe only measures VDD; it does not power the target). `--family` must be one
of the six codes of the Cortex-M0 build (see [Family codes](#family-codes-and-the-probe-firmware)): `0x11` or
`0x12` for a part outside the list, `0x01` / `0x04` only for an MG32F02.

On the generic target `connect`, `read32`, `write32`, `halt`, `resume`, `reset`, `reg` and `dump` work as on the
MG32F003. `write32` is limited to RAM (the given RAM, or the whole `0x20000000` SRAM region when no size is
given), peripherals other than the known flash controllers, and the system space from `0xE0000000`; never the code
region (flash, system memory, option bytes). `flash` and `erase` need `--flm`; `flashtest` is refused.

## Adding a part

1. Add a row to `_VENDOR_LIST` in [`src/mlink_swd/targets.py`](../src/mlink_swd/targets.py), or a full
   `TargetInfo(...)` entry like `MG32F003F4U7`. Leave a field `None` when it is not known. The family code must be
   one of `PROBE_FAMILIES` to be usable (others are listed but refused).
2. `tested=True` only after the part has been connected and flashed with this tool on real hardware.
3. Give `flash=DIRECT_MG32F003` only if the part is shown to have the MG32F003's flash controller at
   `0x40022000` with the same keys, bits and page size. Otherwise flashing goes through `--flm`.
4. If the part has a chip ID, give the register, value and mask; add the register to `ID_REGISTERS` if it is a
   new one (registers that may not exist must be safe to read: a bus fault is cleared and the next is tried).
5. Update the counts in `tests/test_targets.py`, run `python -m unittest discover -s tests -v`, and add the part
   to this page.
