#!/usr/bin/env python3
"""把 live-perf.json 的实测值写回 model-spec.json，并重算三维归一化分。

为什么需要它：speed.json / memory.json 是上一轮受控 bench 的产物，其中
  - gptoss 的 5k decode 记的是 53.3 tok/s（12-03 的孤立测量）；今天连测 5 次 106–108，
    账本 12-05 的真实流量中位 98.8，probe_gptoss_after_flash.py 已证伪"内存压力",
    且 ctx/版本都未变 → 旧值不可复现，按实测改写；
  - memory 的 footprint 用「静态权重 + KV 推算」，对 MoE 模型高估
    （qwen3-30b-a3b 实测只驻留 13.4 GiB，而不是权重 17.28）。
本脚本以 on-load 实测（live-perf.json）为准覆盖这两维，latency 未重测保持不变。

内存口径：
  footprint = max(rss_peak, phys_peak)
    理由：qwen4 的权重是 mmap clean page（只计 RSS），mid/light/gmlx 的 KV+compute
    在 Metal wired（只计 phys_footprint），任取其一都会漏算一半。
  例外：dense 模型若实测驻留 < 权重文件，取权重——dense 每步都要读全部权重，
  实测的低驻留只是按需 page-in 的瞬时状态，不代表容量需求。
  MoE 不适用该例外：未被路由到的专家页本来就不会被 touch。

用法：
    python3 apply_live_perf.py            # 写入
    python3 apply_live_perf.py --dry-run  # 只打印 before/after
"""
import json
import pathlib
import shutil
import sys
import time

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))
from spec_common import MODELS  # noqa: E402

SPEC = HERE / "model-spec.json"
LIVE = HERE / "live-perf.json"
G = 2 ** 30
MOE_KEYS = {"gptoss", "mid", "qwen4"}   # 21B/3.6B、30B/3.3B、35B/3.8B active


def is_moe(key, rec):
    t = (str(rec.get("id", "")) + " " + str(rec.get("label", ""))).lower()
    return "moe" in t or "a3b" in t or key in MOE_KEYS


def snapshot(spec):
    out = {}
    for k, mm in spec["models"].items():
        d = mm.get("decision") or {}
        out[k] = {
            "quality": d.get("quality"),
            "speed": d.get("speed"),
            "latency": d.get("latency"),
            "memory": d.get("memory"),
            "decode": mm.get("speed", {}).get("decode_5k_tps"),
            "prefill": mm.get("speed", {}).get("prefill_5k_tps"),
            "fp_gib": round((mm.get("memory", {}).get("footprint_bytes") or 0) / G, 2),
        }
    return out


def main():
    dry = "--dry-run" in sys.argv
    spec = json.loads(SPEC.read_text(encoding="utf-8"))
    live = json.loads(LIVE.read_text(encoding="utf-8"))["models"]
    before = snapshot(spec)
    stamp = time.strftime("%Y-%m-%dT%H:%M")

    for key, rec in live.items():
        mm = spec["models"].get(key)
        if not mm:
            print("跳过 %s（spec 里没有）" % key)
            continue
        m = rec.get("mem") or {}
        rss_pk = int(round((m.get("rss_peak_gib") or 0) * G))
        phys_pk = int(round((m.get("phys_peak_gib") or 0) * G))
        foot = max(rss_pk, phys_pk)
        weights = mm["memory"].get("weights_bytes") or 0
        if not is_moe(key, mm) and weights > foot:
            foot = weights
            basis = "dense：实测驻留低于权重 → 取权重（每步需读全量）"
        else:
            basis = "live max(RSS, phys_footprint)"

        # ---- speed：5k 档实测 ----
        sp = mm["speed"]
        dec = rec.get("decode_measured_tps")
        pre = rec.get("prefill_measured_tps")
        sp["decode_5k_tps"] = dec
        sp["prefill_5k_tps"] = pre
        sp["prefill_ms_per_token"] = round(1000.0 / pre, 4) if pre else None
        if dec and rec.get("ttft_ms"):
            sp["service_time_s"] = round(
                rec["ttft_ms"] / 1000.0 + (rec.get("completion_tokens") or 0) / dec, 2)
        sp["decode_source"] = "live %s / %s" % (stamp[:10], rec.get("decode_source"))
        bps = sp.setdefault("by_prompt_size", {})
        cell5 = bps.setdefault("5k", {})
        cell5.update({
            "prompt_tokens": rec.get("prompt_tokens"),
            "completion_tokens": rec.get("completion_tokens"),
            "decode_tps": dec,
            "prefill_tps": pre,
            "ttft_ms": rec.get("ttft_ms"),
            "samples": rec.get("samples"),
            "decode_source": rec.get("decode_source"),
            "measured_at": stamp,
        })
        for tag, cell in bps.items():
            if tag != "5k" and isinstance(cell, dict):
                cell["stale_since"] = "%s（速度重测仅 5k 档，其余档保留旧值）" % stamp[:10]

        # ---- memory：实测峰值 ----
        mem = mm["memory"]
        mem["listener_rss_bytes"] = rss_pk
        mem["phys_footprint_bytes"] = phys_pk
        mem["footprint_bytes"] = int(foot)
        mem["footprint_basis"] = basis
        mem["measured_at"] = stamp
        mem["measurement_note"] = (
            "live 采样（请求进行中每 100ms）：RSS=proc_pidinfo pti_resident_size，"
            "phys=proc_pid_rusage ri_phys_footprint（含 Metal/wired，不含可回退 clean page）。"
            "MoE 只驻留被路由的专家，故实测可低于权重；dense 取权重为容量上界。")

    # ---- 候选池内重新归一化 ----
    pool = [k for k in MODELS if k in spec["models"]]
    decs = [spec["models"][k]["speed"].get("decode_5k_tps") or 0 for k in pool]
    fps = [spec["models"][k]["memory"]["footprint_bytes"] or 0 for k in pool]
    dmax = max(decs) or 1
    fmin, fmax = min(fps), max(fps)
    lat_idx = {k: spec["models"][k]["latency"].get("index_ms") for k in pool
               if spec["models"][k]["latency"].get("index_ms") is not None}
    lmin = min(lat_idx.values()) if lat_idx else 0.0
    lmax = max(lat_idx.values()) if lat_idx else 0.0

    for k in pool:
        mm = spec["models"][k]
        mm["speed"]["score"] = round((mm["speed"].get("decode_5k_tps") or 0) / dmax, 4)
        mm["memory"]["score"] = (round(1 - (mm["memory"]["footprint_bytes"] - fmin)
                                       / (fmax - fmin), 4) if fmax > fmin else 1.0)
        mm["latency"]["score"] = (round(1 - (lat_idx[k] - lmin) / (lmax - lmin), 4)
                                  if k in lat_idx and lmax > lmin
                                  else (1.0 if k in lat_idx else None))
        mm["decision"] = {
            "quality": mm["quality"].get("score"),
            "speed": mm["speed"]["score"],
            "latency": mm["latency"].get("score"),
            "memory": mm["memory"]["score"],
        }

    after = snapshot(spec)
    spec["generated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")

    print("%-7s %-30s %-18s %-36s %s" % ("lane", "decode/prefill old→new",
                                         "footprint GiB", "q/s/l/m  old", "q/s/l/m  new"))
    for k in pool:
        b, a = before.get(k, {}), after[k]
        print("%-7s %-30s %-18s %-36s %s" % (
            k,
            "%s→%s / %s→%s" % (b.get("decode"), a.get("decode"), b.get("prefill"), a.get("prefill")),
            "%.2f→%.2f" % (b.get("fp_gib") or 0, a["fp_gib"]),
            "%.3f/%.3f/%.3f/%.3f" % (b["quality"], b["speed"], b["latency"], b["memory"]),
            "%.3f/%.3f/%.3f/%.3f" % (a["quality"], a["speed"], a["latency"], a["memory"])))
    print("\n注意：网关 auto_weights = quality .25 / speed .25 / latency .25 / memory .10 "
          "（另 quant .10、cache .15 为运行时因子，此处不参与比较）。")

    if dry:
        print("\n--dry-run：未写入")
        return
    bak = SPEC.with_name("model-spec.json.bak-%s" % time.strftime("%Y%m%d-%H%M%S"))
    shutil.copy2(SPEC, bak)
    SPEC.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("\n已写入 %s（备份 %s）" % (SPEC.name, bak.name))
    print("网关按 mtime 自动重载，无需重启。")


if __name__ == "__main__":
    main()
