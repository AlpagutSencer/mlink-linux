# mlink-linux

Use a Megawin **M-Link** debug probe (USB `0e6a:0325`) on Linux: read, flash, verify and debug an **MG32F003**
over SWD from the command line.

The M-Link is not a CMSIS-DAP probe, so OpenOCD and pyOCD do not talk to it, and the vendor's driver is a
Windows-only IDE plug-in. This tool speaks the probe's own USB protocol directly.

- One Python package, standard library only. No libusb, no hidapi, no kernel module.
- Runs on any Linux with Python 3.8 or newer, including a Raspberry Pi (the automatic tests run on 3.10 and 3.13).
- Refuses the probe commands that could damage the probe itself (see [Safety](#safety)).

> Not affiliated with or endorsed by Megawin. Names are used only to say what the tool works with.

## What is tested

| Item | Tested with |
|---|---|
| Probe | M-Link, USB `0e6a:0325`, firmware 1.24.00.00, hardware type 5 |
| Target | MG32F003F4U7 (Cortex-M0, 16 KB flash, 2 KB RAM) |
| Host | Raspberry Pi OS (64-bit), Python 3 |

Other MG32F003 packages with the same flash should work. Other Megawin parts are **not** supported yet: the flash
size, the voltage window and the family code sent to the probe are fixed for the MG32F003 (see
[Limits](#limits)). The `0e6a:0331` variant of the probe (with a virtual COM port) is recognised but untested.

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
| VCC | VDD (the probe measures it; 2.0 to 5.5 V must be present) |
| GND | GND |
| SWDIO | SWDIO |
| SWCLK | SWCLK |

The probe's RST line is optional; `mlink reset` uses a software reset.

## Use

```sh
mlink info                               # probe firmware and hardware type (no target needed)
mlink connect                            # target voltage, SWD IDs, CPUID, read-protection state
mlink dump backup.bin 0x08000000 0x4000  # save the whole flash first
mlink flash firmware.hex --dry-run       # show what would be erased and changed, write nothing
mlink flash firmware.hex --verify        # erase, program, verify, reset
mlink verify firmware.hex                # compare the flash with a file
```

| Command | What it does |
|---|---|
| `info` | Probe firmware version, hardware type, USB strings |
| `connect` | Target voltage check, SWD connect, DP IDCODE, CPUID, chip ID, read protection |
| `read32 ADDR [N]` | Read N 32-bit words |
| `write32 ADDR VALUE` | Write one word to RAM, a peripheral or a debug register (never flash) |
| `halt`, `resume`, `reset [--halt] [--hw]` | Core control |
| `reg` | Core registers (the core must be halted) |
| `dump FILE ADDR LEN` | Save memory to a binary file |
| `flash FILE [--addr A] [--verify] [--no-reset] [--dry-run]` | Erase and program a `.hex` or `.bin`, then reset |
| `erase ADDR LEN` | Erase whole 1 KB pages |
| `verify FILE [--addr A]` | Compare flash with a file |
| `flashtest` | Erase / program / verify self-test on the last flash pages; runs only if they are blank |
| `udev-rule` | Print the udev rule |

Addresses and lengths take `0x` hex or decimal. A `.bin` file is placed at `--addr` (default `0x08000000`); a
`.hex` file carries its own addresses. `-v` prints every USB packet.

Typical speed: 16 KB read in 0.3 s; erase, program and verify of 1 KB in 0.2 s.

## Safety

- **Probe commands are on an allow-list.** Only the eleven commands in [docs/PROTOCOL.md](docs/PROTOCOL.md)
  can be sent. The command that restarts the probe into its firmware-update boot loader, and the command groups
  that write the probe's own storage (offline image, probe-run programming), are refused before anything
  reaches USB.
- **Option bytes and read protection are never written.** There is no code path to them, and `write32` refuses
  flash, option-byte and flash-controller addresses.
- **A read-protected target is left alone:** `flash` and `erase` stop if read protection is set.
- **Back up first.** `flash` erases the pages it writes. Use `dump` before the first `flash`, and `--dry-run`
  to see the effect.

This is a tool for development boards and your own hardware. It comes with no warranty: a wrong image can stop
a board from working until it is flashed again.

## Limits

- MG32F003 only: flash `0x08000000`, 16 KB, 1 KB pages; RAM 2 KB.
- No GDB server, no breakpoints or single step. `halt`, `reg`, `read32`, `write32` and `reset --halt` are what
  there is for debugging.
- Linux only (it uses usbfs).
- Tested with one probe firmware version (1.24.00.00). `mlink info` shows yours.

Reports from other probes, firmware versions and Megawin parts are welcome: please open an issue with the
output of `mlink info` and `mlink connect`.

## How it works

The probe is a USB HID device that takes 128-byte feature reports: `55 tag group command`, three 32-bit
arguments, then data. A handful of commands give raw SWD reads and writes and block memory access through the
target's debug port; everything else (halt, reset, flash erase and programming) is done with standard ARM debug
registers and the MG32F003's flash controller on top of those. The details, including one flash-programming
quirk of this chip, are in [docs/PROTOCOL.md](docs/PROTOCOL.md).

## Development

```sh
git clone https://github.com/AlpagutSencer/mlink-linux.git
cd mlink-linux
pip install -e .
python -m unittest discover -s tests -v     # needs no probe
```

Releases are built by GitHub Actions when a `vX.Y.Z` tag is pushed: wheel, source archive and `mlink.pyz`.

## License

MIT, see [LICENSE](LICENSE).
