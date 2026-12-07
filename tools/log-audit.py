#!/usr/bin/env python3
"""日志体检：从 usage.jsonl + 各后端日志里找出"可优化点"，输出机器可读的结论。

设计原则：
  · 只读，不改任何状态；
  · 每个结论都带数字（比例/中位数），不输出"看起来慢"这种判断；
  · 已知的三个测量缺陷（TTFT 8KB 粒度、非流式无 TTFT、score 归一化）单独成节，
    因为它们会污染其它所有关于"快慢"的结论。

用法：
  python3 tools/log-audit.py                # 默认看全部 v2 记录
  python3 tools/log-audit.py --days 3       # 只看最近 3 天
  python3 tools/log-audit.py --json         # 只输出 JSON（给别的脚本用）
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import pathlib
import statistics
import sys
import time

BASE = pathlib.Path(os.path.expanduser("~/.ollama-token-gateway"))
USAGE = BASE / "logs" / "usage.jsonl"
LOGS = BASE / "logs"

# 8KB：http.client 的 resp.read(8192) 会阻塞到凑满 8KB 或 EOF，
# 所以响应体小于 8KB 时"首块时刻"= 响应结束时刻，TTFT 必然等于总时长。
READ_CHUNK = 8192
# 中文/混合文本约 3 字节/token，8KB ≈ 2700 token。
TTFT_UNMEASURABLE_CT = 2700


def load(days: int | None):
    rows = []
    bad = 0
    cutoff = None
    if days:
        cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400))
    with open(USAGE, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                r = json.loads(line)
            except Exception:
                bad += 1
                continue
            if r.get("v") != 2:
                continue
            if cutoff and (r.get("date") or "") < cutoff:
                continue
            rows.append(r)
    return rows, bad


def pct(n, d):
    return 0.0 if not d else 100.0 * n / d


def med(v):
    return round(statistics.median(v), 1) if v else None


def size_bucket(pt: int) -> str:
    if pt < 1024:
        return "<1k"
    if pt < 8192:
        return "1-8k"
    if pt < 32768:
        return "8-32k"
    return ">32k"


def sec_volume(rows):
    by_date = collections.Counter(r.get("date") for r in rows)
    return {
        "records": len(rows),
        "days": len(by_date),
        "span": [min(by_date) if by_date else None, max(by_date) if by_date else None],
        "per_day": dict(sorted(by_date.items())[-7:]),
        "stream_ratio_pct": round(pct(sum(1 for r in rows if r.get("stream")), len(rows)), 1),
    }


def sec_errors(rows):
    err = [r for r in rows if (r.get("status") or 200) >= 400]
    return {
        "errors": len(err),
        "by_status": dict(collections.Counter(r.get("status") for r in err)),
        "samples": [{k: r.get(k) for k in ("date", "time", "model", "status")} for r in err[:5]],
    }


def sec_routing(rows):
    auto = [r for r in rows if r.get("route") == "auto"]
    out = {"auto_n": len(auto), "task": {}, "model": {}, "by_size": {}}
    if not auto:
        return out
    out["task"] = dict(collections.Counter(r.get("task") for r in auto).most_common())
    out["model"] = dict(collections.Counter(r.get("model") for r in auto).most_common())
    cross = collections.defaultdict(collections.Counter)
    for r in auto:
        cross[size_bucket(r.get("prompt_tokens") or 0)][r.get("model")] += 1
    out["by_size"] = {k: dict(v) for k, v in cross.items()}

    # 每个候选池里有没有"从不被选中"的模型
    cands = collections.Counter()
    picked = collections.Counter()
    for r in auto:
        picked[r.get("model")] += 1
        cands["_pool_observed"] += 1
    out["dead_models"] = [m for m in out["model"] if picked[m] == 0]
    return out


def _auto_weights() -> dict:
    """读网关实际生效的权重（config 优先，取不到就返回空——不猜默认值）。"""
    try:
        cfg = json.loads((BASE / "config.json").read_text())
    except (OSError, ValueError):
        return {}
    g = cfg.get("global") or {}
    return dict(g.get("auto_weights") or {})


def sec_scores(rows):
    auto = [r for r in rows if r.get("scores")]
    if not auto:
        return {}
    dims = collections.defaultdict(list)
    for r in auto:
        for k, v in (r["scores"] or {}).items():
            if isinstance(v, (int, float)):
                dims[k].append(v)
    constant = {}
    for k, v in dims.items():
        if len(v) >= 5 and max(v) - min(v) < 1e-6:
            constant[k] = round(v[0], 3)
    zero_share = {k: round(pct(sum(1 for x in v if x < 0.02), len(v)), 1)
                  for k, v in dims.items()}
    # 总分按任务族分开——跨族不可比，混在一起算均值毫无意义
    by_task = {}
    for t in set(r.get("task") for r in auto):
        v = [r.get("score_total") or 0 for r in auto if r.get("task") == t]
        if v:
            by_task[t] = {"n": len(v), "median": med(v), "max": round(max(v), 3)}
    return {
        "dims": {k: {"n": len(v), "median": med(v), "min": round(min(v), 3),
                     "max": round(max(v), 3), "zero_pct": zero_share[k]}
                 for k, v in dims.items()},
        "constant_dims": constant,
        "weights": _auto_weights(),
        "score_total_by_task": by_task,
    }


def sec_ttft(rows):
    """TTFT 可测性：区分"非流式"和"响应体<8KB"两种必然测不到的情况。"""
    usable, blocked_nostream, blocked_small, unknown = 0, 0, 0, 0
    for r in rows:
        el, tt = r.get("elapsed_s"), r.get("ttft_s")
        if el is None or tt is None:
            unknown += 1
            continue
        measurable = (el - tt) >= 0.05
        if measurable:
            usable += 1
        elif not r.get("stream"):
            blocked_nostream += 1
        elif (r.get("completion_tokens") or 0) < TTFT_UNMEASURABLE_CT:
            blocked_small += 1
        else:
            unknown += 1
    n = max(1, len(rows))
    return {
        "usable_n": usable,
        "usable_pct": round(pct(usable, n), 1),
        "no_ttft_because_nonstream": blocked_nostream,
        "no_ttft_because_body_under_8kb": blocked_small,
        "no_ttft_other": unknown,
        "note": "resp.read(8192) 阻塞到满 8KB 或 EOF；非流式请求体本身只有一个块",
    }


def sec_cache_lockin(rows):
    """>=32k 的长上下文请求是否被"缓存暖"的同一个模型长期垄断。"""
    big = [r for r in rows if (r.get("prompt_tokens") or 0) >= 32768]
    if not big:
        return {}
    by_model = collections.Counter(r.get("model") for r in big)
    hit = sum(1 for r in big if (r.get("cache_hit_tokens") or 0) > 0)
    cache_scores = [((r.get("scores") or {}).get("cache") or 0) for r in big]
    return {
        "n_ge_32k": len(big),
        "model_share": dict(by_model.most_common()),
        "cache_hit_pct": round(pct(hit, len(big)), 1),
        "cache_score_median": med(cache_scores),
        "latency_zero_pct": round(pct(sum(1 for r in big
                                           if ((r.get("scores") or {}).get("latency") or 0) < 0.02),
                                       len(big)), 1),
    }


def sec_logs():
    files = []
    total = 0
    for p in sorted(LOGS.glob("*")):
        if not p.is_file():
            continue
        st = p.stat()
        total += st.st_size
        files.append({
            "name": p.name,
            "mib": round(st.st_size / 2 ** 20, 1),
            "age_h": round((time.time() - st.st_mtime) / 3600, 1),
        })
    files.sort(key=lambda x: -x["mib"])
    spam = {}
    lane = LOGS / "ollama-lane.log"
    if lane.exists():
        n = hc = ver = 0
        with open(lane, "r", errors="replace") as f:
            for line in f:
                n += 1
                if 'GET      "/health"' in line:
                    hc += 1
                elif 'GET      "/api/version"' in line:
                    ver += 1
        spam = {"lines": n, "health_404": hc, "api_version": ver,
                "heartbeat_pct": round(pct(hc + ver, n), 1)}
    stale = [f for f in files if f["age_h"] > 24 and f["mib"] > 10]
    # 轮转是否真的接上了：以前这里硬编码 False，于是明明 maintain-gateway.sh 已经
    # 每次维护调用 rotate-logs.py，报告仍年年写"未配置"——误报比不报更糟。
    maint_candidates = [
        BASE / "maintain-gateway.sh",
        pathlib.Path.home() / "Library/Application Support/TRAE SOLO CN/ModularData/"
        "ai-agent/work-mode-projects/6a6e89c7d72e5be37140c8ad/maintain-gateway.sh",
    ]
    rot_script = BASE / "tools" / "rotate-logs.py"
    wired = False
    for m in maint_candidates:
        if not m.exists():
            continue
        try:
            if "rotate-logs" in m.read_text(errors="replace"):
                wired = True
                break
        except OSError:
            continue
    archived = len(list(LOGS.glob("*.log.1"))) + len(list(LOGS.glob("*log*.gz")))
    return {"total_mib": round(total / 2 ** 20, 1), "top": files[:6],
            "lane_log_heartbeat": spam, "stale_big": stale,
            "rotate_configured": bool(wired and rot_script.exists()),
            "rotate_wired": wired, "rotate_script": rot_script.exists(),
            "archived": archived}


def sec_keys():
    """账本里有没有明文 API key（日志一被分享就等于交出调用权）。"""
    p = LOGS / "usage.jsonl"
    if not p.exists():
        return {}
    raw = masked = n = 0
    with open(p, "r", errors="replace") as f:
        for line in f:
            if '"api_key"' not in line:
                continue
            n += 1
            # 先判脱敏：脱敏后仍以 `sk-` 开头（sk-ollama-b2…4feb6e），
            # 只看前缀会把脱敏行又数成明文——误报一次就可能被当成"没修好"。
            if "…" in line:
                masked += 1
            elif '"api_key": "sk-' in line:
                raw += 1
    return {"size_mib": round(p.stat().st_size / 2 ** 20, 1), "lines": n,
            "raw": raw, "masked": masked}


def sec_resident(rows):
    """驻留：有多少请求把时间花在"等权重读进内存"上，以及它落在哪些模型。

    冷加载是一次性固定成本，但它藏在 elapsed 里的样子和"模型慢"完全一样，
    不单独统计就只能靠猜。字段来自 _auto_decision 的解析（resident / load_s）。
    """
    auto = [r for r in rows if r.get("route") == "auto"]
    if not auto:
        return {}
    cold = [r for r in auto if (r.get("load_s") or 0) > 0]
    by_model = collections.Counter(r.get("model") for r in cold)
    load_sum = sum(r.get("load_s") or 0 for r in cold)
    elapsed_cold = sum(r.get("elapsed_s") or 0 for r in cold)
    return {
        "auto_n": len(auto),
        "cold_n": len(cold),
        "cold_pct": round(pct(len(cold), len(auto)), 1),
        "load_s_total": round(load_sum, 1),
        "load_s_median": med([r.get("load_s") for r in cold]) if cold else 0,
        "elapsed_share_pct": round(pct(elapsed_cold, sum(r.get("elapsed_s") or 0
                                                          for r in auto)), 1),
        "by_model": dict(by_model.most_common()),
        "note": "cold 请求的 load_s 累加即这批请求为加载权重多等的秒数；"
                "常驻泳道恒为 hot，出现 cold 说明命中的是 Ollama 侧被换出的模型",
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=None)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    rows, bad = load(a.days)
    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "window_days": a.days,
        "parse_bad": bad,
        "volume": sec_volume(rows),
        "errors": sec_errors(rows),
        "routing": sec_routing(rows),
        "scores": sec_scores(rows),
        "ttft": sec_ttft(rows),
        "resident": sec_resident(rows),
        "long_context": sec_cache_lockin(rows),
        "logs": sec_logs(),
        "keys": sec_keys(),
    }
    if a.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    v, e, r, s, t, lc, lg = (report["volume"], report["errors"], report["routing"],
                             report["scores"], report["ttft"], report["long_context"],
                             report["logs"])
    rs = report["resident"]
    print("=" * 74)
    print("日志体检  %s   窗口=%s 天  记录=%d" % (report["generated_at"],
                                              report["window_days"] or "全量", v["records"]))
    print("=" * 74)
    print("\n[1] 体量")
    print("  日记录: %s" % v["per_day"])
    print("  流式请求占比: %.1f%%  （非流式无法测 TTFT）" % v["stream_ratio_pct"])
    print("  解析失败行: %d" % report["parse_bad"])

    print("\n[2] 错误")
    print("  4xx/5xx: %d  %s" % (e["errors"], e["by_status"] or ""))

    print("\n[3] 自动路由")
    print("  auto 请求: %d" % r.get("auto_n", 0))
    print("  任务族: %s" % r.get("task"))
    print("  命中模型: %s" % r.get("model"))
    for k in ("<1k", "1-8k", "8-32k", ">32k"):
        if k in r.get("by_size", {}):
            print("    %-6s %s" % (k, r["by_size"][k]))

    print("\n[4] 打分维度")
    w = s.get("weights") or {}
    for k, d in s.get("dims", {}).items():
        wt = w.get(k)
        if wt == 0:
            flag = "  <== 权重 0（不参与综合分）"
        elif k in s.get("constant_dims", {}):
            flag = "  <== 池内恒定（已从分母剔除）"
        else:
            flag = ""
        print("  %-9s med=%-5s min=%-5s max=%-5s 近零=%4.1f%%%s"
              % (k, d["median"], d["min"], d["max"], d["zero_pct"], flag))
    print("  总分按任务族（跨族不可比）:")
    for k, d in s.get("score_total_by_task", {}).items():
        print("    %-11s n=%-4d med=%-6s max=%s" % (k, d["n"], d["median"], d["max"]))

    print("\n[5] TTFT 可测性")
    print("  有效: %d (%.1f%%)   非流式: %d   体<8KB: %d   其他: %d"
          % (t["usable_n"], t["usable_pct"], t["no_ttft_because_nonstream"],
             t["no_ttft_because_body_under_8kb"], t["no_ttft_other"]))

    if lc:
        print("\n[6] 长上下文 (>=32k)")
        print("  n=%d  模型份额=%s" % (lc["n_ge_32k"], lc["model_share"]))
        print("  缓存命中率=%.1f%%  cache 分中位=%s  延迟分为0占比=%.1f%%"
              % (lc["cache_hit_pct"], lc["cache_score_median"], lc["latency_zero_pct"]))
    else:
        print("\n[6] 长上下文 (>=32k)")
        print("  本窗口没有 >=32k 的请求（编号保留，避免下面各节编号随数据跳动）")

    if rs:
        print("\n[7] 驻留（等权重读盘的时间）")
        print("  冷加载请求: %d/%d (%.1f%%)  累计多等 %.1fs  中位 %.1fs"
              % (rs["cold_n"], rs["auto_n"], rs["cold_pct"],
                 rs["load_s_total"], rs["load_s_median"]))
        if rs.get("by_model"):
            print("  落在: %s" % rs["by_model"])
        if rs["cold_pct"] > 10:
            print("  <== 占比偏高：Ollama 侧模型在被反复换出，考虑 keep_alive 或固定泳道")

    print("\n[8] 日志文件")
    print("  合计 %.1f MiB" % lg["total_mib"])
    for f in lg["top"]:
        print("    %-28s %7.1f MiB  %5.1f h 前" % (f["name"], f["mib"], f["age_h"]))
    hb = lg["lane_log_heartbeat"]
    print("  ollama-lane.log: %d 行，心跳(health+version)=%d 占 %.1f%%"
          % (hb.get("lines", 0), hb.get("health_404", 0) + hb.get("api_version", 0),
             hb.get("heartbeat_pct", 0)))
    if lg["rotate_configured"]:
        print("  轮转: 已接入 maintain-gateway.sh（归档 %d 个）" % lg["archived"])
    elif lg["rotate_wired"]:
        print("  轮转: 维护脚本有调用但缺 tools/rotate-logs.py")
    else:
        print("  轮转: 未配置")
    if lg["stale_big"]:
        print("  超过 24h 未写入的大文件: %s"
              % ", ".join("%s(%.1f MiB)" % (f["name"], f["mib"]) for f in lg["stale_big"]))

    k = report.get("keys") or {}
    if k:
        print("\n[9] 账本敏感信息")
        print("  usage.jsonl %.1f MiB / %d 条" % (k["size_mib"], k["lines"]))
        print("  明文 key: %d 条   已脱敏: %d 条" % (k["raw"], k["masked"]))
        if k["raw"]:
            print("  <== 明文 key 落盘：日志一被分享/打包就等于交出调用权")
    print()


if __name__ == "__main__":
    main()
