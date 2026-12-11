// SPDX-License-Identifier: GPL-2.0
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
/* Test the optional driver label without defining a duplicate SDK symbol. */
#define LKLFUSE_CRC_DRIVER_LABEL
#define lklfuse_crc_driver_name test_driver_name
char test_driver_name[64] = "crc32c-generic";
#include "crc32c.c"

/* Independent bitwise reference. */
static uint32_t reference(uint32_t crc, const void *data, size_t len)
{
    const unsigned char *p = data;
    while (len--) {
        crc ^= *p++;
        for (int bit = 0; bit < 8; bit++)
            crc = (crc >> 1) ^ (0x82f63b78U & -(crc & 1));
    }
    return crc;
}

#ifndef LKLFUSE_TEST_PINNED_CRC
uint32_t __crc32c_le_base(uint32_t crc, const void *data, size_t len)
{
    return reference(crc, data, len);
}
#endif

int main(void)
{
    unsigned char data[8192 + 8];
    uint32_t random = 1;
    for (size_t i = 0; i < sizeof(data); i++) {
        random = random * 1664525U + 1013904223U;
        data[i] = random >> 24;
    }
    int supported = have_crc32;
    for (int mode = 0; mode <= supported; mode++) {
        have_crc32 = mode;
        strcpy(test_driver_name, "crc32c-generic");
        crc32c_label_driver();
        assert(!strcmp(test_driver_name, mode ? "crc32c-lklhw" : "crc32c-generic"));
        assert(~__crc32c_le(~0U, "123456789", 9) == 0xe3069283U);
        assert(__crc32c_le(0x12345678, NULL, 0) == 0x12345678);
        for (size_t off = 0; off < 8; off++) {
            for (size_t len = 0; len <= 8192; len += len < 64 ? 1 : 127) {
                uint32_t seed = (uint32_t)len * 31337U;
                uint32_t expected = reference(seed, data + off, len);
                assert(__crc32c_le_base(seed, data + off, len) == expected);
                assert(__crc32c_le(seed, data + off, len) == expected);
                size_t split = len / 3;
                uint32_t first = __crc32c_le(seed, data + off, split);
                assert(__crc32c_le(first, data + off + split, len - split) == expected);
            }
        }
    }
    printf("CRC32C known vector, seeds, unaligned buffers, incremental and fallback: OK (hardware=%d)\n", supported);
    return 0;
}
