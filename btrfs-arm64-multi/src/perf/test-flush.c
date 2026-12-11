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

int lkl_printf(const char *fmt, ...)
{
    (void)fmt;
    return 0;
}

int virtio_dev_setup(struct virtio_dev *dev, int queues, int count)
{
    (void)dev; (void)queues; (void)count;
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
    assert(req->type == LKL_DEV_BLK_TYPE_FLUSH);
    assert(req->count == 0);
    calls++;
    return host_status;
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
    puts("FLUSH completion, sync error propagation and feature negotiation: OK");
    return 0;
}
