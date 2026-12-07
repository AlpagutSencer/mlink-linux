# Changelog

## 0.2.0 - unreleased

Other parts than the MG32F003. Everything new in this version has been tested on the simulator in `tests/sim.py`
only; the MG32F003F4U7 behaviour of 0.1.0 is kept and checked packet by packet against the 0.1.0 code.

### Added

- **Device list** (`mlink targets`, `src/mlink_swd/targets.py`): the MG32F003F4U7 (tested) and 32 more parts from
  the vendor driver's device list (untested): voltage window, family code, flash and page size, chip ID. See
  [docs/TARGETS.md](docs/TARGETS.md).
- **`--target NAME`** on every target command, and **detection** of the part from its chip-ID register when no
  `--target` is given. A part with another voltage window or family code gets a second target check with its own.
- **Generic Cortex-M target**, `--target cortex-m` with `--vmin`, `--vmax`, `--family` (and `--ram-base`,
  `--ram-size`): connect, read32, write32, halt, resume, reset, reg and dump.
- **CMSIS flash algorithms**: `mlink flash FILE --flm ALGO.FLM`, `mlink erase ADDR LEN --flm ALGO.FLM` and
  `mlink flm-info ALGO.FLM` (no probe needed). The `.FLM` reader and loader (`src/mlink_swd/flm.py`) check that
  the algorithm fits the target's RAM before anything is written, call `Init`, `EraseSector`, `ProgramPage` and
  `UnInit` with the file's time-outs, and report errors, faults and time-outs. Algorithms for external memory,
  option bytes or system memory are refused.
- Core register writes (`Target.write_reg`, through DCRDR / DCRSR), used by the loader.
- Tests: a simulated probe and target (`tests/sim.py`), byte-for-byte comparison with the 0.1.0 code
  (`tests/legacy_v010`), a test flash algorithm with its source and build script (`tests/flm`), and end-to-end
  tests of both flash paths. The algorithm tests need the `unicorn` package (`pip install ".[test]"`).

### Changed

- Without `--target`, commands that use the target read the chip-ID register (`0x40013400`) once after
  connecting. On an MG32F003F4U7 this is the only change in the USB traffic; with `--target MG32F003F4U7` the
  traffic is exactly that of 0.1.0. Because the part is now known only after connecting, a few refusals that
  0.1.0 gave before connecting (an image outside the flash, a `write32` outside the RAM) now come right after
  connecting, still before anything is written.
- `fcntl` is imported only when the probe is opened, so the module loads on systems without it (the tests run
  there too).

### Checked against the vendor's driver and probe firmware

The logic was compared, by reading them, with the vendor's Windows driver and the probe firmware it installs
(details in [docs/TARGETS.md](docs/TARGETS.md#family-codes-and-the-probe-firmware) and
[docs/PROTOCOL.md](docs/PROTOCOL.md)). Changes that came out of it, none of which touches the MG32F003F4U7 path:

- **Family codes:** only the six codes that probe firmware 1.24 knows (`0x01`, `0x04`, `0x11`, `0x12`, `0x13`,
  `0x16`) are sent. With any other code that firmware drives its RST output and, to a part whose DP is not a
  Cortex-M0 one, sends a key sequence that is not SWD; so `--family` with another code, and the Cortex-M0+ and
  Cortex-M3 entries of the device list (whose driver installs another probe firmware), are refused before
  anything is sent. `mlink targets` marks those entries.
- **Probe firmware:** its version is read from the USB device descriptor in sysfs (no USB transfer). Firmware 1.07
  or 1.14 (installed by the vendor's Cortex-M0+ and Cortex-M3 drivers) is refused; another version than 1.24 gets
  a warning. `mlink info` names the build.
- **MG32F02 (family `0x01` / `0x04`):** the probe holds RST from the target check until the next memory read, so
  connect now makes that read CPUID, as the vendor's driver does; no read asked for is made with the part in
  reset.
- **Flash algorithms:** `Init` and `UnInit` get 3000 ms, as in the vendor's driver (was 1000 ms); a `STACK_SIZE`
  symbol in the file makes the stack at least that large.
- The workflows install the test extra and run all tests on Python 3.10 and 3.13; a release runs them before
  building.

## 0.1.0 - 2026-12-07

First release.

- `mlink` command for the Megawin M-Link (USB `0e6a:0325`) on Linux, standard library only: `info`, `connect`,
  `read32`, `write32`, `halt`, `resume`, `reset`, `reg`, `dump`, `flash` (with `--verify`, `--no-reset`,
  `--dry-run`), `erase`, `verify`, `flashtest`, `udev-rule`.
- MG32F003F4U7 support, tested on hardware: flash erase and programming through the chip's flash controller,
  including the half-word lane quirk; read-protected targets left alone.
- Probe-command allow-list; the boot-loader command and the commands that write the probe's own storage are
  refused.
- Wheel, source archive and single-file `mlink.pyz` built by GitHub Actions.
