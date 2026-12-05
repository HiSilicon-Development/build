/* SPDX-License-Identifier: GPL-2.0-only */
#include "hi3798cv200-pm.h"

#define SYS 0xf8000000UL
#define CRG 0xf8a22000UL
#define PMC 0xf8a23000UL
#define MCU 0xf8400000UL
#define DATA (MCU + 0x7000)
#define START (MCU + 0xf000)
#define GICD 0xf1001000UL
#define GICC 0xf1002000UL
#define SIP 0xc2003798U
#define OFF 1U
#define ON 0U
#define PENDING 2U
#define STOPPING 3U
#define EINVAL 22
#define EACCES 13
#define EBUSY 16
#define EIO 5
#define ENODATA 61
#define EOPNOTSUPP 95
#define ETIMEDOUT 110
#define EAGAIN 11

static inline u32 rd(u64 a) { return *(volatile u32 *)a; }
static inline void barrier(void) { __asm__ volatile("dsb sy" ::: "memory"); }
static inline void wr(u64 a, u32 v) { *(volatile u32 *)a = v; barrier(); }
static inline u32 cpu(void) { u64 v; __asm__ volatile("mrs %0, mpidr_el1" : "=r"(v)); return v & 255; }
static inline void event(void) { __asm__ volatile("sev" ::: "memory"); }
static void fatal(void) __attribute__((noreturn));
static void fatal(void) { for (;;) __asm__ volatile("wfi" ::: "memory"); }

/* EL3 runs with MMU/cache off. Bakery locking deliberately avoids exclusive
 * accesses to default Device memory. Tickets live only in reserved monitor RAM.
 */
static volatile u32 choosing[4], ticket[4];
static volatile u32 state[4];
static u64 entry[4], context[4];
static u32 armed, off_armed, owned, sleeping, wake_valid;
static u32 irlo, irhi, timeout, enabled;
static u32 ca_chip, ca_vendor;
static u32 wake[4];
static u32 saved_gen[11];
static u32 pwm[2], pll[7][2], pll_locks, cpu_clock, bus_clock, ddr_timer;
static u32 ir_access;
static u32 saved_svb;
static u32 gic_words, gic_ctlr, gicc[4], gic_sgi[4];
static u32 gic_group[32], gic_enable[32], gic_pending[32], gic_active[32];
static u32 gic_priority[256], gic_target[256], gic_config[64];
static const u32 pll_offset[7] = {0x00, 0x08, 0x10, 0x20, 0x28, 0x30, 0x38};
static const u32 c51_code[] = {
#include DVBIP_PM_C51_PATH
};

static void lock(void)
{
	u32 c = cpu(), max = 0;
	choosing[c] = 1; barrier();
	for (u32 n = 0; n < 4; n++) if (ticket[n] > max) max = ticket[n];
	ticket[c] = max + 1; barrier(); choosing[c] = 0; barrier();
	for (u32 n = 0; n < 4; n++) {
		while (choosing[n]) barrier();
		while (ticket[n] && (ticket[n] < ticket[c] ||
		       (ticket[n] == ticket[c] && n < c))) barrier();
	}
}
static void unlock(void) { ticket[cpu()] = 0; barrier(); }
static int valid_entry(u64 v)
{
	/* Entire board DRAM is 0..2GiB. Exclude monitor/mailbox reservation. */
	return v && !(v & 3) && v < 0x80000000UL &&
	       (v < 0x11000000UL || v >= 0x11010000UL);
}
static void delay_us(u32 us)
{
	u64 a, b;
	__asm__ volatile("mrs %0, cntpct_el0" : "=r"(a));
	do { __asm__ volatile("mrs %0, cntpct_el0" : "=r"(b)); }
	while (b - a < (u64)us * 24);
}
static int wait_mask(u64 a, u32 mask, u32 value)
{
	for (u32 n = 0; n < 10000; n++) {
		if ((rd(a) & mask) == value) return 0;
		delay_us(10);
	}
	return -ETIMEDOUT;
}
static int interrupt_pending(void)
{
	u64 pending;
	__asm__ volatile("mrs %0, isr_el1" : "=r"(pending));
	return pending != 0;
}
static int hardware_quiescent(void)
{
	/* CV200 CRG22 request and CRG85 acknowledgement must agree. */
	if (((rd(CRG + 0x154) >> 12) & 3) != (rd(CRG + 0x58) & 3)) return 0;
	/* Linux rebuilds its GIC CPU interface, not an interrupted priority
	 * stack. Never power down with a secure or non-secure APR to preserve. */
	for (u32 n = 0; n < 4; n++)
		if (rd(GICC + 0xd0 + n * 4) || rd(GICC + 0xe0 + n * 4)) return 0;
	return !interrupt_pending();
}
static int security(void)
{
	/* Read the BSP CA identity layout, never turn an unknown value into a
	 * non-CA development chip. No fuse, security lock or key register writes.
	 */
	u32 a = rd(0xf8ab0128), b = rd(0xf8ab0060);
	int legacy = a == 0x2a13c812 || a == 0x6edbe953;
	int nocs = b == 0x2a13c812 || b == 0x6edbe953;
	if ((!legacy && !nocs) || (legacy && nocs && a != b)) return -EACCES;
	ca_chip = (legacy ? a : b) == 0x6edbe953;
	ca_vendor = ca_chip ? rd(legacy ? 0xf8ab012c : 0xf8ab00f0) & 255 : 0;
	if (rd(legacy ? 0xf8a90144 : 0xf8ab4108) & 3) return -EACCES;
	if (rd(0xf8ab0080) & 0x10) return -EACCES; /* DDR wake disabled */
	/* A running authenticated runtime-check policy must not be silently
	 * replaced by newly invented vectors or by suppressing the check flag.
	 */
	if (rd(0xf8ab0084) & 0x100000) return -EOPNOTSUPP;
	/* NAGRA's C51 branch intentionally skips DDRPHY save/selfrefresh; its
	 * OEM preparation is not the generic CV200 path. Vendor7 may select
	 * VERIMATRIX_ULTRA's different image/TEE service; identity alone cannot
	 * authorize selecting the non-Ultra image.
	 */
	if (ca_chip) {
		switch (ca_vendor) {
		case 2: case 3: case 5: case 6: case 8: case 0xb: case 0xc: case 0xe:
			break;
		default: return -EOPNOTSUPP;
		}
	}
	return 0;
}
static int load_mcu(void)
{
	int rc = security();
	if (rc) return rc;
	if (rd(START)) return -EBUSY;
	for (u32 n = 0; n < sizeof(c51_code) / sizeof(c51_code[0]); n++)
		wr(MCU + n * 4, c51_code[n]);
	for (u32 n = 0; n < sizeof(c51_code) / sizeof(c51_code[0]); n++)
		if (rd(MCU + n * 4) != c51_code[n]) return -EIO;
	owned = 1;
	return 0;
}
/* BSP ddr_wakeup_check/main.c + hash.c protocol, with bounded waits and
 * checked errors. This is SHA1, not HMAC/key-ladder access. The five raw
 * digest-register words preserve exactly the BSP/BootROM byte convention.
 */
static int prepare_wake_hash(void)
{
	if (!ca_chip || !(rd(0xf8ab0084) & (1U << 24))) return 0;
	u64 h = 0xf9a10000;
	u32 old = rd(CRG + 0xc4), digest[5];
	if ((old & 1) && !(rd(h + 8) & 1)) return -EBUSY;
	pm_clean_all();
	wr(CRG + 0xc4, old | 0x10); delay_us(10);
	wr(CRG + 0xc4, (old & ~0x10U) | 1); delay_us(10);
	int rc = wait_mask(h + 8, 1, 1);
	if (rc) goto out;
	/* C51 SetDDRWakeUpParams fixes address0, length10MiB, count1. */
	wr(h, 0xa00040); wr(h + 4, 0);
	wr(h + 0xc, rd(h + 0xc) & ~7U); wr(h + 0x10, 1);
	rc = wait_mask(h + 8, 8, 8); if (rc) goto out;
	wr(h + 0x14, 0); wr(h + 0x18, 0xa00000);
	rc = wait_mask(h + 0x20, 0xffffffffU, 0xa00000); if (rc) goto out;
	wr(h + 0xc, rd(h + 0xc) | 1);
	for (u32 n = 0; n < 16; n++) {
		rc = wait_mask(h + 8, 8, 8); if (rc) goto out;
		wr(h + 0x1c, n == 0 ? 0x80 : n == 15 ? 5 : 0);
	}
	rc = wait_mask(h + 8, 1, 1); if (rc) goto out;
	if (rd(h + 8) & 0xf0) { rc = -EIO; goto out; }
	for (u32 n = 0; n < 5; n++) digest[n] = rd(h + 0x30 + n * 4);
	for (u32 n = 0; n < 5; n++) wr(SYS + 0xf6c + n * 4, digest[n]);
out:
	/* Reset only the engine acquired above, then restore its clock field. */
	wr(CRG + 0xc4, rd(CRG + 0xc4) | 0x10);
	wr(CRG + 0xc4, old);
	return rc;
}
static void restore_gen(void)
{
	wr(SYS + 0xa4, saved_gen[0]); wr(SYS + 0xf8, saved_gen[1]);
	wr(SYS + 0xb0, saved_gen[2]); wr(SYS + 0xb4, saved_gen[3]);
	wr(SYS + 0xbc, saved_gen[4]); wr(SYS + 0xcc, saved_gen[5]);
	for (u32 n = 0; n < 5; n++) wr(SYS + 0xf6c + n * 4, saved_gen[n + 6]);
	/* BootROM clears the GPU corner byte; Linux's selected OPP bin survives. */
	wr(SYS + 0xc4, saved_svb);
}
static void save_hardware(void)
{
	pwm[0] = rd(PMC + 0x18); pwm[1] = rd(PMC + 0x20);
	for (u32 n = 0; n < 7; n++) {
		pll[n][0] = rd(CRG + pll_offset[n]);
		pll[n][1] = rd(CRG + pll_offset[n] + 4);
	}
	/* CV200 pm_v100 reads the effective APLL integer divider. Its chip
	 * header also exposes the fractional status used by this snapshot. */
	u32 tuned = rd(CRG + 0x294) & 0xfff;
	if (tuned) {
		pll[0][1] = (pll[0][1] & ~0xfffU) | tuned;
		pll[0][0] = (pll[0][0] & ~0xffffffU) | (rd(CRG + 0x298) & 0xffffff);
	}
	pll_locks = rd(CRG + 0x150) & 0x7f;
	cpu_clock = rd(CRG + 0x48); bus_clock = rd(CRG + 0x58);
	ddr_timer = rd(CRG + 0x128);
	/* BootROM resets the shared access policy during DDR-retaining wake. */
	ir_access = rd(0xf8a80010);
	saved_svb = rd(SYS + 0xc4);
	saved_gen[0] = rd(SYS + 0xa4); saved_gen[1] = rd(SYS + 0xf8);
	saved_gen[2] = rd(SYS + 0xb0); saved_gen[3] = rd(SYS + 0xb4);
	saved_gen[4] = rd(SYS + 0xbc); saved_gen[5] = rd(SYS + 0xcc);
	for (u32 n = 0; n < 5; n++) saved_gen[n + 6] = rd(SYS + 0xf6c + n * 4);

	gic_words = ((rd(GICD + 4) & 31) + 1);
	gic_ctlr = rd(GICD);
	gicc[0] = rd(GICC); gicc[1] = rd(GICC + 4); gicc[2] = rd(GICC + 8);
	gicc[3] = rd(GICC + 0x1c);
	for (u32 n = 0; n < 4; n++) gic_sgi[n] = rd(GICD + 0xf20 + n * 4);
	for (u32 n = 0; n < gic_words; n++) {
		gic_group[n] = rd(GICD + 0x80 + n * 4);
		gic_enable[n] = rd(GICD + 0x100 + n * 4);
		gic_pending[n] = rd(GICD + 0x200 + n * 4);
		gic_active[n] = rd(GICD + 0x300 + n * 4);
	}
	for (u32 n = 0; n < gic_words * 8; n++) {
		gic_priority[n] = rd(GICD + 0x400 + n * 4);
		gic_target[n] = rd(GICD + 0x800 + n * 4);
	}
	for (u32 n = 0; n < gic_words * 2; n++) gic_config[n] = rd(GICD + 0xc00 + n * 4);
}
static void restore_hardware(void)
{
	/* BootROM has already brought DDR back. Never touch its live DPLL. */
	if (rd(CRG + 0x10) != pll[2][0] || rd(CRG + 0x14) != pll[2][1]) fatal();
	/* Execute at BSP's 400MHz safe source while restoring voltage first. */
	wr(CRG + 0x48, 0x206); wr(CRG + 0x48, 0x606);
	/* Put the core bus on its safe source before lowering core voltage or
	 * touching source PLLs; a register write alone is not a mux ACK. */
	wr(CRG + 0x58, 0);
	if (wait_mask(CRG + 0x154, 3U << 12, 0)) fatal();
	wr(PMC + 0x18, pwm[0]); wr(PMC + 0x20, pwm[1]);
	if (rd(PMC + 0x18) != pwm[0] || rd(PMC + 0x20) != pwm[1]) fatal();
	/* Match CV200 c51_resume's voltage-settling interval. */
	delay_us(15000);
	for (u32 n = 0; n < 7; n++) {
		if (n == 2) continue;
		u64 a = CRG + pll_offset[n];
		if (rd(a) != pll[n][0] || rd(a + 4) != pll[n][1]) {
			wr(a + 4, pll[n][1] | (1U << 20));
			wr(a, pll[n][0]); wr(a + 4, pll[n][1]);
		}
	}
	if (wait_mask(CRG + 0x150, pll_locks, pll_locks)) fatal();
	wr(CRG + 0x128, ddr_timer);
	wr(CRG + 0x58, bus_clock);
	if (wait_mask(CRG + 0x154, 3U << 12, (bus_clock & 3U) << 12)) fatal();
	wr(CRG + 0x48, cpu_clock & ~(1U << 10)); wr(CRG + 0x48, cpu_clock);
	/* Replay the exact saved policy, never a fixed permissive value. */
	if (rd(0xf8a80010) != ir_access) {
		wr(0xf8a80010, ir_access);
		if (rd(0xf8a80010) != ir_access) fatal();
	}
	/* Preserve distributor configuration and pending wake events. ENTER
	 * required empty APR/NSAPR; Linux subsequently rebuilds its NS CPU
	 * interface and restores its own enable/active snapshot. */
	wr(GICD, 0);
	for (u32 n = 0; n < gic_words; n++) wr(GICD + 0x80 + n * 4, gic_group[n]);
	for (u32 n = 0; n < gic_words * 8; n++) {
		wr(GICD + 0x400 + n * 4, gic_priority[n]);
		if (n >= 8) wr(GICD + 0x800 + n * 4, gic_target[n]);
	}
	for (u32 n = 1; n < gic_words * 2; n++) wr(GICD + 0xc00 + n * 4, gic_config[n]);
	for (u32 n = 0; n < gic_words; n++) {
		wr(GICD + 0x100 + n * 4, gic_enable[n]);
		wr(GICD + 0x200 + n * 4, n ? gic_pending[n] : gic_pending[n] & 0xffff0000U);
		wr(GICD + 0x300 + n * 4, gic_active[n]);
	}
	for (u32 n = 0; n < 4; n++) wr(GICD + 0xf20 + n * 4, gic_sgi[n]);
	wr(GICC + 4, gicc[1]); wr(GICC + 8, gicc[2]);
	wr(GICC + 0x1c, gicc[3]);
	wr(GICC, gicc[0]); wr(GICD, gic_ctlr);
	restore_gen();
}
static void configure_mcu(int poweroff)
{
	/* CV200 chip enum0x21 + revision0x200. No invented CA vendor/key/GPIO.
	 * wdgon=0 retains DDR for suspend; wdgon=1 cold-resets on IR wake.
	 * dbgmask=1 is the BSP default (power-down suppression mask is 0x4).
	 */
	wr(SYS + 0xb0, 0x02000021 | (ca_chip << 8));
	for (u32 n = 0; n < 16; n++) wr(DATA + n * 4, 0);
	wr(DATA, 0x02000021); wr(DATA + 4, poweroff ? 1 : 0); wr(DATA + 8, 1);
	wr(DATA + 0x1c, !poweroff && (enabled & 2) ? timeout : 0xffffffffU);
	/* GPIO-key type suppresses unsupported keyled hardware accesses. */
	wr(DATA + 0x20, 5);
	wr(DATA + 0x28, ca_vendor);
	/* Raw mode's bounded match loop honors zero keys. The BSP standard
	 * ISR unconditionally compares slot0 even when ir_pmocnum is zero.
	 */
	wr(DATA + 0x30, 4); wr(DATA + 0x34, poweroff || (enabled & 1) ? 1 : 0);
	wr(DATA + 0x38, irlo); wr(DATA + 0x3c, irhi);
	wr(DATA + 0x51c, 0); wr(DATA + 0x52c, 0);
	for (u32 n = 0; n < 4; n++) wr(DATA + 0xff0 + n * 4, 0xffffffffU);
	if (poweroff) {
		/* CV200 SaveStandbyFlag only skips writing GEN0 when wdgon=1;
		 * it does NOT erase a stale retention marker. SystemResume writes
		 * SYS+8=1 (not a watchdog). Remove both old resume entrypoints. */
		wr(SYS + 0x80, 0); wr(SYS + 0xa4, 0); wr(SYS + 0xf8, 0);
	} else {
		wr(SYS + 0xa4, (u64)pm_a32_bridge);
		wr(SYS + 0xf8, (u64)pm_warm_entry);
	}
	/* CA ADVCA_RUN_CHECK consumes GEN15; normal WaitforEnterFlag GEN13. */
	if (ca_chip) wr(SYS + 0xbc, 0x80510001);
	else if (!poweroff) wr(SYS + 0xbc, saved_gen[4]);
	wr(SYS + 0xb4, ca_chip ? 0 : 0x12345678);
}
/* UART0 is the existing cold handoff's PL011: FR.TXFF bit5, byte DR.
 * Never wait indefinitely for diagnostics on a stopped/unavailable UART. */
static void off_puts(const char *s)
{
	for (; *s; s++) {
		u32 tries = 10000;
		while ((rd(0xf8b00018) & (1U << 5)) && --tries) barrier();
		if (!tries) return;
		*(volatile unsigned char *)0xf8b00000UL = *s;
		barrier();
	}
}
static void off_fail(const char *reason) __attribute__((noreturn));
static void off_fail(const char *reason)
{
	__asm__ volatile("msr daifset, #0xf\n\tisb" ::: "memory");
	off_puts("CVPM SYSTEM_OFF failed: "); off_puts(reason);
	off_puts("; halted (not powered off)\r\n");
	fatal();
}
void pm_off_start_failed(void)
{
	off_fail("C51 start rejected");
}
static void system_off(void) __attribute__((noreturn));
static void system_off(void)
{
	__asm__ volatile("msr daifset, #0xf\n\tisb" ::: "memory");
	if (cpu()) off_fail("CPU0 required");
	/* Linux smp_send_stop parks secondaries in NS with monitor state ON.
	 * They are NOT PSCI CPU_OFF. Shutdown has no concurrent NS callers;
	 * do not wait on a bakery ticket or fabricate OFF states. Reject any
	 * unfinished secure transition rather than acquiring an unbounded lock.
	 */
	barrier();
	for (u32 n = 0; n < 4; n++)
		if (choosing[n] || ticket[n] || (state[n] != ON && state[n] != OFF))
			off_fail("CPU transition in progress");
	if (state[0] != ON || sleeping || !off_armed || !owned)
		off_fail("poweroff not armed/owned");
	off_armed = 0; armed = 0; wake_valid = 0;
	if (security()) off_fail("security policy rejected");
	if (rd(START)) off_fail("C51 already running");
	/* No hardware snapshot, DDR hash/PHY save, retention or pm_warm path.
	 * Recheck the validated, exclusively acquired image before handoff. */
	for (u32 n = 0; n < sizeof(c51_code) / sizeof(c51_code[0]); n++)
		if (rd(MCU + n * 4) != c51_code[n]) off_fail("C51 image changed");
	configure_mcu(1);
	if (rd(SYS + 0x80) || rd(SYS + 0xa4) || rd(SYS + 0xf8) ||
	    rd(SYS + 0xb0) != (0x02000021 | (ca_chip << 8)) ||
	    rd(DATA) != 0x02000021 || rd(DATA + 4) != 1 || rd(DATA + 8) != 1 ||
	    rd(DATA + 0x1c) != 0xffffffffU || rd(DATA + 0x20) != 5 ||
	    rd(DATA + 0x28) != ca_vendor || rd(DATA + 0x30) != 4 ||
	    rd(DATA + 0x34) != 1 || rd(DATA + 0x38) != irlo || rd(DATA + 0x3c) != irhi ||
	    rd(DATA + 0xc) || rd(DATA + 0x10) || rd(DATA + 0x2c) ||
	    rd(DATA + 0x51c) || rd(DATA + 0x52c) ||
	    rd(SYS + 0xb4) != (ca_chip ? 0 : 0x12345678) ||
	    (ca_chip && rd(SYS + 0xbc) != 0x80510001))
		off_fail("C51 configuration rejected");
	pm_off_wait();
}
void pm_init(void)
{
	for (unsigned char *p = __pm_bss_start; p < __pm_bss_end; p++) *p = 0;
	for (u32 n = 0; n < 4; n++) state[n] = STOPPING;
	state[0] = ON;
	barrier();
}
void pm_secondary(void)
{
	u32 c = cpu();
	/* OFF is a secure-only WFE standby, not a claim of core power removal.
	 * Clean all private NS cache data and leave coherency before publishing
	 * OFF. EL3's MMU/cache are off, so subsequent monitor Device accesses
	 * cannot dirty a private cache. SEV can wake this secure park for CPU_ON;
	 * a masked WFI could not be released by SEV and would deadlock hotplug.
	 */
	pm_clean_private();
	u64 v;
	__asm__ volatile("mrs %0, S3_1_C15_C2_1" : "=r"(v));
	v &= ~0x40UL;
	__asm__ volatile("msr S3_1_C15_C2_1, %0\n\tdsb sy\n\tisb" :: "r"(v) : "memory");
	lock(); state[c] = OFF; unlock(); event();
	for (;;) {
		barrier();
		if (state[c] == PENDING) {
			lock();
			u64 e = entry[c], arg = context[c];
			state[c] = ON; unlock();
			pm_cpu_on_launch(e, arg);
		}
		__asm__ volatile("wfe" ::: "memory");
	}
}
void pm_warm(void)
{
	if (cpu() != 0 || sleeping != 0x4356504d || !owned) fatal();
	/* Read once before stopping/restarting C51: cause0 is valid IR, never a
	 * fabricated default. Poisoned/stale/invalid data remains unavailable.
	 */
	wake[0] = rd(DATA + 0xff8); wake[1] = rd(DATA + 0xffc);
	wake[2] = rd(DATA + 0xff0); wake[3] = rd(DATA + 0xff4);
	wake_valid = wake[0] <= 5 && wake[1] != 0xffffffffU;
	wr(START, 0);
	if (rd(START)) fatal();
	restore_hardware();
	/* CV200 BSP c51_resume clears the BootROM retention-resume marker. */
	wr(SYS + 0x80, 0);
	if (rd(SYS + 0x80)) fatal();
	sleeping = 0; armed = 0;
	/* MCU/system reset also stopped all secure secondary parks. Rearm them
	 * via the same cold EL3 secondary route, never release NS execution.
	 */
	wr(CRG + 0x50, rd(CRG + 0x50) | 0xee00U);
	for (u32 n = 1; n < 4; n++) state[n] = STOPPING;
	barrier();
	wr(0xf8a80034, 0x11000000);
	wr(0xf8a80030, rd(0xf8a80030) | 15);
	u32 old = rd(CRG + 0x48);
	wr(CRG + 0x48, 0x206); wr(CRG + 0x48, 0x606);
	wr(CRG + 0x50, rd(CRG + 0x50) & ~0xee00U);
	wr(CRG + 0x48, old & ~(1U << 10)); wr(CRG + 0x48, old);
	for (u32 n = 1; n < 4; n++) {
		u32 tries = 10000;
		while (state[n] != OFF && tries--) delay_us(10);
		if (state[n] != OFF) fatal();
	}
	pm_launch(entry[0], context[0]);
}
static int feature(u32 fid)
{
	switch (fid) {
	case 0x84000000: case 0x84000002:
	case 0x84000003: case 0xc4000003:
	case 0x84000004: case 0xc4000004:
	case 0x84000008: case 0x8400000a: case 0x80000000:
		return 0;
	default: return -1;
	}
}
/* ---- ADVCA key ladder + DMX key-group service (secure state only) ----
 * ---- ADVCA 密钥梯 + DMX 密钥组服务（只能在安全态做）----
 *
 * 下面这些操作普通内核驱动做不到：相关寄存器被安全滤波（写下去会被静默丢弃），
 * 而且控制字永远不会出现在 CPU 可见的总线上，所以解密必须在安全世界内完成，
 * 结果直接落进解扰器的密钥 RAM。
 * None of this can be done by an ordinary kernel driver: the registers are
 * secure-filtered (writes are dropped silently) and the control word never
 * becomes visible to the CPU, so the decryption has to finish inside the
 * secure world and land directly in the demux key RAM.
 *
 *   cmd0  status: CA_STATE, CA_CONFIG, OTP_PV1                        (read)
 *   cmd0  状态：CA_STATE / CA_CONFIG / OTP_PV1（只读，不含任何密钥）
 *   cmd1  load a 16-byte session key into the ladder, then arm every key
 *         group for ciphertext and report the CW_SECURE_FLAG read-back.
 *   cmd1  装载 16 字节会话密钥（KL_SEC_EN + 两次 MISC 传输，MISC_CTRL=0
 *         表示 TDES、密钥梯第 3 级），随后把全部密钥组置为"吃密文"，
 *         并在 x1 返回 CW_SECURE_FLAG 的读回值。
 *   cmd2  decrypt the card's 16-byte cipher CW into demux key group
 *         key_addr = slot*2 + parity; the plaintext never leaves the block.
 *   cmd2  把卡给的 16 字节密文 CW 解进 DMX 密钥组，key_addr=组*2+奇偶，
 *         明文不出硬件
 *   cmd3  clear one key group through the secure CW registers.
 *         Only the secure CPU may touch 0xF9C03E00/0x3E04, so the kernel
 *         cannot do this at all: its writes to 0x3B80 land in the plain key
 *         RAM that a ciphertext group never reads.
 *   cmd3  清空一个密钥组（走安全态 CW 寄存器 0xF9C03E00/0x3E04）。
 *         非安全态写 0x3B80 只落在明文密钥 RAM，吃密文的组根本不读它，
 *         所以这件事内核做不了。
 *
 * 不再提供"按地址写任意 ADVCA/DMX 寄存器"的命令：它把整个 0xF8A90000 页
 * 开放给非安全态，等于让 root 绕过驱动的锁去改 KL_SEC_EN、DIN 窗口和安全
 * CW 寄存器。绑定 PID/清 CHAN_CW_TAB 这类事由驱动在自己锁内完成，不需要
 * EL3 代劳。
 * There is deliberately no "write an arbitrary ADVCA/DMX register" command:
 * that used to expose the whole 0xF8A90000 page to non-secure code and let
 * root re-programme KL_SEC_EN, the DIN window and the secure CW registers
 * behind the driver's back. PID binding and CHAN_CW_TAB normalisation belong
 * to the driver, inside its own locks.
 */
#define SIP_ADVCA	0xc200a001U
#define ADVCA_CFG	0xf8a90000UL
#define ADVCA_STATE	0xf8a90038UL
#define ADVCA_MISC_CTRL	0xf8a900c0UL
#define ADVCA_DIN0	0xf8a901a0UL
#define ADVCA_KL_SEC_EN	0xf8a90200UL
#define ADVCA_CHIP_ID	0xf8ab0084UL

/* DMX secure window: only the secure CPU may touch 0xF9C03E00..0xF9C03E1F.
 * +0x00/+0x04 mirror the plain CW_SET/CW_DATA pair at 0x3B80/0x3B84, +0x10
 * CW_SECURE_FLAG is a per-group "accepts ciphertext" bitmap, not a switch.
 * DMX 安全窗口只有安全态能碰：+0x00/+0x04 对应明文侧 0x3B80/0x3B84，
 * +0x10 是"每组一位"的吃密文位图（只置 1 位时只有组 0 有效）。 */
#define DMX_SEC_CW_SET		0xf9c03e00UL
#define DMX_SEC_CW_DATA		0xf9c03e04UL
#define DMX_CW_SECURE_FLAG	0xf9c03e10UL
#define DMX_CW_WORD		0x3U
#define DMX_CW_PARITY		(1U << 8)
#define DMX_CW_GROUP		(0x1fU << 9)
#define DMX_CW_TYPE		(0xffU << 16)
#define DMX_CW_IV		(1U << 24)
#define DMX_KEY_GROUPS		32

/* cmd3 的第一个参数是组号（小整数），和旧 cmd3 的地址参数不可能混淆；
 * 再加一个魔数，避免残留的旧调用把某个组误清。 */
#define ADVCA_CLEAR_MAGIC	0x434c5247U	/* "CLRG" */

/* Bounded poll of the ladder busy bit; EL3 must never spin forever.
 * 有界轮询密钥梯忙位，EL3 里绝不允许死等。 */
static int advca_idle(u32 ms)
{
	for (u32 n = 0; n < ms; n++) {
		if (!(rd(ADVCA_STATE) & (1U << 31)))
			return 0;
		delay_us(1000);
	}
	return -ETIMEDOUT;
}
static u32 advca_xfer(u32 ctrl, const u32 *w)
{
	if (advca_idle(20)) return rd(ADVCA_STATE);
	for (u32 n = 0; n < 4; n++)
		wr(ADVCA_DIN0 + n * 4, w[n]);
	wr(ADVCA_MISC_CTRL, ctrl);
	advca_idle(50);
	return rd(ADVCA_STATE);
}
/* 清一个密钥组：往安全态 CW 寄存器写全 0（奇偶 × 2 字）。
 * Clear one key group by writing zeros through the secure CW registers.
 * A ciphertext group reads the secure key RAM, which 0x3B80 cannot reach. */
static int dmx_clear_group(u32 group)
{
	if (group >= DMX_KEY_GROUPS)
		return -EINVAL;
	/* 未 arm 时不许写：安全窗口的写是"一次性"的，先写这里会把
	 * CW_SECURE_FLAG 锁死在 0，之后整台机器只剩组 0 能解。
	 * Refuse before the flag is armed: the window takes one write per boot,
	 * so clearing first would lock CW_SECURE_FLAG at 0 for good. */
	if (rd(DMX_CW_SECURE_FLAG) != 0xffffffffU)
		return -EAGAIN;
	for (u32 parity = 0; parity < 2; parity++) {
		for (u32 word = 0; word < 2; word++) {
			u32 ctrl = rd(DMX_SEC_CW_SET);

			ctrl &= ~(DMX_CW_WORD | DMX_CW_PARITY | DMX_CW_GROUP |
				  DMX_CW_TYPE | DMX_CW_IV);
			ctrl |= word | ((group & 0x1fU) << 9);
			if (parity)
				ctrl |= DMX_CW_PARITY;
			wr(DMX_SEC_CW_SET, ctrl);
			wr(DMX_SEC_CW_DATA, 0);
		}
	}
	rd(DMX_SEC_CW_DATA);
	return 0;
}
static void advca_smc(struct pm_frame *f)
{
	static const u32 k0[4] = { 0x00000001, 0, 0, 0 };
	u64 a[8];
	u32 st;

	for (u32 n = 0; n < 8; n++) a[n] = f->x[n];
	__asm__ volatile("msr daifset, #0xf\n\tisb" ::: "memory");
	lock();
	switch ((u32)a[1]) {
	case 0: /* identity and ladder state only, never key material
		 * 只报身份和密钥梯状态，不返回任何密钥 */
		f->x[0] = 0;
		f->x[1] = rd(ADVCA_STATE);
		f->x[2] = rd(ADVCA_CFG);
		f->x[3] = rd(ADVCA_CHIP_ID);
		break;
	case 1: { /* session key in x3..x6; x7 bit31 selects an extended alg
		 * x3..x6 是 16 字节会话密钥；x7 的 bit31 表示走扩展算法选择 */
		u32 sk[4] = { (u32)a[3], (u32)a[4], (u32)a[5], (u32)a[6] };
		u32 ex = (u32)a[7], alg = 0;

		if (!(rd(ADVCA_CFG) & 1)) { f->x[0] = (u64)-2; break; }
		if (ex & 0x80000000U)
			alg = (((ex >> 2) & 1) << 2) | (((ex >> 7) & 1) << 7);
		wr(ADVCA_KL_SEC_EN, 0x7fff);
		advca_xfer(alg, k0);
		st = advca_xfer(alg | 1, sk);
		f->x[0] = st;
		/* Every demux group must accept ciphertext before a CW is written
		 * anywhere other than group 0.  This has to happen *after* the two
		 * MISC transfers: writing the flag while the ladder is still idle
		 * is dropped silently and leaves only group 0 working, which is
		 * exactly why the kernel used to do it again from EL1.
		 * 全部密钥组必须吃密文，否则只有组 0 有效。这一步必须放在两次
		 * MISC 传输之后 —— 密钥梯还没 arm 时写这个窗口会被静默丢弃，
		 * 以前内核就是因此在 EL1 又补写了一次。
		 * The window accepts one write per boot, so verify the read-back,
		 * retry once, and hand the value to Linux in x1 for logging. */
		if (!(st & 0xf)) {
			for (u32 n = 0; n < 2; n++) {
				if (rd(DMX_CW_SECURE_FLAG) == 0xffffffffU)
					break;
				wr(DMX_CW_SECURE_FLAG, 0xffffffffU);
			}
			f->x[1] = rd(DMX_CW_SECURE_FLAG);
		}
		break;
	}
	case 2: { /* x2=key_addr(slot*2+parity), x3..x6=16 bytes of cipher CW
		 * x2=key_addr(组*2+奇偶)，x3..x6=16 字节密文 CW */
		u32 cw[4] = { (u32)a[3], (u32)a[4], (u32)a[5], (u32)a[6] };
		u32 key_addr = (u32)a[2] & 0xff;
		u32 ex = (u32)a[7];
		u32 ctrl;

		if (ex & 0x80000000U)
			ctrl = (ex & 3) |
			       (((ex >> 2) & 1) << 2) |	/* tdes_aes_sel 算法选择 */
			       (((ex >> 3) & 1) << 3) |	/* target_sel 目标选择 */
			       (((ex >> 7) & 1) << 7) |	/* sm4 */
			       (key_addr << 8) |
			       (((ex >> 8) & 0xff) << 16);	/* dsc_mode 解扰模式 */
		else
			ctrl = 2 | (key_addr << 8);
		f->x[0] = advca_xfer(ctrl, cw);
		break;
	}
	case 3: { /* clear one key group: x2=group, x3=magic, x0=status
		 * 清一个密钥组：x2=组号，x3=魔数，x0=状态 */
		u32 group = (u32)a[2];

		if (group >= DMX_KEY_GROUPS || (u32)a[3] != ADVCA_CLEAR_MAGIC) {
			f->x[0] = (u64)-1;
			break;
		}
		f->x[0] = (u64)(long)dmx_clear_group(group);
		break;
	}
	default:
		f->x[0] = (u64)-1;
	}
	unlock();
}
void pm_dispatch(struct pm_frame *f)
{
	u64 a[8];
	for (u32 n = 0; n < 8; n++) a[n] = f->x[n];
	f->x[0] = -1UL;
	u32 fid = a[0], c = cpu();
	if (a[0] != fid) return;
	if (fid == 0x80000000) { f->x[0] = 0x10002; return; }
	if (fid == 0x84000000) { f->x[0] = 0x10000; return; }
	if (fid == 0x8400000a) { f->x[0] = feature(a[1]); return; }
	/* Standard PSCI SYSTEM_OFF is terminal even when prerequisites fail. */
	if (fid == 0x84000008) system_off();
	if (fid == 0x84000003 || fid == 0xc4000003) {
		if (fid == 0x84000003) { a[1] = (u32)a[1]; a[2] = (u32)a[2]; a[3] = (u32)a[3]; }
		if (a[1] >= 4 || !valid_entry(a[2])) { f->x[0] = -2UL; return; }
		for (u32 n = 0; state[a[1]] == STOPPING && n < 10000; n++) delay_us(10);
		lock();
		u32 target = a[1];
		if (state[target] == ON) f->x[0] = -4UL;
		else if (state[target] != OFF) f->x[0] = -5UL;
		else if (sleeping) f->x[0] = -3UL;
		else {
			entry[target] = a[2]; context[target] = a[3];
			state[target] = PENDING; f->x[0] = 0;
		}
		unlock(); event(); return;
	}
	if (fid == 0x84000004 || fid == 0xc4000004) {
		if (fid == 0x84000004) { a[1] = (u32)a[1]; a[2] = (u32)a[2]; }
		if (a[1] >= 4 || a[2]) { f->x[0] = -2UL; return; }
		lock(); f->x[0] = state[a[1]] == STOPPING ? PENDING : state[a[1]]; unlock(); return;
	}
	if (fid == 0x84000002) {
		lock(); state[c] = STOPPING; unlock();
		pm_secondary();
	}
	/* ADVCA uses its own fid so the SIP namespace stays intact.
	 * ADVCA 用自己的 fid，不改动 SIP 命名空间。 */
	if (fid == SIP_ADVCA) { advca_smc(f); return; }
	if (fid != SIP) return;
	for (u32 n = 0; n < 18; n++) f->x[n] = 0;
	if (a[1] == 0) { f->x[0] = 0x4356504d; f->x[1] = 2; f->x[2] = 7; return; }
	/* Linux prepares and unwinds before/after secondary CPU offlining.
	 * CONFIG, CONFIG_POWEROFF, LAST_WAKE and CANCEL use lock-protected
	 * state; only ENTER requires CPU0's saved execution/hardware context.
	 */
	if (c && a[1] == 2) { f->x[0] = -(u64)EINVAL; return; }
	lock();
	switch (a[1]) {
	case 1:
		armed = 0; off_armed = 0; wake_valid = 0;
		if (a[2] > 0xffffffffUL || a[3] > 0xffffffffUL || a[4] > 0xffffffffUL ||
		    !a[5] || (a[5] & ~3UL) ||
		    ((a[5] & 2) ? (!a[4] || a[4] == 0xffffffffUL) : a[4] != 0xffffffffUL)) {
			f->x[0] = -(u64)EINVAL; break;
		}
		f->x[0] = (u64)(long)load_mcu();
		if (!f->x[0]) {
			irlo = a[2]; irhi = a[3]; timeout = a[4]; enabled = a[5]; armed = 1;
			f->x[1] = 0x1ae4b668; /* first32 SHA256 of exact LE C51 image */
		}
		break;
	case 2:
		if (!valid_entry(a[2]) || a[3]) { armed = 0; f->x[0] = -(u64)EINVAL; break; }
		if (!armed || !owned) { f->x[0] = -(u64)EACCES; break; }
		armed = 0;
		f->x[0] = (u64)(long)security();
		if (f->x[0]) { armed = 0; break; }
		if (rd(START) || state[1] != OFF || state[2] != OFF || state[3] != OFF) {
			f->x[0] = -(u64)EBUSY; armed = 0; break;
		}
		if (!hardware_quiescent()) { f->x[0] = -(u64)EBUSY; break; }
		entry[0] = a[2]; context[0] = a[3];
		save_hardware();
		f->x[0] = (u64)(long)prepare_wake_hash();
		if (f->x[0]) { restore_gen(); break; }
		/* Hash preparation can take time. Recheck late wake interrupts as
		 * BSP PSCI does before entering an irreversible power transition. */
		if (interrupt_pending()) {
			restore_gen(); f->x[0] = -(u64)EBUSY; break;
		}
		configure_mcu(0); sleeping = 0x4356504d;
		unlock();
		pm_deep_wait();
		/* Only an actual MCU-start readback failure returns normally. */
		lock(); sleeping = 0; restore_gen(); f->x[0] = -(u64)EIO;
		break;
	case 3:
		if (!wake_valid) f->x[0] = -(u64)ENODATA;
		else {
			f->x[0] = 0;
			for (u32 n = 0; n < 4; n++) f->x[n + 1] = wake[n];
			wake_valid = 0;
		}
		break;
	case 4:
		armed = 0; off_armed = 0; wake_valid = 0;
		if (owned) {
			wr(START, 0);
			f->x[0] = rd(START) ? -(u64)EIO : 0;
			if (!f->x[0]) owned = 0;
		} else f->x[0] = 0;
		break;
	case 5: /* CONFIG_POWEROFF: one raw IR key, no inherited suspend timer. */
		armed = 0; off_armed = 0; wake_valid = 0;
		if (a[2] > 0xffffffffUL || a[3] > 0xffffffffUL ||
		    a[4] != 0xffffffffUL || a[5] != 1) {
			f->x[0] = -(u64)EINVAL; break;
		}
		f->x[0] = (u64)(long)load_mcu();
		if (!f->x[0]) {
			irlo = a[2]; irhi = a[3]; timeout = 0xffffffffU; enabled = 1;
			off_armed = 1;
			f->x[1] = 0x1ae4b668;
		}
		break;
	default: f->x[0] = -(u64)EINVAL; break;
	}
	unlock();
}
