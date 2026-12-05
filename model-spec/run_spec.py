"""汇总五个维度为统一 model-spec.json，并计算决策用的归一化分数。

能力维度（capability，由 bench_capability.py 实测）：
  modality = image+text / text / unknown；vision/tools 为 true/false/null。
  能力是硬约束（带图请求只能用视觉模型），不做 0~1 软归一化，不进 auto_weights。

质量细项（quality.by_task，由 bench_quality_tasks.py 实测）：
  contest（竞赛解题）/ code（代码工程）/ agent（网页操控）各自客观题正确率。
  总分 quality.score 保持原口径（0.75 客观 + 0.25 盲评）不变，按请求类型取分时才用 by_task。

性能三维分数口径：
  quality  = 客观正确率 0.75 + 主观盲评 0.25，范围 0~1（越高越好）
  speed    = 5k 独占 decode tok/s ÷ 本组最高值，范围 0~1（越高越好）
             同时保留并发降速因子与各规模原始数据
  memory   = 1 - (footprint - min) / (max - min)，范围 0~1（越高越省）
             footprint 按运行时类型计算：
               llama-server 原生 → max(权重, RSS)（RSS 已含 KV/compute/prompt cache）
               gmlx/Ollama       → max(权重, RSS + KV@ctx)（RSS 不含卸载权重）
             同时保留 footprint_theoretical = 权重 + KV@ctx 作为理论下限。

注意：这些分数是"决策输入"，不是直接替换网关打分。网关仍按 config.auto_weights
加权，spec 提供的是可复核的实测因子。
"""
import json
import pathlib
import sys
import datetime

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))
from spec_common import MODELS, SPEC_PATH


def prefill_ms_per_token(buckets) -> float:
    """由各桶实测反推每 token 的 prefill 毫秒数（相邻桶差分）。

    不能直接 elapsed/prompt_tokens：那会把"首个 token 的固定开销"和 decode 一起
    摊进分母，走原生 eval 计数的上游（gptoss）会算出 2400 tok/s 这种假值。
    先把每个桶的 decode 部分扣掉，再取跨度最大的那一对做差分——固定开销在差分里
    自然消掉，剩下的就是长上下文区间的真实 prefill 斜率。
    """
    pts = []
    for cell in (buckets or {}).values():
        p, e = cell.get("prompt_tokens"), cell.get("elapsed_s")
        d, out = cell.get("decode_tps"), cell.get("completion_tokens")
        if not p or not e:
            continue
        dec_s = (float(out) / float(d)) if (d and out) else 0.0
        pts.append((float(p), float(e) - dec_s))
    pts.sort()
    best = None
    for i in range(len(pts)):
        for j in range(i + 1, len(pts)):
            dp, dt = pts[j][0] - pts[i][0], pts[j][1] - pts[i][1]
            if dp <= 0 or dt <= 0:
                continue
            if best is None or dp > best[0]:
                best = (dp, dt / dp * 1000.0)
    return round(best[1], 4) if best else None


def main():
    mem = json.load(open(HERE / "memory.json"))
    spd = json.load(open(HERE / "speed.json"))
    qual = json.load(open(HERE / "quality.json"))
    cap_path = HERE / "capability.json"
    caps = json.load(open(cap_path)) if cap_path.exists() else {"models": {}}
    task_path = HERE / "quality_tasks.json"
    tasks = json.load(open(task_path)) if task_path.exists() else {"models": {}}
    lat_path = HERE / "latency.json"
    lat = json.load(open(lat_path)) if lat_path.exists() else {"models": {}, "concurrency": {}}

    models = {}
    for key, m in MODELS.items():
        # 只做了部分测量时（新加的候选通常只跑了 quality/latency/memory），
        # speed.json 与盲评 quality.json 里没有它，这里必须容错而不是 KeyError。
        mr = mem["models"][key]
        sr = spd["models"].get(key) or {}
        qr = qual["models"].get(key) or {}

        weights = mr["weights_bytes"]
        rss = mr["listener_rss_bytes"]
        kv = mr.get("kv_at_ctx_bytes") or 0
        # 口径：llama-server 的 RSS 已包含 KV cache + compute buffer + prompt cache，
        # 再加 kv 会重复计；gmlx/Ollama 的监听进程 RSS 不含卸载权重，
        # 必须用权重 + KV 估算。按运行时类型分别处理。
        native_llama = m["lane"] in ("light", "mid")
        theoretical = weights + kv
        observed = max(weights, rss) if native_llama else max(weights, rss + kv)
        footprint = observed

        # 速度：5k 独占 decode 为主指标
        idle = sr.get("idle") or {}
        cell5k = idle.get("5k") or {}
        dec = cell5k.get("decode_tps") or 0
        conc = {}
        for label, row in spd.get("concurrency", {}).items():
            if key in row:
                conc[label] = {
                    "decode_tps": row[key].get("decode_tps"),
                    "factor": row[key].get("factor"),
                }

        by_task = (tasks["models"].get(key) or {}).get("by_task") or {}
        accs = [v.get("accuracy") for v in by_task.values()
                if isinstance(v, dict) and v.get("accuracy") is not None]
        q_score = qr.get("quality_score")
        if q_score is None and accs:
            q_score = round(sum(accs) / len(accs), 4)

        models[key] = {
            "id": m["id"],
            "label": m["label"],
            "endpoint": {"host": m["host"], "lane": m["lane"],
                         "via_gateway_model": m["id"]},
            "params_b": m["params_b"],
            "quant": m["quant"],
            "ctx_max": mr["ctx_max"],
            "note": m.get("note", ""),
            "capabilities": caps["models"].get(key) or {
                "modality": "unknown", "vision": None, "tools": None,
                "evidence": {"vision": "capability.json 缺失",
                             "tools": "capability.json 缺失"},
            },
            "speed": {
                "decode_5k_tps": dec,
                "prefill_5k_tps": cell5k.get("prefill_tps"),
                # 会话粘性用：命中前缀时可抵扣的时间 = 命中 token 数 × 该值。
                # 由相邻桶差分得出（见 prefill_ms_per_token），与 elapsed/prompt 无关。
                "prefill_ms_per_token": prefill_ms_per_token(idle),
                "service_time_s": cell5k.get("elapsed_s"),
                "by_prompt_size": idle,
                "by_concurrency": conc,
                "decode_source": cell5k.get("decode_source"),
            },
            # 响应时间：与 speed 是两个口径。speed 衡量长上下文吞吐，
            # latency 衡量"首 token 多快 + 短输出多快"，实时场景（游戏操控、
            # 验证码、短指令）看的是后者。缺失时留 None，网关按中性分处理。
            "latency": dict(
                lat.get("models", {}).get(key) or {},
                concurrency={lbl: row.get(key) for lbl, row in
                             (lat.get("concurrency") or {}).items() if key in row},
            ),
            "quality": {
                # 有盲评就用既有口径；只跑了题库时用各族正确率的均值兜底
                "score": q_score,
                "score_source": ("quality.json 0.75客观+0.25盲评" if qr.get("quality_score") is not None
                                 else ("by_task 均值（未做盲评）" if q_score is not None else "缺失")),
                "by_task": by_task,
                "task_accuracy": (tasks["models"].get(key) or {}).get("task_accuracy") or {},
                "objective_accuracy": qr.get("objective_accuracy"),
                "objective_correct": (qr.get("objective_detail") or {}).get("correct"),
                "objective_total": (qr.get("objective_detail") or {}).get("total"),
                "by_category": (qr.get("objective_detail") or {}).get("by_category"),
                "judge_norm": qr.get("judge_norm"),
                "judge_dims": (qr.get("judge_detail") or {}).get("dims"),
            },
            "memory": {
                "weights_bytes": weights,
                "listener_rss_bytes": rss,
                "kv_bytes_per_token": mr.get("kv_bytes_per_token"),
                "kv_at_ctx_bytes": kv,
                "footprint_bytes": footprint,
                "footprint_theoretical_bytes": theoretical,
                "footprint_basis": "rss (native llama-server, KV included)" if native_llama
                                   else "max(weights, rss + kv)",
                "arch": mr.get("arch") or mr.get("ollama_arch"),
                "measurement_note": (
                    "llama-server RSS 已含 KV/compute/prompt cache，直接用 max(weights, rss)；"
                    "gmlx 权重走 Metal 缓冲、Ollama 权重在 runner 子进程，"
                    "监听进程 RSS 会低估，故用 max(weights, rss+kv)"
                ),
            },
        }

    # 归一化（在候选池内）
    decs = [m["speed"]["decode_5k_tps"] or 0 for m in models.values()]
    fps = [m["memory"]["footprint_bytes"] for m in models.values()]
    dmax = max(decs) or 1
    fmin, fmax = min(fps), max(fps)

    # 响应时间指数：TTFT 权重更高（用户先在意的"有没有反应"），
    # 端到端只作为辅助项。两项都是毫秒，先合成一个可比的标量再归一化。
    lat_idx = {}
    for key, m in models.items():
        row = m["latency"] or {}
        t, e = row.get("ttft_ms"), row.get("e2e_short_ms")
        if t is not None and e is not None:
            lat_idx[key] = 0.6 * float(t) + 0.4 * float(e)
        elif t is not None:
            lat_idx[key] = float(t)
    lmin = min(lat_idx.values()) if lat_idx else 0.0
    lmax = max(lat_idx.values()) if lat_idx else 0.0

    for key, m in models.items():
        m["speed"]["score"] = round((m["speed"]["decode_5k_tps"] or 0) / dmax, 4)
        m["memory"]["score"] = (round(1 - (m["memory"]["footprint_bytes"] - fmin) /
                                      (fmax - fmin), 4) if fmax > fmin else 1.0)
        if key in lat_idx:
            m["latency"]["index_ms"] = round(lat_idx[key], 1)
            # 反向 min-max：越快分越高；全池相同则都给 1.0
            m["latency"]["score"] = (round(1 - (lat_idx[key] - lmin) / (lmax - lmin), 4)
                                     if lmax > lmin else 1.0)
        else:
            m["latency"]["score"] = None
        m["decision"] = {
            "quality": m["quality"]["score"],
            "speed": m["speed"]["score"],
            "latency": m["latency"]["score"],
            "memory": m["memory"]["score"],
        }

    spec = {
        "schema": 1,
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "machine": {
            "host": "openmac-studio",
            "arch": "Apple M3 Ultra",
            "unified_memory_gb": 256,
            "memory_bandwidth_gbs": 819,
        },
        "gateway": {
            "base": "http://127.0.0.1:3000",
            "api_key_env": "TG_API_KEY (此文件不存明文 key)",
            "candidate_pool": list(MODELS.keys()),
        },
        "method": {
            "speed": spd["method"],
            "quality": qual["method"],
            "quality_by_task": tasks.get("method") or {},
            "memory": {
                "weights": "GGUF 文件字节 / Ollama /api/tags size（精确）",
                "kv": "架构元数据 K/V×layers×kv_heads×head_dim×2B(f16)",
                "rss": "libproc proc_pidinfo 监听进程驻留内存",
                "footprint": "max(weights, rss + kv@ctx)",
            },
            "capability": caps.get("method") or {},
            "latency": lat.get("method") or {},
            "normalization": "speed/quality/latency/memory 均在候选池内归一化到 0~1，"
                             "越大越好；capability 是硬约束，不归一化、不参与加权",
        },
        "models": models,
    }
    json.dump(spec, open(SPEC_PATH, "w"), indent=2, ensure_ascii=False)
    print("saved", SPEC_PATH)
    print("%-8s %8s %8s %8s %10s %9s %8s  %-11s %s" % (
        "model", "quality", "speed", "latency", "decode5k", "footprint",
        "ttft_ms", "modality", "contest/code/agent_text/agent_ocr"))
    for key, m in sorted(models.items(), key=lambda x: -(x[1]["quality"]["score"] or 0)):
        ta = m["quality"]["task_accuracy"] or {}
        def fmt(v):
            return " N/A" if v is None else "%.2f" % v
        def fmt3(v):
            return "    N/A" if v is None else "%8.3f" % v
        print("%-8s %8s %8s %8s %10.1f %8.1fGiB %8s  %-11s %s/%s/%s/%s" % (
            key, fmt3(m["decision"]["quality"]), fmt3(m["decision"]["speed"]),
            fmt3(m["decision"]["latency"]),
            m["speed"]["decode_5k_tps"] or 0,
            m["memory"]["footprint_bytes"] / 2 ** 30,
            ("%.0f" % m["latency"]["ttft_ms"]) if m["latency"].get("ttft_ms") else "   --",
            m["capabilities"]["modality"],
            fmt(ta.get("contest")), fmt(ta.get("code")),
            fmt(ta.get("agent_text")), fmt(ta.get("agent_ocr"))))


if __name__ == "__main__":
    main()
