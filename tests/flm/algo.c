/* SPDX-License-Identifier: MIT
 *
 * A small CMSIS-style flash algorithm, written for the mlink tests.
 *
 * It drives the flash controller that tests/sim.py simulates: the MG32F003's controller as described in
 * docs/PROTOCOL.md section 5 (STM32F1-style registers at 0x40022000, 1 KB pages, half-word programming).
 * It has only been run on that simulator, never on a real chip.
 *
 * Position independent: functions call each other PC-relative, constants come from literal pools, and the only
 * static data (struct state, in PrgData) is reached through r9, the static base the loader sets. Init returns
 * 2 if r9 does not point at that data, which the tests use to prove the loader's r9.
 *
 * Build: python build.py (arm-none-eabi-gcc); the result, mlink_test_algo.FLM, is checked in.
 */

#include <stdint.h>

#define FLASH_BASE   0x08000000u
#define FLASH_SIZE   0x00004000u
#define SECTOR       0x00000400u
#define PAGE         0x00000400u

#define REG(off)     (*(volatile uint32_t *)(0x40022000u + (off)))
#define KEYR         REG(0x04)
#define SR           REG(0x0C)
#define CR           REG(0x10)
#define AR           REG(0x14)

#define SR_BSY       0x01u
#define SR_PGERR     0x04u
#define SR_WRPRTERR  0x10u
#define SR_EOP       0x20u
#define CR_PG        0x01u
#define CR_PER       0x02u
#define CR_STRT      0x40u
#define CR_LOCK      0x80u

#define MAGIC        0x4B4E4C4Du        /* "MLNK" */

struct state {
    uint32_t magic;
    uint32_t fnc;
    uint32_t calls;
};

/* The loader points r9 at PrgData, which starts with this structure. */
register struct state *sb __asm__("r9");

__attribute__((used, section(".data.state")))
struct state algo_state = { MAGIC, 0, 0 };

static uint32_t wait_ready(void)
{
    uint32_t sr;
    do {
        sr = SR;
    } while (sr & SR_BSY);
    return sr;
}

int Init(unsigned long adr, unsigned long clk, unsigned long fnc)
{
    (void)adr;
    (void)clk;
    if (sb->magic != MAGIC)
        return 2;
    sb->fnc = fnc;
    sb->calls++;
    if (CR & CR_LOCK) {
        KEYR = 0x45670123u;
        KEYR = 0xCDEF89ABu;
    }
    return (CR & CR_LOCK) ? 1 : 0;
}

int UnInit(unsigned long fnc)
{
    (void)fnc;
    CR = CR_LOCK;
    sb->fnc = 0;
    return 0;
}

int EraseSector(unsigned long adr)
{
    uint32_t sr;
    SR = SR_EOP | SR_PGERR | SR_WRPRTERR;
    CR = CR_PER;
    AR = adr;
    CR = CR_PER | CR_STRT;
    sr = wait_ready();
    CR = 0;
    return (sr & (SR_PGERR | SR_WRPRTERR)) ? 1 : 0;
}

int EraseChip(void)
{
    unsigned long a;
    for (a = FLASH_BASE; a < FLASH_BASE + FLASH_SIZE; a += SECTOR)
        if (EraseSector(a))
            return 1;
    return 0;
}

int ProgramPage(unsigned long adr, unsigned long sz, unsigned char *buf)
{
    unsigned long i;
    uint32_t sr;
    SR = SR_EOP | SR_PGERR | SR_WRPRTERR;
    CR = CR_PG;
    for (i = 0; i < sz; i += 2) {
        uint16_t hw = buf[i];
        hw |= (uint16_t)((i + 1 < sz ? buf[i + 1] : 0xFFu) << 8);
        *(volatile uint16_t *)(adr + i) = hw;
        sr = wait_ready();
        if (sr & (SR_PGERR | SR_WRPRTERR)) {
            CR = 0;
            return 1;
        }
    }
    CR = 0;
    return 0;
}

unsigned long Verify(unsigned long adr, unsigned long sz, unsigned char *buf)
{
    unsigned long i;
    for (i = 0; i < sz; i++)
        if (*(volatile uint8_t *)(adr + i) != buf[i])
            return adr + i;
    return adr + sz;
}

int BlankCheck(unsigned long adr, unsigned long sz, unsigned char pat)
{
    unsigned long i;
    for (i = 0; i < sz; i++)
        if (*(volatile uint8_t *)(adr + i) != pat)
            return 1;
    return 0;
}

/* The device description, laid out as the CMSIS FlashDevice structure. */
struct sector { uint32_t size, addr; };
struct device {
    uint16_t vers;
    char name[128];
    uint16_t type;
    uint32_t addr, size, page, res;
    uint8_t empty;
    uint32_t to_prog, to_erase;
    struct sector sectors[2];
};

__attribute__((used, section("DevDscr")))
const struct device FlashDevice = {
    0x0101,
    "mlink test algorithm (simulated MG32F003 flash controller)",
    1,                                  /* on-chip */
    FLASH_BASE, FLASH_SIZE, PAGE, 0,
    0xFF,
    100, 500,                           /* ms */
    { { SECTOR, 0x000000 }, { 0xFFFFFFFFu, 0xFFFFFFFFu } },
};
