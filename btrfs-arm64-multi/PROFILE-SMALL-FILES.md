# r8 小文件与并发画像：2026-12-11

本轮分析用户态 FUSE → LKL Linux 6.6 Btrfs。生产驱动保持 `0.3-perf8-20261211`，SHA-256 为 `f835989933b01cfb0ba70ceec8bbaf9d2fa00b017bdb5653dbdb0bd7ec6b46e6`。新增内容是基准、诊断工具和证据，没有修改驱动、SDK、缓存策略或线上挂载。

## 方法与适用范围

每次在 tmpfs 中新建稀疏 Btrfs 镜像，正常卸载准备好的数据集，再重挂后测量。主对照使用 4 GiB 镜像、256 MiB LKL 内存、1536 个 4 KiB 文件；测试及子进程的 CPU 范围为 0–5。客户端分别为 1、4、8 个进程，分担相同的总工作量。九次普通计时顺序为 1→4→8→8→4→1→4→1→8，每种并发度三次。

创建包含 open、写入和 close；首次读取遍历数据集一次；反复打开读取及覆盖写各遍历四次，共 6144 次操作。两个扫描阶段各扫描整个目录 64 次，后者额外 stat 每个目录项。同步阶段覆盖 128 个已有文件，每个文件单独 fsync。创建、覆盖写和逐文件同步阶段之后，还通过管理接口单独同步整个文件系统，耗时保存在 `guest_sync_after_s`，没有计入普通操作吞吐。首次读取指 LKL 重挂后的首次访问，宿主后端仍是 tmpfs。

所有客户端都检查读取内容。计时包含客户端校验、进程调度及队列等待。每次完成后正常卸载、重挂，核对全部目录项和全部文件的完整内容。38 次正式运行全部通过；38 次包括九次主对照、较小镜像探索、内存预算对照及独立诊断运行。另有两个小规模冒烟运行核对采样计数与字节数。

普通计时不加载诊断库，也不启用 FUSE debug。回调诊断通过 `LD_PRELOAD` 包装已有的 libfuse 回调，记录累计墙钟时间、回调线程 CPU 和对数延迟直方图。独立的 ARM64 等待诊断记录至少 5 ms 的 `sem_wait` 及受线程栈边界约束的返回地址；离线用同一个被测 ELF 的符号表解码。另行运行 FUSE debug 以统计实际协议请求。诊断运行均排除在吞吐汇总之外。

## 4 GiB 镜像上的结果

下表为每种并发度三次普通运行的中位数，单位为完整操作/秒；扫描的一次操作是扫描整个目录。

| 操作 | 1 路 | 4 路 | 8 路 |
| --- | ---: | ---: | ---: |
| 创建并写入 4 KiB | 3370 | 4624 | 4693 |
| 重挂后首次打开读取 | 3342 | 6002 | 5409 |
| 反复打开读取 | 7529 | 29133 | 27888 |
| 反复打开覆盖写 | 3986 | 10038 | 11957 |
| 只扫描名称 | 418 | 523 | 508 |
| 扫描并 stat 全部目录项 | 91 | 171 | 170 |
| 每文件写入并 fsync | 1692 | 1546 | 2275 |

反复读取和扫描在 4 路之后未继续增加总吞吐；创建也接近平台。并发增加还会增加部分操作的排队延迟，例如扫描并 stat 的客户端 P95 中位数约为 14.5、34.4、57.5 ms。128 次逐文件 fsync 阶段较短，受调度和此前阶段影响，不据此宣称稳定的并发同步排名。

这些数字描述同一个 r8 驱动的负载扩展性，不能当作新版本加速比例或实际存储吞吐。记录期间 CPU 0–5 的频率上限仍在 2.2272–2.4 GHz 之间变化；测试没有修改宿主电源或调频设置。全部运行的驱动 VmSwap 为零。

## 512 MiB 测试卷放大了元数据空间预留等待

最初的探索使用 512 MiB 镜像。覆盖写的绝大多数回调在十几微秒内完成，但少量约 8–34 ms 的长尾占用了大量时间。ARM64 等待栈定位到：

```text
sem_down → __switch_to → __schedule → schedule
  → __reserve_bytes → btrfs_reserve_metadata_bytes
  → btrfs_delalloc_reserve_metadata → btrfs_buffered_write
  → btrfs_do_write_iter → btrfs_file_write_iter → vfs_write
  → ksys_pwrite64 → sys_pwrite64 → lkl_syscall → lklfuse_write
```

创建时也在 `__reserve_bytes` 路径等待。将 LKL 内存从 256 MiB 改为 512 MiB，未消除这种等待。独立诊断中，完全落在覆盖写阶段内、至少 5 ms 且包含 `__reserve_bytes` 的等待如下：

| 镜像容量 | LKL 内存 | 等待次数 | 等待累计 |
| --- | ---: | ---: | ---: |
| 512 MiB | 256 MiB | 83 | 1954 ms |
| 512 MiB | 512 MiB | 83 | 1768 ms |
| 4 GiB | 256 MiB | 4 | 24 ms |

等待诊断自身有开销，上表用于定位等待路径。后台空闲线程的等待被排除，不能把所有线程的等待相加解释为运行时间。

管理接口记录显示，512 MiB 测试卷的 Metadata DUP 逻辑空间为 32 MiB，4 GiB 测试卷为 256 MiB。相同工作负载中，实际使用的元数据都只有约 2.5 MiB；延迟分配等操作的临时预留仍可触发回收等待，实际已用空间不足以描述该压力。大镜像的真实 tmpfs 分配约 58 MiB，并未实际占用 4 GiB 内存。

因此，最初的小镜像长尾需要结合卷的元数据分配状态解释。改用大镜像的收益来自测试条件变化，不能归功于驱动修改。后续小文件基准默认改为 4 GiB，并记录镜像容量、实际分配字节及测前测后的空间信息。

## 后续开发方向

大镜像上的独立请求记录显示，6144 次反复打开读取对应各 6144 次 OPEN、READ、RELEASE；6144 次覆盖写对应各 6144 次 OPEN、GETXATTR、WRITE、RELEASE。GETXATTR 查询的是 `security.capability`。热读取的 LKL 回调累计耗时明显小于完整阶段耗时，请求往返、分发和调度值得继续分析；累计差值本身不能区分这些成本。

下一项优先研究管理接口变更后的主动缓存失效，使重复打开时保留缓存具有完整的一致性保障，再测能减少多少 READ 请求。此前 r4 已证明 size/mtime 启发式无法识别所有旁路变更，不能直接恢复默认 auto_cache。目录缓存也需要覆盖旁路创建、删除和重命名。

`security.capability` 请求是另一个明确的成本来源，但声明 HANDLE_KILLPRIV 会把清除文件权限位和能力的责任转给文件系统，必须先验证 write、truncate、chown 等语义。当前结果不足以支持直接启用该能力。前端仍使用单线程 `fuse_loop`；多线程改造也需要单独处理现有状态的同步和 LKL 行为。

## 复测

在 ARM64 上编译诊断库；等待采样器需要保留自己的帧指针，且只接受 ARM64：

```sh
cc -O2 -Wall -Wextra -Werror -fPIC -shared src/perf/profile-callbacks.c \
  -ldl -o /绝对路径/profile-callbacks.so
cc -O2 -g -fno-omit-frame-pointer -Wall -Wextra -Werror -fPIC -shared \
  src/perf/profile-waits.c -ldl -pthread -o /绝对路径/profile-waits.so
```

普通计时示例：

```sh
taskset -c 0-5 python3 -B src/perf/small-files.py \
  --bundle /绝对路径/工具包 --driver /绝对路径/r8/libexec/lklfuse \
  --control-library /绝对路径/r8/lib/libbtrfs-control.so \
  --image-dir /dev --image-mib 4096 --clients 4 --label r8-4clients \
  --output /绝对路径/结果.json
```

系统需要 root、FUSE、umount 和 Python multiprocessing 使用的 POSIX 共享内存目录 `/dev/shm`。诊断时另加 `--profile-library /绝对路径/profile-callbacks.so`；可再加 `--wait-library /绝对路径/profile-waits.so` 定位等待栈。协议计数单独使用 `--debug`。回调计数器依赖被测驱动目前的单线程回调，不支持 `fuse_loop_mt`；其 ABI 针对工具包的 libfuse 3.17 `_fuse_new_31`。等待栈的地址应使用同一个被测 ELF 解码。

完整证据为 [38 次原始结果](src/perf/results-perf8-small-files-20261211.json.gz) 和 [汇总](src/perf/summary-perf8-small-files-20261211.json)。归档还保留早期基准源码和等待地址的符号映射。可用 [summarize-small-files.py](src/perf/summarize-small-files.py) 从编号 JSON 重新生成汇总。所有测试使用独立临时镜像；本轮没有做持久化设备性能或数小时稳定性结论。
