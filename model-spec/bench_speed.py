"""维度一：不同资源条件下的 token/s 受控实测。

测试矩阵：
  A. 独占：4 种 prompt 规模 × 固定 200 输出 token，串行执行
  B. 并发：2 路 / 3 路 / 4 路同时请求，量化统一内存带宽争抢的降速系数

口径：
  - decode_tps 优先取上游 timings.predicted_per_second（llama.cpp 提供）；
    Ollama/gmlx 无该字段时用 completion_tokens / 墙钟推算（会低估 prefill 占比）。
  - 并发降速 = 并发时 decode_tps / 独占同规模 decode_tps。
  - 每格重复 REPEAT 次取中位数，减少瞬时噪声。

注意：flash (gmlx) 自身并发会触发 MTP mid-flight 缺陷，故并发矩阵中
flash 最多出现一次——这与生产环境网关的串行约束一致。
"""
import json
import pathlib
import statistics
import sys
import threading
import time
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from spec_common import MODELS, NO_THINK

REPEAT = 2
SIZES = [("tiny", 12), ("1k", 2000), ("5k", 10000), ("15k", 30000)]
OUT_TOKENS = 200


def call(key, chars, max_tokens=OUT_TOKENS):
    spec = MODELS[key]
    text = "分布式系统的核心权衡是延迟与一致性。" * max(1, chars // 18)
    body = {
        "model": spec["id"],
        "messages": [{"role": "user", "content": text}],
        "max_tokens": max_tokens,
        "temperature": 0.6,
        "stream": False,
    }
    body.update(NO_THINK)
    req = urllib.request.Request(
        spec["host"] + "/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=420) as r:
        d = json.load(r)
    el = time.time() - t0
    u = d.get("usage") or {}
    t = d.get("timings") or {}
    pt = u.get("prompt_tokens") or 0
    ct = u.get("completion_tokens") or 0
    dec = t.get("predicted_per_second")
    pp = t.get("prompt_per_second")
    return {
        "elapsed": round(el, 3),
        "prompt_tokens": pt,
        "completion_tokens": ct,
        "prefill_tps": round(pp, 1) if pp else None,
        "decode_tps": round(dec, 1) if dec else (round(ct / el, 1) if el else 0),
        "decode_source": "upstream_timings" if dec else "wall_estimate",
    }


def median_row(rows, field):
    vals = [r[field] for r in rows if r.get(field) is not None]
    return round(statistics.median(vals), 2) if vals else None


def main():
    result = {"schema": 1, "method": {
        "output_tokens": OUT_TOKENS,
        "repeat": REPEAT,
        "conc_note": "flash 在并发组中最多 1 个请求（gmlx MTP 不支持自身并发）",
    }, "models": {}}

    print("=== A. 独占服务时间矩阵 ===", flush=True)
    for key in MODELS:
        result["models"][key] = {"idle": {}}
        for tag, chars in SIZES:
            rows = []
            for _ in range(REPEAT):
                try:
                    rows.append(call(key, chars))
                except Exception as e:
                    print("  %s/%s ERROR %s" % (key, tag, e), flush=True)
                    time.sleep(1)
            if not rows:
                result["models"][key]["idle"][tag] = None
                continue
            cell = {
                "elapsed_s": median_row(rows, "elapsed"),
                "prompt_tokens": median_row(rows, "prompt_tokens"),
                "completion_tokens": median_row(rows, "completion_tokens"),
                "prefill_tps": median_row(rows, "prefill_tps"),
                "decode_tps": median_row(rows, "decode_tps"),
                "decode_source": rows[-1]["decode_source"],
                "samples": REPEAT,
            }
            result["models"][key]["idle"][tag] = cell
            print("  %-7s %-5s el=%6.2fs pt=%6d ct=%3d dec=%6.1f tok/s [%s]" % (
                key, tag, cell["elapsed_s"], cell["prompt_tokens"] or 0,
                cell["completion_tokens"] or 0, cell["decode_tps"] or 0,
                cell["decode_source"]), flush=True)
        time.sleep(2)

    print("=== B. 并发降速 ===", flush=True)
    groups = [
        ("x2_light_mid", ["light", "mid"]),
        ("x3_plus_gptoss", ["light", "mid", "gptoss"]),
        ("x4_plus_flash", ["light", "mid", "gptoss", "flash"]),
    ]
    conc = {}
    for label, keys in groups:
        box = {}
        lock = threading.Lock()

        def worker(k):
            try:
                r = call(k, 10000)  # 5k 规模，能体现 prefill 争抢
            except Exception as e:
                r = {"error": str(e), "decode_tps": None}
            with lock:
                box[k] = r

        ths = [threading.Thread(target=worker, args=(k,)) for k in keys]
        [t.start() for t in ths]
        [t.join() for t in ths]
        row = {}
        for k in keys:
            r = box.get(k, {})
            base = (result["models"][k]["idle"].get("5k") or {}).get("decode_tps") or 0
            now = r.get("decode_tps") or 0
            row[k] = {
                "decode_tps": round(now, 1) if now else None,
                "idle_decode_tps": round(base, 1) if base else None,
                "factor": round(now / base, 3) if base and now else None,
                "elapsed_s": r.get("elapsed"),
                "error": r.get("error"),
            }
            print("  %-18s %-7s dec=%6s (独占 %6s) factor=%s" % (
                label, k, row[k]["decode_tps"], row[k]["idle_decode_tps"],
                row[k]["factor"]), flush=True)
        conc[label] = row
        time.sleep(3)
    result["concurrency"] = conc

    path = pathlib.Path(__file__).parent / "speed.json"
    json.dump(result, open(path, "w"), indent=2, ensure_ascii=False)
    print("saved", path, flush=True)


if __name__ == "__main__":
    main()
