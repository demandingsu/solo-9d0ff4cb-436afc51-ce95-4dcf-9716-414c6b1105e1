# 值班操作手册：削波质检服务与 stderr 管道堵塞处置

适用服务：Clip-QC（FastAPI + 子进程扫描器）。所有命令默认在 `clip-qc/` 目录执行；
Compose 部署时把 `localhost:8000` 换成 `docker compose exec qc-api ...` 或直接用
HTTP 端点（端口映射后与本地一致）。

## 0. 日常启动与确认

```bash
docker compose up --build          # 首次或更新后
docker compose ps                  # healthcheck 变 healthy
curl -s http://localhost:8000/health | python -m json.tool
```

`/health` 返回 `pid`（服务进程 PID）、`release`、`log_mode`、`active_jobs`。
浏览器打开 **http://localhost:8000/docs** 即可下单（JSON 路径单或 multipart 上传）。

样例（随仓库/镜像分发，Compose 内路径 `/samples`）：

| 文件 | 用途 | 期望报告 |
|---|---|---|
| `clipped_limits_44k1_mono_s16.wav` | 精确削波计数回归 | peak 32768；+32767=21550；-32768=21550；合计 43100 |
| `clean_sine_16k_mono_s16.wav` | 近满幅但不削波 | peak 16383；上下限 0 |
| `incident_stderr_clip_16k_mono_s16.wav` | 120 s 洪水 stderr + 已知削波标记 | peak 32768；+32767=1000；-32768=1000；verbose stderr 255 791 B |

## 1. 下单与查报告

```bash
# 路径单（服务容器内可访问的路径；默认白名单 /samples 与 /data）
curl -s -X POST http://localhost:8000/jobs \
  -H 'Content-Type: application/json' \
  -d '{"wav_path":"/samples/clipped_limits_44k1_mono_s16.wav","label":"录音单号-A"}'
# 返回体里有 id（J-XXXXXXXXXXXX）与 status；轮询：
curl -s http://localhost:8000/jobs/J-XXXXXXXXXXXX | python -m json.tool
# 取唯一权威报告：
curl -s http://localhost:8000/jobs/J-XXXXXXXXXXXX/report | python -m json.tool
# 尝试次数与每次尝试明细：GET /jobs/{id} 的 attempts / attempts_list
# 读某次尝试的 stderr 日志（file / pipe-drain 模式实时落盘）：
curl -s 'http://localhost:8000/jobs/J-XXXXXXXXXXXX/logs?format=json&tail_bytes=4000000'
```

上传单（等价 /docs 的 Upload File）：

```bash
curl -s -X POST http://localhost:8000/jobs/upload \
  -F 'file=@samples/clipped_limits_44k1_mono_s16.wav' \
  -F 'label=录音单号-B'
```

## 2. 识别“日志把单堵住”

现象：工单长时间 `status=running`、`attempts=1` 不动；扫描子进程还在但 CPU 为 0。

```bash
curl -s http://localhost:8000/admin/runtime | python -m json.tool
```

重点看 `active[]`：`mode=legacy-block`、`pid`（扫描器）、`pipe_inode`、
`diag.wchan`（本机内核 6.8 为 `pipe_write`，旧内核可能 `pipe_wait`）、
`diag.fd2`（应为 `pipe:[<inode>]`）。

在宿主或容器内核对管道两端：

```bash
# 容器内（compose 已授 SYS_PTRACE 且镜像含 strace）：
docker compose exec qc-api sh -c 'ls -l /proc/<scanner_pid>/fd/2; cat /proc/<scanner_pid>/wchan'
# 服务进程持有管道读端（inode 相同）：
docker compose exec qc-api sh -c 'ls -l /proc/<service_pid>/fd | grep <pipe_inode>'
```

用 strace 抓阻塞写（定位到具体调用与管道）：

```bash
# 方式 A：附加到已卡住的扫描器（容器内有 CAP_SYS_PTRACE）
docker compose exec qc-api strace -f -yy -tt -e trace=write -s 240 -p <scanner_pid>
# 会看到最后一行类似：
#   write(2<pipe:[171086653]>, "[qc-scanner] pid=731 chunk=000481 ...", 136 <unfinished ...>
# 该调用不返回 = 结果，即阻塞的写调用；Ctrl-C 脱离即可（不要 kill 扫描器）。

# 方式 B：宿主本地复现/取证（无需服务），一键产出 trace 与分析：
bash tools/capture_evidence.sh
# 或手动：
strace -f -yy -tt -e trace=write -s 260 -o trace.log \
  python -I tools/repro_pipe_deadlock.py --label <任务号> --deadline 9
python -I tools/analyze_strace.py --trace trace.log \
  --transcript docs/evidence/repro-transcript.txt --task-id <任务号>
```

判读要点：阻塞写的 fd 是 **2（stderr）**，`-yy` 注解给出 `pipe:[inode]`；
该 inode 与 `/proc/<扫描器>/fd/2`、服务进程某 fd 的 `pipe:[inode]` 三者一致，
即标明了**任务（job id/label）、扫描 PID、管道**。完整实测样例见
[`incident-strace.md`](incident-strace.md)。

## 3. 切换日志读取方式（不重启服务）

值班员改用更安全的日志读取方式时，**不要重启容器**——用运行时切换端点：

```bash
# 切到“stderr 直接落每单日志文件”（推荐默认）
curl -s -X POST http://localhost:8000/admin/log-mode \
  -H 'Content-Type: application/json' -d '{"mode":"file"}' | python -m json.tool

# 或切到“管道 + 专用 drain 线程”（仍用管道读取，但不会写满）
curl -s -X POST http://localhost:8000/admin/log-mode \
  -H 'Content-Type: application/json' -d '{"mode":"pipe-drain"}'
```

切换前后各查一次 PID，必须相同：

```bash
curl -s http://localhost:8000/health | python -c 'import sys,json;print("service pid =",json.load(sys.stdin)["pid"])'
```

语义（重要）：

- 切换**只影响切换之后新启动的尝试**；已经卡住的旧子进程仍持有旧管道，不会被
  切换动作自动解锁——它们走第 4 节的恢复流程，按原单号重跑。
- 切换后新下的单立即用新模式；洪水样例也能在 ~1 s 内完成，stderr 完整落在
  `data/jobs/<id>/attempt-001.stderr.log`（实测 255 791 B）。
- 每次切换写入审计事件：`curl -s 'http://localhost:8000/admin/events?limit=50'`。

## 4. 恢复已卡住的任务（原单号、一份报告、尝试次数可查）

单个单恢复（推荐值班操作）：

```bash
curl -s -X POST http://localhost:8000/jobs/<JOB_ID>/recover | python -m json.tool
# 服务会 SIGKILL 阻塞的扫描子进程，chain 随即用“当前日志模式”启动第 2 次尝试；
# 轮询直到 done：
watch -n1 'curl -s http://localhost:8000/jobs/<JOB_ID> | python -c "import sys,json;j=json.load(sys.stdin);print(j[\"status\"],j[\"attempts\"],j.get(\"error\"))"'
```

批量巡检（只动真正卡住/超时的单，健康在跑的单不重做）：

```bash
curl -s -X POST http://localhost:8000/admin/recover-stuck | python -m json.tool
# recovered[].reasons 为 pipe_blocked / timeout_expired；healthy[] 为未触碰的活动单
```

恢复后的核对：

```bash
curl -s http://localhost:8000/jobs/<JOB_ID> | python -m json.tool
# attempts == 2；attempts_list[0]: status=killed, mode=legacy-block, kill_reason=stuck_sweep/operator_recover
# attempts_list[1]: status=succeeded, mode=file
curl -s http://localhost:8000/jobs/<JOB_ID>/report | python -m json.tool
# 报告计数与样例 EXPECTED.json 一致；重复 GET 报告内容不变（每单唯一一份）
```

说明：

- 对**已 done** 的单调 `recover` 是 no-op（返回 `action=noop`，不增加尝试）。
- `POST /jobs/{id}/retry` 是显式重跑（任何状态），尝试次数 +1，报告按同一 job id
  覆盖为最新正确结果；失败尝试的日志/原始 stdout 仍保留在 `data/jobs/<id>/`。
- 每尝试看门狗默认 `QC_JOB_TIMEOUT_SECONDS=120`（提交时可带 `timeout_seconds`，
  1..600）；超时自动 kill 并按重试策略再来，上限 `QC_MAX_ATTEMPTS=5`。

## 5. 回退（部署版本/配置回退）

报告与审计在命名卷 `clip-qc-data`（容器内 `/data`），与镜像版本无关。回退镜像
只改变**之后新接单**的默认日志基线/行为，已有报告仍由同一服务读取：

```bash
# 构建旧基线镜像（示例：v1 以 legacy-block 为默认日志方式）
QC_TAG=v1 QC_RELEASE=v1 docker compose build
QC_TAG=v1 QC_RELEASE=v1 docker compose up -d
# 回退后立刻核对历史报告（用回退前记录的 JOB_ID）：
curl -s http://localhost:8000/jobs | python -m json.tool
curl -s http://localhost:8000/jobs/<JOB_ID>/report | python -m json.tool
# 确认 /docs 仍可打开；必要时按第 3 节把日志方式切回 file 并按第 4 节恢复积压单。

# 前进回 v2：
QC_TAG=v2 QC_RELEASE=v2 docker compose up -d
```

本地（无 Docker）等价演练：`python -I tools/rollback_demo.py`，
证据在 `docs/evidence/rollback/` 与 `docs/evidence/rollback-transcript.txt`。

## 6. 取证产物与一键演练

```bash
bash tools/self_test.sh          # 单元/契约/巡检测试 + 服务叙事自测
bash tools/capture_evidence.sh   # 生成 docs/evidence/ 全套证据（含 strace 与回退）
python -I tools/e2e_demo.py --base-url http://localhost:8000 \
  --samples-server-path /samples   # 对 Compose 服务跑完整叙事（路径用容器内 /samples）
```

证据索引见 [`evidence/README.md`](evidence/README.md)，事故分析见
[`incident-strace.md`](incident-strace.md)。

## 7. 故障排查速查

| 现象 | 排查 | 处置 |
|---|---|---|
| `/docs` 打不开 | `docker compose ps`、`docker compose logs qc-api` | 健康检查未过先看启动日志；缺 `python-multipart` 说明镜像旧，重新 `build` |
| 提交返回 403 path outside allowed roots | 路径不在 `QC_ALLOWED_ROOTS`（默认 `/samples:/data`） | 把文件放进 `/samples` 或 `/data/...`，或用 `/jobs/upload` |
| 工单 failed：`not_a_wav` / `unsupported_format` | 文件不是 PCM / 非 16-bit / 非单声道 | 用 `tools/make_fixtures.py` 的正向样例回归；转码后重提 |
| 工单 running 不动 | `/admin/runtime` 看 wchan/fd2/inode；strace 看阻塞写 | 切 `file` 模式 → `POST /jobs/{id}/recover` 或 `/admin/recover-stuck` |
| `strace -p` 报 Operation not permitted | 容器缺 `SYS_PTRACE` 或宿主 ptrace 限制 | 用 compose 已配 cap；或用“启动即 strace”的 `capture_evidence.sh` |
| 容器重建后旧单变 queued/running 重跑 | 启动自愈 `_recover_orphans` | 预期行为：原号新增尝试；已 done 报告不受影响 |
| 磁盘增长 | `data/jobs/*/attempt-*.stderr.log` 与 trace 产物 | 定期清理旧工单目录或加日志轮转；报告在 SQLite，删日志不影响报告 JSON |
