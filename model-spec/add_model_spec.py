#!/usr/bin/env python3
"""把一个新模型外科式加进 model-spec.json。

为什么不用 run_spec.py：run_spec.py 会按 spec_common.MODELS 全量重建，
现网 spec 里还有 gemma4 / qwen38 / qwen25vl 三个"只在 spec、不在候选池"的
条目，重建会把它们抹掉。这里只做三件事：

  1. 追加新模型条目（memory / speed / latency / capabilities 取自实测文件）；
  2. 在**候选池内**重算 speed / memory / latency 的归一化分（新模型加入会
     改变 min-max 区间，不重算会让老模型的分数与新口径不一致）；
  3. quality 取自 quality_tasks.json 的分族结果，并为它合成一个
     加权总分（没有 objective/盲评时如实标注 score_source）。

用法：
    python3 add_model_spec.py qwen4            # 新增
    python3 add_model_spec.py qwen4 --update   # 已存在则原地刷新实测字段
"""
import json
import pathlib
import shutil
import sys
import time

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))
from spec_common import MODELS, SPEC_PATH  # noqa: E402

FAMILIES = ("contest", "code", "agent_text", "agent_ocr")


def _load(name, default=None):
    p = HERE / name
    if not p.exists():
        return default
    return json.loads(p.read_text(encoding="utf-8"))


def _footprint(mem, native):
    w = mem.get("weights_bytes") or 0
    rss = mem.get("listener_rss_bytes") or 0
    kv = mem.get("kv_at_ctx_bytes") or 0
    if native:
        fp = max(w, rss)
        basis = "rss (native llama-server, KV included)"
    else:
        fp = max(w, rss + kv)
        basis = "max(weights, rss + kv)"
    return fp, w + kv, basis


def _weighted_quality(qt_model):
    bt = qt_model.get("by_task") or {}
    num = den = 0
    for f in FAMILIES:
        cell = bt.get(f) or {}
        acc, tot = cell.get("accuracy"), cell.get("total") or 0
        if acc is not None and tot:
            num += acc * tot
            den += tot
    return (round(num / den, 4) if den else None), den


def main():
    key = sys.argv[1] if len(sys.argv) > 1 else "qwen4"
    update = "--update" in sys.argv
    if key not in MODELS:
        raise SystemExit("spec_common.MODELS 里没有 %s" % key)

    spec = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
    caps = (_load("capability.json", {}) or {}).get("models", {})
    mem = (_load("memory.json", {}) or {}).get("models", {})
    spd = (_load("speed.json", {}) or {}).get("models", {})
    lat = (_load("latency.json", {}) or {}).get("models", {})
    qt = (_load("quality_tasks.json", {}) or {}).get("models", {})

    if key in spec["models"] and not update:
        raise SystemExit("%s 已在 spec 里；要刷新实测字段请加 --update" % key)

    m = MODELS[key]
    native = (m["host"].rsplit(":", 1)[1] not in ("11434", "11436")
              and "8090" not in m["host"])
    mr, sr, lr = mem.get(key) or {}, spd.get(key) or {}, lat.get(key) or {}
    if not mr:
        raise SystemExit("memory.json 里没有 %s，先跑 bench_memory.py" % key)

    fp, theo, basis = _footprint(mr, native)
    cell5k = (sr.get("idle") or {}).get("5k") or {}
    qscore, qtot = _weighted_quality(qt.get(key) or {})

    entry = {
        "id": m["id"],
        "label": m["label"],
        "endpoint": {
            "host": m["host"],
            "lane": m["lane"],
            "via_gateway_model": m["id"],
        },
        "params_b": m["params_b"],
        "quant": m["quant"],
        "ctx_max": mr.get("ctx_max") or 32768,
        "note": m["note"],
        "capabilities": caps.get(key) or {
            "modality": "unknown", "vision": None, "tools": None,
            "evidence": {"vision": "capability.json 缺失",
                         "tools": "capability.json 缺失"},
        },
        "speed": {
            "decode_5k_tps": cell5k.get("decode_tps") or 0,
            "prefill_5k_tps": cell5k.get("prefill_tps"),
            "prefill_ms_per_token": (round(1000.0 / cell5k["prefill_tps"], 4)
                                     if cell5k.get("prefill_tps") else None),
            "service_time_s": cell5k.get("elapsed_s"),
            "by_prompt_size": sr.get("idle") or {},
            "by_concurrency": {
                lbl: (row.get(key) if isinstance(row, dict) else None)
                for lbl, row in ((_load("speed.json", {}) or {}).get("concurrency") or {}).items()
            },
            "decode_source": cell5k.get("decode_source"),
            "score": 0.0,
        },
        "latency": dict(lr, concurrency={
            lbl: (row.get(key) if isinstance(row, dict) else None)
            for lbl, row in ((_load("latency.json", {}) or {}).get("concurrency") or {}).items()
        }),
        "quality": {
            "score": qscore,
            "score_source": ("分族加权（%d 题，无 objective/盲评）" % qtot) if qscore else "缺失",
            "by_task": (qt.get(key) or {}).get("by_task") or {},
            "task_accuracy": (qt.get(key) or {}).get("task_accuracy") or {},
            "objective_accuracy": None,
            "objective_correct": None,
            "objective_total": None,
            "by_category": None,
            "judge_norm": None,
            "judge_dims": None,
            "by_task_source": "quality_tasks.json（%s）" % (
                (_load("quality_tasks.json", {}) or {}).get("generated_at") or "?"),
        },
        "memory": {
            "weights_bytes": mr.get("weights_bytes"),
            "listener_rss_bytes": mr.get("listener_rss_bytes"),
            "kv_bytes_per_token": mr.get("kv_bytes_per_token"),
            "kv_at_ctx_bytes": mr.get("kv_at_ctx_bytes"),
            "footprint_bytes": fp,
            "footprint_theoretical_bytes": theo,
            "footprint_basis": basis,
            "arch": mr.get("arch") or mr.get("ollama_arch"),
            "measurement_note": (
                "llama-server RSS 已含 KV/compute/prompt cache，直接用 max(weights, rss)；"
                "gmlx 权重走 Metal 缓冲、Ollama 权重在 runner 子进程，"
                "监听进程 RSS 会低估，故用 max(weights, rss+kv)"),
        },
    }
    if lr:
        t, e = lr.get("ttft_ms"), lr.get("e2e_short_ms")
        if t is not None and e is not None:
            entry["latency"]["index_ms"] = round(0.6 * t + 0.4 * e, 1)

    spec["models"][key] = entry

    # —— 候选池内重新归一化（只动候选池，不碰 gemma4/qwen38/qwen25vl）——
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
        if k in lat_idx:
            mm["latency"]["score"] = (round(1 - (lat_idx[k] - lmin) / (lmax - lmin), 4)
                                      if lmax > lmin else 1.0)
        else:
            mm["latency"]["score"] = None
        mm["decision"] = {
            "quality": mm["quality"].get("score"),
            "speed": mm["speed"]["score"],
            "latency": mm["latency"].get("score"),
            "memory": mm["memory"]["score"],
        }

    spec["generated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    bak = SPEC_PATH.with_name("model-spec.json.bak-%s" % time.strftime("%Y%m%d-%H%M%S"))
    shutil.copy2(SPEC_PATH, bak)
    SPEC_PATH.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n",
                         encoding="utf-8")

    print("已写入 %s（备份 %s）" % (key, bak.name))
    print("  %-7s %-9s %-9s %-9s %-9s %-9s" %
          ("模型", "quality", "speed", "latency", "memory", "decode5k"))
    for k in pool:
        mm = spec["models"][k]
        print("  %-7s %-9s %-9s %-9s %-9s %-9s" % (
            k, mm["quality"].get("score"), mm["speed"]["score"],
            mm["latency"].get("score"), mm["memory"]["score"],
            round(mm["speed"].get("decode_5k_tps") or 0, 1)))


if __name__ == "__main__":
    main()
