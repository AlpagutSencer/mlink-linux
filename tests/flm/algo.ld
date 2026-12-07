/* SPDX-License-Identifier: MIT
 * Section layout of a CMSIS flash algorithm: code at 0, data after it, the device description apart. */
SECTIONS
{
    PrgCode 0x00000000 : { *(.text .text.*) *(.rodata .rodata.*) }
    PrgData : ALIGN(4) { KEEP(*(.data.state)) *(.data .data.*) *(.bss .bss.*) *(COMMON) }
    DevDscr : ALIGN(4) { KEEP(*(DevDscr)) }
    /DISCARD/ : { *(.ARM.exidx*) *(.ARM.extab*) *(.comment) *(.note*) }
}
