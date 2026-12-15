# 在 ARM64 Android 上使用多设备 Btrfs

这个包让缺少 Btrfs 内核驱动的 Android 通过 FUSE 读写原始 Btrfs 分区。随包的 Linux 6.6 Btrfs 代码在用户态运行，文件、子卷、快照和成员关系都保存在标准 Btrfs 卷中。Android 挂载一个目录就能看到整个卷。

当前实验发行版为 r26，包含累积一致性修复，并减少硬链接创建后的路径解析。下载与验证范围见 [r26 发行说明](PERF26-RELEASE.md)。r25 在成功管理同步后省去重复的额外同步，保留并发新增操作。详见 [管理同步](PERF25-MANAGEMENT-SYNC.md)。r24 缓解低内存下批量创建文件后的目录同步停滞。详见 [目录同步](PERF24-DIR-SYNC.md)。r23 将文件标志修改的刷新范围缩到目标 inode。详见 [文件标志](PERF23-FLAGS.md)。r22 减少按 ID 删除子卷时的无关缓存刷新。详见 [按 ID 删除](PERF22-ID.md)。r21 修复删除后仍可访问旧路径的问题，并减少按名称删除时的刷新。详见 [删除与同名重建](PERF21-DELETE.md)。r20 优化空子卷创建，修复开启 negative_timeout 后新名称不可见的问题。详见 [子卷与快照测试](PERF20-SUBVOL.md)。沿用 r18 的 1 MiB LKL Btrfs 预读，guest_readahead_kb=0 保留原策略。详见 [短读对照和限制](PERF18-GUEST-READ.md)。宿主 FUSE 默认预读沿用 3 MiB。实测与恢复旧窗口的方法见 [PERF16-READ.md](PERF16-READ.md)，构建与使用见 [PERFORMANCE.md](PERFORMANCE.md)。解压 `btrfs-arm64-perf-20261215-r26.tar.gz` 后，请使用 `btrfs-arm64-perf/` 中配套的驱动、管理库和 CLI。读缓存保留仍默认关闭。下面保留原始工具包的通用用法。

## 650 多 GB 主分区与若干 64 GB 小分区

可以先让大分区独立运行 Btrfs。日后退役哪个小分区，就把那个分区单独加入，两者在分区表上无需相邻。数据配置用 `single` 可以利用大小不同的成员。每个数据块保存一份，大文件可以跨成员。任一成员丢失都可能影响整个卷。分区同处一颗 UFS 时，即使采用镜像，它们也共用同一硬件故障点。

Btrfs 以整个块设备或分区为成员。仍在使用的 Windows、iOS 或 Linux 系统分区，其文件系统内的剩余空间归该系统管理。若只想让出其中一部分，先用对应文件系统支持的方法缩小文件系统，再收缩分区边界。在腾出的未分配空间中创建新分区，然后把新节点加入 Btrfs。对于已经退役的整块分区，可以先迁出所需文件，卸载后直接回收。

## 首次挂载已有 Btrfs 卷

在能打开目标块设备和 `/dev/fuse` 的 Android root shell 中解压。管理命令使用本包的 `./btrfs`，与 `lklfuse` 使用同一 UID、网络命名空间和可见的挂载点。以下变量是占位符，请替换成已核对的分区节点。

```sh
cd /data/local/tmp
tar -xzf btrfs-arm64-multi.tar.gz
cd btrfs-arm64-multi
data_part=/dev/block/by-name/你的Btrfs数据分区
retired=/dev/block/by-name/你要回收的小分区
mnt=/data/local/tmp/btrfs-mnt
mkdir -p "$mnt"
```

从旧单设备包升级时，先正常卸载旧挂载并等旧进程退出。已有单设备 Btrfs 的第一次只读挂载可以这样做，数据和快照可以直接使用。

```sh
./lklfuse "$data_part" "$mnt" -s -o type=btrfs,mb=256,ro
./btrfs filesystem show "$mnt"
umount "$mnt"
```

已有多设备卷首次挂载就要带齐成员，见下方“重新挂载”。如果大分区是全新空分区，确认可以清空后，在挂载前单独执行一次 `./mkfs.btrfs --nodiscard -d single -m dup "$data_part"`。宿主缺少 Btrfs 驱动时，mkfs 可能提示 `skipping device registration`。已有卷直接挂载，跳过 mkfs。

## 回收一个小分区

先可写挂载主分区。若卷已经包含其他成员，这一步也要用 `--device=路径` 列出它们。新加入的候选分区必须已经卸载。

```sh
./lklfuse "$data_part" "$mnt" -s -o type=btrfs,mb=256
./btrfs filesystem show "$mnt"
```

对于空白新分区，执行下面的命令。添加只需成功一次。它会在该分区写入 Btrfs 结构。

```sh
./btrfs device add -K "$retired" "$mnt"
./btrfs filesystem show "$mnt"
./btrfs filesystem usage "$mnt"
```

**旧分区上有 ext4、NTFS 等文件系统时，强制添加会覆盖原文件系统。** 先把要保留的文件迁出并核对，再卸载旧文件系统、核对分区名和容量。确定整块可以回收时，使用 `./btrfs device add -fK "$retired" "$mnt"`。其中 `-f` 允许覆盖旧签名，`-K` 只关闭整设备 TRIM。命令如果中断，先用 `filesystem show` 检查成员关系再决定下一步。旧签名可能已经被覆盖。

新成员立即贡献可分配空间，原文件可以留在原来的位置。只为扩容无需执行全盘 balance。刚加入时，`filesystem show` 可能显示新成员已分配 0 字节，后续分配数据块组时这个数字会增长。`filesystem usage` 会分别显示设备总量、已分配空间、数据和元数据配置，以及估计可用量。

## 重新挂载与跨系统使用

扩容后，每次正常挂载都要显式提供所有现有成员。任选一个作第一个参数，其余每个分区各用一次 `--device=`。下面是两成员的只读命令。可写挂载删除末尾的 `,ro` 即可。

```sh
./lklfuse "$data_part" "$mnt" --device="$retired" -s -o type=btrfs,mb=256,ro
./btrfs filesystem show "$mnt"
```

第三个成员也已加入时，使用 `./lklfuse "$data_part" "$mnt" --device="$retired" --device="$third" -s -o type=btrfs,mb=256,ro`，其中 `third` 是第三个现有成员的节点。`--device=` 组装已有卷，不会初始化列出的分区。单独运行 `device add` 才会增加成员。

切换系统前同步并正常卸载。后台启动的命令会等挂载就绪才返回。对于切换后要立即重启或重用块设备的脚本，可以用 `-f` 把驱动作为 shell 子进程运行，卸载后通过 `wait` 等到它提交数据并释放所有成员。

```sh
# 从未挂载状态开始
./lklfuse "$data_part" "$mnt" --device="$retired" -s -f -o type=btrfs,mb=256 &
driver_pid=$!
# 完成文件操作后
./btrfs filesystem sync "$mnt"
umount "$mnt"
wait "$driver_pid"
```

Linux 可用主线 Btrfs 驱动，两个成员都已可见时，可以先用系统的 `btrfs device scan "$linux_data" "$linux_extra"` 注册它们，再 `mount -t btrfs -o ro "$linux_data" /mnt/share`。变量要替换成 Linux 下的设备路径。Windows ARM64 的访问取决于实际安装的驱动、其识别到的成员和支持的磁盘特性。本包在 Android 上运行，实测范围不含 Windows 驱动或 iOS。

## 以后把成员退还给其他系统

卷以可写方式挂载，待退出的成员也要在线。先看清其设备路径、devid、数据配置和余量，其他成员必须能按当前配置容纳正在使用的块，还需要搬迁空间。对数据采用 `single` 的卷，可以执行以下命令。

```sh
./btrfs filesystem usage "$mnt"
./btrfs device remove "$retired" "$mnt"
./btrfs filesystem show "$mnt"
```

`device remove` 会在线搬迁数据块、元数据和快照所引用的块，命令可能耗时。也可用 `filesystem show` 中的实际数字 devid 代替设备路径。确认命令成功且成员从列表中消失后，才可将分区用于其他系统。空间不足时命令会失败，分区仍是卷成员。最后一个成员也不能移除。移除操作不会恢复加入前的旧系统，重新挂载时只列剩下的成员。要请求取消，可以在另一个 root shell 中运行 `./btrfs device remove cancel "$mnt"`。用户态驱动繁忙时，取消请求可能在搬迁结束后才得到处理。请等待原命令退出并重新核对成员列表，再决定是否重用分区。

## 子卷和快照

下例创建一个子卷、它的只读快照以及可写的恢复副本。已有子卷可以从快照命令开始。快照针对子卷创建，嵌套子卷保留 Btrfs 自身的快照语义。

```sh
./btrfs subvolume create "$mnt/work"
./btrfs subvolume snapshot -r "$mnt/work" "$mnt/work-snap"
./btrfs subvolume list "$mnt"
./btrfs subvolume show "$mnt/work-snap"
./btrfs subvolume snapshot "$mnt/work-snap" "$mnt/restored"
```

## 全量与增量备份

例子里的 `backup` 是保存流文件的已有目录，`dest` 是第二个已由本包挂载的 Btrfs 目标卷。接收端需要先收到全量父快照，并保留它的只读属性和接收 UUID，再接收以它为父快照的增量流。

```sh
backup=/你的备份目录
dest=/你的第二个Btrfs挂载点
./btrfs send -f "$backup/base.btrfsstream" "$mnt/work-snap"
./btrfs receive -f "$backup/base.btrfsstream" "$dest"
./btrfs subvolume snapshot -r "$mnt/work" "$mnt/work-next"
./btrfs send -p "$mnt/work-snap" -f "$backup/next.btrfsstream" "$mnt/work-next"
./btrfs receive -f "$backup/next.btrfsstream" "$dest"
```

`send --compressed-data` 支持以压缩形式发送已有的压缩数据。发送流经过管道分块传送，使用标准 Btrfs 流格式。

## 校验、挂载选项与支持范围

```sh
./btrfs scrub start -B "$mnt"
./btrfs scrub status -d "$mnt"
```

scrub 会检查所有在线成员，`-d` 分设备显示结果。进度默认保存在工具包的 `state` 目录，可提前设置 `BTRFS_SCRUB_STATE_DIR` 为可写的绝对路径。后台校验可用 `scrub start`、`scrub cancel` 和 `scrub resume -B`。每次操作都使用同一进度目录。原有的子卷配额、碎片整理和 `scrub limit` 管理接口也随包保留。离线校验要先正常卸载、等驱动退出并保证各成员都对 Android 可见，再运行 `./btrfs check --readonly --check-data-csum "$data_part"`。

挂载时可用 `-o type=btrfs,mb=256,opts=compress=zstd` 启用透明压缩，用 `opts=subvolid=5` 访问顶层。可写块设备以 `O_DSYNC` 打开。`part=N` 是整盘镜像中选择单个分区的旧用法。多成员模式应直接提供各分区节点或各成员的文件系统镜像，在线添加需要块设备节点。

- **single** 在 Android 6.6.150、宿主缺少 Btrfs 的环境中，用 256 MiB 和 192 MiB 的临时 loop 分区验证了迁出 ext4 文件、识别并拒绝误覆盖、在线加入、跨成员写入一个 272 MiB 随机文件、反序只读重挂和 SHA-256 核对。还验证了快照、send/receive、两个成员的 scrub 和离线数据校验。卸载后，未经修改的 Debian btrfs-progs 6.14 从卷中恢复出了同一个 272 MiB 文件，SHA-256 与源文件一致。
- **三成员** 已验证重复使用 `--device=`、按路径和 devid 退出、初始挂载成员退出、正常退出的分区再次加入，以及退出后文件和快照保持可读。另用独立测试验证了准备新增设备前客户端断开、两个请求并发添加同一分区以及取消正在进行的移除。
- **RAID0、RAID1** 已验证双成员数据配置，元数据均用 RAID1。两者都验证了正常读写和重挂。数据和元数据均为 RAID1 的测试卷，在干净卸载后从任一剩余成员均可用 `-o type=btrfs,mb=256,ro,opts=degraded` 只读恢复完整测试文件。RAID0 缺成员时，即使显式降级能列出目录，跨成员文件也会缺数据。日常挂载请提供完整成员。
- **其他操作** 设备替换 `btrfs replace` 和第三方程序对任意 Btrfs ioctl 的直接调用不在此版支持范围内。RAID10、RAID5/6、降级写入以及 650 GB 实际卷均未做验证。普通程序经 FUSE 挂载点读写文件，管理操作使用本包配套工具。

源码、补丁、构建依赖和上游版本见随包的 SOURCES.md。
