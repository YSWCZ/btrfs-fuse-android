# r12：低内存下预留 guest 文件描述符表

本文保留 r12 历史结果。r13 已补齐预留回退和启动错误的故障测试，见 [PERF13-CONTROL.md](PERF13-CONTROL.md)。

本地候选为 `0.3-perf12-20261212`，仅对应用户态 FUSE → LKL Linux 6.6 Btrfs。它沿用 r11 的文件身份、管理库和 libfuse，启动时预留 guest 描述符表容量，减少大目录扫描中因内存碎片而失败的机会。候选尚未发布或部署到实际数据卷。

## 原因与修改

r11 的 64 MiB／16384 文件失败日志显示：扫描打开第 1890 个文件时，guest fd 表需要从 16384 扩为 32768 槽；指针数组分配要求连续 256 KiB。调用栈经过 `alloc_fd`、`kvmalloc_node`、`__vmalloc` 和 `__kmalloc`。此时还有 4352 KiB 空闲内存，但最大的连续空闲块只有 128 KiB。固定 LKL SDK 的 vmalloc 最终仍走 kmalloc，不能用不连续页完成这一扩容。这不是句柄泄漏的证据。

`src/inode.c` 在对外处理文件请求之前读取 guest 总内存，以每 2 KiB RAM 一个槽、向上取二次幂的方式选择启动容量，上限沿用现有 1048576 fd 限额。通过一次 `F_DUPFD` 扩大共享表，立即关闭临时副本；它不会为每个槽创建文件。64 MiB 配置预留 32768 槽，128 MiB 预留 65536 槽。指针数组及位图约占配置内存的 0.4%，并非减少 O_PATH 节点本身的内存。

预留分配返回 ENOMEM 时减半重试；全部失败则保留原有按需扩容行为。它不是新的文件数量限制，容量以外仍由 guest 正常扩容。所有仍有 lookup／open 引用的 O_PATH 身份句柄继续保留；不通过丢弃句柄、改变缓存语义或修改 Btrfs SDK 来腾内存。

## 验证与边界

本轮 r11 对照的普通四轮与保留全部引用的两轮测试也通过。历史 ENOMEM 依赖内存布局，不能声称每次都能复现，也不能把本轮结果解释成确定的吞吐或 RSS 收益。原始失败记录保留在 [r11 报告](PERF11-STAT.md) 及其证据归档中。

增强的 `test-inode-lifetime.py --hold-lookups` 使用宿主 O_PATH 引用保留每个文件，使节点回收时机不会绕开 16384 fd 边界；每轮断言节点和 guest fd 数确实达到该边界，再验证内容、删除后 fd/mmap、引用释放与回收。工具另记录创建／扫描阶段及异常，失败时保留进度、错误和临时镜像。

最终 r12 在 64 MiB／16384 文件下完成默认、缓存、缓存加全部引用三组各四轮，128 MiB／16384 文件保留全部引用完成两轮；共 14 轮，每轮核对全部生成内容，32 个删除后 fd/mmap 正常，关闭后节点回到 1–2 个且无零引用残留。四组均通过只读重挂和独立离线 metadata/data checksum 校验。预留容量内未见分配失败。

默认／缓存／零超时 stat 身份和 tar、`cp -a`，默认／缓存的硬链接 fd/mmap 与 12 轮快照轮换，11 项管理缓存回归，全量／增量 send/receive，后台启动及私有命名空间挂载运行库回归通过。机器可读结果见 [汇总](src/perf/summary-perf12-20261212.json)，原始日志、源码和测试工具见 [证据归档](src/perf/results-perf12-20261212.tar.gz)。历史 r11 的两组一小时和饱和写入没有计入 r12 的测试次数。本轮不重复无新针对性的长测。

这项改动只避免预留容量内 fd 指针表扩容的连续页需求。实际 O_PATH、Btrfs inode、dentry、数据缓存和管理操作仍消耗 guest 内存，超大工作集仍可能 ENOMEM；guest 配置值也不是宿主 RSS 上限。真实断电、更多 Android 机型、更大工作集和受控性能对照仍未完成。`cache_reads` 默认关闭，没有启用 FUSE writeback cache。

## 构建与复测

固定 SDK、libfuse 3.17.4 + IGNORE_MTAB 的来源和构建方式见 [SOURCES.md](SOURCES.md)。最终驱动 SHA-256 为 `3f351dbd86fb2f1ea071cfba7e70ddb18b8cb158d65e7952a96832d32b166da4`；管理库仍为 `3b6b5cafe6886b3436e91767824e14cfd02c1f9c7b97ed40285aaa1dc4b84b7a`，libfuse 仍为 `0fe60dafa682d3dbd7b50ce1726f59de3cebb96e282d92c5e8532c32b8f0a878`。

```sh
python3 -B src/perf/test-inode-lifetime.py --bundle /工具包 \
  --output /新结果目录 --memory 64 --files 16384 --rounds 4 \
  --options cache_reads=1 --hold-lookups
```

测试只使用新建的 `/dev` 临时镜像，结果和成品保存在已授权的 sda22。没有访问 NewData，没有改动独立的原生内核项目，没有提交、推送、Release 或实际卷升级。
