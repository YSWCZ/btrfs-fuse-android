// SPDX-License-Identifier: GPL-2.0
/* Exercise the data-less FLUSH request and propagation of host sync errors. */
#include <assert.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "virtio_blk.c"

struct lkl_host_operations lkl_host_ops;
struct lkl_dev_blk_ops lkl_dev_blk_ops;
static int calls, completions, host_status;
static int expected_type = LKL_DEV_BLK_TYPE_FLUSH, expected_count;

int lkl_printf(const char *fmt, ...)
{
    (void)fmt;
    return 0;
}

int virtio_dev_setup(struct virtio_dev *dev, int queues, int count)
{
    struct virtio_blk_dev *blk = container_of(dev, struct virtio_blk_dev, dev);
    assert(queues == 1 && count == 32);
    assert(dev->device_features & (1ULL << LKL_VIRTIO_BLK_F_FLUSH));
    assert(dev->device_features & (1ULL << LKL_VIRTIO_BLK_F_SEG_MAX));
    assert(le32toh(blk->config.seg_max) == VIRTIO_REQ_MAX_BUFS - 2);
    return 0;
}

int virtio_dev_cleanup(struct virtio_dev *dev)
{
    (void)dev;
    return 0;
}

void virtio_req_complete(struct virtio_req *req, uint32_t len)
{
    (void)req; (void)len;
    completions++;
}

static int request(struct lkl_disk disk, struct lkl_blk_req *req)
{
    (void)disk;
    assert(req->type == (unsigned)expected_type);
    assert(req->count == expected_count);
    if (expected_count) {
        assert(req->sector == 123);
        for (int i = 0; i < expected_count; i++) {
            assert(req->buf[i].iov_len == 4096);
            assert(((unsigned char *)req->buf[i].iov_base)[0] == (unsigned char)i);
        }
    }
    calls++;
    return host_status;
}

static int capacity(struct lkl_disk disk, unsigned long long *bytes)
{
    (void)disk;
    *bytes = 1024 * 1024;
    return 0;
}

int main(void)
{
    struct lkl_dev_blk_ops ops = {.request = request};
    struct virtio_blk_dev dev = {.ops = &ops};
    struct lkl_virtio_blk_outhdr hdr = {.type = htole32(LKL_DEV_BLK_TYPE_FLUSH)};
    struct virtio_blk_req_trailer trailer = {.status = 255};
    struct virtio_req req = {.buf_count = 2, .buf = {
        {.iov_base = &hdr, .iov_len = sizeof(hdr)},
        {.iov_base = &trailer, .iov_len = sizeof(trailer)},
    }};
    assert(!blk_enqueue(&dev.dev, 0, &req));
    assert(calls == 1 && completions == 1);
    assert(trailer.status == LKL_DEV_BLK_STATUS_OK);
    host_status = LKL_DEV_BLK_STATUS_IOERR;
    assert(!blk_enqueue(&dev.dev, 0, &req));
    assert(calls == 2 && completions == 2);
    assert(trailer.status == LKL_DEV_BLK_STATUS_IOERR);
    req.buf[0].iov_len--;
    assert(!blk_enqueue(&dev.dev, 0, &req));
    assert(calls == 2 && completions == 3);
    assert(trailer.status == LKL_DEV_BLK_STATUS_IOERR);
    dev.dev.device_features = 1ULL << LKL_VIRTIO_BLK_F_FLUSH;
    assert(!blk_check_features(&dev.dev));
    dev.dev.driver_features = dev.dev.device_features;
    assert(!blk_check_features(&dev.dev));
    dev.dev.driver_features |= 1ULL << 63;
    assert(blk_check_features(&dev.dev) == -LKL_EINVAL);
    /* A full descriptor chain must preserve every data segment and offset. */
    unsigned char blocks[VIRTIO_REQ_MAX_BUFS - 2][4096];
    req.buf_count = VIRTIO_REQ_MAX_BUFS;
    req.buf[0].iov_len = sizeof(hdr);
    req.buf[VIRTIO_REQ_MAX_BUFS - 1] = (struct iovec){&trailer, sizeof(trailer)};
    for (int i = 0; i < VIRTIO_REQ_MAX_BUFS - 2; i++) {
        memset(blocks[i], i, sizeof(blocks[i]));
        req.buf[i + 1] = (struct iovec){blocks[i], sizeof(blocks[i])};
    }
    hdr.sector = htole64(123);
    expected_count = VIRTIO_REQ_MAX_BUFS - 2;
    for (int type = LKL_DEV_BLK_TYPE_READ; type <= LKL_DEV_BLK_TYPE_WRITE; type++) {
        expected_type = type;
        hdr.type = htole32(type);
        host_status = LKL_DEV_BLK_STATUS_OK;
        assert(!blk_enqueue(&dev.dev, 0, &req));
        assert(trailer.status == LKL_DEV_BLK_STATUS_OK);
        host_status = LKL_DEV_BLK_STATUS_IOERR;
        assert(!blk_enqueue(&dev.dev, 0, &req));
        assert(trailer.status == LKL_DEV_BLK_STATUS_IOERR);
    }
    lkl_host_ops.mem_alloc = malloc;
    lkl_host_ops.mem_free = free;
    ops.get_capacity = capacity;
    struct lkl_disk disk = {.ops = &ops};
    assert(lkl_disk_add(&disk) >= 0);
    assert(!lkl_disk_remove(disk));
    puts("FLUSH, maximum-segment READ/WRITE, I/O errors and SEG_MAX negotiation: OK");
    return 0;
}
