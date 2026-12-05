#!/usr/bin/env python3
"""用量账本 → 负载画像 / 跑分 / 迭代建议。

数据源：`~/.ollama-token-gateway/logs/usage*.jsonl`（含轮转出来的历史分片）
  v1 记录：ts/date/time/api_key/model/tokens/elapsed_s/stream/client_ip
  v2 记录：额外有 route/upstream/status/hdr_s/ttft_s/task/scores/cache_*

为什么要这个脚本（2026-12-05）：
  网关过去只在内存里算分，账本只记 token —— 模型在真实流量下到底快不快、稳不稳、
  前缀缓存有没有真的省下时间，全部无从复盘。规格（model-spec/*.json）是离线基准，
  但它会随负载/显存压力/上游版本漂移；只有运行时账本能发现"离线跑分 50 t/s，
  实际只有 12 t/s"这类偏差。

用法：
  access-report.py                     # 最近 7 天，人读表格
  access-report.py --days 1            # 只看今天
  access-report.py --since 2026-12-01  # 指定起点
  access-report.py --model gpt-oss:20b # 单模型深看
  access-report.py --json out.json     # 机器可读（喂给自动调参/bandit）
  access-report.py --spec-dir ~/gateway-repo/model-spec   # 漂移比对

退出码：0 正常；2 没有任何数据。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import statistics
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

DEFAULT_LOG_DIR = Path(os.environ.get("TG_LOG_DIR",
                                      Path.home() / ".ollama-token-gateway" / "logs"))
DEFAULT_SPEC_DIR = Path.home() / "gateway-repo" / "model-spec"


def pct(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def load(log_dir: Path, since_ts: float, only_model: str | None):
    files = sorted(glob.glob(str(log_dir / "usage*.jsonl")))
    recs = []
    bad = 0
    for fp in files:
        try:
            with open(fp, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        r = json.loads(line)
                    except json.JSONDecodeError:
                        bad += 1
                        continue
                    if float(r.get("ts") or 0) < since_ts:
                        continue
                    if only_model and r.get("model") != only_model:
                        continue
                    recs.append(r)
        except OSError as e:
            print(f"⚠️  读不到 {fp}: {e}", file=sys.stderr)
    return files, recs, bad


def load_spec(spec_dir: Path) -> dict:
    """{真实模型名: {alias, ttft_ms, decode_tps, prefill_ms_per_token}}。"""
    out: dict[str, dict] = {}
    ms = spec_dir / "model-spec.json"
    lt = spec_dir / "latency.json"
    spec: dict = {}
    lat: dict = {}
    try:
        spec = json.load(open(ms, encoding="utf-8")).get("models") or {}
    except (OSError, json.JSONDecodeError):
        pass
    try:
        lat = json.load(open(lt, encoding="utf-8")).get("models") or {}
    except (OSError, json.JSONDecodeError):
        pass
    for alias, m in spec.items():
        mid = m.get("id") or alias
        o = out.setdefault(mid, {"alias": alias})
        sp = (m.get("speed") or {})
        if sp.get("decode_5k_tps"):
            o["decode_tps"] = float(sp["decode_5k_tps"])
        if sp.get("prefill_ms_per_token"):
            o["prefill_ms_per_token"] = float(sp["prefill_ms_per_token"])
        lm = lat.get(alias) or {}
        if lm.get("ttft_ms"):
            o["ttft_ms"] = float(lm["ttft_ms"])
    return out


def summarize(recs: list[dict], spec: dict, top: int) -> dict:
    by_model: dict[str, list[dict]] = defaultdict(list)
    by_task: dict[str, Counter] = defaultdict(Counter)
    status_c: Counter = Counter()
    switch_c: Counter = Counter()
    routes: Counter = Counter()
    for r in recs:
        by_model[r.get("model") or "?"].append(r)
        t = r.get("task")
        if t:
            by_task[t][r.get("model") or "?"] += 1
        st = r.get("status")
        status_c["n/a" if st is None else int(st)] += 1
        if r.get("switch_reason"):
            switch_c[r["switch_reason"]] += 1
        routes[r.get("route") or "v1"] += 1

    rows = []
    for model, rs in by_model.items():
        n = len(rs)
        ok = sum(1 for r in rs if (r.get("status") in (None, 200)))
        elapsed = [float(r.get("elapsed_s") or 0) for r in rs if r.get("elapsed_s")]
        hdr = [float(r["hdr_s"]) for r in rs if r.get("hdr_s")]
        ttft = [float(r["ttft_s"]) for r in rs if r.get("ttft_s")]
        dec = []
        eff = []
        for r in rs:
            e = float(r.get("elapsed_s") or 0)
            c = float(r.get("completion_tokens") or 0)
            t = float(r.get("total_tokens") or 0)
            pre = r.get("ttft_s") if r.get("ttft_s") else r.get("hdr_s")
            if c >= 5 and e > 0:
                # 端到端吞吐：任何记录都能算（含 prefill，偏低，作为跨版本可比口径）
                eff.append(t / e)
                # 纯 decode：只有 v2 的分段计时才能扣掉 prefill。
                # 老记录（无 hdr/ttft）用 elapsed 硬扣会把 prefill 算进生成时间，
                # 得到"flash 只有 11 t/s"这种假结论，所以这里宁可不给。
                if pre:
                    gen = e - float(pre)
                    if gen > 0.05:
                        dec.append(c / gen)
        cache_n = sum(1 for r in rs if (r.get("cache_hit_tokens") or 0) > 0)
        cache_tok = sum(int(r.get("cache_hit_tokens") or 0) for r in rs)
        cache_saved = sum(float(r.get("cache_saved_s") or 0) for r in rs)
        # 上游成本可见性（v2 新字段）：连接重试与推理重发的次数
        up_retries = sum(1 for r in rs if (r.get("up_attempts") or 1) > 1)
        resends = sum(1 for r in rs if r.get("reasoning_retry"))
        ptok = [int(r.get("prompt_tokens") or 0) for r in rs]
        ctok = [int(r.get("completion_tokens") or 0) for r in rs]
        rows.append({
            "model": model,
            "n": n,
            "ok_rate": round(ok / n, 4) if n else None,
            "elapsed_p50": round(pct(elapsed, 0.50), 2) if elapsed else None,
            "elapsed_p95": round(pct(elapsed, 0.95), 2) if elapsed else None,
            "hdr_p50": round(pct(hdr, 0.50), 3) if hdr else None,
            "hdr_p95": round(pct(hdr, 0.95), 3) if hdr else None,
            "ttft_p50": round(pct(ttft, 0.50), 3) if ttft else None,
            "decode_p50": round(pct(dec, 0.50), 1) if dec else None,
            "eff_p50": round(pct(eff, 0.50), 1) if eff else None,
            "has_timing": bool(hdr or ttft),
            "prompt_avg": round(statistics.fmean(ptok), 0) if ptok else None,
            "completion_avg": round(statistics.fmean(ctok), 1) if ctok else None,
            "cache_hit_rate": round(cache_n / n, 4) if n else None,
            "cache_hit_tokens": cache_tok,
            "cache_saved_s": round(cache_saved, 1),
            "up_retries": up_retries,
            "reasoning_resends": resends,
            "routes": dict(Counter(r.get("route") or "v1" for r in rs)),
            "spec": spec.get(model),
        })

    # 运行分：用真实流量给模型打分，口径与 auto 的 balanced 对齐。
    # 只用有分段计时的模型（decode 可信）；其余给 None，不参与排序误导。
    timed = [r for r in rows if r["has_timing"] and r["decode_p50"]]
    best_dec = max((r["decode_p50"] for r in timed), default=0)
    best_hdr = min((r["hdr_p50"] for r in timed if r["hdr_p50"]), default=None)
    for r in rows:
        if not (best_dec and r["decode_p50"] and r["hdr_p50"] and best_hdr):
            r["op_score"] = None
            continue
        ok = r["ok_rate"] or 0
        spd = min(1.0, r["decode_p50"] / best_dec)
        lat = min(1.0, best_hdr / r["hdr_p50"])
        cache = min(1.0, (r["cache_hit_rate"] or 0) / 0.5)
        r["op_score"] = round(0.40 * ok + 0.30 * spd + 0.20 * lat + 0.10 * cache, 4)

    rows.sort(key=lambda x: (-x["n"]))
    return {
        "n": len(recs),
        "models": rows[:top] if top else rows,
        "tasks": {k: dict(v.most_common(3)) for k, v in
                  sorted(by_task.items(), key=lambda kv: -sum(kv[1].values()))},
        "status": dict(status_c),
        "switch": dict(switch_c),
        "routes": dict(routes),
        "ts_range": (min((r.get("ts") or 0) for r in recs) if recs else 0,
                     max((r.get("ts") or 0) for r in recs) if recs else 0),
    }


def fmt(v, width, prec=None):
    if v is None:
        return f"{'—':>{width}}"
    if isinstance(v, float):
        return f"{v:>{width}.{prec if prec is not None else 2}f}"
    return f"{str(v):>{width}}"


def print_report(agg: dict, files: list[str], days: int | None) -> None:
    lo, hi = agg["ts_range"]
    span = (f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(lo))} → "
            f"{time.strftime('%m-%d %H:%M', time.localtime(hi))}") if agg["n"] else "—"
    print("=" * 108)
    print(f"  用量账本：{agg['n']} 条 | {span} | 文件 {len(files)} 个"
          f"{f' | 窗口 {days} 天' if days else ''}")
    print("=" * 108)
    if not agg["n"]:
        print("  （窗口内没有记录）")
        return

    head = (f"{'model':28s}{'n':>7s}{'ok%':>6s}{'hdr50':>8s}{'ttft50':>8s}"
            f"{'dec/s':>8s}{'eff/s':>8s}{'p95':>7s}{'prompt':>7s}{'out':>7s}"
            f"{'cache%':>7s}{'op':>7s}")
    print(head)
    print("-" * 108)
    for r in agg["models"]:
        ok = f"{(r['ok_rate'] or 0) * 100:.1f}"
        print(f"{r['model'][:27]:28s}{r['n']:>7d}{ok:>6s}"
              f"{fmt(r['hdr_p50'], 8, 3)}{fmt(r['ttft_p50'], 8, 3)}"
              f"{fmt(r['decode_p50'], 8, 1)}{fmt(r['eff_p50'], 8, 1)}"
              f"{fmt(r['elapsed_p95'], 7, 1)}"
              f"{fmt(r['prompt_avg'], 7, 0)}{fmt(r['completion_avg'], 7, 1)}"
              f"{fmt((r['cache_hit_rate'] or 0) * 100, 7, 1)}{fmt(r['op_score'], 7, 3)}")
    if not any(r["has_timing"] for r in agg["models"]):
        print("\n注：窗口内没有 v2 记录（无 hdr/ttft 分段计时）→ dec/s、op 无法计算，"
              "只能用 eff/s（总 token/总耗时，含 prefill）。")

    print(f"\n路由：{agg['routes']}")
    if agg["switch"]:
        print(f"auto 降级：{agg['switch']}")
    _ret = [(r["model"], r["up_retries"], r["reasoning_resends"])
            for r in agg["models"] if r.get("up_retries") or r.get("reasoning_resends")]
    if _ret:
        print("上游成本标记：")
        for m, ur, rs_ in _ret:
            parts = []
            if ur:
                parts.append(f"连接重试×{ur}")
            if rs_:
                parts.append(f"推理重发×{rs_}")
            print(f"  {m[:28]:29s} {'，'.join(parts)}")
    print(f"状态码：{agg['status']}")
    if agg["tasks"]:
        print("\n任务族 → 主选模型（auto 决策里的任务族）")
        for t, ms in agg["tasks"].items():
            print(f"  {t:12s} {'  '.join(f'{k}×{v}' for k, v in ms.items())}")

    # ---- 漂移：实测 vs 离线规格 ----
    drift = [r for r in agg["models"] if r.get("spec")]
    if drift:
        print("\n漂移检查（实测 vs model-spec 离线基准，>30% 标 ⚠️）")
        for r in drift:
            sp = r["spec"]
            line = f"  {r['model'][:28]:29s}"
            flags = []
            if r.get("hdr_p50") and sp.get("ttft_ms"):
                ratio = r["hdr_p50"] * 1000 / sp["ttft_ms"]
                line += (f" hdr {r['hdr_p50']*1000:.0f}ms"
                         f" vs 基准 {sp['ttft_ms']:.0f}ms ({ratio:.2f}×)")
                if ratio > 1.3:
                    flags.append("首响变慢")
            if r.get("decode_p50") and sp.get("decode_tps"):
                ratio = r["decode_p50"] / sp["decode_tps"]
                line += f" | decode {r['decode_p50']:.1f} vs {sp['decode_tps']:.1f} t/s ({ratio:.2f}×)"
                if ratio < 0.7:
                    flags.append("生成变慢")
            print(line + ("  ⚠️ " + "/".join(flags) if flags else "  ✅"))

    # ---- 迭代建议 ----
    print("\n迭代建议（按优先级）")
    tips = []
    for r in agg["models"]:
        if r["n"] < 5:
            continue
        if (r["ok_rate"] or 0) < 0.9:
            tips.append(f"🔴 {r['model']}：成功率 {(r['ok_rate'] or 0)*100:.0f}%"
                        f"（{r['n']} 次）→ 复核上游加载/上下文上限，考虑移出 auto 池")
        if r.get("elapsed_p95") and r["elapsed_p95"] > 60 and (r["completion_avg"] or 0) < 400:
            tips.append(f"🟡 {r['model']}：p95 {r['elapsed_p95']:.0f}s 但平均只出 "
                        f"{r['completion_avg']:.0f} token → 疑似思考链烧预算或 KV 过大")
        if r.get("cache_hit_rate") and r["cache_hit_rate"] > 0.3:
            tips.append(f"🟢 {r['model']}：前缀命中 {r['cache_hit_rate']*100:.0f}%"
                        f"，累计省 {r['cache_saved_s']:.0f}s → 粘性策略有效，可放宽"
                        f" STICKY_EXTRA_S")
        if r.get("spec") and r.get("decode_p50") and r["spec"].get("decode_tps"):
            if r["decode_p50"] < r["spec"]["decode_tps"] * 0.6:
                tips.append(f"🟡 {r['model']}：实测 {r['decode_p50']:.1f} t/s 仅为基准 "
                            f"{r['spec']['decode_tps']:.1f} 的 "
                            f"{r['decode_p50']/r['spec']['decode_tps']*100:.0f}% → "
                            f"建议重跑 bench_speed 或下调 auto_weights.speed")
    # 只对 v2 记录判定"从未被 auto 选中"：v1 记录没有 route 字段（归为 "v1"），会误报
    for r in agg["models"]:
        if r["n"] > 20 and r["routes"].get("auto", 0) == 0 and r["routes"].get("explicit", 0) > 0:
            tips.append(f"🟢 {r['model']}：只被显式点名、从未被 auto 选中 → 检查是否该留在 auto 池")
    if not tips:
        tips.append("（窗口内数据不足以给建议：样本 <5 或全部正常）")
    for t in tips:
        print("  " + t)


def main() -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--log-dir", default=str(DEFAULT_LOG_DIR))
    ap.add_argument("--spec-dir", default=str(DEFAULT_SPEC_DIR))
    ap.add_argument("--days", type=float, default=7.0)
    ap.add_argument("--since", default=None, help="YYYY-MM-DD")
    ap.add_argument("--model", default=None)
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--json", default=None, help="把聚合结果写到该文件")
    a = ap.parse_args()

    if a.since:
        since_ts = time.mktime(time.strptime(a.since, "%Y-%m-%d"))
        days = None
    else:
        since_ts = time.time() - a.days * 86400
        days = a.days

    log_dir = Path(a.log_dir).expanduser()
    files, recs, bad = load(log_dir, since_ts, a.model)
    if bad:
        print(f"⚠️  跳过 {bad} 行坏记录", file=sys.stderr)

    spec = load_spec(Path(a.spec_dir).expanduser()) if Path(a.spec_dir).expanduser().exists() else {}
    agg = summarize(recs, spec, a.top)
    print_report(agg, files, days)

    if a.json:
        out = Path(a.json).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        payload = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                   "window_days": days, "files": [os.path.basename(f) for f in files], **agg}
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\n已写出 {out}")

    return 0 if agg["n"] else 2


if __name__ == "__main__":
    sys.exit(main())
