# mlink-linux

Use a Megawin **M-Link** debug probe (USB `0e6a:0325`) on Linux: read, flash, verify and debug an **MG32F003**
over SWD from the command line. Other Cortex-M parts can be debugged and, with the part's CMSIS flash algorithm,
flashed too; that part is new and has **not** been tried on real hardware yet (see [What is tested](#what-is-tested)).

The M-Link is not a CMSIS-DAP probe, so OpenOCD and pyOCD do not talk to it, and the vendor's driver is a
Windows-only IDE plug-in. This tool speaks the probe's own USB protocol directly.

- One Python package, standard library only. No libusb, no hidapi, no kernel module.
- Runs on any Linux with Python 3.8 or newer, including a Raspberry Pi (the automatic tests run on 3.10 and 3.13).
- Refuses the probe commands that could damage the probe itself (see [Safety](#safety)).

> Not affiliated with or endorsed by Megawin. Names are used only to say what the tool works with.

## What is tested

| Item | Status |
|---|---|
| Probe: M-Link, USB `0e6a:0325`, firmware 1.24.00.00, hardware type 5 | tested on hardware |
| MG32F003F4U7 (Cortex-M0, 16 KB flash, 2 KB RAM): every command, built-in flash method | tested on hardware |
| Host: Raspberry Pi OS (64-bit), Python 3 | tested |
| The other 32 parts in `mlink targets` | **untested**: values from the vendor driver's device list ([docs/TARGETS.md](docs/TARGETS.md)) |
| Generic Cortex-M target (`--target cortex-m`) | **simulator only** |
| CMSIS flash algorithms (`--flm`) | **simulator only**: the loader has run a test algorithm on a simulated Cortex-M0, never on a real chip |

"Simulator only" means: tested against the simulated probe and target in [`tests/sim.py`](tests/sim.py), which
models the probe's commands, the debug port and a Cortex-M0 that really executes the algorithm's code. It does not
prove that a real chip behaves the same.

Other MG32F003 packages with the same flash should work with the built-in method, but only the MG32F003F4U7 is
given it (see [Targets](#targets)). The `0e6a:0331` variant of the probe (with a virtual COM port) is recognised
but untested.

## Install

Pick one.

**With pipx (recommended):**

```sh
pipx install git+https://github.com/AlpagutSencer/mlink-linux.git
```

**With pip:**

```sh
pip install git+https://github.com/AlpagutSencer/mlink-linux.git
```

A wheel (`mlink_swd-<version>-py3-none-any.whl`) and a source archive are also attached to every
[release](https://github.com/AlpagutSencer/mlink-linux/releases/latest), for machines without git.

**Single file, nothing to install:** download `mlink.pyz` from the
[latest release](https://github.com/AlpagutSencer/mlink-linux/releases/latest) and run it:

```sh
chmod +x mlink.pyz
./mlink.pyz info
```

### Access without sudo

The tool needs to open the probe's USB node. Either run it with `sudo`, or install the udev rule once:

```sh
mlink udev-rule | sudo tee /etc/udev/rules.d/60-mlink.rules
sudo udevadm control --reload && sudo udevadm trigger
```

Then unplug the probe and plug it in again. The rule is also in [`udev/60-mlink.rules`](udev/60-mlink.rules).

## Wiring

| Probe | Target |
|---|---|
| VCC | VDD (the probe measures it; it must be inside the part's window, 2.0 to 5.5 V for the MG32F003) |
| GND | GND |
| SWDIO | SWDIO |
| SWCLK | SWCLK |

The probe's RST line is optional; `mlink reset` uses a software reset.

## Use

```sh
mlink info                               # probe firmware and hardware type (no target needed)
mlink connect                            # target voltage, SWD IDs, CPUID, chip ID, read-protection state
mlink dump backup.bin 0x08000000 0x4000  # save the whole flash first
mlink flash firmware.hex --dry-run       # show what would be erased and changed, write nothing
mlink flash firmware.hex --verify        # erase, program, verify, reset
mlink verify firmware.hex                # compare the flash with a file
```

| Command | What it does |
|---|---|
| `info` | Probe firmware version, hardware type, USB strings |
| `connect` | Target voltage check, SWD connect, DP IDCODE, CPUID, chip ID and the part it names, read protection |
| `targets` | The parts the tool knows (no probe needed) |
| `read32 ADDR [N]` | Read N 32-bit words |
| `write32 ADDR VALUE` | Write one word to RAM, a peripheral or a debug register (never flash) |
| `halt`, `resume`, `reset [--halt] [--hw]` | Core control |
| `reg` | Core registers (the core must be halted) |
| `dump FILE ADDR LEN` | Save memory to a binary file |
| `flash FILE [--addr A] [--verify] [--no-reset] [--dry-run] [--flm ALGO.FLM]` | Erase and program a `.hex` or `.bin`, then reset |
| `erase ADDR LEN [--flm ALGO.FLM]` | Erase whole pages (whole sectors with `--flm`) |
| `verify FILE [--addr A]` | Compare flash with a file |
| `flashtest` | Erase / program / verify self-test on the last flash pages; runs only if they are blank (MG32F003F4U7) |
| `flm-info ALGO.FLM [--target NAME]` | Show a flash algorithm's device, sectors, functions and RAM need (no probe needed) |
| `udev-rule` | Print the udev rule |

Addresses and lengths take `0x` hex or decimal. A `.bin` file is placed at `--addr` (default: the start of the
flash, `0x08000000` on the MG32F003); a `.hex` file carries its own addresses. `-v` prints every USB packet.

Target options, accepted before or after the command: `--target NAME`, `--vmin V`, `--vmax V`, `--family N`,
`--ram-base ADDR`, `--ram-size N`.

Typical speed (MG32F003F4U7): 16 KB read in 0.3 s; erase, program and verify of 1 KB in 0.2 s.

## Targets

Without `--target`, `mlink` finds the part from its chip-ID register after connecting, and says so when the part
is not the tested one. On an MG32F003 nothing changes from version 0.1.0 except one extra 4-byte read. With
`--target NAME` the part is named, and its voltage window and family code go into the probe's target check.

```sh
mlink targets                            # the list
mlink --target MG32F02A072 connect
mlink --target cortex-m --vmin 2.0 --vmax 5.5 --family 0x11 connect     # any other Cortex-M part
```

**Only the MG32F003F4U7 is tested.** The other entries come from the device list in the vendor's Windows driver
package: name, core, voltage window, family code, flash and page size, chip ID. They have never been connected to
this tool, and their RAM size and flash address are not known, so `--ram-size` (and `--addr` for `.bin` files)
must be given where needed. Only the MG32F003F4U7 has the built-in flash method; every other part, and the
generic `cortex-m` target, is flashed through its CMSIS flash algorithm. The Cortex-M0+ and Cortex-M3 entries are
listed for reference only and refused: their family codes are unknown to the probe firmware this tool works with
(the vendor's drivers for those parts install another one). `--family` takes `0x01`, `0x04`, `0x11`, `0x12`,
`0x13` or `0x16`; use `0x11` or `0x12` for a part outside the list. Details, sources and how to add a part:
[docs/TARGETS.md](docs/TARGETS.md).

## Flash algorithms (`--flm`)

**Tested on the simulator only.** The loader has never run on a real chip. Try it first on a board you can
recover, with `--dry-run`, and after a `dump` backup.

A CMSIS flash algorithm (`.FLM` file) is a small program, written by the chip vendor, that erases and programs the
chip's flash from the chip's own RAM. `mlink` loads it into RAM, calls its functions through the debug registers
and feeds it the image page by page; how, in [docs/PROTOCOL.md](docs/PROTOCOL.md#7-running-a-cmsis-flash-algorithm---flm).

```sh
mlink flm-info ALGO.FLM --target MG32F02A128 --ram-size 0x3000   # does it fit? sectors? (no probe needed)
mlink flash app.hex --flm ALGO.FLM --ram-size 0x3000 --dry-run
mlink flash app.hex --flm ALGO.FLM --ram-size 0x3000 --verify
mlink erase ADDR LEN --flm ALGO.FLM --ram-size 0x3000            # whole sectors only
```

(`0x3000` stands for your part's RAM size, from its data sheet; the device list does not give it.)

**Where to get the algorithm.** From the part's CMSIS device family pack (DFP), published by the chip vendor and
listed in the CMSIS pack index. A `.pack` file is a zip archive: the algorithms are the `.FLM` files in it
(usually in a `Flash` folder), and the pack's `.pdsc` file says which one belongs to which part, with the flash
address and RAM. Use the algorithm for the main flash. No vendor algorithm is shipped with this tool; the only
`.FLM` in the repository is the test algorithm in [`tests/flm`](tests/flm), which drives the simulated controller
and is of no use on a real chip.

**What `mlink` checks before writing anything:** the file is a flash algorithm for on-chip flash (not for option
bytes or system memory); the image lies inside the algorithm's device; the target's RAM is known and the
algorithm, a page buffer and the stack fit in it (the MG32F003F4U7 has only 2 KB; `flm-info` shows the
calculation); on the MG32F003F4U7, read protection is off. Every function call has the time-out given in the
file; a fault or a time-out halts the core and is reported.

## Safety

- **Probe commands are on an allow-list.** Only the eleven commands in [docs/PROTOCOL.md](docs/PROTOCOL.md)
  can be sent. The command that restarts the probe into its firmware-update boot loader, and the command groups
  that write the probe's own storage (offline image, probe-run programming), are refused before anything
  reaches USB. The flash-algorithm loader uses the same commands: memory reads and writes only.
- **Family codes are checked.** With a family code it does not know, the probe drives its RST output and may send
  a key sequence that is not SWD to the target; `mlink` sends only the six codes probe firmware 1.24 knows, and
  refuses a probe that holds another build's firmware. See
  [docs/TARGETS.md](docs/TARGETS.md#family-codes-and-the-probe-firmware).
- **Option bytes and read protection are never written by `mlink`.** The built-in method has no code path to
  them, `write32` refuses flash, option-byte and flash-controller addresses, and `--flm` refuses algorithms for
  option bytes or system memory. With `--flm` the erasing and programming is done by the vendor's algorithm, so
  what it touches is up to that code: use the algorithm for the main flash.
- **A read-protected MG32F003 is left alone:** `flash` and `erase` stop if read protection is set. For other
  parts `mlink` does not know where read protection is shown; their algorithm decides.
- **Back up first.** `flash` erases the pages (or sectors) it writes. Use `dump` before the first `flash`, and
  `--dry-run` to see the effect.

This is a tool for development boards and your own hardware. It comes with no warranty: a wrong image can stop
a board from working until it is flashed again.

## Limits

- Built-in flash method: MG32F003F4U7 only (flash `0x08000000`, 16 KB, 1 KB pages; RAM 2 KB).
- Flash algorithms must fit the target's RAM together with one programming page and the stack (256 bytes by
  default, `--flm-stack`). On a 2 KB part that leaves little room: with a 1 KB page, at most 764 bytes are left
  for the algorithm's code and data.
- Flash algorithms: on-chip flash only; `EraseChip`, `Verify` and `BlankCheck` from the file are not used
  (`--verify` reads the flash back through the debug port).
- No GDB server, no breakpoints or single step. `halt`, `reg`, `read32`, `write32` and `reset --halt` are what
  there is for debugging.
- Linux only (it uses usbfs).
- Tested with one probe firmware version (1.24.00.00, the one the vendor's Cortex-M0 driver installs). The
  firmware of the vendor's Cortex-M0+ and Cortex-M3 drivers (1.07, 1.14) is refused; other versions get a
  warning. `mlink info` shows yours.

Reports from other probes, firmware versions and Megawin parts are welcome: please open an issue with the
output of `mlink info` and `mlink connect`.

## How it works

The probe is a USB HID device that takes 128-byte feature reports: `55 tag group command`, three 32-bit
arguments, then data. A handful of commands give raw SWD reads and writes and block memory access through the
target's debug port; everything else (halt, reset, core registers, flash erase and programming, running a flash
algorithm) is done with standard ARM debug registers and the MG32F003's flash controller on top of those. The
details, including one flash-programming quirk of this chip, are in [docs/PROTOCOL.md](docs/PROTOCOL.md).

## Development

```sh
git clone https://github.com/AlpagutSencer/mlink-linux.git
cd mlink-linux
pip install -e ".[test]"                    # the test extra adds unicorn, used only by the tests
python -m unittest discover -s tests -v     # needs no probe
```

The tests run every command against the simulated probe and target in `tests/sim.py`, compare the MG32F003
traffic byte for byte with version 0.1.0 (`tests/legacy_v010`), and run the test flash algorithm on a simulated
Cortex-M0 through the `unicorn` emulator. Without `unicorn` those last tests are skipped. The test algorithm is
built from [`tests/flm/algo.c`](tests/flm/algo.c) with `python tests/flm/build.py` (needs `arm-none-eabi-gcc`);
the built file is checked in, so the tests need no compiler.

Releases are built by GitHub Actions when a `vX.Y.Z` tag is pushed: wheel, source archive and `mlink.pyz`.
Changes are listed in [CHANGELOG.md](CHANGELOG.md).

## License

MIT, see [LICENSE](LICENSE).
