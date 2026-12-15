// SPDX-License-Identifier: GPL-2.0
#ifndef LKL_BTRFS_CONTROL_H
#define LKL_BTRFS_CONTROL_H

#include <stdint.h>
#include <linux/btrfs.h>
#include <linux/fs.h>
#include <sys/socket.h>
#include <sys/ioctl.h>

#define CONTROL_VERSION 1
#define ADD_MEMBER _IO(0xb7, 0xe6)
#define MEMBER_READY 1
#define CONTROL_MAX (16U * 1024 * 1024 + 4096U)
struct endpoint {
    unsigned char bytes[16];
};
struct backing_device {
    char path[BTRFS_DEVICE_PATH_NAME_MAX];
};
struct internal_handle {
    unsigned char verifier[16];
    int32_t fd;
    uint32_t reserved;
    uint64_t nodeid; /* Private GET_INTERNAL only, pinned by the host fd. */
};
struct guest_identity {
    uint64_t dev, ino;
};
#define GET_ENDPOINT _IOR(0xb7, 0xe0, struct endpoint)
#define GET_INTERNAL _IOR(0xb7, 0xe1, struct internal_handle)
#define GET_GUEST_IDENTITY _IOR(0xb7, 0xe3, struct guest_identity)
#define GET_BACKING_DEVICE _IOR(0xb7, 0xe4, struct backing_device)

struct request {
    uint32_t version;
    uint32_t command;
    uint32_t bytes;
    uint32_t reserved;
    uint64_t scalar;
};
struct reply {
    int64_t result;
};
struct handles {
    int fd[2];
    unsigned int count;
};

enum layout {
    UNSUPPORTED,
    FIXED,
    SCALAR,
    CLONE,
    CLONE_RANGE,
    MAKE_SUBVOL,
    SNAPSHOT,
    OLD_SNAPSHOT,
    SPACE,
    SEARCH,
    EXTENT_MAP,
    STREAM,
    ENCODED_WRITE,
    DATA_CONTAINER,
};
enum layout ioctl_layout(unsigned int cmd);
int make_endpoint(const struct endpoint *id, int server);
int send_request(int socket, const struct request *r, const struct handles *handles);
int recv_request(int socket, struct request *r, struct handles *handles);
int send_all(int socket, const void *buf, size_t n);
int recv_all(int socket, void *buf, size_t n);
/* Returns the combined fixed and inline lengths, or a negative errno. */
long wire_size(unsigned int cmd, const void *fixed, size_t encoded_bytes);
#endif
