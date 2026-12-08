# 事故取证报告：stderr 管道写满导致削波扫描单卡死

日期：2026-12-08　环境：Linux 6.8.0-147-generic x86_64；Python 3.11.2；strace 6.1
（本地解包 Debian bookworm `strace_6.1-0.1` + `libunwind8_1.6.2-3` 运行）。

本报告所有结论均可由仓库脚本复现，原始输出在 [`evidence/`](evidence/)。
复现命令：

```bash
bash tools/capture_evidence.sh     # 一键重采全部证据（PID/inode 会变，结论不变）
# 或单独跑复现器：
python -I tools/repro_pipe_deadlock.py --label J-STraceDemo-0001 --deadline 9
```

## 1. 样例：能把 stderr 管道写满的 WAV

` samples/incident_stderr_clip_16k_mono_s16.wav`（由 `tools/make_fixtures.py`
确定性生成）：

- 16 kHz、单声道、16-bit PCM、120 s，共 **1 920 000** 样本，文件 3 840 044 B；
- 开头埋有精确削波标记：`[0,1000)` 为 `+32767`、`[1000,2000)` 为 `-32768`，
  其余为幅度 2000 的 440 Hz 正弦（不会触及上下限）；
- 扫描器 `--verbose`（或环境 `QC_SCANNER_VERBOSE=1`）每处理 1024 样本输出一行
  约 136 字节进度到 **fd 2 (stderr)**，共 1875 行。

实测 verbose stderr 总量 **255 791 字节**
（[`evidence/scanner-incident-verbose.stderr`](evidence/scanner-incident-verbose.stderr)），
而 Linux 管道容量为 **65 536 字节**——样例稳定超过管道容量约 3.9 倍。
同一样例的正确报告（不看日志量）见
[`evidence/scanner-incident-stdout.json`](evidence/scanner-incident-stdout.json)：
`absolute_peak=32768`，`+32767=1000`、`-32768=1000`、合计 2000。

## 2. 死锁机制（旧日志读取方式）

复现器 `tools/repro_pipe_deadlock.py --mode buggy` 实现旧父进程的不安全顺序：

```python
p = Popen([python, "-I", app/scanner.py, incident.wav, "--verbose"],
          stdout=PIPE, stderr=PIPE)
out = p.stdout.read()   # 先把 stdout 读到 EOF —— 扫描器只在结束时写 JSON，此前一直空
rc  = p.wait()
err = p.stderr.read()   # stderr 最后才 drain
```

双方互锁：

1. 扫描器持续写 stderr；管道缓冲满后，某次 `write(2, fd=2, 136B)` 在内核
   `pipe_write` 中睡眠等待读者取走数据；
2. 父进程没有在读 stderr，且正阻塞在 `stdout.read()` 等扫描器退出；
3. 扫描器卡在 stderr 写 → 永远到不了写 stdout JSON / 退出的阶段；
4. 父进程永远等不到 stdout EOF。

`--mode safe`（`subprocess.run(capture_output=True)`，内部 `communicate()`
并发排空两条管道）则在约 1 s 内正常完成，作为对照。

## 3. strace 找到的阻塞写调用（独立复现）

一次实跑（产物 [`evidence/repro-strace-write.log`](evidence/repro-strace-write.log)、
[`evidence/repro-transcript.txt`](evidence/repro-transcript.txt)、
[`evidence/strace-findings.txt`](evidence/strace-findings.txt)）的任务/管道映射：

| 项 | 值 |
|---|---|
| 任务标签（TASK_LABEL） | `J-STraceDemo-0001` |
| 父复现进程 PID | 698 |
| 卡住的扫描子进程 PID | **699** |
| stderr 管道 inode | **`171089080`** |
| 父进程持有的读端 | `/proc/698/fd/5 -> pipe:[171089080]` |
| 扫描器持有的写端 | `/proc/699/fd/2 -> pipe:[171089080]` |

`/proc/699` 轮询快照（[`evidence/repro-proc-J-STraceDemo-0001.txt`](evidence/repro-proc-J-STraceDemo-0001.txt)）：
从 t≈0.5 s 起持续 `State: S`、`wchan=pipe_write`、`fd2=pipe:[171089080]`。

strace 命令：

```bash
strace -f -yy -tt -e trace=write -s 260 -o repro-strace-write.log \
  python -I tools/repro_pipe_deadlock.py --label J-STraceDemo-0001 --deadline 9
```

trace 中第 487 行是最后一次成功写（chunk 480，`= 136`）；**第 488 行即阻塞写**，
进入内核后未返回（`<unfinished ...>`）：

```text
699   14:32:10.066485 write(2<pipe:[171089080]>, "[qc-scanner] pid=699 chunk=000481 \
block_samples=1024 scanned=492544/1920000 peak_abs=32768 at_+32767=1000 \
at_-32768=1000 elapsed=0.294s\n", 136 <unfinished ...>
```

9 s 观察到期后复现器 `SIGKILL` 扫描器，该系统调用恢复并以 `?` 结束：

```text
526: 699   14:32:18.681997 <... write resumed>) = ?
527: 699   14:32:18.683426 +++ killed by SIGKILL +++
```

复现器收尾报告：`RESULT=BLOCKED_REPRODUCED`，`rc=-9`，
`stdout_bytes=0`，**`stderr_bytes=65172`**（被杀时管道中已积压约 64 KiB 日志，
与 65 536 管道容量吻合）。

> 内核版本差异：本机 6.8 上 `/proc/<pid>/wchan` 解析为 `pipe_write`；
> 部分旧内核/工具链下同一等待点显示为 `pipe_wait`。服务端判定同时接受
> wchan 含 `pipe` 且 `fd2` 为 `pipe:[inode]`。

## 4. 真实 FastAPI 服务中的同一阻塞（任务与管道标明）

为证明问题发生在交付服务而非仅独立脚本，`tools/capture_evidence.sh` 把
**整个 uvicorn 服务放在 strace 下启动**（`strace -f -yy ... uvicorn app.main:app
--port 8011`），再运行 `tools/e2e_demo.py` 走完整值班叙事。产物：
[`evidence/service-strace-write.log`](evidence/service-strace-write.log)
（6595 行 write 跟踪）、
[`evidence/service-strace-findings.txt`](evidence/service-strace-findings.txt)、
[`evidence/e2e-service-transcript.txt`](evidence/e2e-service-transcript.txt)、
[`evidence/e2e-service/proc-blocked-J-A4BCB3B3307D.txt`](evidence/e2e-service/proc-blocked-J-A4BCB3B3307D.txt)。

叙事在 `legacy-block` 日志模式下提交洪水单，得到现场映射：

| 项 | 值 |
|---|---|
| 工单（任务）号 | **`J-A4BCB3B3307D`**（label `INCIDENT-stderr-pipe-JBAD`） |
| FastAPI 服务 PID | **711**（三次日志方式切换前后 `/health.pid` 均为 711） |
| 卡住扫描器 PID | **731**（`PPid: 711`，即服务的子进程） |
| stderr 管道 inode | **`171086653`** |
| 扫描器 fd 2（写端） | `/proc/731/fd/2 -> pipe:[171086653]` |
| 服务进程 fd 18（读端） | `/proc/711/fd/18 -> pipe:[171086653]` |
| stdout 管道 | 扫描器 `fd 1 -> pipe:[171086652]`（服务侧读端另持） |
| 阻塞时内核等待点 | `State: S (sleeping)`，`wchan=pipe_write` |

strace 中同一调用（trace 第 519 行）：

```text
731   14:32:21.978263 write(2<pipe:[171086653]>, "[qc-scanner] pid=731 chunk=000481 \
block_samples=1024 scanned=492544/1920000 ... elapsed=0.282s\n", 136 <unfinished ...>
```

随后值班动作（切换 `file` 模式 → 新单 `J-646FAA23200C` 一次成功 →
`POST /admin/recover-stuck` 巡检命中 `pipe_blocked` 并恢复原单）杀掉 731，
trace 配对收尾（第 2431/2432 行）：

```text
2431: 731   14:32:27.780203 <... write resumed>) = ?
2432: 731   14:32:27.781646 +++ killed by SIGKILL +++
```

恢复后原单 `J-A4BCB3B3307D`：`attempts=2`——attempt 1
`status=killed, mode=legacy-block, kill_reason=stuck_sweep`；attempt 2
`status=succeeded, mode=file`；唯一报告
[`evidence/e2e-service/final-report-J-A4BCB3B3307D.json`](evidence/e2e-service/final-report-J-A4BCB3B3307D.json)
计数 `+32767=1000 / -32768=1000 / total=2000 / peak=32768`，与样例设计一致。
第二周期手动恢复单 `J-C558F63BB912` 的扫描器 PID 744 对应 trace 第 4847 行
`+++ killed by SIGKILL +++`。

另一次对常驻 8000 端口服务（未挂 strace）的手动叙事留下等价 `/proc` 映射
[`evidence/e2e-run/proc-blocked-J-6734A6F8AA7E.txt`](evidence/e2e-run/proc-blocked-J-6734A6F8AA7E.txt)：
任务 `J-6734A6F8AA7E`、服务 PID 506、扫描 PID 530、
`pipe:[171071701]`（扫描 fd 2 写端、服务 fd 18 读端），转录
[`evidence/e2e-run-transcript.txt`](evidence/e2e-run-transcript.txt) 末尾
`[e2e] ALL CHECKS PASSED. jobs=9 service_pid=506`。

## 5. 关于 `strace -p` 附加的沙箱限制

e2e 尝试从驱动进程对已卡住的扫描器执行 `strace -p 731`，被宿主 Yama
`ptrace_scope=1`（仅允许祖先关系附加）拒绝，记录于
[`evidence/e2e-service/strace-attach-J-A4BCB3B3307D.txt`](evidence/e2e-service/strace-attach-J-A4BCB3B3307D.txt)：

```text
strace: attach: ptrace(PTRACE_SEIZE, 731): Operation not permitted
```

因此本仓库采用“服务启动即置于 strace `-f` 之下”的方式取得服务级 trace
（strace 是服务进程的父进程，符合 ptrace 关系）。在交付的 Docker Compose 中
已为服务加 `cap_add: [SYS_PTRACE]` 且镜像内置 strace，值班员可在容器内直接
`docker compose exec qc-api strace -f -p <scanner_pid>` 附加取证；
无该 cap 时可沿用本报告的启动跟踪方式或在宿主以 root 附加。

## 6. 修复与处置结论

1. **根因**：父进程对扫描子进程 stderr 管道只在 stdout 读完后才排空；
   洪水进度日志写满 64 KiB 管道后，扫描器阻塞在 `write(2)`，与父进程形成死锁。
2. **服务修复**：默认 `file` 模式把 stderr 直接重定向到每尝试日志文件
   （`data/jobs/<id>/attempt-NNN.stderr.log`）；`pipe-drain` 模式用专用线程
   持续排空管道；`legacy-block` 仅保留为事故复现/演练模式。
3. **运行时切换**：`POST /admin/log-mode` 不重启服务（PID 不变，实测 711/506
   全程不变），切换后的新单立即不再被日志堵住（洪水单 1 次尝试完成，
   日志落盘 255 791 B）。
4. **卡住单恢复**：`POST /jobs/{id}/recover` 或 `/admin/recover-stuck`
   杀掉阻塞子进程，按**原 job id** 以当前模式重跑；尝试次数递增可查，
   报告表按 job id 唯一 UPSERT，故“已卡住的任务仍按原号只出一份正确报告”。
   巡检只命中 pipe 阻塞/超时单，健康在跑单由 `tests/test_sweep.py` 证明不被重做。
5. **回退**：报告持久化在数据卷 SQLite；v2→v1 基线重启→v2 同库演练中
   历史报告逐字段可读（见
   [`rollback-transcript.txt`](evidence/rollback-transcript.txt)），
   回退只改变后续接单的默认配置。
