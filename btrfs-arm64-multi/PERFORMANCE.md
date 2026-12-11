# 2026-12-11 性能版

性能版针对底层写入和目录访问。原始 2026-12-09 工具包与其校验清单仍作为归档保存；性能版另行构建和打包。

## 第二轮：硬件 CRC32C

第二轮在 CPU 支持时使用 ARM64 CRC32C 指令，运行时读取 HWCAP，缺少指令支持时继续使用 SDK 中原有的软件实现。保留 Linux 的初值、增量计算和最终取反语义，不改变磁盘格式或关闭数据校验。链接时只覆盖固定 SDK 中 `__crc32c_le` 的引用，原软件实现通过其既有别名保留。

两轮交替测试上一轮性能版和第二轮版本，LKL 内存均为 512 MiB。以下取两次测量的中位数，原始 JSON 见 [results-perf2-20261211.json](src/perf/results-perf2-20261211.json)。

| 测试 | 第一轮性能版 | 第二轮 |
| --- | --- | --- |
| tmpfs 镜像：256 MiB 写入加 fsync | 236.2 MiB/s | 299.9 MiB/s，+27% |
| tmpfs 镜像：重挂读取，含 SHA-256 | 187.1 MiB/s | 226.4 MiB/s，+21% |
| 当前 Btrfs 卷中的镜像：重挂读取 | 171.7 MiB/s | 201.8 MiB/s，+18% |
| 当前 Btrfs 卷中的镜像：写入加 fsync | 154.4 MiB/s | 154.8 MiB/s，未观察到稳定提升 |

tmpfs 对比用于衡量软件开销，不能当作持久化存储速度。实际存储的写入结果波动较大。标准 CRC32C 向量、不同初值、非对齐长度、增量计算均与独立逐位算法一致，也验证了固定 SDK 的软件回退。已通过新建卷、双成员添加/移除、272 MiB 文件与快照重挂、SHA-256 及离线数据校验。

随后在本机实际分区进行了一次升级前后对比，均写入 1 GiB 数据并调用 `fsync`：第一轮性能版 223.7 MiB/s，第二轮 288.4 MiB/s；随后读取并计算 SHA-256 分别为 204.0 和 305.7 MiB/s，校验均通过。这是单次实际分区测量，仍会受缓存和设备状态影响。第二轮已经用于 `/data/nd` 挂载。

第二轮完整包名为 `btrfs-arm64-perf-20261211-r2.tar.gz`，版本显示为 `0.3-perf2-20261211`。解压后的目录和挂载用法与第一轮相同。

## 实测

在同一台 ARM64 Android 6.6.150 设备上，将临时 Btrfs 镜像放在当前用户态 Btrfs 卷中，使用相同的 256 MiB LKL 内存、单线程 FUSE 和配套运行库，依次测试原版与性能版。两轮均使用 64 MiB 随机数据，写入计时包含 `fsync`，目录包含 1200 个长文件名。原始 JSON 见 [src/perf/results-20261211.json](src/perf/results-20261211.json)。

| 测试 | 原版，两轮 | 性能版，两轮 |
| --- | --- | --- |
| 顺序写入，包含 fsync | 51.2 / 58.2 MiB/s | 117.1 / 133.7 MiB/s |
| 逐个读取文件属性，重复五遍 | 0.822 / 0.782 秒 | 0.053 / 0.071 秒 |
| 列出目录，重复五遍 | 0.024 / 0.031 秒 | 0.017 / 0.016 秒 |
| 顺序创建空文件 | 0.406 / 0.396 秒 | 0.301 / 0.326 秒 |
| 重挂后首次读取，含 SHA-256 | 160.1 / 159.1 MiB/s | 160.3 / 156.4 MiB/s |

这是镜像套在现有用户态卷上的对比，反映该测试环境中的变化，不能直接预测裸分区速度。当前线上实验版已经包含部分写入优化，升级到完整性能版的收益也会不同。读取吞吐未观察到稳定提升。未做断电或硬件故障注入测试。

完成上述验证后，已将此版挂载到本机 `/data/nd`，LKL 内存为 512 MiB。对该实际分区写入 512 MiB 随机数据，包含 `fsync` 共 3.255 秒，即 157.3 MiB/s；随后读取并校验 SHA-256 通过。这次测量不构成与原版的裸分区对照。

此外通过了：无数据描述符的 FLUSH 与同步错误返回、目录分页和 `seekdir`/回退重读、文件追加和重命名、正常卸载后的 SHA-256 和目录持久化、双 loop 成员在线添加与移除、272 MiB 文件、只读快照、双成员重挂、移除后再次重挂，以及卸载后的 `btrfs check --readonly --check-data-csum`。

## 变化

原版 virtio 块设备没有宣告 FLUSH，靠每次底层写入的 `O_DSYNC` 保证同步。性能版宣告 `VIRTIO_BLK_F_FLUSH`，接受仅包含头和状态描述符的 FLUSH 请求，并使用该 LKL 版本已有的宿主 `fdatasync` 实现。底层普通写入可合并，由 Btrfs 的提交和同步请求触发刷盘。在线添加的成员保留 CLI 的独占描述符和锁，另开描述符供缓冲写入，避免新成员继续逐次同步。不要将取消 `O_DSYNC` 单独移植到原版后端。

目录从 LKL 每批 1 KiB 改为 64 KiB，并正确保留目录 cookie 和未装入回复的条目。READDIRPLUS 可以携带属性。FUSE 使用 libfuse 默认的一秒目录项和属性缓存，并接受用户指定的超时。管理命令绕过 FUSE 的变更，可能最多一秒后才在缓存中反映；需要立即重新查询时，挂载加 `entry_timeout=0,attr_timeout=0`。文件数据缓存策略保持 libfuse 原有默认值。

正常卸载在退出 LKL 前调用 `syncfs`，防止延迟的挂载清理尚未提交目录元数据时就停止内核。测试中原版可复现未单独同步的新建目录在重挂后消失；性能版通过了这一回归检查。

## 使用

解压 `btrfs-arm64-perf-20261211.tar.gz` 后，完整工具包位于 `btrfs-arm64-perf/`。先同步并正常卸载旧驱动，等待其退出，再用新目录的脚本启动。已有多成员卷仍须提供全部成员。

```sh
cd btrfs-arm64-perf
./lklfuse /dev/block/你的主成员 /你的挂载点 -s -o type=btrfs,mb=512
```

需要额外成员时加 `--device=/dev/block/其他成员`。管理命令使用同目录的 `./btrfs`。严格禁用属性和目录项缓存的例子：

```sh
./lklfuse /dev/block/你的主成员 /你的挂载点 -s -o type=btrfs,mb=512,entry_timeout=0,attr_timeout=0
```

快照、send/receive 和多设备管理用法见 [README.md](README.md)。

## 重建与复测

从原 Release 解压 `lkl-arm64-sdk.tar.gz`。性能构建固定使用该 SDK 的私有 virtio ABI，构建脚本检查 `liblkl.a` 的 SHA-256。它替换块设备前端，并为 CRC32C 调用增加硬件加速，不重编译内核中的 Btrfs。

```sh
sh src/perf/build.sh /绝对路径/lkl-arm64-sdk /绝对路径/输出目录
```

将输出的 `libexec/lklfuse` 和 `lib/libbtrfs-control.so` 配合原包脚本与运行库使用。若要直接生成第二轮完整包，运行 `sh src/perf/package.sh /绝对路径/输出目录 /绝对路径/dist 20261211-r2`。

```sh
cc -O2 -I/绝对路径/lkl-arm64-sdk/include src/perf/test-flush.c -o /临时目录/test-flush
/临时目录/test-flush
cc -O2 src/perf/test-crc32c.c -o /临时目录/test-crc32c
/临时目录/test-crc32c
python3 src/perf/bench.py --bundle /原工具包 --driver /输出目录/libexec/lklfuse \
  --label perf --image-dir /有足够空间的目录
```

测试会创建并删除自己的临时镜像，通过 `/dev/fuse` 挂载，检查 `fsync`、目录分页、回退定位和重挂。需要 root 权限和 `umount`。`--image-dir` 决定实际测试的存储；放在 tmpfs 上只能衡量软件开销，不能测持久化设备吞吐。

要验证真正链接的 SDK 软件实现，再为 `test-crc32c.c` 添加 `-DLKLFUSE_TEST_PINNED_CRC`，链接构建目录中的 `objects/liblkl-perf.a -ldl -pthread -lrt`。基准支持 `--memory` 指定 LKL 内存，`--log-file` 保存驱动日志。
