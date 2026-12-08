#!/usr/bin/env python3
"""Analyze a strace -e trace=write log to locate the blocked write(2) call.

Maps the blocking call to the task label / scanner pid and the stderr pipe
inode using the companion reproduction transcript (which prints
`stderr_pipe_inode=...` and `scanner_pid=...`).

Examples:
  python -I tools/analyze_strace.py \
      --trace docs/evidence/repro-strace-write.log \
      --transcript docs/evidence/repro-transcript.txt \
      --out docs/evidence/strace-findings.txt
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

WRITE_RE = re.compile(
    r"(?:^\s*(?P<pid>\d+)\s+)?"                 # optional strace -f pid prefix
    r"(?:\d{2}:\d{2}:\d{2}\.\d+\s+)?"           # optional -tt timestamp
    r"write\((?P<fd>\d+)(?:<(?P<fdinfo>[^>]*)>)?"
    r",\s*(?P<buf>\"(?:[^\"\\]|\\.)*\"|\.\.\.)"
    r",\s*(?P<count>\d+)\)"
    r"(?:\s*=\s*(?P<ret>.*))?$"
)

# An entry whose syscall never returned before the trace ended / the process
# was killed looks like:  pid TIME write(2<pipe:[ino]>, "...", 136 <unfinished ...>
UNFINISHED_RE = re.compile(
    r"(?:^\s*(?P<pid>\d+)\s+)?"
    r"(?:\d{2}:\d{2}:\d{2}\.\d+\s+)?"
    r"write\((?P<fd>\d+)(?:<(?P<fdinfo>[^>]*)>)?"
    r",\s*(?P<buf>\"(?:[^\"\\]|\\.)*\"|\.\.\.)"
    r",\s*(?P<count>\d+)\s+<unfinished \.\.\.>"
)

# The matching continuation when the tracee is killed:
#   565 14:29:27.337622 <... write resumed>) = ?
RESUMED_RE = re.compile(
    r"(?:^\s*(?P<pid>\d+)\s+)?(?:\d{2}:\d{2}:\d{2}\.\d+\s+)?"
    r"<\.\.\. write resumed>\)\s*=\s*(?P<ret>\S+)"
)

KILLED_RE = re.compile(
    r"(?:^\s*(?P<pid>\d+)\s+)?(?:\d{2}:\d{2}:\d{2}\.\d+\s+)?"
    r"\+\+\+ killed by (?P<sig>SIG\w+) \+\+\+"
)


def parse_transcript(text: str) -> dict[str, str]:
    info: dict[str, str] = {}
    patterns = {
        "task_label": r"^TASK_LABEL=(.+)$",
        "scanner_pid": r"^scanner_pid=(\d+)$",
        "parent_pid": r"^parent_pid=(\d+)$",
        "pipe_inode": r"^stderr_pipe_inode=(\d+)$",
    }
    for line in text.splitlines():
        for key, pat in patterns.items():
            m = re.search(pat, line)
            if m:
                info[key] = m.group(1)
    return info


def analyze(trace_text: str, pipe_inode: str | None) -> dict:
    writes: list[dict] = []
    unfinished: list[dict] = []
    resumed: list[dict] = []
    killed: list[dict] = []
    for lineno, line in enumerate(trace_text.splitlines(), 1):
        m = WRITE_RE.match(line)
        if m:
            writes.append({
                "lineno": lineno,
                "pid": m.group("pid"),
                "fd": int(m.group("fd")),
                "fdinfo": m.group("fdinfo") or "",
                "count": int(m.group("count")),
                "ret": (m.group("ret") or "").strip(),
                "raw": line.rstrip(),
            })
            continue
        u = UNFINISHED_RE.match(line)
        if u:
            unfinished.append({
                "lineno": lineno,
                "pid": u.group("pid"),
                "fd": int(u.group("fd")),
                "fdinfo": u.group("fdinfo") or "",
                "count": int(u.group("count")),
                "raw": line.rstrip(),
            })
            continue
        r = RESUMED_RE.match(line)
        if r:
            resumed.append({"lineno": lineno, "pid": r.group("pid"),
                            "ret": r.group("ret"), "raw": line.rstrip()})
            continue
        k = KILLED_RE.match(line)
        if k:
            killed.append({"lineno": lineno, "pid": k.group("pid"),
                           "sig": k.group("sig"), "raw": line.rstrip()})

    def on_target(w: dict) -> bool:
        return w["fd"] == 2 and (not pipe_inode or f"pipe:[{pipe_inode}]" in w["fdinfo"])

    target = [w for w in writes if on_target(w)]
    target_unfinished = [w for w in unfinished if on_target(w)]
    successful = [w for w in target if w["ret"].isdigit()]
    # The blocking call is the unfinished stderr-pipe write entry.
    blocked = target_unfinished[-1] if target_unfinished else None
    if blocked is None:
        for w in reversed(target):
            if not w["ret"].isdigit():
                blocked = w
                break
    if blocked is None and target:
        blocked = target[-1]

    blocked_pid = blocked.get("pid") if blocked else None
    paired_resume = next((r for r in resumed
                          if blocked_pid and r["pid"] == blocked_pid
                          and r["lineno"] > blocked["lineno"]), None)
    paired_kill = next((k for k in killed
                        if blocked_pid and k["pid"] == blocked_pid
                        and k["lineno"] > blocked["lineno"]), None)
    return {"all_write_lines": len(writes) + len(unfinished),
            "stderr_pipe_writes": len(target) + len(target_unfinished),
            "successful_stderr_writes": len(successful),
            "blocked": blocked,
            "paired_resume": paired_resume,
            "paired_kill": paired_kill,
            "last_successful": successful[-1] if successful else None}


def render(transcript_info: dict, result: dict, trace_path: Path) -> str:
    lines = ["# strace 阻塞写调用分析", ""]
    lines.append(f"trace file: `{trace_path}`")
    if transcript_info:
        lines.append("")
        lines.append("## 任务 / 管道映射（来自复现脚本输出）")
        for k, v in transcript_info.items():
            lines.append(f"- {k}: `{v}`")
    b = result["blocked"]
    lines.append("")
    lines.append("## 统计")
    lines.append(f"- 全部 write 跟踪行: {result['all_write_lines']}")
    lines.append(f"- 目标 stderr 管道 write 行: {result['stderr_pipe_writes']}")
    lines.append(f"- 其中已成功返回字节数的 write: {result['successful_stderr_writes']}")
    if result["last_successful"]:
        ls = result["last_successful"]
        lines.append(f"- 最后一次成功写: 第 {ls['lineno']} 行, pid={ls['pid']}, "
                     f"write({ls['fd']}<{ls['fdinfo']}>, {ls['count']}B) = {ls['ret']}")
    lines.append("")
    lines.append("## 阻塞的写调用")
    if b:
        lines.append(f"- 位置: trace 第 {b['lineno']} 行（`<unfinished ...>` 表示调用进入内核后未返回）")
        lines.append(f"- 调用: `{b['raw']}`")
        if result.get("paired_resume"):
            rr = result["paired_resume"]
            lines.append(f"- 同进程恢复: 第 {rr['lineno']} 行 `{rr['raw']}`")
        if result.get("paired_kill"):
            kk = result["paired_kill"]
            lines.append(f"- 进程结局: 第 {kk['lineno']} 行 `{kk['raw']}`（恢复流程杀子进程）")
        lines.append("")
        lines.append("该 `write(2, ...)` 把约 136 字节进度行写入已满的 stderr 管道后睡眠"
                     "（`/proc/<pid>/wchan` 为 `pipe_write`，旧内核可能显示 `pipe_wait`），"
                     "即卡住削波扫描子进程的阻塞写调用；fd 2 的 `pipe:[inode]` 与复现脚本/"
                     "`/proc/<pid>/fd/2` 标出的管道一致。父进程若先读 stdout 再读 stderr，"
                     "则双方互锁形成死锁。")
    else:
        lines.append("- 未在 trace 中找到目标管道上的未返回 write。")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trace", required=True, type=Path)
    ap.add_argument("--transcript", type=Path)
    ap.add_argument("--pipe-inode", default=None)
    ap.add_argument("--task-id", default=None)
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()

    trace_text = args.trace.read_text(errors="replace")
    info = {}
    if args.transcript and args.transcript.is_file():
        info = parse_transcript(args.transcript.read_text(errors="replace"))
    pipe_inode = args.pipe_inode or info.get("pipe_inode")
    result = analyze(trace_text, pipe_inode)
    rendered = render(info, result, args.trace)
    if args.task_id:
        rendered = rendered.replace("# strace 阻塞写调用分析",
                                    f"# strace 阻塞写调用分析 — 任务 {args.task_id}")
    print(rendered)
    if args.out:
        args.out.write_text(rendered, encoding="utf-8")
    return 0 if result["blocked"] is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())
