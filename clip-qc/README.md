# Clip-QC — 录音入库削波质检服务

本地 FastAPI 质检服务：录音入库前由**子进程**扫描 16 位单声道 PCM WAV，报告
**绝对峰值**与达到 16 位取值上下限（`+32767` / `-32768`）的样本数。
配套一套完整的「stderr 管道写满 → strace 定位阻塞写 → 运行时切换日志读取方式 →
原单号恢复 → 尝试次数可查 → 回退不影响已有报告」演练与证据包。

- 演示入口：启动后打开 **http://localhost:8000/docs**（FastAPI Swagger UI，可直接上传/下单）
- 事故取证报告：[`docs/incident-strace.md`](docs/incident-strace.md)
- 值班员操作手册：[`docs/runbook.md`](docs/runbook.md)
- 实测证据包：[`docs/evidence/`](docs/evidence/)（strace 日志、转录、proc/pipe 映射、报告）

---

## 1. 需求与实现对照

| 需求 | 实现 | 验证 |
|---|---|---|
| FastAPI 本地质检服务 | `app/main.py`，uvicorn 启动，`/docs` Swagger | `GET /docs` → 200；e2e 全检通过 |
| 子进程扫描 16 位单声道 PCM WAV | `app/scanner.py`（纯标准库，`python -I` 独立子进程），校验声道/位宽/编码 | `tests/test_scanner.py` 5 项 |
| 绝对峰值 + 上下限样本数 | `array('h')` 分块扫描；`max/min` 求峰值，`array.count(32767/-32768)` 计数，附首现位置/百分比/sha256 | 手工构造精确计数样例，断言逐值一致 |
| 能写满 stderr 管道的样例 | `samples/incident_stderr_clip_16k_mono_s16.wav`（120 s，1 920 000 样本）+ scanner `--verbose` 每 1024 样本一行 | verbose stderr **255 791 B** ≫ 管道 65 536 B |
| strace 找到阻塞写调用，标明任务和管道 | `tools/repro_pipe_deadlock.py` + `tools/analyze_strace.py`；服务级 trace 由 `tools/capture_evidence.sh` 采集 | `docs/evidence/strace-findings.txt`、`service-strace-findings.txt` |
| 切换日志读取方式，PID 不变、照常接单、新单不被堵 | `POST /admin/log-mode` 运行时切换 `file / pipe-drain / legacy-block`；管理器不重启 | e2e 三次切换前后 `/health.pid` 均为同一 PID；切换后洪水单 1 次尝试完成 |
| 已卡住任务按原号只出一份正确报告 | 恢复（`/jobs/{id}/recover` 或 `/admin/recover-stuck`）杀阻塞子进程 → 同 job id 下一尝试用新管道重跑；`reports` 表以 job_id 为主键 UPSERT | 卡住单 `J-6734A6F8AA7E` 等：attempts 1(killed,legacy)→2(succeeded,file)，报告计数 1000/1000 |
| 正常在跑任务无需重做 | 巡检只恢复 `wchan` 含 pipe 且 fd2 为 pipe 的 legacy 阻塞单（或超时单）；`tests/test_sweep.py` 用真实 sleep 子进程证明健康单不被kill | 巡检测试 OK；e2e 中新单 attempts=1 |
| 每单可查尝试次数 | `GET /jobs/{id}` 返回 `attempts` 与 `attempts_list`（每次模式/PID/inode/状态/杀因/错误） | e2e 断言 2 次尝试明细 |
| 回退只影响后续接单，已有报告仍可查 | SQLite（WAL）持久化 jobs/attempts/reports/events/kv 于数据卷；schema 稳定 additive；`tools/rollback_demo.py` 做 v2→v1(legacy 基线)→v2 同库重启 | 回退演练：v2 报告在 v1 下逐字节一致可读，回滚后三份报告均可查 |
| 可启动 Docker Compose，从 /docs 演示 | `Dockerfile` + `docker-compose.yml`（含健康检查、命名卷、只读样例挂载、`SYS_PTRACE` 供容器内 strace、镜像内置 strace） | Compose YAML 校验通过；应用以本地 uvicorn 全量自测 |
| 整场 ZIP 收包 API（按文件名回工单号） | `POST /packages`：1 MiB 分块流式落盘 → 流式解包（CRC/截断检测）→ RIFF 头逐段校验（缺帧/非 16-bit 单声道 PCM）→ 全通过才每段建单并启动扫描；`GET /packages(/{id})` 查询 | `tests/test_package_ingest.py` 14 项 + `tests/test_package_api.py` 5 项全绿 |
| 坏包区分包损坏/段错误，不留单不扫描 | 包级 `scope=package`：`zip_truncated`/`entry_crc_mismatch`/`not_a_zip` 等；段级 `scope=entry`：`wav_missing_frames`/`wav_unsupported_format` 等并带段名；拒绝即清 staging，仅写退件审计行 | 截断/CRC/末段少一帧（CRC 正常）三类样例实测均 422 且工单数零增长 |
| 连退三次服务不重启、旧报告可查、随后收好包 | 收包在请求线程内完成，异常不进事件循环、不动管理器状态；退件只落 `packages`/`events` 表 | e2e：连退 3 包后 `/health.pid` 不变、旧报告 200 可读，再收好包 4 单全 done |
| 4×32 MiB 收包峰值 RSS 增量 ≤ 32 MiB | 全程流式（上传分块 spool、`ZipExtFile.read(1MiB)`、硬链接入工单目录），无整包/整段入内存；`/admin/runtime.rss_bytes` 可测 | 实测 128 MiB STORED 包 RSS 增量约 **4.3 MiB**（预算 32 MiB） |
| 完工核对与自测、说明实测与未完成项 | `tools/self_test.sh`；本 README 第 8/9 节 | `SELF-TEST PASSED` |

---

## 2. 架构与数据流

```
浏览器 / curl / 演练脚本
        │  HTTP (FastAPI + /docs Swagger)
        ▼
┌──────────────────────────────────────────────┐
│ app/main.py  FastAPI 路由 + Pydantic 模型      │
│ app/manager.py JobManager（每单一条 chain 线程）│
│   ├─ 提交：JSON 路径 / multipart 单段 / 整场 ZIP│
│   │        （package_ingest 流式 spool+解包+    │
│   │         RIFF 头校验，全过才每段建单）        │
│   ├─ 每尝试：Popen([python -I, app/scanner.py])│
│   ├─ 看门狗 Timer（超时 SIGKILL）              │
│   ├─ 三种 stderr 管道模式（见第 5 节）          │
│   └─ 恢复/巡检：kill 阻塞子进程 → 同号下一尝试  │
│ app/package_ingest.py 流式收包/坏包分类         │
│ app/storage.py SQLite(WAL)                     │
│   jobs / attempts / reports(每单一行) /        │
│   packages + package_entries / events          │
└───────────────┬──────────────────────────────┘
                │ stdout: 仅一个 JSON 报告（小，不堵）
                │ stderr: 进度日志（洪水样例 > 64 KiB）
                ▼
   app/scanner.py（子进程，纯标准库 wave+array）
        读取 16-bit mono PCM → 峰值/上下限计数 → JSON
                │
                ▼
   data/jobs/<JOB-ID>/attempt-NNN.stderr.log （file/pipe-drain 模式）
   data/jobs/<JOB-ID>/attempt-NNN.stdout.json（原始报告留档）
   data/qc.db                                  （Docker 命名卷 clip-qc-data）
```

关键设计：

- **扫描与服务进程隔离**：扫描在独立子进程，崩溃/超时/被杀都不影响 API；子进程固定 `python -I`（忽略 `PYTHONPATH`/用户站点，避免污染），扫描器只用标准库。
- **报告唯一**：`reports.job_id` 为主键，成功才 UPSERT；失败/被杀的尝试只写 `attempts` 审计行和日志，绝不产生第二份报告。
- **尝试可追溯**：每次执行新增一条 `attempts`（序号、模式、PID、管道 inode、起止时间、返回码、stderr 字节数、杀因、错误），工单上的 `attempts` 即尝试次数。
- **运行时切换无重启**：日志方式是 `JobManager.mode` 内存状态 + 审计事件；切换只影响切换后**新启动的尝试**，已在跑的子进程仍沿用原管道（这正是事故现场的真实语义，恢复流程再把旧单的下一尝试切到新方式）。
- **重启自愈**：服务启动时把上一进程遗留的 `running/queued` 单标记中断并按原号重新入链（`QC_RECOVER_ON_START`）；已完成报告不动。

## 3. 快速开始（Docker Compose，推荐交付方式）

```bash
cd clip-qc
docker compose up --build        # 首次构建（镜像内已含 strace 与样例生成）
# 等待健康检查：
curl -s http://localhost:8000/health
# 浏览器打开：
#   http://localhost:8000/docs
```

Compose 要点（`docker-compose.yml`）：

- 端口 `8000:8000`（可用 `QC_PORT` 改宿主端口）；
- 命名卷 `clip-qc-data → /data` 保存 SQLite 与每单日志/原始输出，**容器重建/回退不丢报告**；
- `./samples → /samples:ro` 挂载全部确定性样例（镜像内 `/samples` 也烘焙了一份兜底）；
- 环境变量：`QC_LOG_MODE`（默认 `file`）、`QC_RELEASE`（默认 `v2`）、
  `QC_JOB_TIMEOUT_SECONDS`（默认 120）、`QC_MAX_ATTEMPTS`（默认 5）；
- `cap_add: SYS_PTRACE` + 镜像内置 `strace`，允许在容器内对扫描子进程做附加取证；
- 内置 `HEALTHCHECK` 打 `/health`。

### 不用 Docker 的本地方式（本仓库自测所用）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -I tools/make_fixtures.py --out samples     # 生成样例（仓库已附带生成结果）
bash tools/run_local_stack.sh 8000                # 等价于 uvicorn app.main:app
# 另一个终端：
python -I tools/e2e_demo.py \
  --base-url http://127.0.0.1:8000 \
  --samples-server-path "$PWD/samples" \
  --evidence-dir docs/evidence/e2e-run
```

一键自测（扫描器契约 + 巡检测试 + 拉起服务跑完整叙事）：

```bash
bash tools/self_test.sh
```

## 4. 从 /docs 演示（建议脚本）

1. 打开 `http://localhost:8000/docs`，看到 **Clip-QC 录音削波质检服务** 的分组：
   `jobs`、`ops`、`admin`。
2. 先点 `GET /health` → **Execute**，记录 `pid`（后面切换日志方式时对比，PID 不变）。
3. 点 `POST /jobs/upload` → **Try it out** → `file` 选择
   `samples/clipped_limits_44k1_mono_s16.wav` → Execute，得到 `id`（形如 `J-XXXXXXXXXXXX`）。
4. 点 `GET /jobs/{job_id}`，看 `status=done`、`attempts=1`、`report.clipping`：
   `at_positive_max_32767=21550`、`at_negative_minus_32768=21550`、
   `at_limits_total=43100`、`absolute_peak=32768`。
5. 点 `GET /jobs/{job_id}/report` 取完整报告；点 `GET /jobs` 看全部工单。
6. 事故演练（命令行自动化，等价于在 /docs 上逐端点操作）：

```bash
# 一键完整叙事 + 取证（strace/回退），产物在 docs/evidence/
bash tools/capture_evidence.sh
# 或只跑叙事（对已启动的服务）：
python -I tools/e2e_demo.py --samples-server-path /samples
```

curl 等价示例：

```bash
# 提交精确削波样例（Compose 内路径为 /samples）
J=$(curl -s -X POST localhost:8000/jobs -H 'Content-Type: application/json' \
     -d '{"wav_path":"/samples/clipped_limits_44k1_mono_s16.wav","label":"demo"}' \
   | python -c 'import sys,json;print(json.load(sys.stdin)["id"])')
curl -s localhost:8000/jobs/$J/report | python -m json.tool

# 切换日志读取方式（PID 不变）
curl -s -X POST localhost:8000/admin/log-mode -H 'Content-Type: application/json' \
     -d '{"mode":"legacy-block"}'
curl -s localhost:8000/health        # pid 与切换前相同
```

### 4.1 整场 ZIP 收包（`POST /packages`，/docs 的 `packages` 分组）

录音机按场次交一个 ZIP，包内是**文件名各异的 16 位单声道 PCM WAV**。服务先把
整包验过（ZIP 结构 + 每段 WAV 头与帧数），才按文件名返回每段工单号；任何一段
不过关则整包退回，**不留工单、不触发扫描**。

```bash
# 好包：201，entries[].name -> entries[].job_id
curl -s -X POST localhost:8000/packages \
     -F "file=@samples/packages/session_good.zip;type=application/zip" | python -m json.tool

# 坏包：422，detail.scope 区分“包损坏 (package)”还是“哪一段出错 (entry)”
curl -s -X POST localhost:8000/packages \
     -F "file=@samples/packages/session_missing_frame.zip;type=application/zip"
# -> detail: {scope:"entry", reason:"wav_missing_frames",
#             entry:"recorder01_sessionA_seg04_16k_mono_s16.wav",
#             details:{declared_frames:8000, actual_frames:7999, missing_frames:1}}
curl -s -X POST localhost:8000/packages \
     -F "file=@samples/packages/corrupt_truncated.zip;type=application/zip"
# -> detail: {scope:"package", reason:"zip_truncated", ...}

# 收包记录与每段状态/峰值/削波计数
curl -s localhost:8000/packages | python -m json.tool
curl -s localhost:8000/packages/P-XXXXXXXXXXXX | python -m json.tool
```

退件词汇（HTTP 422，`detail` 对象）：

| scope | reason | 含义 |
|---|---|---|
| `package` | `not_a_zip` / `zip_truncated` | 不是 ZIP / ZIP 截断（缺 EOCD 中央目录尾） |
| `package` | `entry_crc_mismatch` | 条目 CRC-32 与中央目录不符（含出错条目名） |
| `package` | `nested_entry` / `unsafe_entry_name` / `duplicate_entry` / `non_wav_entry` / `empty_package` / `too_large` / `too_many_entries` / `encrypted_entry` | 包结构与限额问题 |
| `entry` | `wav_missing_frames` | WAV 头声明的音频帧没有实际载荷那么多（含 `missing_frames`） |
| `entry` | `wav_unsupported_format` / `not_a_wav` / `wav_malformed` | 该段不是 16-bit 单声道 PCM 或头损坏（含段名） |

内存口径：上传以 1 MiB 分块 spool 到 `data/staging/<P-id>/upload.zip`，解包同样
分块流式写盘，WAV 校验只读 44 字节级 RIFF 头与文件偏移；通过后用**硬链接**把
段文件接入各工单目录（跨文件系统回退为分块拷贝），随即删除 staging。整包与整段
PCM 从不停留在 API 进程内存中。

## 5. 削波判定口径

16 位有符号 PCM 取值区间是 **`[-32768, +32767]`**（没有 `+32768`）。服务报告：

- `absolute_peak`：`max(|sample|)`，范围 0..32768；同时给 `peak_sample_value` 与
  `peak_sample_index`、`peak_percent_of_full_scale`（以 32768 为满幅）。
- `clipping.at_positive_max_32767`：恰好等于上界 `+32767` 的样本数；
  `clipping.at_negative_minus_32768`：恰好等于下界 `-32768` 的样本数；
  `at_limits_total` 为二者之和（“达到 16 位取值上下限的样本数”）。
- 另给两个首现下标，便于定位录音中削波段。

注意区分“接近满幅”与“真的打到上下限”：`clean_sine_16k_mono_s16.wav` 峰值 16383
（约 50% FS），上下限计数为 0；而硬削波样例峰值 32768、计数精确可核。

样例清单与机器可读期望值见 [`samples/EXPECTED.json`](samples/EXPECTED.json) 与
[`samples/README.md`](samples/README.md)。

## 6. stderr 管道堵塞机制与三种日志模式

Linux 管道容量默认 **65 536 字节**。扫描器 verbose 模式每 1024 样本输出一行约
136 字节进度；120 s 样例共 1875 行、**255 791 字节**。当父进程像旧实现那样
`Popen(stderr=PIPE)` 后**先 `stdout.read()`、最后才 `stderr.read()`**：

1. 扫描器写到约第 481 行（约 64 KiB）时，`write(2, fd=2, ...)` 阻塞在内核
   `pipe_write`（`/proc/<pid>/wchan` 在本机内核 6.8 实测为 `pipe_write`，旧内核常为
   `pipe_wait`）；
2. 扫描器不退出 → 永远不写 stdout 的最终 JSON；
3. 父进程阻塞在 stdout 读取 → 双向互锁，工单永久 `running`。

`JobManager` 提供三种模式（`POST /admin/log-mode` 运行时切换，只影响新尝试）：

| 模式 | stderr 处理 | 行为 |
|---|---|---|
| `file`（默认/修复后） | 子进程 stderr 直接重定向到 `data/jobs/<id>/attempt-NNN.stderr.log` | 写文件不占管道，永不因日志堵死；可用 `GET /jobs/{id}/logs` 读尾 |
| `pipe-drain` | `stderr=PIPE` + 专用守护线程持续 `read` 并落同一日志 | 管道不满；适合“必须用管道实时读”的日志读取方式 |
| `legacy-block`（事故复现） | `stderr=PIPE`，stdout 读完后才读 stderr | 对洪水样例必然死锁；用于演练、strace 取证和巡检识别 |

恢复路径：`POST /jobs/{id}/recover` 对非终态单杀掉当前阻塞子进程并让 chain 用
**当前模式**重跑同一单号；`POST /admin/recover-stuck` 批量巡检，只恢复
“legacy 模式且 /proc 显示阻塞在 pipe 写”或超过尝试超时的单，健康单（file 模式、
被 drain 的 pipe、正常计算）原样保留。看门狗（每尝试超时）是另一层兜底。

## 7. 回退语义

- 数据层（SQLite + 每单目录）在 Compose 命名卷 `clip-qc-data` 中，与镜像版本解耦；
  schema 只用 `CREATE TABLE IF NOT EXISTS` 和新增表/列，保持向后可读。
- 部署级回退（真实 Compose 流程）：

```bash
# 构建并标记 v1 回退镜像（Dockerfile 的 ARG RELEASE 会烘焙 QC_RELEASE）
QC_TAG=v1 QC_RELEASE=v1 docker compose build
QC_TAG=v1 QC_RELEASE=v1 docker compose up -d      # 复用同一 clip-qc-data 卷
# 验证旧报告仍在：
curl -s localhost:8000/jobs | python -m json.tool
curl -s localhost:8000/jobs/<原单号>/report
# 回到 v2：
QC_TAG=v2 QC_RELEASE=v2 docker compose up -d
```

- 本地等价演练（同代码、不同 `QC_RELEASE/QC_LOG_MODE` 基线、同一数据目录的
  进程重启）：`python -I tools/rollback_demo.py`，实测结果见
  [`docs/evidence/rollback-transcript.txt`](docs/evidence/rollback-transcript.txt)。
- 运行时把日志方式切回旧模式属于“配置回退”：同样只影响之后的新尝试，已有报告不变。

## 8. 实测结果（本沙箱真实执行，2026-12-08）

**环境**：Linux 6.8.0-147-generic x86_64；Python 3.11.2（venv，FastAPI 0.165 /
Uvicorn 0.56 / Pydantic 2.14）；strace 6.1（解包 Debian bookworm 包到
`.tools/` 本地前缀运行）。本沙箱**无 Docker 守护进程、无 root、禁止 user namespace**，
因此镜像未在此处实际 build/run；应用全部以本地 uvicorn + 子进程方式完成等价自测，
Compose 文件经 PyYAML 结构校验。

1. **扫描器单测** `python -m unittest tests.test_scanner`：5/5 通过。
   - 精确削波样例：`peak=32768`（峰值样本 `-32768` @index 2000），
     `+32767=21550`（首现 1000）、`-32768=21550`（首现 2000）、合计 43100；
     扫描 44100 样本耗时约 0.016 s。
   - 干净正弦：`peak=16383`，上下限 0。
   - 事故样例：计数 1000/1000/合计 2000，verbose stderr `255791` 字节 > 65536。
   - 非 WAV / 8-bit / 立体声 / 缺文件均按约定 exit 2 并返回 `ok:false` 错误码。
2. **巡检选择性测试** `tests/test_sweep.py`：用真实 `sleep 30` 子进程代表健康单、
   用“stderr 管道无人读的洪水进程”代表阻塞单；巡检后仅阻塞单被 kill 并恢复，
   健康单仍存活。
3. **完整服务叙事** `tools/e2e_demo.py`（对 uvicorn 实跑，40+ 断言）：
   [`docs/evidence/e2e-run-transcript.txt`](docs/evidence/e2e-run-transcript.txt)
   末尾 `[e2e] ALL CHECKS PASSED. jobs=9 service_pid=506`。覆盖：精确报告、
   legacy 堵塞与 `/proc`/inode 映射、两次运行时切换 PID 恒为 506、切换后洪水单
   1 次成功且日志文件 255791 B、巡检恢复原单（attempts=2，attempt1
   `killed/legacy-block/kill=stuck_sweep`，attempt2 `succeeded/file`）、
   重复读报告一致、done 单 recover noop、第二阻塞周期手动 recover、显式 retry
   attempts→2 报告不变、multipart 上传、400/403/404、审计事件 30 条。
   `bash tools/self_test.sh` 全绿（含自行拉起的服务，`SELF-TEST PASSED`）。
4. **strace 取证**（证据文件均为 `tools/capture_evidence.sh` 最近一次实跑产物，
   PID/inode 每次运行会变，以文件内为准）：
   - 独立复现：任务 `J-STraceDemo-0001`，父 PID 698（读端 fd 5），扫描 PID 699，
     管道 inode `171089080`；trace 第 488 行
     `write(2<pipe:[171089080]>, "...chunk=000481...", 136 <unfinished ...>`
     即阻塞写（14:32:10）；9 s deadline 后杀进程，第 526 行
     `<... write resumed>) = ?`、第 527 行 `+++ killed by SIGKILL +++`；
     被杀时管道内残留 **65172 B**（≈64 KiB 管道容量）。
     详见 [`docs/incident-strace.md`](docs/incident-strace.md) 与
     [`docs/evidence/strace-findings.txt`](docs/evidence/strace-findings.txt)。
   - 真实服务（整服务在 strace `-f -yy` 下启动，端口 8011）：叙事任务
     `J-A4BCB3B3307D`，服务 PID 711（切换前后不变），扫描 PID 731（PPid 711）；
     `/proc` 映射：扫描 `fd 2 -> pipe:[171086653]`（写端）、服务 `fd 18 ->
     pipe:[171086653]`（读端），扫描 `fd 1 -> pipe:[171086652]`（stdout）；
     trace 第 519 行（14:32:21）阻塞写、第 2431/2432 行（14:32:27）恢复杀进程配对。
     结论：[`docs/evidence/service-strace-findings.txt`](docs/evidence/service-strace-findings.txt)，
     原始 trace `service-strace-write.log`（约 1.7 MB / 6595 行）。
   - 另一次对常驻 8000 端口服务的手动叙事（未在 strace 下）留下
     `e2e-run/`：卡住单 `J-6734A6F8AA7E`，服务 PID 506，扫描 PID 530，
     管道 `pipe:[171071701]`（服务 fd 18 为读端），转录
     `e2e-run-transcript.txt` 全检通过。
   - 附带说明：从 e2e 进程对已运行扫描器做 `strace -p` 附加在本沙箱被
     yama `ptrace_scope=1` 拒绝（`Operation not permitted`，见
     `e2e-service/strace-attach-*.txt`）；容器 Compose 已授 `SYS_PTRACE`，
     `docker compose exec qc-api strace -f -p <pid>` 可用。
5. **回退演练** `tools/rollback_demo.py`：v2（PID 777）建 R1
   `J-A53AD794E181` → 停进程 → v1 基线（PID 785，`QC_RELEASE=v1/QC_LOG_MODE=
   legacy-block`）同库启动，R1 报告逐字段一致可读、`/docs` 200、列表含 R1；
   普通单 R2 `J-C6447CB80E9C` 一次成功；洪水单 R3 `J-B5D0D2698E07`
   （扫描 PID 794，`pipe:[171085449]`）堵塞，切 file 后 PID 仍 785，
   recover 后 attempts=2 报告正确；再前进 v2，R1/R2/R3 报告全部可查。
   转录：[`docs/evidence/rollback-transcript.txt`](docs/evidence/rollback-transcript.txt)。
6. **整场收包（本次新增）** `tests/test_package_ingest.py`（14 项）与
   `tests/test_package_api.py`（对实跑 uvicorn，5 项）：
   - 好包 `session_good.zip` → 201，4 个互异文件名各得一个工单号；段 1/3 有削波
     （`at_limits_total` 400/800、`absolute_peak=32768`），段 2/4 无削波（峰值
     12000/8000），与 `packages/EXPECTED.json` 及**逐段 `/jobs/upload` 同字节
     上传**的报告逐字段一致（峰值、`at_limits_total` 完全相同）。
   - 三类坏包均 422 且**工单数零增长、无扫描 attempt、staging 无残留**：
     截断 ZIP → `scope=package, reason=zip_truncated`；CRC 不符 →
     `scope=package, reason=entry_crc_mismatch`（附段名）；末段少一帧且 CRC
     正常 → `scope=entry, reason=wav_missing_frames, missing_frames=1`，
     明确点到 `...seg04....wav`。
   - 连退三个坏包后 `/health.pid` 与测试开始时相同（服务未重启），既有报告
     `GET /jobs/{id}/report` 全部 200 可读；随后再收好包，4 单全部 `done`。
   - **内存实测**（`/admin/runtime.rss_bytes`，上传期间 20 ms 轮询）：
     4 段各 32 MiB PCM、ZIP_STORED（线上传输 134 218 566 字节 ≈ 128 MiB）时，
     空闲基线 RSS ≈ 51.9 MiB，收包峰值 ≈ 56.1 MiB，**增量约 4.3 MiB**，
     远低于 32 MiB 上限；DEFLATED 小包增量约 5.5 MiB。扫描在独立子进程完成，
     不计入 API 进程 RSS。
   - 另含非 ZIP 上传、嵌套/`..` 路径条目、重名条目、非 `.wav` 条目、空包、
     spool 超限等结构负例。

## 9. 未完成项 / 已知限制

- **未在本沙箱实际 `docker compose build/up`**：环境无 Docker 守护进程且无 root/
  user namespace；已用 PyYAML 校验 compose、`compileall` 校验全部 Python，并用
  同一 `requirements.txt` 的依赖在本地 venv 跑通全部功能与取证。目标环境执行
  `docker compose up --build` 即为交付路径；如构建期 PyPI 网络受限，可把
  `requirements.txt` 改为内网镜像或锁定版本。
- **镜像内 strace 附加**依赖 `SYS_PTRACE`（compose 已加）；若目标容器运行时
  禁用该 cap，取证改用本仓库 `capture_evidence.sh` 的“启动即 strace”方式或在
  宿主侧 `strace -f -p <容器内服务PID>`（需宿主权限）。
- v1/v2 回退演练在本地是“同代码 + 发布环境变量基线 + 同数据卷重启”；
  严格的双镜像 tag 回退命令已在第 7 节给出但未在无 daemon 沙箱执行。
- 服务面向**本机/可信内网**的值班质检，未加认证与多租户；路径白名单
  `QC_ALLOWED_ROOTS` 默认仅允许样例目录与数据目录，上传内容落数据目录。
- 扫描为单进程标准库实现，分块读取可处理长文件，但数小时级音频的 Python 计数
  仍有优化空间（可换 numpy/向量化或多进程）；当前样例 120 s 全扫描约 0.3 s 量级。
- 收包默认只接受**扁平** ZIP（无目录条目）、`.wav` 成员、文件名互不相同；
  限额由 `QC_PACKAGE_MAX_BYTES`（默认 512 MiB）与 `QC_PACKAGE_MAX_ENTRIES`
  （默认 64）控制，可按现场场次规模调整。收包校验为串行（一把包级锁），
  面向值班网的单场提交场景；高并发多场同时上传需再做队列化。
- 收包的 WAV 校验是**头级**校验（RIFF/ fmt / data 长度与实际文件偏移），
  数值扫描仍由既有的 `scanner.py` 子进程完成，口径与逐段下单完全相同；
  头级通过但 PCM 字节级异常的极端情况由扫描器 `decode_error` 兜底。
- `/docs` 的 Swagger UI 静态资源默认从 CDN 加载；纯离线浏览器需另行 vendor
  swagger-ui 资源（API 本身与 `/openapi.json` 不依赖 CDN）。
- 按约定未创建 git commit；所有改动均在工作区 `clip-qc/` 下，可自行审查后提交。

## 10. 目录结构

```
clip-qc/
├── Dockerfile                 # python:3.12-slim + strace + 依赖 + 样例
├── docker-compose.yml         # 可启动编排（卷/健康检查/SYS_PTRACE）
├── requirements.txt
├── README.md                  # 本文件
├── app/
│   ├── main.py                # FastAPI 路由（/docs、/jobs、/packages、/admin）
│   ├── manager.py             # 子进程编排/三模式/看门狗/恢复/巡检/收包/ /proc 诊断
│   ├── package_ingest.py      # 流式 ZIP 收包 + RIFF/WAV 头级校验（坏包分类）
│   ├── storage.py            # SQLite 持久化（jobs/attempts/reports/packages/events）
│   ├── scanner.py             # 扫描子进程（纯标准库，stdout 一个 JSON）
│   ├── schemas.py             # 请求/响应模型
│   └── config.py              # 环境配置与路径白名单
├── tools/
│   ├── make_fixtures.py       # 生成确定性 WAV + EXPECTED.json
│   ├── make_package_fixtures.py # 生成整场 ZIP 样例（好包/缺帧/截断/CRC 坏包）
│   ├── repro_pipe_deadlock.py # 管道满死锁复现器（buggy/safe 两模式）
│   ├── e2e_demo.py            # 完整叙事演练（也被 tests 复用）
│   ├── rollback_demo.py       # v2→v1→v2 同卷回退演练
│   ├── analyze_strace.py      # 从 strace 日志定位阻塞 write 并映射管道
│   ├── capture_evidence.sh    # 一键采集全部证据
│   ├── self_test.sh           # 一键自测
│   └── run_local_stack.sh     # 无 Docker 本地启动
├── tests/
│   ├── test_scanner.py        # 扫描契约/精确计数/负例/洪水 stderr
│   ├── test_sweep.py          # 巡检选择性（健康单不被重做）
│   ├── test_package_ingest.py # 收包/ZIP/WAV 校验与坏包分类（含 4×32MiB 流式用例）
│   ├── test_package_api.py    # 实跑 uvicorn 的收包 e2e（退件/存活/一致性/RSS）
│   └── test_service.py        # 拉起 uvicorn 跑完整 e2e
├── samples/                   # 交付样例（含 EXPECTED.json）
│   └── packages/              # 整场 ZIP 样例（好包、末段少一帧、截断/CRC 坏包）
└── docs/
    ├── runbook.md             # 值班操作手册
    ├── incident-strace.md    # 事故与 strace 取证报告
    └── evidence/              # 实测证据（trace/转录/映射/报告）
```
