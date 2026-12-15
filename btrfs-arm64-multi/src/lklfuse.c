// SPDX-License-Identifier: GPL-2.0-only
#define _GNU_SOURCE
#include <fcntl.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <errno.h>
#include <unistd.h>
#define FUSE_USE_VERSION 35
#include <fuse3/fuse.h>
#include <fuse3/fuse_opt.h>
#include <fuse3/fuse_lowlevel.h>
#include <lkl.h>
#include <lkl_host.h>
#include "admin.h"
#include "members.h"
#include "readahead.h"
#include "cache.h"
#include "inode.h"
#include <mntent.h>

#ifdef LKLFUSE_VIRTIO_FLUSH
#define LKLFUSE_VERSION "0.3-perf26-20261215"
#else
#define LKLFUSE_VERSION "0.3"
#endif

/* Keep directory cookies and a full getdents batch between FUSE requests. */
#define LKLFUSE_DIRENT_BUFSIZE (64 * 1024)
struct lklfuse_dir {
	int fd;
	off_t offset;
	size_t pos, len;
	char *buf;
};

struct lklfuse {
	const char *file;
	const char *log;
	const char *type;
	const char *opts;
	const char *lock;
	int disk_id;
	int part;
	int ro;
	int mb;
	int readahead_kb;
	int guest_readahead_kb;
	uint64_t dir_sync_threshold;
	int readahead_fd;
	int cache_reads;
	/* Accessed only by callbacks on the single fuse_loop thread. */
	char *spare_dir_buf;
	char guest_mount[32];
} lklfuse = {
	.mb = 64,
	.readahead_kb = -1,
	.guest_readahead_kb = 1024,
	.readahead_fd = -1,
};

#define LKLFUSE_OPT(t, p, v) { t, offsetof(struct lklfuse, p), v }

enum {
	KEY_HELP,
	KEY_VERSION,
	KEY_DEVICE,
	KEY_READAHEAD,
	KEY_GUEST_READAHEAD,
};

static struct fuse_opt lklfuse_opts[] = {
	LKLFUSE_OPT("log=%s", log, 0),
	LKLFUSE_OPT("type=%s", type, 0),
	LKLFUSE_OPT("mb=%d", mb, 0),
	FUSE_OPT_KEY("readahead_kb=", KEY_READAHEAD),
	FUSE_OPT_KEY("guest_readahead_kb=", KEY_GUEST_READAHEAD),
	LKLFUSE_OPT("cache_reads=%d", cache_reads, 0),
	LKLFUSE_OPT("opts=%s", opts, 0),
	LKLFUSE_OPT("part=%d", part, 0),
	LKLFUSE_OPT("lock=%s", lock, 0),
	FUSE_OPT_KEY("--device=%s", KEY_DEVICE),
	FUSE_OPT_KEY("-h", KEY_HELP),
	FUSE_OPT_KEY("--help", KEY_HELP),
	FUSE_OPT_KEY("-V",             KEY_VERSION),
	FUSE_OPT_KEY("--version",      KEY_VERSION),
	FUSE_OPT_END
};

#define ARRAY_SIZE(arr) (sizeof(arr) / sizeof(arr[0]))

static void usage(void)
{
	printf(
"usage: lklfuse block-device mountpoint [options]\n"
"\n"
"general options:\n"
"    -o opt,[opt...]        mount options\n"
"    -h   --help            print help\n"
"    -V   --version         print version\n"
"\n"
"lklfuse options:\n"
"    --device=PATH          additional existing Btrfs member (repeatable)\n"
"    -o log=FILE            log file\n"
"    -o type=fstype         filesystem type\n"
"    -o mb=memory           amount of memory to allocate in MB (default: 64)\n"
"    -o readahead_kb=N      host read-ahead in KiB (Btrfs: 3072, others: 2048, 0: unchanged)\n"
"    -o guest_readahead_kb=N  LKL Btrfs read-ahead (1024 KiB, 0: unchanged)\n"
"    -o cache_reads=0|1     retain read data across opens (default: 0)\n"
"    -o part=partition      partition number in a whole-disk image\n"
"    -o ro                  open block-device read-only\n"
"    -o lock=FILE           only mount after taking an exclusive lock on FILE\n"
"    -o opts=options        mount options (use \\ to escape , and =)\n"
);
}

static int lklfuse_opt_proc(void *data, const char *arg, int key,
			  struct fuse_args *args)
{
	switch (key) {
	case KEY_READAHEAD:
	case KEY_GUEST_READAHEAD: {
		bool guest = key == KEY_GUEST_READAHEAD;
		const char *value = strchr(arg, '=') + 1;
		char *end;
		long kb = strtol(value, &end, 10);
		if (guest && (!*value || value[strspn(value, "0123456789")] ||
		              kb > 16384 || kb % 4)) {
			fprintf(stderr, "guest_readahead_kb must be a multiple of 4 between 0 and 16384\n");
			return -1;
		}
		if (end == value || *end || kb < 0 || kb > 16384) {
			fprintf(stderr, "readahead_kb must be between 0 and 16384\n");
			return -1;
		}
		if (guest) lklfuse.guest_readahead_kb = kb;
		else lklfuse.readahead_kb = kb;
		return 0;
	}
	case KEY_DEVICE: {
		int ret = members_option(arg + strlen("--device="));
		if (ret < 0)
			fprintf(stderr, "invalid --device argument: %s\n", strerror(-ret));
		return ret < 0 ? -1 : 0;
	}
	case FUSE_OPT_KEY_OPT:
		if (strcmp(arg, "ro") == 0)
			lklfuse.ro = 1;
		return 1;

	case FUSE_OPT_KEY_NONOPT:
		if (!lklfuse.file) {
			lklfuse.file = strdup(arg);
			return 0;
		}
		return 1;

	case KEY_HELP:
		usage();
		/* suppress fuse usage */
		args->argv[0] = "";
		fuse_opt_add_arg(args, "-h");
		fuse_main(args->argc, args->argv, NULL, NULL);
		exit(1);

	case KEY_VERSION:
		printf("lklfuse version %s\n", LKLFUSE_VERSION);
		fuse_opt_add_arg(args, "--version");
		fuse_main(args->argc, args->argv, NULL, NULL);
		exit(0);

	default:
		fprintf(stderr, "internal error\n");
		abort();
	}
}

static void lklfuse_xlat_stat(const struct lkl_stat *in, struct stat *st)
{
	st->st_dev = in->st_dev;
	st->st_ino = in->st_ino;
	st->st_mode = in->st_mode;
	st->st_nlink = in->st_nlink;
	st->st_uid = in->st_uid;
	st->st_gid = in->st_gid;
	st->st_rdev = in->st_rdev;
	st->st_size = in->st_size;
	st->st_blksize = in->st_blksize;
	st->st_blocks = in->st_blocks;
	st->st_atim.tv_sec = in->lkl_st_atime;
	st->st_atim.tv_nsec = in->st_atime_nsec;
	st->st_mtim.tv_sec = in->lkl_st_mtime;
	st->st_mtim.tv_nsec = in->st_mtime_nsec;
	st->st_ctim.tv_sec = in->lkl_st_ctime;
	st->st_ctim.tv_nsec = in->st_ctime_nsec;
}

static int lklfuse_getattr(const char *path, struct stat *st,
			   struct fuse_file_info *fi)
{
	long ret;
	struct lkl_stat lkl_stat;

	/*
	 * With nullpath_ok, path will be provided only if the struct
	 * fuse_file_info argument is NULL.
	 */
	if (fi)
		ret = lkl_sys_fstat(fi->fh, &lkl_stat);
	else
		ret = lkl_sys_lstat(path, &lkl_stat);
	if (!ret)
		lklfuse_xlat_stat(&lkl_stat, st);

	return ret;
}

static int lklfuse_readlink(const char *path, char *buf, size_t len)
{
	long ret;

	ret = lkl_sys_readlink(path, buf, len);
	if (ret < 0)
		return ret;

	if ((size_t)ret == len)
		ret = len - 1;

	buf[ret] = 0;

	return 0;
}

static int lklfuse_mknod(const char *path, mode_t mode, dev_t dev)
{
	return lkl_sys_mknod(path, mode, dev);
}

static int lklfuse_mkdir(const char *path, mode_t mode)
{
	return lkl_sys_mkdir(path, mode);
}

static int lklfuse_unlink(const char *path)
{
	return lkl_sys_unlink(path);
}

static int lklfuse_rmdir(const char *path)
{
	return lkl_sys_rmdir(path);
}

static int lklfuse_symlink(const char *oldname, const char *newname)
{
	return lkl_sys_symlink(oldname, newname);
}


static int lklfuse_rename(const char *oldname, const char *newname,
			  unsigned int flags)
{
	/* libfuse: *flags* may be `RENAME_EXCHANGE` or `RENAME_NOREPLACE` */
	return lkl_sys_renameat2(LKL_AT_FDCWD, oldname, LKL_AT_FDCWD, newname,
				 flags);
}

static int lklfuse_link(const char *oldname, const char *newname)
{
	return lkl_sys_link(oldname, newname);
}

static int lklfuse_chmod(const char *path, mode_t mode,
			 struct fuse_file_info *fi)
{
	int ret;

	if (fi)
		ret = lkl_sys_fchmod(fi->fh, mode);
	else
		ret = lkl_sys_fchmodat(LKL_AT_FDCWD, path, mode);

	return ret;
}

static int lklfuse_chown(const char *path, uid_t uid, gid_t gid,
			 struct fuse_file_info *fi)
{
	int ret;

	if (fi)
		ret = lkl_sys_fchown(fi->fh, uid, gid);
	else
		ret = lkl_sys_fchownat(LKL_AT_FDCWD, path, uid, gid,
				LKL_AT_SYMLINK_NOFOLLOW);
	return ret;
}

static int lklfuse_truncate(const char *path, off_t off,
			    struct fuse_file_info *fi)
{
	int ret;

	if (fi)
		ret = lkl_sys_ftruncate(fi->fh, off);
	else
		ret = lkl_sys_truncate(path, off);

	return ret;
}

static int lklfuse_openat(int parent, const char *path, bool create, mode_t mode,
	                 struct fuse_file_info *fi)
{
	long ret;
	int flags;

	if ((fi->flags & O_ACCMODE) == O_RDONLY)
		flags = LKL_O_RDONLY;
	else if ((fi->flags & O_ACCMODE) == O_WRONLY)
		flags = LKL_O_WRONLY;
	else if ((fi->flags & O_ACCMODE) == O_RDWR)
		flags = LKL_O_RDWR;
	else
		return -EINVAL;

	/*
	 * XXX see rules in fuse3/fuse.h:
	 * Creation (O_CREAT, O_EXCL, O_NOCTTY) flags will be filtered out /
	 * handled by FUSE kernel...
	 */
	if (create)
		flags |= LKL_O_CREAT;
	if (fi->flags & O_TRUNC)
		flags |= LKL_O_TRUNC;
	if (fi->flags & O_APPEND)
		flags |= LKL_O_APPEND;
	if (fi->flags & O_NONBLOCK)
		flags |= LKL_O_NONBLOCK;
	if (fi->flags & O_DSYNC)
		flags |= LKL_O_DSYNC;
	if (fi->flags & O_DIRECT)
		flags |= LKL_O_DIRECT;
	if (fi->flags & O_LARGEFILE)
		flags |= LKL_O_LARGEFILE;
	if (fi->flags & O_DIRECTORY)
		flags |= LKL_O_DIRECTORY;
	if (fi->flags & O_NOFOLLOW)
		flags |= LKL_O_NOFOLLOW;
	if (fi->flags & O_NOATIME)
		flags |= LKL_O_NOATIME;
	if (fi->flags & O_CLOEXEC)
		flags |= LKL_O_CLOEXEC;
	if (fi->flags & O_SYNC)
		flags |= LKL_O_SYNC;
	if (fi->flags & O_PATH)
		flags |= LKL_O_PATH;
	if (fi->flags & O_TMPFILE)
		flags |= LKL_O_TMPFILE;

	ret = lkl_sys_openat(parent, path, flags, mode);
	if (ret < 0)
		return ret;

	fi->fh = ret;
	/* Read-only closes need no no-op FUSE FLUSH round trip. RELEASE
	 * still closes the guest fd; fsync/fdatasync are unchanged. */
	if ((fi->flags & O_ACCMODE) == O_RDONLY)
		fi->noflush = 1;

	return 0;
}

int lklfuse_createat(int parent, const char *path, mode_t mode,
	                  struct fuse_file_info *fi)
{
	return lklfuse_openat(parent, path, true, mode, fi);
}

static int lklfuse_open(const char *path, struct fuse_file_info *fi)
{
	return lklfuse_openat(LKL_AT_FDCWD, path, false, 0, fi);
}

static int lklfuse_read(const char *path, char *buf, size_t size, off_t offset,
		      struct fuse_file_info *fi)
{
	long ret;
	ssize_t orig_size = size;

	do {
		ret = lkl_sys_pread64(fi->fh, buf, size, offset);
		if (ret <= 0)
			break;
		size -= ret;
		offset += ret;
		buf += ret;
	} while (size > 0);

	return ret < 0 ? ret : orig_size - (ssize_t)size;

}

static int lklfuse_write(const char *path, const char *buf, size_t size,
		       off_t offset, struct fuse_file_info *fi)
{
	long ret;
	ssize_t orig_size = size;

	do {
		ret = lkl_sys_pwrite64(fi->fh, buf, size, offset);
		if (ret <= 0)
			break;
		size -= ret;
		offset += ret;
		buf += ret;
	} while (size > 0);

	return ret < 0 ? ret : orig_size - (ssize_t)size;
}


static int lklfuse_statfs(const char *path, struct statvfs *stat)
{
	long ret;
	struct lkl_statfs lkl_statfs;

	ret = lkl_sys_statfs(path, &lkl_statfs);
	if (ret < 0)
		return ret;

	stat->f_bsize = lkl_statfs.f_bsize;
	stat->f_frsize = lkl_statfs.f_frsize;
	stat->f_blocks = lkl_statfs.f_blocks;
	stat->f_bfree = lkl_statfs.f_bfree;
	stat->f_bavail = lkl_statfs.f_bavail;
	stat->f_files = lkl_statfs.f_files;
	stat->f_ffree = lkl_statfs.f_ffree;
	stat->f_favail = stat->f_ffree;
	stat->f_fsid = *(unsigned long *)&lkl_statfs.f_fsid.val[0];
	stat->f_flag = lkl_statfs.f_flags;
	stat->f_namemax = lkl_statfs.f_namelen;

	return 0;
}

static int lklfuse_release(const char *path, struct fuse_file_info *fi)
{
	return lkl_sys_close(fi->fh);
}

static int lklfuse_fsync(const char *path, int datasync,
		       struct fuse_file_info *fi)
{
	if (datasync)
		return lkl_sys_fdatasync(fi->fh);
	else
		return lkl_sys_fsync(fi->fh);
}

static int lklfuse_setxattr(const char *path, const char *name, const char *val,
		   size_t size, int flags)
{
	return lkl_sys_lsetxattr(path, name, val, size, flags);
}

static int lklfuse_getxattr(const char *path, const char *name, char *val,
			  size_t size)
{
	return lkl_sys_lgetxattr(path, name, val, size);
}

static int lklfuse_listxattr(const char *path, char *list, size_t size)
{
	return lkl_sys_llistxattr(path, list, size);
}

static int lklfuse_removexattr(const char *path, const char *name)
{
	return lkl_sys_lremovexattr(path, name);
}

static int lklfuse_opendir(const char *path, struct fuse_file_info *fi)
{
	struct lklfuse_dir *dir = calloc(1, sizeof(*dir));
	if (!dir)
		return -ENOMEM;
	dir->fd = lkl_sys_open(path, LKL_O_RDONLY | LKL_O_DIRECTORY, 0);
	if (dir->fd < 0) {
		int err = dir->fd;
		free(dir);
		return err;
	}

	fi->fh = (uintptr_t)dir;

	return 0;
}

static int lklfuse_readdir(const char *path, void *buf, fuse_fill_dir_t fill,
			 off_t off, struct fuse_file_info *fi,
			 enum fuse_readdir_flags flags)
{
	struct lklfuse_dir *dir = (struct lklfuse_dir *)(uintptr_t)fi->fh;

	/* Directory handles used only for fstat, fsync or management ioctls
	 * need no getdents storage. The guest fills this buffer before use. */
	if (!dir->buf) {
		dir->buf = lklfuse.spare_dir_buf;
		lklfuse.spare_dir_buf = NULL;
		if (!dir->buf)
			dir->buf = malloc(LKLFUSE_DIRENT_BUFSIZE);
		if (!dir->buf)
			return -ENOMEM;
	}
	if (off != dir->offset) {
		long ret = lkl_sys_lseek(dir->fd, off, LKL_SEEK_SET);
		if (ret < 0)
			return ret;
		dir->pos = dir->len = 0;
		dir->offset = off;
	}
	for (;;) {
		if (dir->pos == dir->len) {
			long ret = lkl_sys_getdents64(dir->fd,
				(struct lkl_linux_dirent64 *)dir->buf, LKLFUSE_DIRENT_BUFSIZE);
			if (ret <= 0)
				return ret;
			dir->pos = 0;
			dir->len = ret;
		}
		struct lkl_linux_dirent64 *de = (void *)(dir->buf + dir->pos);
		size_t header = offsetof(struct lkl_linux_dirent64, d_name);
		if (dir->len - dir->pos < header + 1 ||
		    de->d_reclen < header + 1 || de->d_reclen > dir->len - dir->pos ||
		    !memchr(de->d_name, 0, de->d_reclen - header))
			return -EIO;
		struct stat st = { 0, };
		enum fuse_fill_dir_flags fill_flags = 0;

		st.st_ino = de->d_ino;
		st.st_mode = de->d_type << 12;
		if (flags & FUSE_READDIR_PLUS) {
			struct lkl_stat lst;
			if (!lkl_sys_fstatat(dir->fd, de->d_name, &lst,
					    LKL_AT_SYMLINK_NOFOLLOW)) {
				lklfuse_xlat_stat(&lst, &st);
				fill_flags = FUSE_FILL_DIR_PLUS;
			}
		}

		/* Do not consume an entry which did not fit in the reply. */
		if (fill(buf, de->d_name, &st, de->d_off, fill_flags))
			return 0;
		dir->pos += de->d_reclen;
		dir->offset = de->d_off;
	}
}

static int lklfuse_releasedir(const char *path, struct fuse_file_info *fi)
{
	struct lklfuse_dir *dir = (struct lklfuse_dir *)(uintptr_t)fi->fh;
	int ret = lkl_sys_close(dir->fd);
	/* Keep at most one buffer for the next directory traversal. */
	if (!lklfuse.spare_dir_buf)
		lklfuse.spare_dir_buf = dir->buf;
	else
		free(dir->buf);
	free(dir);
	return ret;
}

static int lklfuse_fsyncdir(const char *path, int datasync,
			  struct fuse_file_info *fi)
{
	struct lklfuse_dir *dir = (struct lklfuse_dir *)(uintptr_t)fi->fh;
	int fd = dir->fd;

	/* Each live node pins a guest inode. At one pin per 4 KiB of
	 * configured memory, logging a large new directory tree can stall
	 * reclaim. Commit the guest transaction before entering the tree
	 * logger. Keep the per-directory sync and its error reporting. */
	if (lklfuse.dir_sync_threshold && inode_large_batch() &&
	    inode_live_count() >= lklfuse.dir_sync_threshold) {
		uint64_t sequence = inode_batch_sequence();
		int ret = lkl_sys_syncfs(fd);
		if (ret < 0)
			return ret;
		inode_batch_synced(sequence);
	}
	if (datasync)
		return lkl_sys_fdatasync(fd);
	else
		return lkl_sys_fsync(fd);
}

int lklfuse_guest_dir_fd(const struct fuse_file_info *fi)
{
	return ((const struct lklfuse_dir *)(uintptr_t)fi->fh)->fd;
}

static int lklfuse_access(const char *path, int mode)
{
	return lkl_sys_access(path, mode);
}

static int lklfuse_utimens(const char *path, const struct timespec tv[2],
			   struct fuse_file_info *fi)
{
	int ret;
	struct __lkl__kernel_timespec ts[2] = {
		{ .tv_sec = tv[0].tv_sec, .tv_nsec = tv[0].tv_nsec },
		{ .tv_sec = tv[1].tv_sec, .tv_nsec = tv[1].tv_nsec },
	};

	if (fi)
		ret = lkl_sys_utimensat(fi->fh, NULL, ts, 0);
	else
		ret = lkl_sys_utimensat(-1, path, ts, LKL_AT_SYMLINK_NOFOLLOW);

	return ret;
}

static int lklfuse_fallocate(const char *path, int mode, off_t offset,
			     off_t len, struct fuse_file_info *fi)
{
	return lkl_sys_fallocate(fi->fh, mode, offset, len);
}

static ssize_t lklfuse_copy_file_range(const char *path_in,
				       struct fuse_file_info *fi_in,
				       off_t off_in, const char *path_out,
				       struct fuse_file_info *fi_out,
				       off_t off_out, size_t len, int flags)
{
	lkl_loff_t loff_in = off_in, loff_out = off_out;

	return lkl_sys_copy_file_range(fi_in->fh, &loff_in, fi_out->fh,
				       &loff_out, len, flags);
}

static off_t lklfuse_lseek(const char *path, off_t off, int whence,
			   struct fuse_file_info *fi)
{
	return lkl_sys_lseek(fi->fh, off, whence);
}

static void *lklfuse_init(struct fuse_conn_info *conn, struct fuse_config *cfg)
{
	if (lklfuse.cache_reads) {
		if (cfg->auto_cache || cfg->kernel_cache)
			fprintf(stderr, "cache_reads uses explicit invalidation instead of legacy cache options\n");
		cfg->auto_cache = 0;
		cfg->kernel_cache = 0;
	}
	if (lklfuse.readahead_fd >= 0) {
		char value[32];
		int len = snprintf(value, sizeof(value), "%d\n", lklfuse.readahead_kb);
		ssize_t n;
		do { n = write(lklfuse.readahead_fd, value, len); } while (n < 0 && errno == EINTR);
		if (n == len)
			conn->max_readahead = lklfuse.readahead_kb * 1024U;
		else
			fprintf(stderr, "cannot set mount read-ahead: %s\n",
				strerror(n < 0 ? errno : EIO));
		close(lklfuse.readahead_fd);
		lklfuse.readahead_fd = -1;
	}
	if (!strcmp(lklfuse.type, "btrfs"))
		fuse_set_feature_flag(conn, FUSE_CAP_IOCTL_DIR);
	cfg->nullpath_ok = 1;
	/* Honor libfuse's cache options (one-second positive caches by default).
	 * Administrative changes bypass FUSE, so keep negative caching disabled
	 * by default and allow strict entry_timeout=0,attr_timeout=0 mounts. */
	/* lkl provides valid st_ino values */
	cfg->use_ino = 1;

	return NULL;
}

const struct fuse_operations lklfuse_ops = {
	.init = lklfuse_init,

	.getattr = lklfuse_getattr,
	.readlink = lklfuse_readlink,
	.mknod = lklfuse_mknod,
	.mkdir = lklfuse_mkdir,
	.unlink = lklfuse_unlink,
	.rmdir = lklfuse_rmdir,
	.symlink = lklfuse_symlink,
	.rename = lklfuse_rename,
	.link = lklfuse_link,
	.chmod = lklfuse_chmod,
	.chown = lklfuse_chown,
	.truncate = lklfuse_truncate,
	.open = lklfuse_open,
	.read = lklfuse_read,
	.write = lklfuse_write,
	.statfs = lklfuse_statfs,
	/* No close-time guest work or POSIX locks: libfuse returns ENOSYS once,
	 * letting Linux skip later FLUSH messages. The kernel still waits for
	 * its pending writes and checks mapping errors; fsync/release stay below. */
	.release = lklfuse_release,
	.fsync = lklfuse_fsync,
	.setxattr = lklfuse_setxattr,
	.getxattr = lklfuse_getxattr,
	.listxattr = lklfuse_listxattr,
	.removexattr = lklfuse_removexattr,
	.opendir = lklfuse_opendir,
	.readdir = lklfuse_readdir,
	.releasedir = lklfuse_releasedir,
	.fsyncdir = lklfuse_fsyncdir,
	.access = lklfuse_access,
	/* .lock, */
	.utimens = lklfuse_utimens,
	/* .bmap, */
	/* .poll, */
	/* .write_buf, (SG io) */
	/* .read_buf, (SG io) */
	/* .flock, */
	.fallocate = lklfuse_fallocate,
	.copy_file_range = lklfuse_copy_file_range,
	.lseek = lklfuse_lseek,
};

static int lklfuse_parse_vfs_flags(bool ro, const char *opts, int *flags,
				   char *remain, size_t remlen)
{
	size_t optslen;
	char tokbuf[4096];
	char *tb = tokbuf;
	char *tok;
	char *saveptr = NULL;
	/* we could consider using libmount for this mapping */
	struct flagmap {
		const char *opt;
		int flag;
		bool invert;
	} map[] = {
		{ "ro", LKL_MS_RDONLY },
		{ "nosuid", LKL_MS_NOSUID },
		{ "nodev", LKL_MS_NODEV },
		{ "noexec", LKL_MS_NOEXEC },
		{ "sync", LKL_MS_SYNCHRONOUS },
		{ "remount", LKL_MS_REMOUNT },
		{ "dirsync", LKL_MS_DIRSYNC },
		{ "nosymfollow", LKL_MS_NOSYMFOLLOW },
		{ "noatime", LKL_MS_NOATIME },
		{ "nodiratime", LKL_MS_NODIRATIME },
		{ "bind", LKL_MS_BIND },
		{ "rbind", LKL_MS_BIND | LKL_MS_REC },
		{ "move", LKL_MS_MOVE },
		{ "silent", LKL_MS_SILENT },

		{ "relatime", LKL_MS_RELATIME },
		{ "iversion", LKL_MS_I_VERSION },
		{ "strictatime", LKL_MS_STRICTATIME },
		{ "lazytime", LKL_MS_LAZYTIME },

		/* opts below aren't passed to external mount.type helpers */
		{ "unbindable", LKL_MS_UNBINDABLE },
		{ "runbindable", LKL_MS_UNBINDABLE | LKL_MS_REC },
		{ "private", LKL_MS_PRIVATE },
		{ "rprivate", LKL_MS_PRIVATE | LKL_MS_REC },
		{ "slave", LKL_MS_SLAVE },
		{ "rslave", LKL_MS_SLAVE | LKL_MS_REC },
		{ "shared", LKL_MS_SHARED },
		{ "rshared", LKL_MS_SHARED | LKL_MS_REC },

		/* opts below invert flags */
		{ "rw", LKL_MS_RDONLY, true },
		{ "suid", LKL_MS_NOSUID, true },
		{ "dev", LKL_MS_NODEV, true },
		{ "exec", LKL_MS_NOEXEC, true },
		{ "async", LKL_MS_SYNCHRONOUS, true },
		{ "symfollow", LKL_MS_NOSYMFOLLOW, true },
		{ "atime", LKL_MS_NOATIME, true },
		{ "diratime", LKL_MS_NODIRATIME, true },
		{ "loud", LKL_MS_SILENT, true },
		{ "norelatime", LKL_MS_RELATIME, true },
		{ "noiversion", LKL_MS_I_VERSION, true },
		{ "nostrictatime", LKL_MS_STRICTATIME, true },
		{ "nolazytime", LKL_MS_LAZYTIME, true },
	};
	*flags = ro ? LKL_MS_RDONLY : 0;

	optslen = opts ? strlen(opts) : 0;
	/* need enough space in @remain to at most pass through all options */
	if (optslen >= remlen || optslen >= sizeof(tokbuf))
		return -EINVAL;

	*remain = '\0';
	if (optslen == 0)
		return 0;

	strncpy(tokbuf, opts, sizeof(tokbuf));
	/*
	 * '\,' and '\=' escapes for mount options provided via -o opts=... are
	 * removed by libfuse, so we just need to map and remove any VFS flags.
	 */
	while ((tok = strtok_r(tb, ",", &saveptr)) != NULL) {
		size_t i;

		tb = NULL;
		for (i = 0; i < ARRAY_SIZE(map); i++) {
			if (strcmp(tok, map[i].opt))
				continue;
			if (map[i].invert)
				*flags &= ~map[i].flag;
			else
				*flags |= map[i].flag;
			break;
		}
		/* opts mapped to a flag shouldn't be retained */
		if (i < ARRAY_SIZE(map))
			continue;

		if (*remain != '\0')
			strcat(remain, ",");
		strcat(remain, tok);
	}

	return 0;
}

static int start_lkl(void)
{
	long ret;
	struct timespec walltime;
	struct __lkl__kernel_timespec ts;
	int mount_flags = 0;
	char remaining_mopts[4096] = { 0 };

	ret = lklfuse_parse_vfs_flags(lklfuse.ro, lklfuse.opts, &mount_flags,
			remaining_mopts, sizeof(remaining_mopts));
	if (ret < 0) {
		fprintf(stderr, "failed to parse mount flags: %s\n",
			lklfuse.opts);
		goto out;
	}
	if (lklfuse.ro)
		mount_flags |= LKL_MS_RDONLY;

	ret = lkl_start_kernel("mem=%dM", lklfuse.mb);
	if (ret) {
		fprintf(stderr, "can't start kernel: %s\n", lkl_strerror(ret));
		goto out;
	}

	/* forward host walltime to lkl */
	ret = clock_gettime(CLOCK_REALTIME, &walltime);
	if (ret < 0)
		goto out_halt;

	ts = (struct __lkl__kernel_timespec){ .tv_sec = walltime.tv_sec,
					      .tv_nsec = walltime.tv_nsec };
	ret = lkl_sys_clock_settime(LKL_CLOCK_REALTIME, &ts);
	if (ret < 0) {
		fprintf(stderr, "lkl_sys_clock_settime() failed: %s\n",
			lkl_strerror(ret));
		goto out_halt;
	}

	if (!strcmp(lklfuse.type, "btrfs")) {
		ret = members_scan();
		if (ret < 0) {
			fprintf(stderr, "Btrfs member scan: %s\n", lkl_strerror(ret));
			goto out_halt;
		}
	}
	ret = lkl_mount_dev(lklfuse.disk_id, lklfuse.part, lklfuse.type,
			    mount_flags, remaining_mopts,
			    lklfuse.guest_mount, sizeof(lklfuse.guest_mount));
	if (ret == -LKL_EACCES && !(mount_flags & LKL_MS_RDONLY)) {
		ret = lkl_mount_dev(lklfuse.disk_id, lklfuse.part, lklfuse.type,
				    mount_flags | LKL_MS_RDONLY,
				    remaining_mopts, lklfuse.guest_mount, sizeof(lklfuse.guest_mount));
		if (!ret) {
			mount_flags |= LKL_MS_RDONLY;
			fprintf(stderr,
				"device write-protected, mounted read-only\n");
		}
	}

	if (ret) {
		fprintf(stderr, "can't mount disk: %s\n", lkl_strerror(ret));
		if (!strcmp(lklfuse.type, "btrfs") && (ret == -ENOENT || ret == -ENODEV))
			fprintf(stderr, "For a multi-device volume, supply every other member with --device=PATH\n");
		goto out_halt;
	}

	if (!strcmp(lklfuse.type, "btrfs")) {
		struct mntent opts = { .mnt_opts = remaining_mopts };
		ret = members_mounted(lklfuse.guest_mount, hasmntopt(&opts, "degraded") != NULL);
		if (ret < 0) goto out_umount;
		if (!(mount_flags & LKL_MS_RDONLY) && lklfuse.mb > 0)
			lklfuse.dir_sync_threshold = (uint64_t)lklfuse.mb * 256;
		admin_open_sysfs();
		if (lklfuse.guest_readahead_kb) {
			int kb = lklfuse.guest_readahead_kb;
			int err = readahead_guest_btrfs(kb);
			if (err)
				fprintf(stderr, "cannot verify LKL Btrfs read-ahead: %s\n", lkl_strerror(err));
			else
				fprintf(stderr, "LKL Btrfs read-ahead: %d KiB\n", kb);
		}
	}
	ret = inode_prepare();
	if (ret < 0) {
		fprintf(stderr, "cannot prepare guest inode handles: %s\n", lkl_strerror(ret));
		goto out_umount;
	}
	ret = lkl_sys_chroot(lklfuse.guest_mount);
	if (ret) {
		fprintf(stderr, "can't chroot to %s: %s\n", lklfuse.guest_mount,
			lkl_strerror(ret));
		goto out_umount;
	}

	ret = inode_start();
	if (ret < 0) goto out_umount;
	return 0;

out_umount:
	inode_stop();
	if (!strcmp(lklfuse.type, "btrfs"))
		members_unmount(lklfuse.guest_mount);
	else
		lkl_umount_dev(lklfuse.disk_id, lklfuse.part, 0, 1000);

out_halt:
	lkl_sys_halt();

out:
	return ret;
}

static int stop_lkl(void)
{
	int ret;
	inode_stop();

	if (!strcmp(lklfuse.type, "btrfs")) {
		ret = members_unmount(lklfuse.guest_mount);
	} else {
		ret = lkl_sys_chdir("/");
		if (!ret)
			ret = lkl_sys_umount("/", 0);
	}
	if (ret)
		fprintf(stderr, "failed to umount disk: %d: %s\n",
			lklfuse.disk_id, lkl_strerror(ret));
	lkl_sys_halt();
	return ret;
}

/* libfuse's background fork reports success before the guest mounts. Keep
 * the initiating shell waiting until every member and the control socket
 * are ready, including failures in the child. */
static int background_start(int foreground, int *notify_fd)
{
	if (foreground) return fuse_daemonize(1);
	int ends[2];
	if (pipe2(ends, O_CLOEXEC)) return -errno;
	pid_t child = fork();
	if (child < 0) {
		int e = -errno;
		close(ends[0]);
		close(ends[1]);
		return e;
	}
	if (child) {
		unsigned char ready;
		ssize_t n;
		close(ends[1]);
		do { n = read(ends[0], &ready, 1); } while (n < 0 && errno == EINTR);
		_exit(n == 1 && ready == 1 ? 0 : 1);
	}
	close(ends[0]);
	*notify_fd = ends[1];
	if (setsid() < 0 || chdir("/") < 0) return -errno;
	lkl_host_ops.print = NULL;
	return 0;
}

static int background_ready(int fd)
{
	if (fd < 0) return 0;
	int sink = open("/dev/null", O_RDWR | O_CLOEXEC);
	if (sink < 0) return -errno;
	for (int n = 0; n < 3; n++)
		if (dup2(sink, n) < 0) {
			int e = -errno;
			close(sink);
			return e;
		}
	if (sink > 2) close(sink);
	ssize_t n;
	do { n = write(fd, "\1", 1); } while (n < 0 && errno == EINTR);
	return n == 1 ? 0 : -EIO;
}

int main(int argc, char **argv)
{
	struct fuse_args args = FUSE_ARGS_INIT(argc, argv);
	struct fuse_cmdline_opts cli_opts;
	struct fuse_session *session;
	struct stat st;
	int ret, lockfd = -1, notify_fd = -1;

	/* A later daemon redirect must never overwrite a backing fd. */
	for (int fd = 0; fd < 3; fd++) {
		if (fcntl(fd, F_GETFD) < 0 && (errno != EBADF || open("/dev/null", O_RDWR) != fd))
			return 1;
	}

	if (fuse_opt_parse(&args, &lklfuse, lklfuse_opts, lklfuse_opt_proc))
		return 1;
	/* Keep libfuse's default open-time data invalidation. Administrative
	 * same-size writes can preserve mtime within one guest clock tick, so
	 * auto_cache cannot reliably detect them. */
	if (lklfuse.cache_reads != 0 && lklfuse.cache_reads != 1) {
		fprintf(stderr, "cache_reads must be 0 or 1\n");
		return 1;
	}

	if (!lklfuse.file || !lklfuse.type) {
		fprintf(stderr, "no file or filesystem type specified\n");
		return 1;
	}

	/* Three 1 MiB requests keep sequential Btrfs reads in flight without
	 * changing explicit windows, including the host-default opt-out. */
	if (lklfuse.readahead_kb < 0)
		lklfuse.readahead_kb = !strcmp(lklfuse.type, "btrfs") ? 3072 : 2048;

	if (lklfuse.lock) {
		lockfd = open(lklfuse.lock, O_RDWR | O_CREAT | O_CLOEXEC, 0644);
		if (lockfd < 0) {
			fprintf(stderr, "failed to open %s: %s\n",
				lklfuse.lock, strerror(errno));
			return 1;
		}

		ret = flock(lockfd, LOCK_EX | LOCK_NB);
		if (ret < 0) {
			fprintf(stderr, "unable to exclusively lock %s: %s\n",
				lklfuse.lock, strerror(errno));
			return 2;
		}
		/* lock dropped when lockfd is closed on program exit */
	}

	if (fuse_parse_cmdline(&args, &cli_opts))
		return 1;

	ret = stat(cli_opts.mountpoint, &st);
	if (ret) {
		perror(cli_opts.mountpoint);
		goto out_free;
	}

	ret = members_open(lklfuse.file, lklfuse.part, lklfuse.ro, lklfuse.type);
	if (ret < 0) goto out_members;

	session = inode_session_new(&args, &lklfuse_ops);
	if (!session) {
		ret = -1;
		goto out_members;
	}

	ret = fuse_set_signal_handlers(session);
	if (ret < 0)
		goto out_fuse_destroy;

	ret = fuse_session_mount(session, cli_opts.mountpoint);
	if (ret < 0)
		goto out_remove_signals;
	if (lklfuse.readahead_kb) {
		lklfuse.readahead_fd = readahead_open(cli_opts.mountpoint);
		if (lklfuse.readahead_fd < 0)
			fprintf(stderr, "cannot tune mount read-ahead: %s (using host default)\n",
				strerror(-lklfuse.readahead_fd));
	}

	fuse_opt_free_args(&args);

	ret = background_start(cli_opts.foreground, &notify_fd);
	if (ret < 0) goto out_fuse_unmount;
	if (lklfuse.cache_reads || !strcmp(lklfuse.type, "btrfs"))
		ret = cache_start(session, lklfuse.cache_reads);
	if (ret < 0) goto out_fuse_unmount;
	ret = lkl_init(&lkl_host_ops);
	if (ret < 0) goto out_fuse_unmount;
	ret = members_register();
	if (ret < 0) {
		fprintf(stderr, "cannot attach virtio disk: %s\n", lkl_strerror(ret));
		goto out_lkl;
	}
	lklfuse.disk_id = ret;
	ret = start_lkl();
	if (ret < 0) goto out_lkl;

	if (!cli_opts.singlethread)
		fprintf(stderr, "warning: multithreaded mode not supported\n");

	if (!strcmp(lklfuse.type, "btrfs")) {
		ret = admin_start();
		if (ret < 0) {
			fprintf(stderr, "Btrfs control socket: %s\n", strerror(-ret));
			goto out_stop;
		}
	}
	ret = background_ready(notify_fd);
	if (!ret) {
		if (notify_fd >= 0) { close(notify_fd); notify_fd = -1; }
		ret = fuse_session_loop(session);
	}
	cache_loop_done();
	fuse_session_unmount(session);
	cache_unmounted();
	admin_stop();
	int unmount_result = stop_lkl();
	if (!ret)
		ret = unmount_result;
	lkl_cleanup();
	goto out_remove_signals;

out_stop:
	stop_lkl();
out_lkl:
	lkl_cleanup();
out_fuse_unmount:
	fuse_session_unmount(session);
out_remove_signals:
	fuse_remove_signal_handlers(session);

out_fuse_destroy:
	fuse_session_destroy(session);
	cache_stop();
	free(lklfuse.spare_dir_buf);

out_members:
	members_close();
out_free:
	if (lklfuse.readahead_fd >= 0) close(lklfuse.readahead_fd);
	if (notify_fd >= 0) close(notify_fd);
	free(cli_opts.mountpoint);

	return ret < 0 ? 1 : 0;
}
