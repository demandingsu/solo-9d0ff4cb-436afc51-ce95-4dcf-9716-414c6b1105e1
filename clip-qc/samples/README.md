# 样例 WAV 说明

全部样例由 `tools/make_fixtures.py` 确定性生成（纯标准库），期望值记录在
[`EXPECTED.json`](EXPECTED.json)，自测逐值核对。重新生成：

```bash
python -I ../tools/make_fixtures.py --out .
```

| 文件 | 格式 | 内容与设计 | 期望扫描结果 |
|---|---|---|---|
| `clipped_limits_44k1_mono_s16.wav` | 44.1 kHz /  mono / 16-bit PCM / 1 s | 1000 静音 → 1000 个 `+32767`（index 1000 起）→ 1000 个 `-32768`（index 2000 起）→ 41100 样本 `±32767` 交替方波 | `absolute_peak=32768`（峰值样本 `-32768` @2000）；`+32767=21550`；`-32768=21550`；`at_limits_total=43100` |
| `clean_sine_16k_mono_s16.wav` | 16 kHz / mono / 16-bit / 2 s | 440 Hz 正弦，幅度 16383（约 0.5 FS） | `absolute_peak=16383`；上下限计数均 0（“接近满幅”≠削波） |
| `incident_stderr_clip_16k_mono_s16.wav` | 16 kHz / mono / 16-bit / 120 s | 开头 1000×`+32767`、1000×`-32768` 标记，其余为幅度 2000 的 440 Hz 正弦；1 920 000 样本 | `absolute_peak=32768`；`+32767=1000`；`-32768=1000`；合计 2000。**配合 scanner `--verbose` 产生 255 791 B stderr，可写满 64 KiB 管道** |
| `pcm_u8_8k_mono.wav` | 8 kHz / mono / **8-bit unsigned** | 负例：位宽不符 | 拒绝码 `unsupported_format`（need 16-bit），exit 2 |
| `stereo_s16_22050.wav` | 22.05 kHz / **stereo** / 16-bit | 负例：声道数不符 | 拒绝码 `unsupported_format`（need mono），exit 2 |
| `not_a_wav.wav` | 文本文件，`.wav` 扩展名 | 负例：RIFF 头不存在 | 拒绝码 `not_a_wav`，exit 2 |

> 16 位有符号 PCM 的取值区间是 `[-32768, +32767]`：负下界幅度 32768 是绝对峰值的
> 最大可能值，但不存在 `+32768` 样本。服务对两个边界分别计数并求和。

## 整场收包样例（`packages/`）

录音机按场次交来的 ZIP 由 `tools/make_package_fixtures.py` 确定性生成，期望值在
[`packages/EXPECTED.json`](packages/EXPECTED.json)。重新生成（含可选手工损坏包）：

```bash
python -I ../tools/make_package_fixtures.py --out packages --with-corrupt
# 额外生成 4 x 32 MiB PCM 的大包用于内存实测（约 128 MiB，不入库）：
python -I ../tools/make_package_fixtures.py --out packages --rss-package
```

| 文件 | 内容 | 收包结论 |
|---|---|---|
| `packages/session_good.zip` | 4 个文件名各异的 16 kHz 单声道 16-bit PCM WAV（各 0.5 s），两段带精确削波标记 | **accepted**：逐段开工单，峰值/削波计数与逐段 `POST /jobs/upload` 完全一致 |
| `packages/session_missing_frame.zip` | 与好包同内容，但末段 `...seg04....wav` 载荷少 2 字节（1 帧），RIFF 头仍声明原帧数；**ZIP 的 CRC 正常** | **rejected，scope=`entry`，reason=`wav_missing_frames`**，`missing_frames=1`，指明出错段名 |
| `packages/corrupt_truncated.zip`（`--with-corrupt`） | 好包从中间截断，丢失中央目录/EOCD | **rejected，scope=`package`，reason=`zip_truncated`** |
| `packages/corrupt_crc.zip`（`--with-corrupt`） | 首段压缩流被改 1 字节，中央目录 CRC-32 仍为原值 | **rejected，scope=`package`，reason=`entry_crc_mismatch`**，并给出条目名 |

坏包（后三类）不留任何工单、不启动扫描子进程，仅在 `packages` 表与审计事件里
留一条退件记录；连退之后服务 PID 不变、既有报告照常可查，随后仍可收好包。

