#!/usr/bin/env python3
"""把 truth-perf.json（bench_truth.py 的可复现实测）写回 model-spec.json。

与 apply_live_perf.py 的区别：
  - 不再只取 5k 一格，1k/5k/15k 三档全部按实测写入；
  - latency（TTFT / e2e）用同一批流式实测刷新，不再保留旧快照；
  - 每格带 n / min / max / CV / 采样协议，可回溯；CV>15% 的格子拒绝写入（除非 --force）；
  - decision 四维分数按当前候选池重算，并同时把 quality 从 quality.score 同步过来
    （历史上 decision.quality 因派生字段漏更新而与 quality.score 脱节）。

内存口径（与实测数据一起落盘，不再靠推断）：
  footprint = max over 档位( max(peak_RSS, peak_phys) )
    - MoE（mid/qwen4/gptoss）直接用实测：未被路由的专家页不会驻留；
    - dense（flash）若实测低于权重文件，取权重文件——每步都要读全量，
      低驻留只是 page-in 过程中的瞬时状态，按低值记账会低估容量需求。

用法：
    python3 apply_truth_perf.py --dry-run
    python3 apply_truth_perf.py
"""
import json
import pathlib
import shutil
import statistics
import sys
import time

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))
from spec_common import MODELS  # noqa: E402

SPEC = HERE / "model-spec.json"
TRUTH = HERE / "truth-perf.json"
G = 2 ** 30
MOE_KEYS = {"gptoss", "mid", "qwen4"}
SIZE_TAGS = ("1k", "5k", "15k")
OUT_TOK = {"1k": 200, "5k": 200, "15k": 120}


def st(vals):
    """中位/极值/CV；样本 <0.5×max_tokens 的短答（提前 EOS）不参与吞吐统计。"""
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    med = statistics.median(vals)
    cv = (statistics.pstdev(vals) / med * 100) if len(vals) > 1 and med else 0.0
    return {"n": len(vals), "median": round(med, 2), "min": round(min(vals), 2),
            "max": round(max(vals), 2), "cv_pct": round(cv, 1)}


def cell(runs, tag, field):
    return st([r.get(field) for r in runs
               if not r.get("discarded")
               and (r.get("completion_tokens") or 0) >= 0.5 * OUT_TOK[tag]])


def snapshot(spec):
    out = {}
    for k, mm in spec["models"].items():
        d = mm.get("decision") or {}
        out[k] = {"quality": d.get("quality"), "speed": d.get("speed"),
                  "latency": d.get("latency"), "memory": d.get("memory"),
                  "decode": mm.get("speed", {}).get("decode_5k_tps"),
                  "prefill": mm.get("speed", {}).get("prefill_5k_tps"),
                  "fp": round((mm.get("memory", {}).get("footprint_bytes") or 0) / G, 2),
                  "ttft": (mm.get("latency") or {}).get("ttft_ms")}
    return out


def main():
    dry = "--dry-run" in sys.argv
    force = "--force" in sys.argv
    spec = json.loads(SPEC.read_text(encoding="utf-8"))
    truth = json.loads(TRUTH.read_text(encoding="utf-8"))
    before = snapshot(spec)
    stamp = truth.get("generated_at") or time.strftime("%Y-%m-%dT%H:%M")
    pool = [k for k in MODELS if k in spec["models"]]

    for key in pool:
        rec = truth["models"].get(key) or {}
        runs_all = rec.get("runs") or {}
        if not runs_all.get("5k"):
            print("跳过 %-7s（truth 缺 5k）" % key)
            continue
        mm = spec["models"][key]
        c5 = cell(runs_all["5k"], "5k", "decode_tps")
        if not c5:
            print("跳过 %-7s（5k 无有效样本）" % key)
            continue
        unstable = [t for t in SIZE_TAGS
                    if (cell(runs_all.get(t) or [], t, "decode_tps") or {}).get("cv_pct", 0) > 15]
        if unstable and not force:
            print("!! %-7s 档位 %s CV>15%%，未写入（加 --force 覆盖）" % (key, unstable))
            continue

        # ---- speed：三档 + 5k 主指标 ----
        sp = mm["speed"]
        dec = c5["median"]
        pre = cell(runs_all["5k"], "5k", "prefill_tps")["median"]
        sp["decode_5k_tps"] = dec
        sp["prefill_5k_tps"] = pre
        sp["prefill_ms_per_token"] = round(1000.0 / pre, 4) if pre else None
        c5ct = cell(runs_all["5k"], "5k", "completion_tokens")
        sp["service_time_s"] = (round(c5["median"] / 1000.0 + c5ct["median"] / dec, 2)
                                if dec else None)
        sp["decode_source"] = "live %s / %s" % (stamp[:10], runs_all["5k"][-1].get("source"))
        bps = {}
        for tag in SIZE_TAGS:
            runs = runs_all.get(tag) or []
            c = cell(runs, tag, "decode_tps")
            if not c:
                continue
            pk = {"rss": max([r["mem_peak"]["rss_gib"] for r in runs] or [0]),
                  "phys": max([r["mem_peak"]["phys_gib"] for r in runs] or [0])}
            bps[tag] = {
                "prompt_tokens": cell(runs, tag, "prompt_tokens")["median"],
                "completion_tokens": cell(runs, tag, "completion_tokens")["median"],
                "decode_tps": c["median"],
                "prefill_tps": cell(runs, tag, "prefill_tps")["median"],
                "ttft_ms": cell(runs, tag, "ttft_ms")["median"],
                "e2e_ms": cell(runs, tag, "e2e_ms")["median"],
                "samples": c["n"],
                "spread": {"decode_min": c["min"], "decode_max": c["max"],
                           "cv_pct": c["cv_pct"]},
                "mem_peak_gib": max(pk["rss"], pk["phys"]),
                "mem_peak_rss_gib": pk["rss"],
                "mem_peak_phys_gib": pk["phys"],
                "decode_source": runs[-1].get("source"),
                "measured_at": stamp,
            }
        lat = rec.get("latency") or {}
        lt_ttft = (lat.get("ttft_ms") or {})
        if lt_ttft.get("median"):
            bps["tiny"] = {
                "prompt_tokens": None, "completion_tokens": None,
                "decode_tps": None, "prefill_tps": None,
                "ttft_ms": lt_ttft["median"],
                "e2e_ms": (lat.get("e2e_ms") or {}).get("median"),
                "samples": lt_ttft["n"],
                "spread": {"ttft_min": lt_ttft["min"], "ttft_max": lt_ttft["max"],
                           "cv_pct": lt_ttft["cv_pct"]},
                "decode_source": "stream_wall", "measured_at": stamp,
            }
        sp["by_prompt_size"] = bps

        # ---- latency：同批流式实测 ----
        if lat.get("ttft_ms"):
            lt = mm["latency"]
            lt["ttft_ms"] = lat["ttft_ms"]["median"]
            lt["ttft_p95_ms"] = lat["ttft_ms"]["max"]
            lt["e2e_short_ms"] = (lat.get("e2e_ms") or {}).get("median")
            lt["e2e_blocking_ms"] = (lat.get("e2e_ms") or {}).get("median")
            lt["samples"] = lat["ttft_ms"]["n"]
            lt["ttft_spread_ms"] = {"min": lat["ttft_ms"]["min"], "max": lat["ttft_ms"]["max"],
                                    "cv_pct": lat["ttft_ms"]["cv_pct"]}
            lt["measured_at"] = stamp
            lt["measurement"] = "bench_truth 流式短请求（26 chars / 24 tok / 5 次，丢第 1 次）"

        # ---- memory：实测 idle + 各档峰值 ----
        mem = mm["memory"]
        m = rec.get("mem") or {}
        weights = mem.get("weights_bytes") or 0
        peak_gib = max([(bps.get(t) or {}).get("mem_peak_gib") or 0 for t in SIZE_TAGS] or [0])
        peak_phys_gib = max([(bps.get(t) or {}).get("mem_peak_phys_gib") or 0
                             for t in SIZE_TAGS] or [0])
        peak_rss_gib = max([(bps.get(t) or {}).get("mem_peak_rss_gib") or 0
                            for t in SIZE_TAGS] or [0])
        foot = max(peak_gib * G, int(round((m.get("idle_max_gib") or 0) * G)))
        if key not in MOE_KEYS and weights > foot:
            foot = weights
            basis = "dense：实测驻留低于权重 → 取权重（每步需读全量）"
        else:
            basis = "live max(peak RSS, peak phys_footprint)，三档取最大"
        mem["listener_rss_bytes"] = int(round((m.get("idle_rss_gib") or 0) * G))
        mem["phys_footprint_bytes"] = int(round((m.get("idle_phys_gib") or 0) * G))
        mem["peak_rss_bytes"] = int(round(peak_rss_gib * G))
        mem["peak_phys_bytes"] = int(round(peak_phys_gib * G))
        mem["footprint_bytes"] = int(foot)
        mem["footprint_basis"] = basis
        mem["measured_at"] = stamp
        mem["measurement_note"] = (
            "bench_truth 分块实测：请求窗口内 100ms 采样；RSS=proc_pidinfo pti_resident_size，"
            "phys=proc_pid_rusage ri_phys_footprint。峰值取 1k/5k/15k 三档的最大值。")
        if m.get("ollama_ps"):
            mem["ollama_ps"] = m["ollama_ps"]

    # ---- 归一化（候选池内） ----
    decs = [spec["models"][k]["speed"].get("decode_5k_tps") or 0 for k in pool]
    fps = [spec["models"][k]["memory"]["footprint_bytes"] or 0 for k in pool]
    dmax = max(decs) or 1
    fmin, fmax = min(fps), max(fps)
    lat_idx = {}
    for k in pool:
        lt = spec["models"][k]["latency"]
        t, e = lt.get("ttft_ms"), lt.get("e2e_short_ms")
        if t is not None and e is not None:
            lat_idx[k] = 0.6 * float(t) + 0.4 * float(e)
        elif t is not None:
            lat_idx[k] = float(t)
    lmin = min(lat_idx.values()) if lat_idx else 0.0
    lmax = max(lat_idx.values()) if lat_idx else 0.0

    for k in pool:
        mm = spec["models"][k]
        mm["speed"]["score"] = round((mm["speed"].get("decode_5k_tps") or 0) / dmax, 4)
        mm["memory"]["score"] = (round(1 - (mm["memory"]["footprint_bytes"] - fmin) / (fmax - fmin), 4)
                                 if fmax > fmin else 1.0)
        if k in lat_idx:
            mm["latency"]["index_ms"] = round(lat_idx[k], 1)
            mm["latency"]["score"] = (round(1 - (lat_idx[k] - lmin) / (lmax - lmin), 4)
                                      if lmax > lmin else 1.0)
        else:
            mm["latency"]["score"] = None
        mm["decision"] = {"quality": mm["quality"].get("score"),
                          "speed": mm["speed"]["score"],
                          "latency": mm["latency"].get("score"),
                          "memory": mm["memory"]["score"]}

    spec["generated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    spec["measurement_protocol"] = {
        "tool": "bench_truth.py",
        "artifact": "truth-perf.json",
        "generated_at": stamp,
        "design": "blocked-per-lane",
        "summary": "分块实测：每条泳道连续跑一个块，块间静置 8s，块内首轮作为预热丢弃；"
                   "1k/5k/15k 三档、随机前缀破坏 prompt cache；全流式，引擎自报 decode/prefill "
                   "与逐 token 墙钟双计；内存请求窗口内 100ms 采样 RSS+phys_footprint；"
                   "每次请求前做可用内存预检，避免触发 supervisor 的 94.7% 内存保护。",
    }

    after = snapshot(spec)
    print("%-7s %-10s %-24s %-16s %-22s %s" % (
        "lane", "decode5k", "prefill5k / ttft", "footprint GiB", "speed/lat/mem  old", "new"))
    for k in pool:
        b, a = before.get(k, {}), after[k]
        print("%-7s %-10s %-24s %-16s %-22s %s" % (
            k, "%s→%s" % (b.get("decode"), a.get("decode")),
            "%s→%s / %s→%s" % (b.get("prefill"), a.get("prefill"),
                               b.get("ttft"), a.get("ttft")),
            "%.2f→%.2f" % (b.get("fp") or 0, a.get("fp")),
            "%.3f/%.3f/%.3f" % (b["speed"], b["latency"], b["memory"]),
            "%.3f/%.3f/%.3f" % (a["speed"], a["latency"], a["memory"])))
    print("\nquality 同步：", ", ".join("%s %.3f" % (k, after[k]["quality"]) for k in pool))

    if dry:
        print("\n--dry-run：未写入")
        return
    bak = SPEC.with_name("model-spec.json.bak-%s" % time.strftime("%Y%m%d-%H%M%S"))
    shutil.copy2(SPEC, bak)
    SPEC.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("\n已写入 %s（备份 %s）\n网关按 mtime 自动重载。" % (SPEC.name, bak.name))


if __name__ == "__main__":
    main()
