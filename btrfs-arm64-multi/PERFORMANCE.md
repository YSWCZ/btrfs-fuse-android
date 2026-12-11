# 2026-12-11 性能版

性能版针对底层写入和目录访问。原始 2026-12-09 工具包与其校验清单仍作为归档保存；性能版另行构建和打包。

## 第八轮：目录缓冲区按需分配与复用

当前本地版本为 `0.3-perf8-20261211`，完整包为 `btrfs-arm64-perf-20261211-r8.tar.gz`。实际 `/data/nd` 仍运行第二轮驱动，第八轮尚未部署到该分区或发布 Release。

此前每个打开的目录句柄立即分配并清零 64 KiB 批量读取缓冲区，即使应用只对目录执行 fstat、fsync 或管理 ioctl。第八轮只在首次 readdir 时分配，直接由 getdents 填充有效字节；关闭目录时保留至多一个缓冲区，供后续遍历复用，其余释放。每个正在遍历的目录仍独占自己的批次和 cookie，批量读取容量仍为 64 KiB。复用槽仅由当前单线程 `fuse_loop` 访问，退出时释放；未来若启用多线程回调，需相应增加同步。

在新建 tmpfs 镜像上以 r7→r8→r8→r7→r7→r8 对照，仅将测试及其子进程限制在 CPU 0–5，宿主电源和调频策略未变。每次打开 768 个同一路径的目录句柄并 fstat，尚未读取目录内容时采样 smaps_rollup。每版三次中位数如下：

| 测试 | 第七轮 | 第八轮 |
| --- | --- | --- |
| 目录句柄引入的额外 RSS | 38.16 MiB | 3.35 MiB，减少约 91% |

这是高并发持有目录句柄时的内存收益，包含 LKL 和 FUSE 的句柄开销，不能解释为整个驱动 RSS 降低 91%。短时打开/关闭和列目录耗时有波动，本轮不宣称稳定吞吐提升。原始结果和测试用驱动摘要见 [目录对照](src/perf/results-perf8-directories-20261211.json)，复测脚本为 [test-directories.py](src/perf/test-directories.py)。

验证覆盖未遍历目录的 fstat/fsync、重命名后继续通过原句柄遍历、空目录、多次打开/关闭、回绕，以及 600 个长文件名下交错进行的多路分页遍历。另对首次 64 KiB 分配注入 ENOMEM：readdir 正确返回错误，同一目录流重试后内容完整，后续缓冲区复用和正常卸载通过。完整基准还检查目录 cookie、dup 后继续写、覆盖写/截断/重命名、保留 mtime 的管理 reflink、未显式同步的目录及小文件正常卸载重挂；双成员增删、272 MiB 数据及只读快照重挂、离线数据校验通过。见 [第八轮回归](src/perf/regressions-perf8-20261211.json)。

```sh
python3 src/perf/test-directories.py --bundle /工具包 \
  --driver /工具包/libexec/lklfuse --label perf8 --image-dir /dev
```

### 第八轮后续：小文件与并发画像

保持 r8 驱动不变，新增 1／4／8 路客户端、4 KiB 文件的独立镜像基准。主对照使用 4 GiB 稀疏镜像，每种并发度三次：反复打开读取中位数约为 7529／29133／27888 次每秒，覆盖写约为 3986／10038／11957 次每秒。这是同一驱动的负载扩展性，不能当作新版本提速或实际存储吞吐。

最初 512 MiB 小镜像中的写长尾定位到 LKL Btrfs 元数据空间预留；增大 LKL 内存未消除，大镜像上等待明显减少，因此后续小文件基准记录容量和空间分配，默认采用 4 GiB。38 次正式运行均通过全部文件的卸载重挂校验，驱动未观察到换页。普通计时与回调、等待栈和协议采样分开；详见 [方法、限制与下一步](PROFILE-SMALL-FILES.md)、[原始记录](src/perf/results-perf8-small-files-20261211.json.gz) 和 [汇总](src/perf/summary-perf8-small-files-20261211.json)。

## 第七轮：可写文件关闭时的空 FLUSH 往返

第七轮归档版本为 `0.3-perf7-20261211`，完整包为 `btrfs-arm64-perf-20261211-r7.tar.gz`。实际 `/data/nd` 仍运行第二轮驱动，第七轮尚未部署到该分区或发布 Release。

原先可写文件每次关闭都发送 FUSE FLUSH，但前端回调只返回成功，也没有实现 POSIX 锁回调。第七轮省略这个空回调，让 libfuse 返回一次 ENOSYS，Linux 随后停止发送此挂载的 FLUSH 消息。[Linux 6.6 fuse_flush](https://github.com/torvalds/linux/blob/v6.6/fs/fuse/file.c#L481) 仍先完成待写等待和 mapping 错误检查，再根据 `no_flush` 跳过消息；显式 fsync/fdatasync 和最终 RELEASE 关闭 LKL fd 继续执行。已有只读 `noflush` 设置保留。这里减少的是关闭文件的 FUSE 消息，底层 virtio FLUSH 刷盘支持及其错误返回保留。

两版执行同样的 450 文件调试回归，含三遍 4 KiB 打开/写入/关闭、dup 后关闭原 fd 并继续写、fsync、目录 cookie、管理 reflink 和正常卸载重挂。请求计数如下：

| FUSE 请求 | r6 | r7 |
| --- | --- | --- |
| FLUSH | 1813 | 1 |
| WRITE | 1362 | 1362 |
| FSYNC | 2 | 2 |
| RELEASE | 3181 | 3181 |
| OPEN | 2726 | 2726 |

首次 FLUSH 的 ENOSYS 被宿主内核识别并转为成功，应用关闭正常返回。原始请求记录见 [请求对照](src/perf/results-perf7-requests-20261211.json)。三组交替测试还覆盖每次 1200 文件和 128 MiB 负载；用户随后指出宿主低电量限制性能，因此 [耗时记录](src/perf/results-perf7-small-files-20261211.json) 只作探索数据，不用来宣称稳定速度或大文件吞吐提升。低电量阶段停止新增性能长测，未修改宿主电源或调频设置。

用户报告电量恢复后另完成 r7→r6→r6→r7 的四次 32 GiB tmpfs 对照，两版各两次：写入含 fsync 中位数 400.1→405.0 MiB/s（约 +1.2%），fsync P95 为 19.45→19.39 ms，驱动未换页，四次重挂校验通过。小文件另做默认 CPU 范围及限制测试子进程到 CPU 0–5 的各六次对照；创建 1200 个空文件耗时中位数分别约下降 21%，已有文件反复打开/写入/关闭未出现一致收益。电量恢复后仍观测到 CPU 频率上限变化，因此不将这些结果当作稳定的大文件加速证明。完整环境采样见 [默认范围复测](src/perf/results-perf7-power-restored-default-20261211.json.gz) 和 [固定 CPU 范围复测](src/perf/results-perf7-power-restored-affinity-20261211.json.gz)。这两组此前已完成的测试在续接时补齐归档，第八轮没有追加性能长测。

功能验证通过：小文件数据和未显式同步的目录元数据正常卸载后保留；dup 后继续写、显式 fsync、覆盖写/截断/重命名、保留 mtime 的管理 reflink、目录 cookie、双成员在线增删、272 MiB 数据及只读快照重挂、离线数据校验。临时镜像单比特损坏仍返回 EIO，独立 btrfs-progs 离线检查也拒绝；CRC 硬件/固定 SDK 软件回退及 17 段 I/O、FLUSH 错误测试通过。见 [第七轮回归](src/perf/regressions-perf7-20261211.json)。

本轮还尝试了更大的块请求解析器：126 数据段、256 队列槽，保留原 SDK 请求布局。4 GiB 采样的写请求约由 7739 降到 4037，但反向顺序的两次 32 GiB/版 tmpfs 对照吞吐中位数为 408.2→396.2 MiB/s，持久化镜像为 186.1→187.0 MiB/s，未显示稳定吞吐收益；fsync P95 约改善 5–6%。宿主内存压力及低电量限制可影响结果，因此已撤回默认解析器改动，仍采用 r6 的 17 段、32 槽配置。保留 [实验补丁](src/perf/experiment-large-requests.patch)、[32 GiB 结果](src/perf/results-large-requests-32GiB-20261211.json)、[持久化镜像结果](src/perf/results-large-requests-persistent-20261211.json) 和 [请求采样](src/perf/results-large-requests-profile-20261211.json)；其中实验标签 r7 指被撤回的候选，不是最终第七轮包。持久化镜像仍套在运行 r2 的卷内，不能当作裸分区成绩。

另对 r6 的 `thread_pool=1` 完成两次 32 GiB/配置对照，后半段显著掉速且夹杂内存压力，未据此更改默认值，见 [线程池实验](src/perf/results-thread-pool-32GiB-20261211.json)。本轮未关闭校验、COW 或同步，也未启用写回缓存。

## 第六轮：硬件校验路径的调度

第六轮归档版本为 `0.3-perf6-20261211`，完整包为 `btrfs-arm64-perf-20261211-r6.tar.gz`。实际 `/data/nd` 仍运行第二轮驱动，第六轮尚未部署到该分区或发布 Release。

第二轮已经使用硬件 CRC32C，但 SDK 中的 crypto 驱动仍叫 `crc32c-generic`。固定版本 Btrfs 的 [disk-io.c](https://github.com/lkl/linux/blob/9c51103caa1481493ebbbaf858f016e7f25ab921/fs/btrfs/disk-io.c#L1997) 据驱动名是否含 `generic` 标记快速校验实现，[bio.c](https://github.com/lkl/linux/blob/9c51103caa1481493ebbbaf858f016e7f25ab921/fs/btrfs/bio.c#L598) 再据此决定是否把校验交给工作队列。第六轮在启动 LKL 前，仅当 HWCAP 支持 CRC 指令时，将驱动名设为 `crc32c-lklhw`，让 Btrfs 直接采用已有的快速路径。校验算法、初值、增量语义、COW 和 FLUSH 均保留；不支持硬件 CRC 的主机仍使用 SDK 软件实现和原驱动名。

构建仍锁定 SDK 静态库 SHA-256。[export-crc-driver.py](src/perf/export-crc-driver.py) 额外检查 ARM64 ELF 类型、可写数据段和完整的 64 字节驱动名，再通过 objcopy 导出该字段；不匹配就拒绝。没有在宿主代码中复制 crypto 私有结构或修改内核指令。此字段偏移仅适用于固定 SDK，不能直接用于其他内核构建。

两组反向顺序对照分别为 r6→r5、r5→r6，每次累计写入 32 GiB（128 轮覆盖 256 MiB 文件，每 64 MiB fsync），均使用 tmpfs 镜像和 256 MiB LKL 内存，每次约 77–84 秒。下表取每版两次的中位数：

| 测试 | 第五轮 | 第六轮 |
| --- | --- | --- |
| 全程写入，含 fsync | 392.7 MiB/s | 422.7 MiB/s，+7.6% |
| 最后 8 GiB 写入，含 fsync | 373.4 MiB/s | 399.3 MiB/s，+6.9% |
| 驱动 CPU 时间 | 55.08 秒 | 50.56 秒，-8.2% |
| fsync P95 | 23.04 ms | 18.40 ms，-20.2% |

四次重挂 SHA-256 均通过，驱动 VmSwap 均为零，没有观察到 RSS 随轮次持续增长；第六轮最后阶段仍比全程均值慢。这是两次约一分多钟的对照，不能代表数小时运行或真实存储吞吐。见 [32 GiB 原始结果](src/perf/results-perf6-32GiB-20261211.json)。此前两组 8 GiB 短测约提升 6%，见 [短测](src/perf/results-perf6-8GiB-20261211.json)。

另以 r6→r5→r5→r6 在实际 `/data/nd` 卷内创建临时镜像，每次累计写入 4 GiB。吞吐中位数 193.4→191.0 MiB/s（-1.2%），fsync P95 中位数 154.0→158.2 ms（+2.7%），未测出稳定收益，四次重挂校验均通过。这一测试包含仍运行 r2 的外层 FUSE 开销，不能当作第六轮裸分区成绩。见 [持久化镜像对照](src/perf/results-perf6-persistent-20261211.json)。

验证覆盖硬件与固定 SDK 软件 CRC、标准向量、初值、非对齐、增量、错误字段拒绝、FLUSH 与 17 段 I/O；另通过目录 cookie、保留 mtime 的管理 reflink、正常卸载元数据持久化、双成员在线增删、272 MiB 数据与只读快照重挂以及离线数据校验。[test-integrity.py](src/perf/test-integrity.py) 在独立临时镜像中定位已写入的数据，正常卸载后翻转一个数据位：第六轮重挂读取返回 EIO，驱动记录校验失败，独立的 btrfs-progs 离线校验也拒绝该镜像。测试只修改自行创建的镜像，原始记录见 [第六轮回归](src/perf/regressions-perf6-20261211.json)。

此前 `thread_pool=1` 短测收益约 5%，未改默认值；本轮仍采用原线程池设置。FUSE 写回缓存要求修改经过 FUSE，本项目有旁路管理接口，仍保持现有缓存策略。

## 第五轮：写入合并与持续负载

第五轮归档版本为 `0.3-perf5-20261211`，完整包为 `btrfs-arm64-perf-20261211-r5.tar.gz`。尚未切换实际分区挂载或发布 Release；旧版包保留。

块设备现在宣告 `VIRTIO_BLK_F_SEG_MAX`，允许每个请求包含 17 个数据段。此前未宣告时 Linux virtio-blk 默认只允许一个数据段。17 段加头、状态正好符合固定 SDK 的 19 槽私有结构，不扩大队列、不修改 SDK ABI。宿主已有的 preadv/pwritev 可直接处理合并后的请求，减少拆分和往返。FLUSH、fdatasync、Btrfs 校验及 COW 均保留。

新增 [sustained.py](src/perf/sustained.py)：在独立临时镜像中反复覆盖 256 MiB 文件，每 64 MiB 调用 fsync，逐轮记录吞吐、驱动 RSS/Swap，以及写入和 fsync 延迟。最终数据在卸载前、重挂后分别流式 SHA-256 校验。计时不包括生成预期校验值和最终校验，但包括每次同步；测试不会直接打开真实块设备。

两组交替的短测，每次累计写入 8 GiB，tmpfs 镜像、256 MiB LKL 内存：吞吐中位数 367.6→421.6 MiB/s（+15%），驱动 CPU 时间 13.45→12.19 秒。原始结果见 [8 GiB 对照](src/perf/results-perf5-8GiB-20261211.json)；其中 `segments17` 是仅增加同一 SEG_MAX 改动的实验驱动。

随后各累计写入 64 GiB（256 轮，1024 次 fsync），每版约运行三分钟，均使用 tmpfs 镜像和 256 MiB LKL 内存：

| 测试 | 第四轮 | 第五轮 |
| --- | --- | --- |
| 全程写入，含 fsync | 358.1 MiB/s | 380.5 MiB/s，+6% |
| 最后 16 GiB 写入，含 fsync | 339.2 MiB/s | 363.5 MiB/s，+7% |
| 驱动 CPU 时间 | 124.45 秒 | 115.58 秒，-7% |
| fsync P95 | 29.84 ms | 24.65 ms，-17% |

| 连续四个 16 GiB 区间 | 第一段 | 第二段 | 第三段 | 第四段 |
| --- | --- | --- | --- | --- |
| 第四轮，MiB/s | 383.5 | 367.0 | 353.0 | 339.2 |
| 第五轮，MiB/s | 406.8 | 378.1 | 384.7 | 363.5 |

原始结果见 [64 GiB 长测](src/perf/results-perf5-64GiB-20261211.json)。两版都遇到宿主内存压力和换页，驱动最大 VmSwap 分别约 7 和 9 MiB；没有观察到 RSS 随轮次持续增长。第五轮仍存在后半程掉速，不能将本轮约三分钟的结果外推成数小时稳定性，也不能把 tmpfs 吞吐当作真实存储速度。

另在当前 `/data/nd` 用户态卷内创建临时镜像，以第五轮、第四轮、第四轮、第五轮的顺序各累计写入 4 GiB。每版两次吞吐中位数 134.2→185.5 MiB/s（+38%），每次 fsync P95 的中位数 193.9→146.3 ms（-25%），四次重挂 SHA-256 均通过。这是叠在仍运行第二轮驱动的实际卷上的镜像测试，包含两层用户态文件系统开销，并非裸分区对照；设备缓存、内存压力和运行顺序仍会影响结果。见 [持久化镜像结果](src/perf/results-perf5-persistent-20261211.json)。

验证还覆盖最大 17 数据段读写及宿主错误返回、特征协商、FLUSH、目录 cookie、保留 mtime 的管理 reflink、正常卸载元数据持久化，以及双成员在线增删、272 MiB 文件与只读快照重挂、离线只读数据校验。正常功能回归与管理回归记录见 [第五轮回归](src/perf/regressions-perf5-20261211.json)。

复测示例（临时镜像目录必须有空间；`/dev` 为 tmpfs，只测软件开销）：

```sh
python3 src/perf/sustained.py --bundle /工具包 --driver /输出目录/libexec/lklfuse \
  --image-dir /有空间的目录 --label perf5 --memory 256 --mib 256 \
  --rounds 256 --sync-mib 64 --log-file /临时目录/perf5.log
```

## 第四轮：只读关闭与缓存正确性

第四轮归档版本为 `0.3-perf4-20261211`，完整包为 `btrfs-arm64-perf-20261211-r4.tar.gz`；尚未部署到实际分区或发布 Release。

只读文件设置 `fi->noflush`，省去关闭时原本直接返回成功的 FUSE FLUSH 往返。RELEASE 仍关闭 LKL 文件描述符，写入文件的关闭路径和显式 fsync/fdatasync 保持原样。调试对照中，FLUSH 从 1827 次减到 461 次，OPEN（1370）、RELEASE（1825）、WRITE（23）及 FSYNC（1）次数相同。

同时撤回第三轮默认 `auto_cache,ac_attr_timeout=0`。本轮测试发现同大小管理 reflink 后偶发旧数据；size/mtime 启发式不能保证识别所有变更。基准新增恢复目标原 mtime 的确定性回归：第三轮默认配置失败，第三轮显式 `noauto_cache` 与第四轮默认配置均通过。因此第三轮的重新打开缓存收益仅作为历史实验记录，不再推荐该缓存设置；旧第三轮归档保留以供复核，使用时应加 `noauto_cache`。

三组交替对照使用 tmpfs 镜像、128 MiB 文件、1200 个目录项和 512 MiB LKL 内存。基线为第三轮加 `noauto_cache`，候选为第四轮默认配置，均启用 2048 KiB 预读。

| 测试，中位数 | 第三轮，关闭 auto_cache | 第四轮 |
| --- | --- | --- |
| 1200 个空文件打开、读 EOF、关闭，重复三遍 | 0.443 秒 | 0.312 秒，耗时 -30% |
| 同上驱动 CPU 时间 | 0.23 秒 | 0.16 秒，-30% |
| 写入含 fsync | 375.0 MiB/s | 369.6 MiB/s |
| 重挂读取，含 SHA-256 | 458.3 MiB/s | 458.0 MiB/s |

顺序吞吐未观察到稳定提升；小文件结果衡量的是打开/关闭往返成本，并非有数据小文件的吞吐。原始结果见 [results-perf4-20261211.json](src/perf/results-perf4-20261211.json)，缓存回归输出见 [regressions-perf4-20261211.json](src/perf/regressions-perf4-20261211.json)。六次均通过 SHA-256、目录 cookie、覆盖写/截断/重命名、保留 mtime 的管理 reflink 以及正常卸载元数据持久化检查。另通过双成员在线增删、272 MiB 文件及只读快照重挂、离线只读数据校验。

并行 CRC32C/PMULL 微基准虽有收益，但三组完整驱动对照的顺序读写中位数没有稳定改善，未纳入成品；[实验数据](src/perf/results-pmull-experiment-20261211.json)均使用 `noauto_cache`、256 MiB 文件和 2048 KiB 预读。普通 CRC 循环展开也未采用。所有本轮速度测试均使用临时镜像，不能代表真实存储或冷缓存吞吐。

## 第三轮：预读与重新打开文件（历史实验）

第三轮将当前 FUSE 挂载的宿主预读窗口从默认 128 KiB 调整到 2048 KiB，顺序读取可使用 1 MiB 请求。通过 `O_PATH`、fdinfo 和 mountinfo 确定当前挂载的 BDI，只修改该挂载；宿主缺少可写 sysfs 时回退到宿主默认设置。可用 `readahead_kb=0` 保留宿主设置，或指定 1–16384 KiB。

第三轮实验曾默认启用 libfuse `auto_cache,ac_attr_timeout=0`：每次打开时重新检查文件大小和修改时间，未变化时保留已有数据缓存。显式 `noauto_cache` 可以关闭，用户提供的 libfuse 选项优先。覆盖写、截断、重命名替换，以及通过控制接口在相同大小目标文件上执行 reflink 后的立即重读都已验证。

三组交替运行 r2 与 r3，使用 tmpfs 临时镜像、512 MiB LKL 内存、128 MiB 文件和 450 个目录项，取中位数。读取与 SHA-256 按 1 MiB 分块处理，避免整文件分配影响内存压力；重新打开读取重复三遍。原始数据见 [results-perf3-20261211.json](src/perf/results-perf3-20261211.json)。

| 测试 | r2 | r3 |
| --- | --- | --- |
| 重挂后读取，含 SHA-256 | 233.4 MiB/s | 290.0 MiB/s，+24% |
| 重新打开并读取，含 SHA-256 | 457.9 MiB/s | 638.8 MiB/s，+40% |
| 上述三遍读取的驱动 CPU 时间 | 0.24 秒 | 0.06 秒，-75% |
| 写入加 fsync | 269.3 MiB/s | 273.9 MiB/s，基本持平 |

tmpfs 结果衡量软件开销，不能直接预测存储设备吞吐。同一组 64 MiB 调试测试的 FUSE READ 请求总数从 2566 降至 198 次。另验证了带空格的挂载路径、显式关闭缓存和预读调整、缺少 sysfs 时正常回退、双成员在线增删、272 MiB 文件与快照重挂，以及离线数据校验。

参考资料：[Linux FUSE I/O 模式](https://docs.kernel.org/filesystems/fuse/fuse-io.html)、[Linux 6.6 预读请求分批](https://github.com/torvalds/linux/blob/v6.6/fs/fuse/file.c)、[FUSE INIT 与 BDI 预读窗口](https://github.com/torvalds/linux/blob/v6.6/fs/fuse/inode.c)、[libfuse auto_cache](https://libfuse.github.io/doxygen/structfuse__config.html)、[libfuse 3.17.4 文件打开时的缓存检查](https://github.com/libfuse/libfuse/blob/fuse-3.17.4/lib/fuse.c)。

### 大文件顺序读取配置补测

在同一第三轮驱动上，以 2、8、8、2 MiB 预读窗口交替测试，使用 tmpfs 临时镜像、512 MiB LKL 内存、128 MiB 文件和 450 个目录项。重挂读取（含 SHA-256）的中位数从 414.4 提升到 498.1 MiB/s，约 +20%；写入含 fsync 从 354.5 到 361.6 MiB/s，基本持平。四次均通过重挂校验、覆盖写/截断/重命名缓存一致性、目录 cookie 和正常卸载元数据持久化检查。原始结果见 [results-readahead-20261211.json](src/perf/results-readahead-20261211.json)。

大文件顺序读取可使用 `-o type=btrfs,mb=512,readahead_kb=8192`。默认仍为 2048 KiB：更大的窗口可能增加随机访问的无效预读，本次没有验证随机访问、低内存或实际存储设备的收益。这组数据不能与此前不同时间的 r2/r3 数据直接比较，也不代表冷缓存磁盘吞吐。没有切换实际分区挂载。

第三轮完整包名为 `btrfs-arm64-perf-20261211-r3.tar.gz`，版本显示为 `0.3-perf3-20261211`。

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

目录从 LKL 每批 1 KiB 改为 64 KiB，并正确保留目录 cookie 和未装入回复的条目。READDIRPLUS 可以携带属性。FUSE 使用 libfuse 默认的一秒目录项和属性缓存，并接受用户指定的超时。管理命令绕过 FUSE 的变更，可能最多一秒后才在缓存中反映；需要立即重新查询时，挂载加 `entry_timeout=0,attr_timeout=0`。第一轮和第二轮的文件数据缓存策略使用 libfuse 原有默认值；第三轮的改动见上文。

正常卸载在退出 LKL 前调用 `syncfs`，防止延迟的挂载清理尚未提交目录元数据时就停止内核。测试中原版可复现未单独同步的新建目录在重挂后消失；性能版通过了这一回归检查。

## 使用

解压当前本地的 `btrfs-arm64-perf-20261211-r8.tar.gz` 后，完整工具包位于 `btrfs-arm64-perf/`。先同步并正常卸载旧驱动，等待其退出，再用新目录的脚本启动。已有多成员卷仍须提供全部成员。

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

将输出的 `libexec/lklfuse` 和 `lib/libbtrfs-control.so` 配合原包脚本与运行库使用。若要直接生成第八轮完整包，运行 `sh src/perf/package.sh /绝对路径/输出目录 /绝对路径/dist 20261211-r8`。

```sh
cc -O2 -I/绝对路径/lkl-arm64-sdk/include src/perf/test-flush.c -o /临时目录/test-flush
/临时目录/test-flush
cc -O2 src/perf/test-crc32c.c -o /临时目录/test-crc32c
/临时目录/test-crc32c
python3 src/perf/test-export-crc-driver.py
python3 src/perf/test-integrity.py --bundle /原工具包 \
  --driver /输出目录/libexec/lklfuse --log-file /临时目录/integrity.log
python3 src/perf/bench.py --bundle /原工具包 --driver /输出目录/libexec/lklfuse \
  --label perf --image-dir /有足够空间的目录
```

测试会创建并删除自己的临时镜像，通过 `/dev/fuse` 挂载，检查 `fsync`、目录分页、回退定位和重挂。需要 root 权限和 `umount`。`--image-dir` 决定实际测试的存储；放在 tmpfs 上只能衡量软件开销，不能测持久化设备吞吐。

要验证真正链接的 SDK 软件实现，再为 `test-crc32c.c` 添加 `-DLKLFUSE_TEST_PINNED_CRC`，链接构建目录中的 `objects/liblkl-perf.a -ldl -pthread -lrt`。基准支持 `--memory` 指定 LKL 内存，`--log-file` 保存驱动日志，`--control-library /输出目录/lib/libbtrfs-control.so` 验证管理 reflink 后的缓存一致性。`--readahead-kib` 可在基准侧为临时挂载单独指定预读窗口。
