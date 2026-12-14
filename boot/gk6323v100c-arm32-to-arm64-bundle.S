/* SPDX-License-Identifier: GPL-2.0-only */
/*
 * GK6323V100C (CM311-5S-ZG) cold-boot AArch32 to AArch64 BL31 trampoline.
 *
 * U-Boot loads this standalone gzip uImage (-A arm -O u-boot -T standalone)
 * at 0x12000000 via a single:
 *   mmc read 0 0x1FFFFC0 0x1800 0x8000; bootm 0x1FFFFC0
 *
 * Before requesting the AArch64 warm reset into BL31 (0x08020000), unpack the
 * embedded BL31, DTB, and Linux ARM64 Image to their fixed physical addresses
 * and populate the bl31_params structure expected by BL31 at PA 0x0.
 */

	.syntax unified
	.arch armv7-a
	.arm
	.section .text.start, "ax", %progbits
	.global _start
	.type _start, %function

	.equ	BL31_ADDR,		0x08020000
	.equ	BL31_CLEAR_SIZE,	0x00200000
	.equ	DTB_ADDR,		0x00020000
	.equ	IMAGE_ADDR,		0x02000000
	.equ	PARAMS_ADDR,		0x00010000
	.equ	BL32_EP_ADDR,		0x00010040
	.equ	BL33_EP_ADDR,		0x000100a0
	.equ	BL33_SPSR_EL1H,		0x000003c5

_start:
	cpsid	if

	ldr	r0, =message_banner
	bl	puts

	/* Zero full 2 MiB BL31 window, then unpack non-zero BL31 image. */
	ldr	r0, =BL31_ADDR
	ldr	r1, =BL31_CLEAR_SIZE
	bl	zero_mem

	ldr	r0, =arm64_bl31
	ldr	r1, =BL31_ADDR
	ldr	r2, =arm64_bl31_end - arm64_bl31
	bl	copy_blob

	/* Unpack DTB and ARM64 Linux Image. */
	ldr	r0, =arm64_dtb
	ldr	r1, =DTB_ADDR
	ldr	r2, =arm64_dtb_end - arm64_dtb
	bl	copy_blob

	ldr	r0, =arm64_image
	ldr	r1, =IMAGE_ADDR
	ldr	r2, =arm64_image_end - arm64_image
	bl	copy_blob

	/* Build bl31_params / bl32_ep / bl33_ep matching GK6323 Fastboot. */
	ldr	r0, =PARAMS_ADDR
	mov	r1, #0x200
	bl	zero_mem

	ldr	r4, =PARAMS_ADDR
	ldr	r5, =BL32_EP_ADDR
	str	r5, [r4, #0x10]
	ldr	r5, =BL33_EP_ADDR
	str	r5, [r4, #0x20]

	/* bl33_ep_info at BL33_EP_ADDR (offsets match Fastboot 0xc13da0..0xc13df0). */
	ldr	r6, =IMAGE_ADDR
	str	r6, [r5, #0x08]		/* pc = 0x02000000 */
	ldr	r7, =BL33_SPSR_EL1H
	str	r7, [r5, #0x10]		/* spsr = 0x3c5 (EL1h) */
	ldr	r7, =DTB_ADDR
	str	r7, [r5, #0x18]		/* args.arg0 = DTB */
	str	r6, [r5, #0x20]		/* image_base = 0x02000000 */
	ldr	r7, =arm64_image_end - arm64_image
	str	r7, [r5, #0x28]		/* image_size */
	mov	r7, #0x100
	str	r7, [r5, #0x30]
	ldr	r7, =0x00010100
	str	r7, [r5, #0x38]
	ldr	r7, =0x00020000
	str	r7, [r5, #0x40]

	/* Publish bl31_params pointer at physical address 0x0 for BL31 entry. */
	mov	r0, #0
	mov	r1, #0
	str	r4, [r0, #0x0]
	str	r1, [r0, #0x4]
	str	r1, [r0, #0x8]
	str	r1, [r0, #0xc]

	/* Clean all unpacked regions to PoC so AArch64 EL3 sees them after reset. */
	mov	r0, #0
	mov	r1, #0x100
	bl	clean_blob_to_poc

	ldr	r0, =PARAMS_ADDR
	mov	r1, #0x200
	bl	clean_blob_to_poc

	ldr	r0, =DTB_ADDR
	ldr	r1, =arm64_dtb_end - arm64_dtb
	bl	clean_blob_to_poc

	ldr	r0, =IMAGE_ADDR
	ldr	r1, =arm64_image_end - arm64_image
	bl	clean_blob_to_poc

	ldr	r0, =BL31_ADDR
	ldr	r1, =BL31_CLEAR_SIZE
	bl	clean_blob_to_poc

	/* Invalidate I-cache and branch predictor. */
	mov	r0, #0
	mcr	p15, 0, r0, c7, c5, 0
	mcr	p15, 0, r0, c7, c5, 6
	dsb	sy
	isb

	ldr	r0, =message_reset
	bl	puts

	/* Point CPU0 RVBAR to BL31 and switch all 4 cores to AArch64. */
	ldr	r0, =0xf8a80034
	ldr	r1, =BL31_ADDR
	str	r1, [r0]

	ldr	r0, =0xf8a80030
	ldr	r1, [r0]
	dmb	sy
	orr	r1, r1, #0x0f
	dmb	sy
	str	r1, [r0]

	dsb	sy
	isb
	mrc	p15, 0, r0, c12, c0, 2
	orr	r0, r0, #3
	mcr	p15, 0, r0, c12, c0, 2
	isb

1:
	wfi
	b	1b

zero_mem:
	mov	r2, #0
2:
	cmp	r1, #4
	blo	3f
	str	r2, [r0], #4
	subs	r1, r1, #4
	bne	2b
3:
	bx	lr

copy_blob:
	cmp	r2, #4
	blo	5f
4:
	ldr	r3, [r0], #4
	str	r3, [r1], #4
	subs	r2, r2, #4
	cmp	r2, #4
	bhs	4b
5:
	cmp	r2, #0
	bxeq	lr
6:
	ldrb	r3, [r0], #1
	strb	r3, [r1], #1
	subs	r2, r2, #1
	bne	6b
	bx	lr

/* r0=start, r1=size. CTR.DminLine defines the D-cache line in words. */
clean_blob_to_poc:
	add	r1, r0, r1
	mrc	p15, 0, r2, c0, c0, 1
	ubfx	r2, r2, #16, #4
	mov	r3, #4
	lsl	r3, r3, r2
	sub	r2, r3, #1
	bic	r0, r0, r2
	add	r1, r1, r2
	bic	r1, r1, r2
clean_blob_line:
	cmp	r0, r1
	bhs	clean_blob_done
	mcr	p15, 0, r0, c7, c10, 1
	add	r0, r0, r3
	b	clean_blob_line
clean_blob_done:
	dsb	sy
	bx	lr

puts:
	ldrb	r1, [r0], #1
	cmp	r1, #0
	bxeq	lr
7:
	ldr	r2, =0xf8b00018
	ldr	r3, [r2]
	tst	r3, #0x20
	bne	7b
	ldr	r2, =0xf8b00000
	strb	r1, [r2]
	b	puts

message_banner:
	.asciz	"\r\n[CM311-5S/GK6323] A32 to A64 BL31 handoff\r\n"
message_reset:
	.asciz	"[CM311-5S/GK6323] requesting AArch64 warm reset into BL31\r\n"

	.ltorg
	.size _start, . - _start

	.balign 64
arm64_bl31:
	.incbin ARM64_BL31_BIN
arm64_bl31_end:

	.balign 64
arm64_dtb:
	.incbin ARM64_DTB_BIN
arm64_dtb_end:

	.balign 64
arm64_image:
	.incbin ARM64_IMAGE_BIN
arm64_image_end:
