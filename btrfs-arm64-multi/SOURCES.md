# 组件来源

- lklfuse 0.3 的前端加入了多成员注册、运行期间增删 virtio 块设备和管理服务，并在 ARM64 上重新链接。Btrfs 实现取自 NixOS 26.05 ARM64 的预编译 `liblkl.a`，LKL 源码版本为 `9c51103caa1481493ebbbaf858f016e7f25ab921`。头文件与静态库均来自同一构建，已对照 narinfo 核对压缩文件和 NAR 内容的 SHA-256。[预编译库](https://hydra.nixos.org/build/353538648) · [构建配方](https://github.com/NixOS/nixpkgs/blob/b349185bb79c7cf7ad8ea8c097931730bf473c71/pkgs/by-name/lk/lkl/package.nix) · [对应源码](https://github.com/lkl/linux/tree/9c51103caa1481493ebbbaf858f016e7f25ab921)
- 同一 NixOS 构建使用的运行库包括 glibc 2.42-103、libfuse 3.17.4 和 GCC 15.3.0 的 libgcc_s。提取 Nix 产物时校验了压缩包和解压内容的 SHA-256。[构建记录](https://hydra.nixos.org/build/353538648) · [Nixpkgs 源码与构建配方](https://github.com/NixOS/nixpkgs/tree/b349185bb79c7cf7ad8ea8c097931730bf473c71) · [libfuse 源码](https://github.com/libfuse/libfuse/tree/fuse-3.17.4)
- mkfs.btrfs 来自 Debian arm64 的 btrfs-progs 6.14-1。[Debian 源码](https://sources.debian.org/src/btrfs-progs/6.14-1/)
- liblzo2 2.10-3+b1、libblkid 和 libuuid 2.41.5-0+deb13u1、libudev 257.13-1~deb13u1、zlib 1.3.1、libzstd 1.5.7+dfsg-1 和 libcap 2.75-10+b1 来自 Debian arm64。[lzo2](https://sources.debian.org/src/lzo2/) · [util-linux](https://sources.debian.org/src/util-linux/) · [systemd](https://sources.debian.org/src/systemd/) · [zlib](https://sources.debian.org/src/zlib/) · [libzstd](https://sources.debian.org/src/libzstd/) · [libcap2](https://sources.debian.org/src/libcap2/)
- `./btrfs` 运行 btrfs-progs 6.14，并为这个进程加载 `libbtrfs-control.so`。补丁修改了 `cmds/device.c`、`cmds/scrub.c` 和 `cmds/send.c`。在本包挂载点上添加设备时，CLI 把已独占打开的块设备 fd 通过 Unix 套接字传给驱动，等待驱动验证可写卷和候选成员后，才通过同一个 fd 调用上游的设备准备函数。取消移除支持在搬迁期间发出。scrub 改动涉及进度文件、套接字和限速，send 改动涉及发送流协议查询。上游源码包的 SHA-256 为 `df5ab804fcb36e291c42ad8361f801ad1e10241b43bd304fe50ce3df9e7e3da1`。[上游发布源码](https://www.kernel.org/pub/linux/kernel/people/kdave/btrfs-progs/btrfs-progs-v6.14.tar.xz)
- `src/` 包含管理接口、客户端、修改后的 lklfuse 源码和 Makefile。启动脚本直接使用包中的 ARM64 动态加载器和运行库。许可证与版权声明在 `licenses/` 中。

r11 的普通应用 inode 编号与管理库身份转换位于 `src/inode.c`、`src/client.c` 和只读控制 ioctl；驱动与管理库须配套。该改动不重编译或修改 SDK 内的 Btrfs 实现，沿用下述 r10p1 运行库构建方式。修复与成品摘要见 [PERF11-STAT.md](PERF11-STAT.md)。

r12 在 `src/inode.c` 的启动准备阶段预留 guest fd 表容量，避免扫描大目录时临时申请连续页；固定 SDK、管理库和运行库均沿用 r11。来源、容量预算及复测入口见 [PERF12-MEMORY.md](PERF12-MEMORY.md)。

r13 新增三个输出容器 ioctl 的协议布局，以及 `cmds/filesystem.c` 的显式用户态路径查询补丁。配套 CLI 仍使用官方 btrfs-progs 6.14 源码（摘要见下文），构建选项保留 LZO、Zstd、libudev、fsverity、zoned 和 builtin crypto；`btrfs-progs-build.json` 记录源码、完整补丁、特性头文件、四个修改源文件和二进制摘要。`package.sh` 在构建输出包含 CLI 时要求该记录并一同打包。[实现和验证](PERF13-CONTROL.md)。

r14 修改用户态驱动的管理失效逻辑和私有 GET_INTERNAL 布局。驱动和管理库由同一版源码重建，外部管理报文协议不变。CLI、libfuse 和两份构建记录沿用 r13。成品应将这四项连同重建的驱动和管理库一起交给打包脚本。[实现与复测](PERF14-CACHE.md)。

r15 修改用户态的 inode 管理、读取缓冲区及缓存失效范围。沿用 r14 的固定 LKL SDK、CLI、libfuse 和两份构建记录。管理库重新编译后与 r14 的 SHA-256 相同。管理协议保持不变。[r15 实测与复测](PERF15-IO.md)。

r26 在 src/inode.c 中复用硬链接源文件的固定 inode，以 fstat 代替按新名称解析属性。固定 SDK、CLI 与运行库沿用 r25，独立探针只用于测试。[r26 发行说明](PERF26-RELEASE.md)。

r25 在 src/inode.c、inode.h、admin.c 和 lklfuse.c 中使用原子操作序号记录已完成同步的批次。沿用 r24 的固定 SDK、CLI 和运行库，管理同步的独立测试探针不进入生产驱动。[r25 复测](PERF25-MANAGEMENT-SYNC.md)。

r24 在 src/inode.c、inode.h 和 lklfuse.c 中增加高节点压力下的批量目录同步判断。沿用 r23 固定 SDK、CLI 和运行库。测试探针由 src/perf/build-dir-sync-probe.sh 另行链接。[r24 复测](PERF24-DIR-SYNC.md)。

r23 在 src/admin.c 中为 FS_IOC_SETFLAGS 指定目标节点。沿用 r22 的固定 SDK、CLI 和运行库，重建后的管理库摘要与 r22 相同。[r23 对照](PERF23-FLAGS.md)。

r22 在 src/admin.c、cache.c、cache.h、inode.c 和 inode.h 中按目标树筛选按 ID 删除的刷新对象。沿用 r21 的 SDK、CLI 和运行库。[r22 对照](PERF22-ID.md)。

r21 在 src/admin.c、cache.c、cache.h、inode.c 和 inode.h 中处理子卷删除通知，按树 ID 筛选刷新对象。沿用 r20 的 SDK、CLI 和运行库。[r21 对照](PERF21-DELETE.md)。

r20 在 src/admin.c、cache.c、cache.h、inode.c 和 inode.h 中收窄子卷创建通知，按名称更新负查找缓存。沿用固定 SDK 和配套运行库。[r20 对照](PERF20-SUBVOL.md)。

r19 修改 src/inode.c 与 src/cache.c，优化目录操作和读缓存保留。[r19 对照](PERF19-NAMESPACE.md)。

r18 在 src/lklfuse.c 和 src/readahead.c、src/readahead.h 配置 LKL 内部 Btrfs 预读。沿用 r17 的 SDK、CLI、libfuse 和构建记录，原型的块请求计数未进入成品驱动。[r18 对照](PERF18-GUEST-READ.md)。

r17 在 src/inode.c、src/inode.h 和 src/lklfuse.c 改进 CREATE 和 READDIRPLUS，沿用固定 SDK 与 r16 的 CLI、libfuse 和构建记录。管理库重建后与 r16 摘要相同。[r17 对照](PERF17-DIRECTORY.md)。

r16 在 src/lklfuse.c 调整 Btrfs 默认预读并检查显式参数。沿用 r15 的 SDK、CLI、libfuse 和两份构建记录，重建的管理库与 r15 摘要一致。[r16 对照和复测](PERF16-READ.md)。

## 重建管理工具

r10p1 的 libfuse 运行库单独由上游 `fuse-3.17.4` 源码重建，以 `IGNORE_MTAB` 禁用外部 mount/umount 记账助手；驱动、glibc 和固定 LKL SDK 沿用 r10。源码包 SHA-256 为 `dd21d1545c05e73ada594b93fe593351b7dbf10940fd93b934b9395513108b34`，地址是 `https://github.com/libfuse/libfuse/archive/refs/tags/fuse-3.17.4.tar.gz`。构建依赖 Meson、Ninja、C 编译器和 pkg-config：

```sh
sh src/perf/build-fuse.sh /源码包/libfuse-3.17.4.tar.gz /构建输出
```

构建脚本校验源码摘要，并记录参数、编译器和最终运行库摘要到 `libfuse-build.json`。3.17.4 的 `disable-mtab` 选项未实际接入库编译参数，脚本同时显式指定 `-Dc_args=-DIGNORE_MTAB`。这适用于本工具的 root 直接挂载模式，不维护 mtab/utab；真实挂载信息仍由内核 mountinfo 提供。`package.sh` 在构建输出包含新 libfuse 和该记录时，将二者一起打包。原始 2026-12-09 归档目录中的运行库保持原样。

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
