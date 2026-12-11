# 组件来源

- lklfuse 0.3 的前端加入了多成员注册、运行期间增删 virtio 块设备和管理服务，并在 ARM64 上重新链接。Btrfs 实现取自 NixOS 26.05 ARM64 的预编译 `liblkl.a`，LKL 源码版本为 `9c51103caa1481493ebbbaf858f016e7f25ab921`。头文件与静态库均来自同一构建，已对照 narinfo 核对压缩文件和 NAR 内容的 SHA-256。[预编译库](https://hydra.nixos.org/build/353538648) · [构建配方](https://github.com/NixOS/nixpkgs/blob/b349185bb79c7cf7ad8ea8c097931730bf473c71/pkgs/by-name/lk/lkl/package.nix) · [对应源码](https://github.com/lkl/linux/tree/9c51103caa1481493ebbbaf858f016e7f25ab921)
- 同一 NixOS 构建使用的运行库包括 glibc 2.42-103、libfuse 3.17.4 和 GCC 15.3.0 的 libgcc_s。提取 Nix 产物时校验了压缩包和解压内容的 SHA-256。[构建记录](https://hydra.nixos.org/build/353538648) · [Nixpkgs 源码与构建配方](https://github.com/NixOS/nixpkgs/tree/b349185bb79c7cf7ad8ea8c097931730bf473c71) · [libfuse 源码](https://github.com/libfuse/libfuse/tree/fuse-3.17.4)
- mkfs.btrfs 来自 Debian arm64 的 btrfs-progs 6.14-1。[Debian 源码](https://sources.debian.org/src/btrfs-progs/6.14-1/)
- liblzo2 2.10-3+b1、libblkid 和 libuuid 2.41.5-0+deb13u1、libudev 257.13-1~deb13u1、zlib 1.3.1、libzstd 1.5.7+dfsg-1 和 libcap 2.75-10+b1 来自 Debian arm64。[lzo2](https://sources.debian.org/src/lzo2/) · [util-linux](https://sources.debian.org/src/util-linux/) · [systemd](https://sources.debian.org/src/systemd/) · [zlib](https://sources.debian.org/src/zlib/) · [libzstd](https://sources.debian.org/src/libzstd/) · [libcap2](https://sources.debian.org/src/libcap2/)
- `./btrfs` 运行 btrfs-progs 6.14，并为这个进程加载 `libbtrfs-control.so`。补丁修改了 `cmds/device.c`、`cmds/scrub.c` 和 `cmds/send.c`。在本包挂载点上添加设备时，CLI 把已独占打开的块设备 fd 通过 Unix 套接字传给驱动，等待驱动验证可写卷和候选成员后，才通过同一个 fd 调用上游的设备准备函数。取消移除支持在搬迁期间发出。scrub 改动涉及进度文件、套接字和限速，send 改动涉及发送流协议查询。上游源码包的 SHA-256 为 `df5ab804fcb36e291c42ad8361f801ad1e10241b43bd304fe50ce3df9e7e3da1`。[上游发布源码](https://www.kernel.org/pub/linux/kernel/people/kdave/btrfs-progs/btrfs-progs-v6.14.tar.xz)
- `src/` 包含管理接口、客户端、修改后的 lklfuse 源码和 Makefile。启动脚本直接使用包中的 ARM64 动态加载器和运行库。许可证与版权声明在 `licenses/` 中。

## 重建管理工具

2026-12-11 性能版的额外块设备前端和构建脚本位于 `src/perf/`，固定使用下述同版 SDK，另见 [PERFORMANCE.md](PERFORMANCE.md)。原始归档中的可执行文件保持原版本。

在 ARM64 Linux 构建机上准备 C 编译器、pkg-config、libfuse3、libblkid、libuuid 的开发头文件和链接库。构建管理程序还需要 btrfs-progs 的常规依赖，包括 libudev、LZO、Zstd 和 zlib 的开发包。请使用与包内运行库 ABI 兼容的版本。本包的 libfuse SONAME 为 `libfuse3.so.4`。在工具包目录中运行以下命令，指定同一 Nix 构建的 LKL 头文件和静态库。手机上使用成品只需解压。

```sh
make -B -C src LKL_INCLUDE=/绝对路径/include LKL_ARCHIVE=/绝对路径/liblkl.a
```

管理命令基于上面链接的 btrfs-progs 6.14 官方发布包。在解压后的上游源码目录中应用随附补丁，使用对应的头文件构建。这里的 `pkg` 指向本工具包所在目录。

```sh
pkg=/工具包的绝对路径
patch --fuzz=0 -p1 < "$pkg/src/btrfs-progs-6.14.patch"
cp "$pkg/src/lkl-features.h" cmds/
./configure --disable-documentation --disable-python --disable-convert
make btrfs
install -m 755 btrfs "$pkg/libexec/btrfs"
```
