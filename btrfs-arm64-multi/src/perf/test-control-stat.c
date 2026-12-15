// SPDX-License-Identifier: GPL-2.0-only
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>

/* Run in an owned temporary directory, with the delivered control library
 * preloaded. Metadata and errno on ordinary files must match raw syscalls. */
static void same(const struct stat *a, const struct stat *b)
{
    assert(a->st_dev == b->st_dev && a->st_ino == b->st_ino);
    assert(a->st_mode == b->st_mode && a->st_nlink == b->st_nlink);
    assert(a->st_uid == b->st_uid && a->st_gid == b->st_gid);
    assert(a->st_size == b->st_size && a->st_rdev == b->st_rdev);
}

int main(int argc, char **argv)
{
    assert(argc == 2 && !chdir(argv[1]));
    int fd = open("regular", O_CREAT | O_EXCL | O_RDWR, 0640);
    assert(fd >= 0 && write(fd, "payload", 7) == 7);
    assert(!mkdir("directory", 0750));
    assert(!symlink("regular", "symlink"));
    assert(!symlink("absent", "dangling"));
    assert(!mkfifo("fifo", 0600));
    const char *paths[] = {"regular", "directory", "symlink", "dangling", "fifo", "absent"};
    for (size_t i = 0; i < sizeof(paths)/sizeof(*paths); i++) {
        for (int follow = 0; follow < 2; follow++) {
            struct stat raw, actual;
            int flags = follow ? 0 : AT_SYMLINK_NOFOLLOW;
            errno = EDOM;
            int expected = syscall(SYS_newfstatat, AT_FDCWD, paths[i], &raw, flags);
            int error = errno;
            errno = EDOM;
            int got = follow ? stat(paths[i], &actual) : lstat(paths[i], &actual);
            assert(got == expected && errno == error);
            if (!got) same(&raw, &actual);
            errno = EDOM;
            got = fstatat(AT_FDCWD, paths[i], &actual, flags);
            assert(got == expected && errno == error);
            if (!got) same(&raw, &actual);
        }
    }
    int dir = open("directory", O_RDONLY | O_DIRECTORY);
    int path = open("symlink", O_PATH | O_NOFOLLOW);
    int handles[] = {fd, dir, path, -1};
    for (size_t i = 0; i < sizeof(handles)/sizeof(*handles); i++) {
        struct stat raw, actual;
        errno = EDOM;
        int expected = syscall(SYS_fstat, handles[i], &raw);
        int error = errno;
        errno = EDOM;
        assert(fstat(handles[i], &actual) == expected && errno == error);
        if (!expected) same(&raw, &actual);
        errno = EDOM;
        expected = syscall(SYS_newfstatat, handles[i], "", &raw, AT_EMPTY_PATH);
        error = errno;
        errno = EDOM;
        assert(fstatat(handles[i], "", &actual, AT_EMPTY_PATH) == expected && errno == error);
        if (!expected) same(&raw, &actual);
    }
    struct stat raw, actual;
    assert(!syscall(SYS_newfstatat, dir, "../regular", &raw, 0));
    assert(!fstatat(dir, "../regular", &actual, 0));
    same(&raw, &actual);
    close(fd); close(dir); close(path);
    puts("ordinary stat/lstat/fstat/fstatat and errno match raw syscalls");
    return 0;
}
