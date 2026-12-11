// SPDX-License-Identifier: GPL-2.0
#define _GNU_SOURCE
#include "members.h"
#include "control.h"
#include <blkid/blkid.h>
#include <uuid/uuid.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <sched.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>
#include <lkl.h>
#include <lkl_host.h>

struct member {
    struct member *next;
    char *input;
    char *path;
    struct lkl_disk disk;
    int claim_fd;
    struct stat st;
    int disk_id;
    unsigned int part;
    char node[32];
    char fsid[37], subid[37];
    bool active;
};

static struct member primary = {.disk.fd = -1, .claim_fd = -1}, *last = &primary;
static int guest_root = -1;
static bool read_only;
/* Serialize changes, but never hold the registry lock across guest I/O or
 * host preparation. FUSE lookups must still be able to resolve device paths. */
static pthread_mutex_t changes = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t registry = PTHREAD_MUTEX_INITIALIZER;

static bool same_file(const struct stat *a, const struct stat *b)
{
    if (S_ISBLK(a->st_mode) && S_ISBLK(b->st_mode))
        return a->st_rdev == b->st_rdev;
    return a->st_dev == b->st_dev && a->st_ino == b->st_ino;
}

static int identify_host(struct member *m, int fd)
{
    char link[64], path[BTRFS_DEVICE_PATH_NAME_MAX];
    if (fstat(fd, &m->st))
        return -errno;
    if (!S_ISREG(m->st.st_mode) && !S_ISBLK(m->st.st_mode))
        return -ENOTBLK;
    snprintf(link, sizeof(link), "/proc/self/fd/%d", fd);
    ssize_t n = readlink(link, path, sizeof(path));
    if (n < 0)
        return -errno;
    if ((size_t)n >= sizeof(path))
        return -ENAMETOOLONG;
    path[n] = 0;
    m->path = strdup(path);
    return m->path ? 0 : -ENOMEM;
}

/* Probe the pinned descriptor. UUID_SUB identifies one member, even for a
 * byte-for-byte copy presented through a different device node. */
static int probe(struct member *m, bool existing, bool force)
{
    blkid_probe pr = blkid_new_probe();
    const char *type = NULL, *fsid = NULL, *subid = NULL;
    if (!pr)
        return -ENOMEM;
    int rc = blkid_probe_set_device(pr, m->disk.fd, 0, 0);
    if (!rc)
        rc = blkid_probe_enable_partitions(pr, 1);
    if (!rc)
        rc = blkid_probe_set_superblocks_flags(pr, BLKID_SUBLKS_TYPE | BLKID_SUBLKS_UUID);
    if (!rc)
        rc = blkid_do_safeprobe(pr);
    if (!rc) {
        blkid_probe_lookup_value(pr, "TYPE", &type, NULL);
        blkid_probe_lookup_value(pr, "UUID", &fsid, NULL);
        blkid_probe_lookup_value(pr, "UUID_SUB", &subid, NULL);
    }
    if (!rc && type && !strcmp(type, "btrfs") && fsid && subid && strlen(fsid) == 36 &&
        strlen(subid) == 36) {
        strcpy(m->fsid, fsid);
        strcpy(m->subid, subid);
    }
    if (existing)
        rc = m->fsid[0] ? 0 : -EINVAL;
    else if (rc == 1 || ((rc == 0 || rc == -2) && force))
        rc = 0;
    else
        rc = rc == 0 || rc == -2 ? -EEXIST : -EIO;
    blkid_free_probe(pr);
    return rc;
}

int members_option(const char *path)
{
    if (!*path)
        return -EINVAL;
    struct member *m = calloc(1, sizeof(*m));
    if (!m)
        return -ENOMEM;
    m->disk.fd = -1;
    m->claim_fd = -1;
    m->input = strdup(path);
    if (!m->input) {
        free(m);
        return -ENOMEM;
    }
    last->next = m;
    last = m;
    return 0;
}

int members_open(const char *name, int part, int ro, const char *type)
{
    if (part < 0 || (primary.next && (part || strcmp(type, "btrfs")))) {
        fprintf(stderr, "--device requires Btrfs partition nodes or filesystem images (part=0)\n");
        return -EINVAL;
    }
    primary.input = strdup(name);
    if (!primary.input)
        return -ENOMEM;
    primary.part = part;
    read_only = ro;
    for (struct member *m = &primary; m; m = m->next) {
        /* Buffered backing writes require the matching FLUSH-capable virtio
         * backend. Keep the original durability policy for normal builds. */
#ifdef LKLFUSE_VIRTIO_FLUSH
        int flags = ro ? O_RDONLY : O_RDWR;
#else
        int flags = ro ? O_RDONLY : O_RDWR | O_DSYNC;
#endif
        /* O_EXCL also excludes a mounted native block device. For regular
         * files flock on the same open description protects the backing image. */
        m->disk.fd = open(m->input, flags | O_CLOEXEC | O_EXCL);
        int e = m->disk.fd < 0 ? -errno : identify_host(m, m->disk.fd);
        if (!e && flock(m->disk.fd, (ro ? LOCK_SH : LOCK_EX) | LOCK_NB) < 0)
            e = -errno;
        if (!e && primary.next)
            e = probe(m, true, false);
        if (!e && m != &primary && strcmp(m->fsid, primary.fsid)) {
            fprintf(stderr, "%s has FSID %s, expected %s\n", m->input, m->fsid, primary.fsid);
            e = -EXDEV;
        }
        for (struct member *p = &primary; !e && p != m; p = p->next)
            if (same_file(&p->st, &m->st) || !strcmp(p->subid, m->subid))
                e = -EEXIST;
        if (e) {
            fprintf(stderr, "Btrfs backing device %s: %s\n", m->input, strerror(-e));
            return e;
        }
        m->active = true;
    }
    return 0;
}

int members_register(void)
{
    for (struct member *m = &primary; m; m = m->next) {
        m->disk_id = lkl_disk_add(&m->disk);
        if (m->disk_id < 0)
            return m->disk_id;
    }
    return primary.disk_id;
}

static int guest_node(struct member *m, bool create)
{
    unsigned int dev;
    int e = lkl_get_virtio_blkdev(m->disk_id, m->part, &dev);
    if (e < 0)
        return e;
    snprintf(m->node, sizeof(m->node), "/dev/%08x", dev);
    if (create) {
        e = lkl_sys_mknod(m->node, LKL_S_IFBLK | 0600, dev);
        if (e < 0)
            m->node[0] = 0;
    }
    return e;
}

int members_scan(void)
{
    int e = guest_node(&primary, false);
    if (e < 0 || !primary.next)
        return e;
    e = lkl_sys_mkdir("/dev", 0700);
    if (e < 0 && e != -EEXIST)
        return e;
    unsigned int ctrl_dev;
    e = lkl_encode_dev_from_sysfs("/sysfs/class/misc/btrfs-control/dev", &ctrl_dev);
    if (e < 0)
        return e;
    e = lkl_sys_mknod("/dev/btrfs-control", LKL_S_IFCHR | 0600, ctrl_dev);
    if (e < 0 && e != -EEXIST)
        return e;
    int ctl = lkl_sys_open("/dev/btrfs-control", LKL_O_RDONLY, 0);
    if (ctl < 0)
        return ctl;
    for (struct member *m = primary.next; m; m = m->next) {
        struct btrfs_ioctl_vol_args a = {0};
        e = guest_node(m, true);
        if (e < 0)
            break;
        strcpy(a.name, m->node);
        e = lkl_sys_ioctl(ctl, BTRFS_IOC_SCAN_DEV, (unsigned long)&a);
        if (e < 0)
            break;
    }
    lkl_sys_close(ctl);
    return e;
}

int members_mounted(const char *mountpoint, int allow_missing)
{
    struct btrfs_ioctl_fs_info_args info = {0};
    int fd = lkl_sys_open(mountpoint, LKL_O_RDONLY | LKL_O_DIRECTORY, 0);
    if (fd < 0)
        return fd;
    int e = lkl_sys_ioctl(fd, BTRFS_IOC_FS_INFO, (unsigned long)&info);
    lkl_sys_close(fd);
    if (e < 0)
        return e;
    size_t n = 0;
    for (struct member *m = &primary; m; m = m->next)
        n++;
    if (!allow_missing && n != info.num_devices) {
        fprintf(stderr, "Btrfs volume has %llu members, supplied %zu\n",
                (unsigned long long)info.num_devices, n);
        return -ENODEV;
    }
    guest_root = lkl_sys_open("/", LKL_O_DIRECTORY | LKL_O_RDONLY, 0);
    return guest_root < 0 ? guest_root : 0;
}

int members_primary_path(char *path, size_t size)
{
    int rc = -ENOENT;
    pthread_mutex_lock(&registry);
    for (struct member *m = &primary; m; m = m->next)
        if (m->active && !m->part) {
            snprintf(path, size, "%s", m->path);
            rc = 0;
            break;
        }
    pthread_mutex_unlock(&registry);
    return rc;
}

void members_device_path(struct btrfs_ioctl_dev_info_args *info)
{
    pthread_mutex_lock(&registry);
    for (struct member *m = &primary; m; m = m->next)
        if (m->active && !m->part && !strcmp((const char *)info->path, m->node)) {
            snprintf((char *)info->path, sizeof(info->path), "%s", m->path);
            break;
        }
    pthread_mutex_unlock(&registry);
}

static int restore_device_root(void)
{
    int e = lkl_sys_fchdir(guest_root);
    return e < 0 ? e : lkl_sys_chroot(".");
}

/* Give this short-lived LKL worker a private cwd/root before accessing the
 * guest device namespace. All FUSE and other administrative threads stay
 * rooted in the mounted filesystem. File descriptors remain shared. */
static int enter_device_root(void)
{
    int e = lkl_sys_unshare(CLONE_FS);
    return e < 0 ? e : restore_device_root();
}

/* At shutdown all FUSE and control workers have stopped. The original
 * mountpoint stays valid even when its initial block device was retired. */
int members_unmount(char *mountpoint)
{
    if (guest_root >= 0) {
        int e = restore_device_root();
        lkl_sys_close(guest_root);
        guest_root = -1;
        if (e < 0)
            return e;
    }
    /* LKL may defer the final mount teardown until after umount returns.
     * Halting immediately can otherwise discard metadata which was never
     * fsynced by an application. Commit before starting that teardown. */
    int fd = lkl_sys_open(mountpoint, LKL_O_RDONLY | LKL_O_DIRECTORY, 0);
    if (fd < 0)
        return fd;
    int sync_error = lkl_sys_syncfs(fd);
    lkl_sys_close(fd);
    int e = lkl_umount_timeout(mountpoint, 0, 1000);
    return sync_error < 0 ? sync_error : e;
}

static int writable(int fd)
{
    struct lkl_statfs st;
    int e = lkl_sys_fstatfs(fd, &st);
    if (e < 0)
        return e;
    return read_only || (st.f_flags & LKL_MS_RDONLY) ? -EROFS : 0;
}

static void publish(struct member *m, bool active)
{
    pthread_mutex_lock(&registry);
    m->active = active;
    last->next = m;
    last = m;
    pthread_mutex_unlock(&registry);
}

static int detach_disk(struct member *m)
{
    if (m->node[0])
        lkl_sys_unlink(m->node);
    if (m->disk_id < 0)
        return 0;
    int e = lkl_disk_remove(m->disk);
    if (e < 0)
        fprintf(stderr, "cannot detach %s: %s (holding backing device until unmount)\n", m->path,
                lkl_strerror(e));
    return e;
}

static void free_member(struct member *m)
{
    if (m->disk.fd >= 0)
        close(m->disk.fd);
    if (m->claim_fd >= 0)
        close(m->claim_fd);
    free(m->path);
    free(m->input);
    if (m != &primary)
        free(m);
}

/* The candidate fd is exclusively opened and pinned by the CLI. Reply READY
 * only after we can address it in this writable guest. The CLI then runs
 * upstream btrfs_prepare_device on that same open file description. */
long members_add(int sock, int fsfd, int hostfd, int force)
{
    int e = writable(fsfd);
    if (e < 0)
        return e;
    if (primary.part)
        return -EOPNOTSUPP;
    e = enter_device_root();
    if (e < 0)
        return e;
    struct member *m = calloc(1, sizeof(*m));
    if (!m)
        return -ENOMEM;
    m->claim_fd = -1;
    m->disk.fd = fcntl(hostfd, F_DUPFD_CLOEXEC, 0);
    m->disk_id = -1;
    pthread_mutex_lock(&changes);
    e = m->disk.fd < 0 ? -errno : identify_host(m, m->disk.fd);
    if (!e && !S_ISBLK(m->st.st_mode))
        e = -ENOTBLK;
    for (struct member *p = &primary; !e && p; p = p->next)
        if (p->disk.fd >= 0 && same_file(&p->st, &m->st))
            e = -EBUSY;
    if (!e && flock(m->disk.fd, LOCK_EX | LOCK_NB) < 0)
        e = -errno;
    if (!e)
        e = probe(m, false, force);
    if (!e && m->fsid[0]) {
        struct btrfs_ioctl_fs_info_args fs = {0};
        unsigned char uuid[16];
        e = lkl_sys_ioctl(fsfd, BTRFS_IOC_FS_INFO, (unsigned long)&fs);
        if (!e && uuid_parse(m->fsid, uuid))
            e = -EINVAL;
        if (!e && !uuid_compare(uuid, fs.fsid))
            e = -EEXIST;
    }
    /* SCM_RIGHTS preserves the CLI's O_DSYNC open description. Reopen the
     * pinned device for the backend so the CLI retains its preparation
     * policy and every member uses the same FLUSH-aware write policy. */
#ifdef LKLFUSE_VIRTIO_FLUSH
    if (!e) {
        char link[64];
        snprintf(link, sizeof(link), "/proc/self/fd/%d", m->disk.fd);
        int fd = open(link, O_RDWR | O_CLOEXEC);
        if (fd < 0)
            e = -errno;
        else {
            /* Retain the original exclusive claim and flock for the whole
             * membership lifetime, including CLI preparation. */
            m->claim_fd = m->disk.fd;
            m->disk.fd = fd;
        }
    }
#endif
    if (!e) {
        m->disk_id = lkl_disk_add(&m->disk);
        e = m->disk_id < 0 ? m->disk_id : guest_node(m, true);
    }
    if (!e) {
        struct timeval unlimited = {0};
        struct reply reply = {.result = MEMBER_READY};
        if (setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &unlimited, sizeof(unlimited)) < 0)
            e = -errno;
        if (!e)
            e = send_all(sock, &reply, sizeof(reply));
        if (!e)
            e = recv_all(sock, &reply, sizeof(reply));
        if (!e && reply.result)
            e = -ECANCELED;
    }
    if (!e) {
        struct btrfs_ioctl_vol_args a = {0};
        strcpy(a.name, m->node);
        e = lkl_sys_ioctl(fsfd, BTRFS_IOC_ADD_DEV, (unsigned long)&a);
    }
    if (!e) {
        publish(m, true);
    } else {
        if (detach_disk(m) < 0) {
            /* Still registered: the virtio backend must keep its fd. */
            publish(m, false);
        } else {
            free_member(m);
        }
    }
    pthread_mutex_unlock(&changes);
    return e;
}

long members_remove(int fsfd, struct btrfs_ioctl_vol_args_v2 *args)
{
    /* Cancellation must bypass the in-flight change and its device-list
     * locks. Linux 6.6 reports an accepted cancellation as ECANCELED. */
    if (!args->flags && !strncmp(args->name, "cancel", sizeof(args->name))) {
        int rc = lkl_sys_ioctl(fsfd, BTRFS_IOC_RM_DEV_V2, (unsigned long)args);
        return rc == -ECANCELED ? 0 : rc;
    }
    int e = writable(fsfd);
    if (e < 0)
        return e;
    e = enter_device_root();
    if (e < 0)
        return e;
    pthread_mutex_lock(&changes);
    struct member *m = NULL;
    if (args->flags == BTRFS_DEVICE_SPEC_BY_ID) {
        struct btrfs_ioctl_dev_info_args di = {.devid = args->devid};
        e = lkl_sys_ioctl(fsfd, BTRFS_IOC_DEV_INFO, (unsigned long)&di);
        if (!e)
            for (m = &primary; m; m = m->next)
                if (m->active && !strcmp((char *)di.path, m->node))
                    break;
    } else if (!args->flags && memchr(args->name, 0, sizeof(args->name))) {
        struct stat st;
        e = stat(args->name, &st) < 0 ? -errno : 0;
        if (!e)
            for (m = &primary; m; m = m->next)
                if (m->active && !m->part && same_file(&m->st, &st))
                    break;
        if (m)
            strcpy(args->name, m->node);
    } else {
        e = -EINVAL;
    }
    if (!e && !m)
        e = -ENODEV;
    if (!e)
        e = lkl_sys_ioctl(fsfd, BTRFS_IOC_RM_DEV_V2, (unsigned long)args);
    if (!e) {
        pthread_mutex_lock(&registry);
        m->active = false;
        pthread_mutex_unlock(&registry);
        if (!detach_disk(m)) {
            if (m == &primary) {
                close(m->disk.fd);
                m->disk.fd = -1;
            } else {
                pthread_mutex_lock(&registry);
                struct member *prev = &primary;
                while (prev->next != m)
                    prev = prev->next;
                prev->next = m->next;
                if (last == m)
                    last = prev;
                pthread_mutex_unlock(&registry);
                free_member(m);
            }
        }
    }
    pthread_mutex_unlock(&changes);
    return e;
}

void members_close(void)
{
    for (struct member *m = &primary, *next; m; m = next) {
        next = m->next;
        free_member(m);
    }
}
