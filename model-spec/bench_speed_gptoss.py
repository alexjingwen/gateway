"""gptoss 速度校准：OpenAI 兼容层不返回 timings，wall 估算会把 prefill
与 reasoning 全摊进分母，系统性低估 decode。改用 Ollama 原生 /api/generate
的 eval_count / eval_duration 直接算 decode tok/s。
"""
import json
import pathlib
import statistics
import sys
import time
import urllib.request

HERE = pathlib.Path(__file__).parent
HOST = "http://127.0.0.1:11436"
MODEL = "gpt-oss:20b"
SIZES = [("tiny", 12), ("1k", 2000), ("5k", 10000), ("15k", 30000)]
OUT = 200


def native_call(chars):
    text = "分布式系统的核心权衡是延迟与一致性。" * max(1, chars // 18)
    body = {
        "model": MODEL, "prompt": text, "stream": False,
        "options": {"num_predict": OUT, "temperature": 0.6},
    }
    req = urllib.request.Request(HOST + "/api/generate",
        data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=420) as r:
        d = json.load(r)
    el = time.time() - t0
    ns = d.get("eval_duration") or 0
    ec = d.get("eval_count") or 0
    pc = d.get("prompt_eval_count") or 0
    pns = d.get("prompt_eval_duration") or 0
    return {
        "elapsed": round(el, 3),
        "decode_tps": round(ec / (ns / 1e9), 1) if ns else None,
        "prefill_tps": round(pc / (pns / 1e9), 1) if pns else None,
        "prompt_tokens": pc, "completion_tokens": ec,
        "source": "ollama native eval_duration",
    }


def main():
    path = HERE / "speed.json"
    spd = json.load(open(path))
    out = {}
    for tag, chars in SIZES:
        rows = [native_call(chars) for _ in range(2)]
        dec = [r["decode_tps"] for r in rows if r["decode_tps"]]
        pp = [r["prefill_tps"] for r in rows if r["prefill_tps"]]
        cell = {
            "elapsed_s": round(statistics.median([r["elapsed"] for r in rows]), 3),
            "decode_tps": round(statistics.median(dec), 1) if dec else None,
            # Ollama 的 prompt_eval_duration 在 prompt cache 命中时只计未命中部分，
            # 分母极小会算出 20 万 tok/s 的虚高值，故不纳入 prefill 指标。
            "prefill_tps": None,
            "prompt_tokens": rows[-1]["prompt_tokens"],
            "completion_tokens": rows[-1]["completion_tokens"],
            "decode_source": "ollama native eval_duration",
            "samples": len(rows),
        }
        out[tag] = cell
        print("%-5s dec=%6s tok/s pp=%7s tok/s el=%5.2fs" % (
            tag, cell["decode_tps"], cell["prefill_tps"], cell["elapsed_s"]), flush=True)
    spd["models"]["gptoss"]["idle"] = out
    spd["method"]["gptoss_calibration"] = (
        "用 Ollama 原生 /api/generate 的 eval_count/eval_duration 重测；"
        "OpenAI 兼容层的 wall 估算把 prefill 与 reasoning 摊入分母，系统性低估")
    # 并发因子按新的独占基准重算
    base = (out.get("5k") or {}).get("decode_tps") or 0
    for label, row in spd.get("concurrency", {}).items():
        if "gptoss" in row and row["gptoss"].get("decode_tps") and base:
            row["gptoss"]["idle_decode_tps"] = base
            row["gptoss"]["factor"] = round(row["gptoss"]["decode_tps"] / base, 3)
    json.dump(spd, open(path, "w"), indent=2, ensure_ascii=False)
    print("updated", path, flush=True)


if __name__ == "__main__":
    main()
