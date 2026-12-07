#!/usr/bin/env python3
"""按大小轮转网关相关日志（copytruncate，不打断写入方）。

为什么不用 mv：`mv` 之后写入方还持有旧 inode 的 fd，日志会写进"已删除"的文件里，
du 看不到、tail 也看不到，等于静默丢日志；重启后端才恢复，代价太大。
copytruncate 先复制副本再清零原文件——要求写入方以 O_APPEND 打开（shell 的 `>>`
重定向和 launchd 的 StandardOutPath 都是），否则会留下一个稀疏洞。

用法：
  python3 tools/rotate-logs.py --dry-run
  python3 tools/rotate-logs.py
  python3 tools/rotate-logs.py --max-mb 50 --keep 2
"""
from __future__ import annotations

import argparse
import gzip
import os
import pathlib
import shutil
import time

LOG_DIR = pathlib.Path(os.path.expanduser("~/.ollama-token-gateway/logs"))

# 只轮转会无限增长的追加型日志。usage.jsonl 由网关自己按 64MiB 轮转，这里不重复处理。
TARGETS = (
    "ollama-lane.log",
    "ollama-main.log",
    "supervisor.log",
    "supervisor.out",
    "ensure-supervisor.log",
    "maintain-restart.log",
)


def mib(p: pathlib.Path) -> float:
    try:
        return p.stat().st_size / 2 ** 20
    except FileNotFoundError:
        return 0.0


def rotate(p: pathlib.Path, keep: int, dry: bool) -> dict:
    """copy → gzip → truncate，并滚动已有 .gz 副本。"""
    if keep < 1:
        keep = 1
    # 先滚动历史副本：app.log.2.gz → 删除，.1.gz → .2.gz
    for i in range(keep, 0, -1):
        src = p.with_name(f"{p.name}.{i}.gz")
        if not src.exists():
            continue
        if i >= keep:
            if not dry:
                src.unlink()
        else:
            dst = p.with_name(f"{p.name}.{i + 1}.gz")
            if not dry:
                if dst.exists():
                    dst.unlink()
                src.rename(dst)

    stamp = time.strftime("%Y%m%d-%H%M%S")
    gz = p.with_name(f"{p.name}.1.gz")
    before = mib(p)
    if dry:
        return {"file": p.name, "mib_before": round(before, 1), "action": "would rotate"}
    tmp = p.with_name(f".{p.name}.rotating-{stamp}")
    shutil.copyfile(p, tmp)
    with open(tmp, "rb") as fi, gzip.open(gz, "wb", compresslevel=6) as fo:
        shutil.copyfileobj(fi, fo, 1 << 20)
    tmp.unlink()
    # 清零：写入方是 O_APPEND，下一次写会从 0 开始，不会留洞。
    with open(p, "wb"):
        pass
    return {"file": p.name, "mib_before": round(before, 1),
            "mib_after": round(mib(p), 3), "gz": gz.name,
            "gz_mib": round(mib(gz), 1)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-mb", type=float, default=40.0,
                    help="单文件超过这个大小才轮转（默认 40 MiB）")
    ap.add_argument("--keep", type=int, default=2, help="保留几份 .gz 历史（默认 2）")
    ap.add_argument("--stale-h", type=float, default=24.0,
                    help="超过这么多小时没写入、且超过阈值的文件，视为死日志直接压缩（默认 24h）")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    now = time.time()
    done, skipped = [], []
    for name in TARGETS:
        p = LOG_DIR / name
        if not p.exists():
            continue
        size = mib(p)
        if size < a.max_mb:
            skipped.append({"file": name, "mib": round(size, 1)})
            continue
        age_h = (now - p.stat().st_mtime) / 3600
        # 死日志（长时间没人写）直接压缩归档，不需要保留活文件语义
        if age_h >= a.stale_h:
            gz = p.with_name(f"{name}.{time.strftime('%Y%m%d-%H%M%S')}.gz")
            if not a.dry_run:
                with open(p, "rb") as fi, gzip.open(gz, "wb", compresslevel=6) as fo:
                    shutil.copyfileobj(fi, fo, 1 << 20)
                p.unlink()
            done.append({"file": name, "mib_before": round(size, 1),
                         "action": "archived-stale", "age_h": round(age_h, 1),
                         "gz": gz.name})
            continue
        done.append(rotate(p, a.keep, a.dry_run))

    for d in done:
        if d.get("age_h") is not None:
            print("archive %-22s %6.1f MiB  静默 %5.1f h  → %s"
                  % (d["file"], d["mib_before"], d["age_h"], d["gz"]))
        elif d.get("action"):
            print("plan    %-22s %6.1f MiB（dry-run，未改动）" % (d["file"], d["mib_before"]))
        else:
            print("rotate  %-22s %6.1f MiB → %5.3f MiB  副本 %s (%.1f MiB)"
                  % (d["file"], d["mib_before"], d["mib_after"], d["gz"], d["gz_mib"]))
    for s in skipped:
        print("skip    %-22s %6.1f MiB（未达阈值 %.0f）" % (s["file"], s["mib"], a.max_mb))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
