# 证据包索引（docs/evidence/）

所有产物由 `tools/capture_evidence.sh` 生成；PID/inode/时间戳随每次运行变化，
结论以同一次运行的转录、trace 与分析文件互相印证为准。本目录中
`*-transcript.txt`、`*findings.txt`、`proc-blocked-*.txt`、JSON 报告可直接阅读；
`*.log` 为 strace 原始跟踪（较大，可用 `tools/analyze_strace.py` 分析）。

## 核心取证

| 文件 | 内容 |
|---|---|
| `repro-transcript.txt` | 管道死锁复现器输出：任务号、父/子 PID、管道 inode、每秒 `/proc`  wchan 轮询、`BLOCKED_REPRODUCED`、被杀时积压字节 65172 |
| `repro-strace-write.log` | 复现全过程 `strace -f -yy -tt -e trace=write`；第 488 行为 `<unfinished ...>` 的阻塞 `write(2<pipe:[inode]>, ...chunk=000481...)`，第 526/527 行为 resume `= ?` 与 SIGKILL |
| `repro-proc-J-STraceDemo-0001.txt` | 复现期间 `/proc/<scanner>/status|wchan|fd/2` 快照 |
| `strace-findings.txt` | `tools/analyze_strace.py` 对上述 trace 的结构化结论（任务/管道映射 + 阻塞行） |
| `service-strace-write.log` | **真实 FastAPI 服务**整体置于 strace 下、跑完整 e2e 叙事的 write 跟踪（约 1.7 MB / 6595 行） |
| `service-strace-findings.txt` | 服务级阻塞写结论：任务 `J-A4BCB3B3307D`、扫描 PID 731、`pipe:[171086653]`、trace 第 519/2431/2432 行配对 |
| `capture-run.log` | 一键取证脚本的完整运行日志（含 e2e 与回退结果） |

## 服务叙事（strace 下那次）

| 文件 | 内容 |
|---|---|
| `e2e-service-transcript.txt` | 对 8011 端口服务的完整断言输出，末尾 `[e2e] ALL CHECKS PASSED. jobs=9 service_pid=711` |
| `e2e-service/e2e-summary.json` | 各关键工单 id（bad/new/man/upload）与服务 PID |
| `e2e-service/proc-blocked-J-A4BCB3B3307D.txt` | 卡住单的任务→服务 PID 711→扫描 PID 731→管道 inode 171086653 两端 fd 映射 |
| `e2e-service/proc-blocked-J-C558F63BB912.txt` | 第二周期手动恢复单的同类映射 |
| `e2e-service/final-report-J-A4BCB3B3307D.json` | 卡住单恢复后按原号产出的唯一正确报告（1000/1000/peak 32768） |
| `e2e-service/strace-attach-*.txt` | 尝试 `strace -p` 附加被 yama ptrace_scope=1 拒绝的记录（容器内 SYS_PTRACE 可解） |

## 常驻服务手动叙事（未挂 strace 的一次）

| 文件 | 内容 |
|---|---|
| `e2e-run-transcript.txt` | 对 8000 端口服务（PID 506）的 40+ 断言全过转录 |
| `e2e-run/e2e-summary.json` | 该轮工单 id 汇总 |
| `e2e-run/proc-blocked-J-6734A6F8AA7E.txt` | 卡住单 `J-6734A6F8AA7E`：服务 506 / 扫描 530 / `pipe:[171071701]`（服务 fd 18 读端） |
| `e2e-run/final-report-*.json` | 恢复后报告留档 |

## 扫描器直接产物

| 文件 | 内容 |
|---|---|
| `scanner-report-clipped.json` | 精确削波样例的完整扫描 JSON（43100 计数、sha256、耗时） |
| `scanner-incident-stdout.json` | 洪水样例的报告 JSON（1000/1000） |
| `scanner-incident-verbose.stderr` | 洪水样例 verbose 进度原文，**255 791 字节**（> 64 KiB 管道容量） |

## 回退演练

| 文件 | 内容 |
|---|---|
| `rollback-transcript.txt` | `capture_evidence.sh` 内回退演练的完整输出（v2 PID 777 → v1 PID 785 同库 → v2） |
| `rollback/rollback-transcript.txt` | `rollback_demo.py` 自身写入的带时间线转录 |
| `rollback/rollback-summary.json` | R1/R2/R3 工单 id 与两阶段 PID |
| `rollback/report-r1-v2.json` | v2 阶段创建、v1 回退后逐字段一致可读的报告 |
| `rollback/proc-blocked-J-B5D0D2698E07.txt` | v1 legacy 基线下洪水单堵塞的 /proc 映射（PID 794 / `pipe:[171085449]`） |

复现/分析入口：

```bash
python -I tools/analyze_strace.py --trace docs/evidence/repro-strace-write.log \
  --transcript docs/evidence/repro-transcript.txt --task-id J-STraceDemo-0001
bash tools/self_test.sh        # 重新跑全部自动化自测
```
