"""Build mlink_test_algo.FLM from algo.c (SPDX-License-Identifier: MIT).

Needs arm-none-eabi-gcc on PATH (or CC=/path/to/arm-none-eabi-gcc). The .FLM is checked in, so the tests run
without a compiler; run this only after changing algo.c or algo.ld.

Also checks that the code holds no absolute address of its own code or data (no R_ARM_ABS32 relocation outside
DevDscr), which a position-independent algorithm must not have.
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CC = os.environ.get("CC", "arm-none-eabi-gcc")
CFLAGS = ["-mcpu=cortex-m0", "-mthumb", "-Os", "-ffixed-r9", "-ffreestanding", "-fno-common", "-fno-builtin",
          "-fno-jump-tables", "-ffunction-sections", "-Wall", "-Wextra", "-Werror"]


def run(*cmd):
    print(" ".join(cmd))
    subprocess.check_call(cmd, cwd=HERE)


def main():
    obj = "algo.o"
    out = "mlink_test_algo.FLM"
    run(CC, *CFLAGS, "-c", "algo.c", "-o", obj)
    readelf = CC[:-3] + "readelf" if CC.endswith("gcc") else "arm-none-eabi-readelf"
    relocs = subprocess.check_output([readelf, "-r", obj], cwd=HERE, universal_newlines=True)
    section = None
    for line in relocs.splitlines():
        if line.startswith("Relocation section"):
            section = line.split("'")[1]
        elif "R_ARM_ABS32" in line and section != ".relDevDscr":
            sys.exit("absolute relocation in %s: %s" % (section, line.strip()))
    run(CC, "-nostdlib", "-nostartfiles", "-Wl,-T,algo.ld", "-Wl,-n", "-Wl,--gc-sections", "-Wl,--no-warn-rwx-segments",
        "-Wl,-u,Init", "-Wl,-u,UnInit", "-Wl,-u,EraseSector", "-Wl,-u,EraseChip", "-Wl,-u,ProgramPage",
        "-Wl,-u,Verify", "-Wl,-u,BlankCheck", "-Wl,-u,FlashDevice", "-o", out, obj)
    os.remove(os.path.join(HERE, obj))
    print("built %s (%d bytes)" % (out, os.path.getsize(os.path.join(HERE, out))))


if __name__ == "__main__":
    main()
