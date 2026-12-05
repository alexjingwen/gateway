#!/usr/bin/env python3
"""RAP 式可路由性审计（Routeability Before Routing, arXiv:2611.34825）。

背景（2026-12-05 精读结论）：RAP 论文实证发现，通用路由增强在多数基准上
打不过单一最佳模型——路由有收益的前提是"不同模型确实在不同请求上互有胜负"。
在给 token-gateway 的 auto 路由上线 bandit 之前，必须先回答：
  1. 每类 task 下，候选模型池是否真的存在分数差异（可区分性）？
  2. 是否存在一模型全赢（tied-best / dominant）导致路由无收益？

数据源与 access-report.py 相同：~/.ollama-token-gateway/logs/usage*.jsonl
的 v2 记录（有 task + scores 字段）。

用法：
  routability-audit.py                 # 全量审计，人读表格
  routability-audit.py --eps 0.05     # tied-best 判定容差
  routability-audit.py --json out.json

退出码：0 可审计；2 数据不足（v2 记录 < 10 或 task 类 < 1）。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

DEFAULT_LOG_DIR = Path(os.environ.get(
    "TG_LOG_DIR", Path.home() / ".ollama-token-gateway" / "logs"))


def load(log_dir: Path) -> list[dict]:
    recs = []
    for fp in sorted(glob.glob(str(log_dir / "usage*.jsonl"))):
        try:
            with open(fp, encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if r.get("task") and isinstance(r.get("scores"), dict):
                        recs.append(r)
        except OSError:
            continue
    return recs


def audit(recs: list[dict], eps: float, min_n: int) -> dict:
    # (task, model) → quality 分数列表
    cell: dict[tuple[str, str], list[float]] = defaultdict(list)
    for r in recs:
        q = r["scores"].get("quality")
        if q is None:
            continue
        cell[(r["task"], r["model"])].append(float(q))

    tasks = sorted({t for t, _ in cell})
    result: dict = {"eps": eps, "min_n": min_n, "tasks": {}, "verdict": None}
    total_pairs = 0
    routable_pairs = 0

    for task in tasks:
        models = {m for tt, m in cell if tt == task}
        stats = {}
        for m in sorted(models):
            v = cell[(task, m)]
            n = len(v)
            stats[m] = {
                "n": n,
                "mean_q": round(sum(v) / n, 4),
                "min_q": round(min(v), 4),
                "max_q": round(max(v), 4),
            }
        # tied-best 分析：与最佳均值差 ≤ eps 的模型集合（n ≥ min_n 才参评）
        eligible = {m: s for m, s in stats.items() if s["n"] >= min_n}
        if eligible:
            best_m = max(eligible, key=lambda m: eligible[m]["mean_q"])
            best_q = eligible[best_m]["mean_q"]
            tied = [m for m, s in eligible.items()
                    if best_q - s["mean_q"] <= eps]
        else:
            best_m, tied = None, []
        # 主导模型占比：最大 arm 的样本数 / 该 task 总样本数（越接近 1 越不可路由）
        _total = sum(len(cell[(task, m)]) for m in models)
        _dom = max(models, key=lambda m: len(cell[(task, m)]))
        dominant_share = len(cell[(task, _dom)]) / max(1, _total)
        # 可路由性：≥2 个合格模型且都不是全赢（即差异真实存在）
        n_elig = len(eligible)
        pair_routable = n_elig >= 2 and len(tied) < n_elig and best_m is not None
        total_pairs += 1
        routable_pairs += int(pair_routable)
        result["tasks"][task] = {
            "models": stats, "best": best_m, "tied_best": tied,
            "eligible": len(eligible), "routable": pair_routable,
            "dominant_share": round(dominant_share, 4),
        }

    # 总体裁定（RAP 口径：路由收益必须先证明可路由）
    if total_pairs == 0:
        result["verdict"] = "NO_DATA"
    elif routable_pairs == 0:
        result["verdict"] = ("NOT_ROUTABLE：所有 task 类都呈单模型主导/tied-best，"
                             "bandit 上线无收益预期——维持现状或先扩充候选池差异")
    elif routable_pairs < total_pairs:
        result["verdict"] = (f"PARTIALLY_ROUTABLE：{routable_pairs}/{total_pairs} "
                             "类 task 存在可利用差异——bandit 仅对可路由 task 类启用")
    else:
        result["verdict"] = "ROUTABLE：全 task 类均有可利用的模型差异，可推进 bandit 接线"
    result["routable_pairs"] = routable_pairs
    result["total_pairs"] = total_pairs
    return result


def print_report(res: dict) -> None:
    print(f"== RAP 可路由性审计（eps={res['eps']}，min_n={res['min_n']}）==\n")
    for task, info in res["tasks"].items():
        print(f"[{task}]  最佳: {info['best']}  tied-best: {info['tied_best']}  "
              f"可路由: {'✅' if info['routable'] else '❌'}")
        for m, s in sorted(info["models"].items(), key=lambda kv: -kv[1]["mean_q"]):
            flag = " ✅合格" if s["n"] >= res["min_n"] else " ⚠️样本不足"
            print(f"    {m:<24} n={s['n']:>4}  meanQ={s['mean_q']:.4f}  "
                  f"范围[{s['min_q']:.3f}, {s['max_q']:.3f}]{flag}")
        print()
    print(f"裁定：{res['verdict']}")


def main() -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--log-dir", default=str(DEFAULT_LOG_DIR))
    ap.add_argument("--eps", type=float, default=0.05,
                    help="tied-best 均值差容差")
    ap.add_argument("--min-n", type=int, default=5,
                    help="模型参与评比的最低样本数")
    ap.add_argument("--json", default=None)
    args = ap.parse_args()

    recs = load(Path(args.log_dir))
    if len(recs) < 10:
        print(f"v2 记录仅 {len(recs)} 条（<10），数据不足，退出码 2", file=sys.stderr)
        return 2
    res = audit(recs, args.eps, args.min_n)
    if args.json:
        Path(args.json).write_text(json.dumps(res, ensure_ascii=False, indent=2))
        print(f"JSON → {args.json}")
    print_report(res)
    return 0


if __name__ == "__main__":
    sys.exit(main())
