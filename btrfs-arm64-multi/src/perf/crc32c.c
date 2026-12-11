// SPDX-License-Identifier: GPL-2.0
/* Preserve Linux's raw, incremental CRC32C ABI (no initial/final xor). */
#include <arm_acle.h>
#include <asm/hwcap.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
#include <sys/auxv.h>

extern uint32_t __crc32c_le_base(uint32_t crc, const void *data, size_t len);
static int have_crc32;

#ifdef LKLFUSE_CRC_DRIVER_LABEL
/* Added by build.sh only for the SHA-256-pinned SDK. This is the crypto
 * algorithm's writable driver-name field, not executable kernel code.
 * Btrfs 6.6 recognizes accelerated CRC by the absence of "generic" here. */
extern char lklfuse_crc_driver_name[64];
static void crc32c_label_driver(void)
{
    if (have_crc32 && !strcmp(lklfuse_crc_driver_name, "crc32c-generic"))
        memcpy(lklfuse_crc_driver_name, "crc32c-lklhw", sizeof("crc32c-lklhw"));
}
#endif

__attribute__((constructor))
static void crc32c_init(void)
{
    have_crc32 = !!(getauxval(AT_HWCAP) & HWCAP_CRC32);
#ifdef LKLFUSE_CRC_DRIVER_LABEL
    /* Constructors run before lkl_start_kernel registers the algorithm.
     * Software-only hosts keep the generic name and scheduling policy. */
    crc32c_label_driver();
#endif
}

__attribute__((target("+crc")))
static uint32_t crc32c_arm64(uint32_t crc, const unsigned char *p, size_t len)
{
    while (len >= 8) {
        uint64_t word;
        /* memcpy supports unaligned buffers without aliasing violations. */
        memcpy(&word, p, sizeof(word));
        crc = __crc32cd(crc, word);
        p += 8;
        len -= 8;
    }
    while (len--)
        crc = __crc32cb(crc, *p++);
    return crc;
}

uint32_t __crc32c_le(uint32_t crc, const void *data, size_t len)
{
    if (have_crc32)
        return crc32c_arm64(crc, data, len);
    return __crc32c_le_base(crc, data, len);
}
