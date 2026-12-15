# r13：管理查询与故障回退验证

当前本地候选为 `0.3-perf13-20261212`，对应用户态 FUSE → LKL Linux 6.6 Btrfs。r13 补齐 `inode-resolve` 和逻辑块反查接口，并让显式的 `filesystem show /用户态挂载点` 避开无关宿主挂载。r12 的描述符表预留逻辑保持，新增了独立故障注入验证。候选尚未发布或部署。

## 管理查询

过去 `BTRFS_IOC_INO_PATHS`、`BTRFS_IOC_LOGICAL_INO` 和 `BTRFS_IOC_LOGICAL_INO_V2` 没有管理协议布局，返回 ENOTTY。r13 将固定参数和输出空间一起编码，驱动校验长度，使用自己的缓冲区执行原有 guest ioctl。用户进程指针不会在驱动中解引用，回复前清零驱动指针；客户端只复制指向的输出，不覆盖调用方的参数结构。

容量、u32 长度转换和上限依照固定 LKL SDK 对应源码：路径查询最多 4 KiB，逻辑查询 v1 最多 64 KiB，v2 最多 16 MiB。路径偏移和 inode／offset／tree 三元组由 Btrfs 本身生成。客户端用对自身的 `process_vm_readv/writev` 复制这三项接口的参数及输出，使不可访问或跨受保护页的指针返回 EFAULT。其他接口的既有复制策略保持。

默认、缓存、缓存加零超时配置通过跨子卷／快照的硬链接路径查询、CLI `inode-resolve`、逻辑反查 v1/v2、空和小缓冲区、容量上限、无效标志及 reserved 字段、缺失 inode／extent、空指针／无效指针／部分受保护内存、错误后重试。原始管理报文测试确认尾部长度不匹配返回 EINVAL，报文中的伪造指针不会被解引用，成功回复的指针字段为零。

## 显式 filesystem show

本轮机器出现了另一个 r12 也有的问题：`filesystem show /用户态卷` 在处理指定路径前扫描宿主挂载列表；无关但不可访问的 Btrfs 挂载让整个查询失败。r13 的配套 btrfs-progs 先用已有的管理端点识别显式目录，再直接查询该卷的 FS_INFO、DEV_INFO、SPACE_INFO 和 label。它适用于挂载点及卷内目录、`--mounted` 和单位选项；没有显式管理路径时仍使用上游扫描行为。

独立测试用一个完全由测试拥有的不可访问目录组成合成挂载列表：旧 CLI 失败，新 CLI 的六种挂载点／子目录／选项组合通过，并确认没有进入挂载列表扫描。测试没有修改宿主挂载表。btrfs-progs 仍基于官方 6.14，现有 device、scrub、send 补丁保留，新增 `cmds/filesystem.c` 补丁，重建参数和摘要见包内 `btrfs-progs-build.json`。

## r12 回退与启动失败

单独的测试驱动在链接时包装 `lkl_syscall`，只对启动预留使用的 `F_DUPFD` 和 sysinfo 注入故障；生产驱动不包含这段代码。r12 和 r13 分别验证正常预留、一次 ENOMEM、两次 ENOMEM、全部预留 ENOMEM、不可恢复 EIO、sysinfo EIO 六种场景。

减半重试后容量正确，临时副本立即关闭；全部预留失败时 1200 个有引用文件仍可按需扩容并完成内容与硬链接／mmap 验证。不可恢复错误导致启动非零退出且没有残留挂载，随后可用生产驱动只读重挂。所有场景均通过独立离线校验。测试构建入口是 `src/perf/build-fd-reserve-test.sh`，验证入口是 `test-fd-reserve.py`。

## 本版验证与限制

最终驱动在 64 MiB／16384 文件、缓存加全部 lookup 引用下完成四轮创建、读取和删除，关闭已删除文件 fd/mmap 后节点回到 1–2，重挂与离线 metadata/data checksum 通过。默认和缓存各六轮 SIGKILL 恢复、ENOSPC 恢复、全量／增量备份、后台启动、双成员在线增删及 272 MiB 数据／快照重挂通过。另有 stat/tar/`cp -a`、普通与脏 mmap、快照轮换、11 项管理缓存和前后通知失败注入、普通非 FUSE stat 与 errno、便携挂载运行库回归。

最终驱动完成 300 秒 tmpfs 缓存混合负载，2998 次文件更新、23408 次固定读取、4 次快照，2112 个文件清单在正常卸载和只读重挂后匹配，离线校验通过。这组有固定节奏，存在宿主换页和并发活动；当时使用旧 CLI 执行不涉及新 `filesystem show` 的操作，新 CLI 的独立回归随后完成。它不能替代数小时长测、真实断电或多机型验证，也不是吞吐或 RSS 改善对照。

测试中断和失败记录保留：早期路径期望／缺失 inode 错误码断言修正、旧 CLI `filesystem show` 的真实失败、缺少 loop 节点及私有节点 sysfs 名称的脚本失败。最终通过结果分别记录，不将失败改写。多设备测试现在通过 loop-control 分配空闲 index，按 sysfs 的实际 major/minor 创建私有节点，只绑定自己的镜像，并在退出时释放。

正式发布前仍缺最终包的更长持续负载、真实断电和更多机型证据；更大工作集仍可能 ENOMEM。`cache_reads` 默认关闭，不启用 FUSE writeback cache。固定 LKL SDK、Btrfs 磁盘格式和 libfuse 保持；r13 的驱动、管理库和 CLI 应使用同一工具包。

报告对应的机器可读汇总为 `src/perf/summary-perf13-20261212.json`，原始日志、源码快照和工具为 `src/perf/results-perf13-20261212.tar.gz`。所有测试只使用 `/dev` 新建镜像，产物保存于已授权的 sda22；本轮未使用 sda21、未修改独立原生内核项目、未提交／推送／发布或升级实际卷。旧 CLI 诊断过程中曾自动探测无关宿主挂载及设备元数据；这一行为超出测试目标，日志保留。显式用户态路径的新实现不再进入该扫描，确定性回归使用合成挂载表；没有对实际数据卷写入。
