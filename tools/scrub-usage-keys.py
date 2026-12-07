#!/usr/bin/env python3
"""把用量账本里的明文 API key 就地脱敏（历史清洗）。

为什么需要：2026-08 起的 15.7 万行账本把 `sk-ollama-<32hex>` 原样写盘，日志被
分享、打包、上传就跟着泄露一把能直接调用网关的钥匙。网关代码已改成写 `_key_id`
（前 12 位 + 6 位哈希），但历史行还在。

为什么用 os.replace 而不是原地截断：网关每条记录 `open(path,'a')` 重新打开文件，
os.replace 之后下一条就写进新 inode，不存在"写入方还拿着旧 fd"的问题；反过来
原地 truncate+write 会在写入方并发追加时留下空洞。

用法：
  python3 tools/scrub-usage-keys.py --dry-run
  python3 tools/scrub-usage-keys.py
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import time

BASE = pathlib.Path(os.path.expanduser("~/.ollama-token-gateway"))
LOGS = BASE / "logs"


def key_id(api_key: str) -> str:
    s = (api_key or "").strip()
    if not s:
        return "anon"
    if "…" in s:
        return s
    h = hashlib.sha256(s.encode()).hexdigest()[:6]
    return (s[:12] if len(s) > 12 else s[:4]) + "…" + h


def scrub_file(p: pathlib.Path, dry: bool) -> tuple:
    changed = kept = bad = 0
    tmp = p.with_suffix(p.suffix + ".scrub-tmp")
    out = None if dry else open(tmp, "w", encoding="utf-8")
    try:
        with open(p, "r", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    bad += 1
                    continue
                k = r.get("api_key")
                if isinstance(k, str):
                    nk = key_id(k)
                    if nk != k:
                        r["api_key"] = nk
                        changed += 1
                if out:
                    out.write(json.dumps(r, ensure_ascii=False) + "\n")
                kept += 1
    finally:
        if out:
            out.close()
    if not dry:
        # 原子替换：网关每条记录都重新 open，替换后自然写新 inode
        os.replace(tmp, p)
    return changed, kept, bad


def load_keys() -> list:
    try:
        cfg = json.loads((BASE / "config.json").read_text())
    except (OSError, ValueError):
        return []
    return [k for k in (cfg.get("keys") or {}) if isinstance(k, str) and len(k) > 20]


def scrub_text(p: pathlib.Path, keys: list, dry: bool) -> int:
    """非 JSON 日志（网关 stdout 的 `Key:sk-...`）按整串替换。"""
    if not p.exists():
        return 0
    b = p.read_bytes()
    hit = 0
    for k in keys:
        n = b.count(k.encode())
        if n:
            hit += n
            b = b.replace(k.encode(), key_id(k).encode())
    if hit and not dry:
        with open(p, "r+b") as f:      # 保持 inode：写入方（launchd）还持有它
            f.write(b)
            f.truncate()
    return hit


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--extra", action="append", default=[],
                    help="额外需要按整串脱敏的文本日志（可重复）")
    a = ap.parse_args()
    files = sorted(LOGS.glob("usage*.jsonl"))
    if not files:
        print("没有 usage*.jsonl")
    for p in files:
        before = p.stat().st_size
        changed, kept, bad = scrub_file(p, a.dry_run)
        after = p.stat().st_size
        tag = "（dry-run 未写盘）" if a.dry_run else ""
        print("%-32s %7.1f→%7.1f MiB  脱敏 %d / %d 行  坏行 %d %s"
              % (p.name, before / 2 ** 20, after / 2 ** 20, changed, kept, bad, tag))
    keys = load_keys()
    for raw in a.extra:
        p = pathlib.Path(os.path.expanduser(raw))
        hit = scrub_text(p, keys, a.dry_run)
        print("%-32s 整串脱敏 %d 处 %s" % (p.name, hit,
                                          "（dry-run）" if a.dry_run else ""))
    if not a.dry_run:
        print("完成 %s" % time.strftime("%Y-%m-%d %H:%M:%S"))


if __name__ == "__main__":
    main()
