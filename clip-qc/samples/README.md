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
