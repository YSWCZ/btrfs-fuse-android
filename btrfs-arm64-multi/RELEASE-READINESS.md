# 用户态发行验证记录

**r26 以实验发行版发布。** 本次发行允许发布 prerelease，不将历史单机测试推广为稳定版保证。已修复历史硬链接身份与缓存一致性问题，并覆盖管理操作、备份、低内存和正常卸载重挂。未做断电或强制中断测试，未替换现有数据卷驱动。范围和证据见 [r26 发行说明](PERF26-RELEASE.md)。

以下为历轮本地候选与 r9 的历史记录，各状态及测试范围仅对应所述版本。

**r24 仅为本地候选。** 低内存下的目录同步停滞在四轮复测中未再出现。经验阈值无法保证所有负载下均无停滞。未做断电和强制中断测试。[r24 报告](PERF24-DIR-SYNC.md)。

**r23 归档候选。** 64 MiB guest 保留 16384 个文件引用时遇到目录 fsync 停滞，128 MiB 复测通过。 已在单机临时镜像验证文件标志修改、硬链接脏页回写、并发改名和只读重挂。未做断电和强制中断测试。[r23 报告](PERF23-FLAGS.md)。

**r22 归档候选。** 按 ID 删除和刷新期间移动子卷已在单机临时镜像上验证。未在旧内核上实测。未做断电和强制中断测试。[r22 报告](PERF22-ID.md)。

**r21 归档候选。** 三种删除接口和同名重建已在单机临时镜像上验证。旧协议回退用辅助库验证，未在旧内核上实测。未做断电和强制中断测试。[r21 报告](PERF21-DELETE.md)。

**r20 归档候选。** 空子卷创建和快照名称可见性已在单机临时镜像验证。旧内核名称通知回退路径未实测。未做断电和强制中断测试。[r20 报告](PERF20-SUBVOL.md)。

r19 归档结果。读缓存开启后减少无关文件重读，默认配置结果波动。[r19 报告](PERF19-NAMESPACE.md)。

r18 归档结果。 分批读取文件开头耗时下降，跨步读和低内存随机读尾延迟增加。仅在一台设备上做临时镜像正常流程测试，未做断电和强制中断测试。详见 [r18 报告](PERF18-GUEST-READ.md)。

r17 归档结果。 目录分页、重命名、跨子卷身份、备份和低内存回归通过。不同 CPU 配置下吞吐变化不一致，仅测临时镜像正常卸载，未做断电和强制中断测试。详见 [r17 报告](PERF17-DIRECTORY.md)。

r16 归档结果。 正常卸载重挂、读取与离线校验、备份、快照和低内存回归通过。重挂顺序读取改善，低内存下随机读尾延迟和短读耗时增加。仅使用一台设备上的临时镜像，没有断电或强制中断测试。详见 [r16 报告](PERF16-READ.md)。

r15 的临时镜像上的快照内容、映射写入、正常卸载重挂、备份、低内存和 150 秒混测通过。默认配置下重挂读取和写入加 fsync 吞吐有所下降。只验证了单台设备的正常流程，本轮没有断电或强制中断测试。详见 [r15 报告](PERF15-IO.md)。

r13 默认配置下可复现管理克隆后旧页覆盖新内容，离线校验仍正常。r14 的两种缓存配置均通过重挂逐字节对照，见 [r14 报告](PERF14-CACHE.md)。

 r13 补齐指针输出管理查询、显式 filesystem show 和 r12 启动故障回退验证。默认和缓存的恢复／空间／备份／后台／多设备验收、低内存及五分钟混测通过，见 [r13 报告](PERF13-CONTROL.md)。正式发布仍缺最终包更长持续负载、真实断电和更多机型证据。r12 的内存预算与限制见 [r12 报告](PERF12-MEMORY.md)，r11 的文件身份修复见 [r11 报告](PERF11-STAT.md)。下面保留 r9 冻结包的验收原文，结论只适用于该旧包。

## r9 冻结包验收原文

**当前结论：已复现已同步数据被覆盖，阻止正式稳定版发布。** 这份记录只对应用户态 FUSE → LKL Linux 6.6 Btrfs，不对应 Android 原生内核 Btrfs。尚未发布新版或替换 `/data/nd` 的 r2 驱动。

通过硬链接 `source` 写入并完成 `fsync` 后，已经通过 `alias` 打开的只读 fd 和已 fault 的 mmap 仍会返回修改前的数据。重新打开 `alias` 可以读到新数据；正常卸载重挂及离线数据校验通过。因此，重挂校验通过不足以证明挂载期间的缓存一致性。

进一步的共享 mmap 测试确认了持久化的数据丢失：先 fault 一页值为 `A` 的 alias 映射，通过 source 将字节 `[0,64)` 写为 `B` 并完成 `fsync`，然后通过 alias mmap 只将不重叠的 `[2048,2112)` 写为 `C`，完成 `msync` 和 alias `fsync`。重挂后前 64 字节变回 `A`，`C` 则正常保存。r2、r8、r9 默认和实验缓存均得到同样结果；r9 在实际存储 r2 卷内的一次性镜像也复现。页回写带上了另一别名尚未更新的旧字节，离线数据校验仍成功。同样操作在宿主 tmpfs 对照中保留了两段更新。当前应避免通过不同硬链接别名混用 mmap 与普通写入。

同一复现已在已归档的 r2、r8、r9 默认配置和 r9 `cache_reads=1` 上得到相同结果；r9 的 `attr_timeout=0,entry_timeout=0` 也失败。协议日志中 `source` 和 `alias` 对应不同的 FUSE node ID，而它们的 guest inode 相同、链接数均为 2。普通 FUSE 写入没有同步更新另一 node 的现有页缓存。r9 对管理 ioctl 的全量失效不能覆盖这条普通写入路径。

复现工具 [test-hardlink-cache.py](src/perf/test-hardlink-cache.py) 返回非零状态表示失败；[各版结果和协议日志](src/perf/release-results-perf9-20261211/hardlink-baselines/) 同时保存了驱动 SHA-256、旧数据/新数据/实际读出数据的 SHA-256，以及重挂和离线检查结果。

已同步写入被覆盖的独立工具为 [test-hardlink-mmap.py](src/perf/test-hardlink-mmap.py)，[各版结果](src/perf/release-results-perf9-20261211/hardlink-mmap-baselines/) 含操作顺序、重挂结果、SHA-256、实际与预期的 8192 字节合成文件，以及离线检查日志。

```sh
python3 -B btrfs-arm64-multi/src/perf/test-hardlink-cache.py \
  --bundle dist/perf9/btrfs-arm64-perf --image-dir /dev \
  --output /dev/hardlink-repro --debug
python3 -B btrfs-arm64-multi/src/perf/test-hardlink-mmap.py \
  --bundle dist/perf9/btrfs-arm64-perf --image-dir /dev \
  --output /dev/hardlink-mmap-repro
```

需要在文件身份和缓存共享/失效层解决该问题，并覆盖普通写入、截断、已有 fd/mmap、dirty mmap、重命名、删除后句柄和跨子卷 inode 数字碰撞。直接在单线程 FUSE 回调内等待失效通知可能与脏页回写形成等待环；仅调低超时或关闭实验缓存未能解决复现。修复前不能把 r9 提升为正式稳定版，暂不承诺修复工期。

本轮以已冻结的 r9 成品包为对象，驱动与此前性能实验相同：

- 包：`dist/perf9/btrfs-arm64-perf-20261211-r9.tar.gz`。
- 包 SHA-256：`3d9fcb332d60562aa49ced6b9d804b9811eedc31448ecc39ebacfb13b978bcd4`。
- 驱动 SHA-256：`194d9bbaa3a7f65993498e67ce9bf1f0f6ccdc1b33ceb6633280533de2c0bcac`。

已完成的短项验收如下，默认配置与 `cache_reads=1` 各执行一遍。

| 验收 | 结果与范围 |
| --- | --- |
| SIGKILL 恢复 | 每种配置 6 轮，交替在已确认同步后和未完成的并发写入中强杀驱动；每轮恢复后检查全部已确认文件、快照锚点，并卸载做离线数据校验。 |
| 分配压力 | 128 MiB LKL 内存、256 MiB 一次性镜像，写到 guest ENOSPC；已有锚点保持，删除填充文件、同步后可重新写入，重挂与离线校验通过。 |
| 全量与增量备份 | 两个独立镜像，覆盖覆盖写、截断、重命名、删除、新建、权限、user xattr、符号链接、硬链接和稀疏文件内容；接收结果及只读父快照匹配，双方重挂与离线检查通过。 |
| 后台启动 | 不存在的镜像返回错误且不挂载；正常后台返回时挂载可用，写入、同步、卸载并等守护进程退出后重挂与离线校验通过。成品启动脚本由当前环境的 `sh` 执行。 |
| 多成员管理 | 两个自行分配的临时 loop 成员，在线加入、写入 272 MiB 随机数据、快照、双成员重挂、在线移除、单成员重挂与离线数据校验通过，loop 均已释放。 |

工具为 [release-acceptance.py](src/perf/release-acceptance.py) 和 [release_common.py](src/perf/release_common.py)。正式短项结果为 [默认配置](src/perf/release-results-perf9-20261211/acceptance-default-mountinfo/result.json) 和 [实验缓存](src/perf/release-results-perf9-20261211/acceptance-cache/result.json)。SIGKILL 测试只验证进程异常退出，不能替代断电测试；本轮没有强杀实际 r2 驱动。

默认配置另在实际 r2 卷内的一次性镜像完成 [6 轮进程强杀恢复](src/perf/release-results-perf9-20261211/acceptance-default-persistent-crash/result.json) 及 [guest ENOSPC 恢复写入](src/perf/release-results-perf9-20261211/acceptance-default-persistent-space/result.json)，重挂和离线数据校验通过。它们同样包含 r2 宿主文件系统的缓存及同步语义。

计划三组各一小时混合长测。默认 tmpfs 组在 2166 秒收到发送者未知的 SIGTERM，正常清理后离线检查及只读重挂通过；2048 份固定文件内容匹配，全部 2112 个普通文件可重复读取。这组不能计为一小时通过，记录见 [中断后核验](src/perf/release-results-perf9-20261211/default-tmpfs/post-SIGTERM-verification.json)。实验缓存 tmpfs 和真实存储默认配置两组均已完整通过各自 3600 秒负载、正常卸载只读重挂检查和离线数据校验。

实验缓存组完成 35952 次文件更新、271888 次固定文件读取、59 次快照。抽样记录的临时文件 `fsync` P95 为 4.09 ms，最长 117.20 ms；计时不含 mmap/目录 fsync、快照或管理同步，负载有节奏限制，不能当作饱和吞吐或全同步尾延迟成绩。每 30 秒采样的最大 RSS 为 79.92 MiB、最大换页为 50.21 MiB，两者不一定发生在同一时刻。随后全清单核对时 RSS 高水位达到 99.52 MiB、换页仍有约 12.0 MiB。本轮 67 次只读近似计数采样中 node_count 为 1999–4145，没有 poisoned 标记；采样进程本身约 33 分钟后收到未知来源 SIGTERM，不能当作完整一小时的节点追踪。见 [缓存长测最终结果](src/perf/release-results-perf9-20261211/cache-tmpfs/result.json) 和 [计数采样范围](src/perf/release-results-perf9-20261211/cache-tmpfs/cache-counters-summary.json)。

持久化默认组完成 35928 次文件更新、277856 次固定文件读取、59 次快照，2112 项文件清单在正常卸载、只读重挂后全部匹配。临时文件 `fsync` P95 为 22.42 ms，最长 442.79 ms，快照创建最长 380.48 ms。30 秒采样最大 RSS 为 219.24 MiB、最大换页为 227.74 MiB，两者不同步；最后全清单核对后的 RSS 高水位为 226.79 MiB、换页约 31.85 MiB。镜像实际分配从约 10 MiB 增至约 524 MiB，15 分钟后增长趋缓，40 分钟后不再增长。这个负载写入节奏固定，不能用于证明持续饱和写入不掉速，也不能把默认组与缓存组的数字解释成版本加速。见 [持久化长测最终结果](src/perf/release-results-perf9-20261211/default-persistent-r2-final/result.json)。

每组两个写入线程、两个读取线程，覆盖替换后的旧 fd、mmap、截断、硬链接、xattr、删除后句柄、目录遍历和周期性只读快照。写入受控节奏运行，目的是检查稳定性；不用于宣称吞吐提升。实验缓存组有 4096 个不变文件，其余组各 1024 个，另有每组 32 个持续改变的文件。长测覆盖的硬链接只做同步内容核对，不能替代前文独立的别名 fd/mmap 反例。

默认配置的持久化镜像通过 `/proc/22138/root/data/nd` 创建在实际 r2 用户态挂载卷内；挂载点单独放在当前环境的 tmpfs。这包含两层 FUSE 及 r2 的调度、缓存、同步成本，并非 r9 裸分区性能测试。只创建并删除本工具拥有的一次性镜像，不更换实际卷驱动。使用 4 GiB 稀疏镜像，保留至少 1 GiB 底层余量。实际驱动仍为 PID 22138，原命令行保存在长测存储来源记录中。

最初在 `/workspace` 的真实存储镜像于约 83 秒触发宿主空间保护并正常卸载，离线校验无错误；这次中断不能计为一小时通过。其 256 MiB 镜像先稀疏复制到 tmpfs，日志归档后已清理。早期故障脚本还暴露 `os.path.ismount` 漏检断开 FUSE 挂载的问题；改用 `/proc/self/mountinfo` 后完成上述 12 轮恢复，旧脚本的镜像也已清理。被中断或脚本失败的日志保留在原结果目录，不混入通过结果；未删除其他项目文件。

长测的状态、30 秒采样、驱动日志、文件清单和最终结果保存在 [release-results-perf9-20261211](src/perf/release-results-perf9-20261211/)。测试初期清理逻辑及镜像配置参数的工具版本也单独保存，工作负载相同。观察到宿主内存压力和部分驱动换页，不能套用此前短测“没有驱动换页”的结论，也不据此宣称无内存泄漏或稳定的同步尾延迟。

本轮最终机器可读结论见 [summary.json](src/perf/release-results-perf9-20261211/summary.json)，`ready_for_release=false`。18 轮 SIGKILL 恢复、ENOSPC、备份恢复、后台启动、多成员及两组一小时混合长测通过，不能覆盖独立反例。发布前必须修复硬链接文件身份/页缓存一致性，复测普通及 mmap 写入的已打开别名，并补齐默认 tmpfs 长测。数小时持续饱和写入、真实断电和更多 Android 机型也尚未完成，先前“1–2 天收尾”的估计不能继续当作承诺。

所有本轮创建的测试挂载、驱动进程和临时 loop 均已释放，临时镜像已清理。冻结的 r9 包与二进制摘要未变；本轮新增验收工具、日志和文档，尚未进行运行时代码修复、重新打包、提交、推送、Release 或实际卷升级。
