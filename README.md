# Android ARM64 的 Btrfs-FUSE 多设备版

**当前实验发行版为 r26。** 包含硬链接文件身份与缓存一致性修复、管理操作和低内存改进，本轮减少硬链接创建后的重复路径解析。[下载发行包](https://github.com/YSWCZ/btrfs-fuse-android/releases/tag/arm64-perf26-20261215.1) · [r26 验证与限制](btrfs-arm64-multi/PERF26-RELEASE.md) · [r25 管理同步](btrfs-arm64-multi/PERF25-MANAGEMENT-SYNC.md) · [r24 目录同步](btrfs-arm64-multi/PERF24-DIR-SYNC.md) · [r23 文件标志](btrfs-arm64-multi/PERF23-FLAGS.md) · [r22 按 ID 删除](btrfs-arm64-multi/PERF22-ID.md) · [r21 删除与同名重建](btrfs-arm64-multi/PERF21-DELETE.md) · [r20 实测与限制](btrfs-arm64-multi/PERF20-SUBVOL.md) · [r19 目录操作](btrfs-arm64-multi/PERF19-NAMESPACE.md) · [r18 预读](btrfs-arm64-multi/PERF18-GUEST-READ.md) · [r17 目录实测](btrfs-arm64-multi/PERF17-DIRECTORY.md) · [r16 实测与限制](btrfs-arm64-multi/PERF16-READ.md) · [r15 快照优化](btrfs-arm64-multi/PERF15-IO.md) · [发布前验收](btrfs-arm64-multi/RELEASE-READINESS.md)。

2026-12-11 新增了可重建的性能版：改进 FLUSH、目录批量读取和属性缓存，并补齐退出前同步；第二轮增加 ARM64 硬件 CRC32C，第三轮增加预读调节，第四轮优化只读关闭，并撤回第三轮默认 auto_cache；第五轮合并块 I/O，第六轮减少硬件校验调度开销，第七轮减少可写文件关闭时的空 FLUSH 往返，第八轮按需分配并复用目录缓冲区，第九轮增加默认关闭的 `cache_reads=1` 实验及管理失效通知，第十轮修复文件身份和硬链接页缓存一致性，第十一轮修复跨子卷 stat 编号与通用备份工具的硬链接识别，第十二轮预留 guest fd 表以减少低内存下的连续页分配失败。[已发布的第二轮性能版](https://github.com/YSWCZ/btrfs-fuse-android/releases/tag/arm64-perf2-20261211) · [性能数据、构建与使用](btrfs-arm64-multi/PERFORMANCE.md)。第八轮的 768 个未遍历目录句柄引入的额外 RSS 约减少 91%。下述 Release 是 2026-12-09 原始归档。

本仓库保存 2026-12-09 的工具包。Android 通过 FUSE 调用用户态的 Linux 6.6 Btrfs 实现，可以直接读写标准 Btrfs 分区。使用成品需要 ARM64 Android、可用的 FUSE，以及能打开目标块设备和 `/dev/fuse` 的权限。

手机上下载并解压 `btrfs-arm64-multi.tar.gz` 即可使用。仓库的 `btrfs-arm64-multi/` 目录也保存了原包里的全部文件，包括启动脚本、可执行文件和运行库。[下载原包](https://github.com/YSWCZ/btrfs-fuse-android/releases/tag/arm64-multi-20261209) · [原包使用说明和实测范围](btrfs-arm64-multi/README.md)

如果按“大分区独立、回收的小分区另组一卷”布局，两个文件系统各自挂载。以后再回收小分区时，原包说明中 `device add` 的目标挂载点应选小分区组成的第二个卷。

## 源码与重建

自定义 FUSE 前端、多设备管理、控制接口、客户端、Makefile 和 btrfs-progs 补丁均保存在 Git 中。[浏览源码](btrfs-arm64-multi/src/) · [构建步骤和依赖版本](btrfs-arm64-multi/SOURCES.md) · [随包许可证](btrfs-arm64-multi/licenses/)

同一版 Release 还归档了三个构建附件。

- `btrfs-progs-v6.14.tar.xz` 是官方 6.14 源码包。按构建说明应用仓库里的补丁并复制 `lkl-features.h`，即可得到配套管理命令的源码。
- `lkl-linux-9c51103caa1481493ebbbaf858f016e7f25ab921.tar.gz` 保存了此版 LKL 的完整源码，包含实际使用的 Linux Btrfs 实现。[上游提交](https://github.com/lkl/linux/commit/9c51103caa1481493ebbbaf858f016e7f25ab921)
- `lkl-arm64-sdk.tar.gz` 保存了同一 Nix 构建产出的 ARM64 `lib/liblkl.a` 和 `include/`。在 ARM64 Linux 上重建前端时，可以直接链接这份静态库。压缩包的 `provenance/` 目录保存了原始 Nix 缓存元数据和构建配方。[对应的 Nix 构建](https://hydra.nixos.org/build/353538648)

将四个压缩包与 `SHA256SUMS` 下载到同一目录后，执行 `sha256sum -c SHA256SUMS` 可逐一校验。[校验清单](SHA256SUMS)
