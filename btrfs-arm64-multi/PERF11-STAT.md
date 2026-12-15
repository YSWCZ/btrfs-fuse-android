# r11：跨子卷文件编号与备份完整性

本文保留 r11 的历史结果。当前 r12 针对下述低内存 fd 表扩容的连续页需求增加启动预留，结果与限制见 [PERF12-MEMORY.md](PERF12-MEMORY.md)；r11 的失败记录不改写为通过。

本地候选为 `0.3-perf11-20261212`，仅对应用户态 FUSE → LKL Linux 6.6 Btrfs。r11 修复普通应用看到的文件编号冲突，沿用 r10 的共享页缓存与 r10p1 的便携 libfuse 运行库。`cache_reads` 继续默认关闭，没有开启 FUSE writeback cache，没有部署到实际数据卷。

## 问题与修复

r10/r10p1 内部用 guest 设备号、Btrfs tree ID 和 inode 区分文件，但仍把原始 guest inode 返回给应用。一个 FUSE 挂载对外只有一个设备号，不同子卷中常见的 inode 257 因而产生相同的 `(st_dev, st_ino)`。在两个子卷分别写入不同内容、各建一个真正硬链接后，GNU tar 将第二个子卷的文件也记成第一个的硬链接；解包后第二份内容错误。该反例已在独立 tmpfs 镜像复现，结果随后续证据归档，原始记录未改写。

r11 在 LOOKUP、CREATE、READDIRPLUS、GETATTR 和 SETATTR 回复中统一报告该文件的 FUSE node ID。同一文件的硬链接仍共享编号，不同子卷和快照保持独立。普通 READDIR 返回未知 inode 标记，避免把有冲突的 guest 编号泄露给目录遍历；应用通过 stat 获取文件身份。协议采样同时覆盖普通 READDIR 与 READDIRPLUS，备份和内容检查通过。

这些编号只在本次挂载及节点存活期间有效。节点引用全部释放后再次查找或重挂，编号可能改变；不要将其存作持久文件标识。磁盘上的 Btrfs inode、tree ID 和磁盘格式没有改变。

配套 `libbtrfs-control.so` 为管理命令提供原始 guest 文件身份。Btrfs 工具用 inode 256 识别子卷根，也会将原始 inode 用于管理查询；仅改变 FUSE 属性会使快照命令拒绝有效的子卷。新增只读身份 ioctl 通过已打开句柄查询 guest 属性，保留原有同 UID 检查；管理库的 stat 包装只在匹配的 FUSE 文件上替换设备号与 inode，并检查新打开句柄仍对应原查询对象。普通应用继续看到独立的 FUSE 编号。使用 r11 时须配套使用同包的管理库。

## 验证范围

默认、`cache_reads=1`、缓存加零属性／目录项超时三种配置，均通过跨子卷与快照身份、tar 解包、`cp -a`、真正硬链接、重命名、最终 unlink 后的已打开句柄和同名重建测试。另通过既有硬链接 fd/mmap、先脏 mmap 后普通写入、截断扩展、12 次快照轮换及 1536 个活跃 lookup 的回归。正常卸载、只读重挂与独立离线数据校验通过。

默认与实验缓存各完成 6 轮 SIGKILL 恢复，并通过 ENOSPC 后恢复写入、全量和增量 send/receive、后台启动、多成员在线增删与重挂。管理 reflink、范围 clone、encoded write、已有 fd/mmap、并发读取和通知故障注入通过。新的管理库配合旧 r10 驱动的全量／增量备份兼容测试通过。普通非 FUSE 文件的 stat/lstat/fstat/fstatat、符号链接、相对路径、空路径、无效句柄及 errno 均与直接系统调用一致。

子卷 show、list、rootid 与 ro 属性设置／恢复也通过；`inspect-internal inode-resolve` 的指针布局 ioctl 尚未实现，r10 和 r11 对照均返回 ENOTTY，这项未计入通过列表。

128 MiB 文件和 1200 个目录项的常规基准通过内容、目录 cookie、管理 reflink、未显式同步元数据的卸载回归。768 个目录句柄的分页、交错、回绕、重命名和目录 fsync 通过。故意破坏一次性镜像的一个数据位后，读取返回 EIO，驱动报告 checksum 错误，独立离线检查拒绝该镜像。

持续负载的最终数字见下表及本版 `summary.json`。r10p1 的一小时和十分钟结果记录在 [后续报告](PERF10-FOLLOWUP.md)，不计为 r11 的测试次数。

## 低内存边界

64 MiB guest 内存、16384 个文件的一组测试在第一次扫描时返回 ENOMEM，本组失败记录保留。正常卸载后，以 128 MiB 只读重挂，16384 个文件全部按生成种子匹配，离线 metadata/data checksum 检查通过。失败期间没有将这组当作回收测试通过，也不以事后恢复声称低内存分配问题已解决。

64 MiB／8192 文件与 128 MiB／16384 文件各四轮创建、核对、删除通过；保留 32 个已删除文件 fd/mmap 时内容和不重叠写入正常，关闭句柄后节点回到 1–2 个，没有零引用节点遗留。guest 内存值不限制宿主进程总 RSS。低内存、大目录工作集仍可能分配失败，建议按工作集提供足够内存。

## 持续负载

本版两组一小时 tmpfs 混测，以及 sda21 五分钟混测均完整通过。每组正常卸载、只读重挂后核对全部清单，离线 metadata/data checksum 校验通过。

| 后端与配置 | 负载秒数 | 文件更新 | 固定文件读取 | 快照 | 清单文件 | 临时文件 fsync P95／最长 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| tmpfs 实验缓存 | 3600.01 | 35963 | 272160 | 59 | 8256 | 3.17／67.28 |
| tmpfs 默认 | 3600.00 | 35964 | 278016 | 59 | 4160 | 3.09／30.89 |
| sda21 默认 | 300.01 | 2998 | 23104 | 4 | 4160 | 8.34／17.40 |

sda21 饱和写入完成 600.32 秒，累计 205.38 GiB，平均 350.3 MiB/s；每 32 MiB fsync，P95 38.61 ms、最长 119.48 ms。最终 128 MiB 文件在卸载前和只读重挂后 SHA-256 匹配，离线数据校验通过。

一小时混测有固定写入节奏，表内 fsync 只计临时文件，不含 mmap、目录、快照或管理同步。内存和节点的部分只读采样、每分钟饱和吞吐详见机器可读汇总；存在宿主活动、调频和换页，不能作为版本提速对照或无泄漏证明。

证据归档为 [results-perf11-20261212.tar.gz](src/perf/results-perf11-20261212.tar.gz)，[summary-perf11-20261212.json](src/perf/summary-perf11-20261212.json) 保留低内存失败及恢复结论。r10/r10p1 的成绩没有计入本表。

测试有宿主并发活动、调频和换页，混合写入有固定节奏；这些结果不能作为新旧版稳定提速对照，也不能替代真实断电和其他 Android 机型验证。当前仍是本地候选版。

## 构建与复测

沿用固定 ARM64 LKL SDK；驱动 SHA-256 为 `c1c45e68c058aecb8e5d82429fde5f6517d40098d4b2db7a821645c7909dff09`，管理库为 `3b6b5cafe6886b3436e91767824e14cfd02c1f9c7b97ed40285aaa1dc4b84b7a`。libfuse 沿用 r10p1 的 `0fe60dafa682d3dbd7b50ce1726f59de3cebb96e282d92c5e8532c32b8f0a878`。源码、依赖和运行库构建见 [SOURCES.md](SOURCES.md)。

```sh
python3 -B src/perf/test-stat-identity.py --bundle /工具包 --output /新结果目录
python3 -B src/perf/test-inode-identity.py --bundle /工具包 --output /另一新结果目录
```

测试仅使用自行创建的临时镜像和已授权的 sda21，产物保存在 sda22。没有访问 NewData，没有修改独立的原生内核项目，没有推送或发布 Release。
