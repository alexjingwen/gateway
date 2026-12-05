"""维度五：响应时间（延迟）受控实测。

为什么单独立一维：speed 用的是 5k 上下文、200 token 输出的 decode tok/s，
衡量的是"长任务吞吐"。实时场景（网页操控、游戏、验证码、短指令）关心的是
**首 token 多快出现**、**一条短输出多久结束**，两者排序并不一致：
参数量大的模型 decode 不慢，但 prefill 与首 token 往往更迟。

测量口径：
  ttft_ms        流式首 token 延迟（prompt ≈ 60 字符，max_tokens=24）
                 取第一个非空 delta（含 reasoning/tool_calls），因为对调用方
                 来说"开始吐字"才是响应开始，无所谓它是思考还是正文。
  e2e_short_ms   同一请求完整结束的端到端时间（流式读完）
  ttft_conc2_ms  两路并发同时发同样请求时的 TTFT，反映带宽争抢下的实时可用性
  p95            与中位数一起记录，实时场景的尾延迟比均值更关键

约束：
  flash 走 gmlx，自身并发会触发 MTP mid-flight 缺陷（Cannot broadcast），
  因此并发组里 flash 最多出现一次，与生产网关的串行约束一致。

输出 latency.json，由 run_spec.py 归一化成 decision.latency（越大越好）。
"""
import json
import pathlib
import statistics
import sys
import threading
import time
import urllib.request

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))
from spec_common import MODELS, NO_THINK, selected  # noqa: E402

REPEAT = 5
WARMUP = 2
MAX_TOKENS = 24
# 实时请求的真实形态：一条短指令 + 极少量上下文
TINY_TEXT = "网页上出现一个提交按钮，下一步该做什么？只回答一句话。"


def _post_stream(host, model, text, max_tokens=MAX_TOKENS, timeout=300):
    """发流式请求，返回 (ttft_ms, e2e_ms, completion_tokens)。"""
    body = {
        "model": model,
        "messages": [{"role": "user", "content": text}],
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "stream": True,
        # 实时场景不该被思考链拖慢；与质量测试口径一致，关闭 thinking
        "stream_options": {"include_usage": True},
    }
    body.update(NO_THINK)
    req = urllib.request.Request(
        host + "/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"})
    t0 = time.time()
    ttft = None
    ct = 0
    with urllib.request.urlopen(req, timeout=timeout) as r:
        for raw in r:
            line = raw.strip()
            if not line or not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if payload == b"[DONE]":
                break
            try:
                d = json.loads(payload)
            except Exception:
                continue
            u = d.get("usage") or {}
            if u.get("completion_tokens"):
                ct = u["completion_tokens"]
            for ch in d.get("choices") or []:
                delta = ch.get("delta") or {}
                if (delta.get("content") or delta.get("reasoning")
                        or delta.get("reasoning_content") or delta.get("tool_calls")
                        or (ch.get("message") or {}).get("content")):
                    if ttft is None:
                        ttft = (time.time() - t0) * 1000.0
    e2e = (time.time() - t0) * 1000.0
    return (ttft if ttft is not None else e2e), e2e, ct


def _post_blocking(host, model, text, max_tokens=MAX_TOKENS, timeout=300):
    """非流式对照：确认流式不会引入额外开销（也用作 fallback）。"""
    body = {
        "model": model,
        "messages": [{"role": "user", "content": text}],
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "stream": False,
    }
    body.update(NO_THINK)
    req = urllib.request.Request(
        host + "/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        json.load(r)
    return (time.time() - t0) * 1000.0


def p95(vals):
    if not vals:
        return None
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round(0.95 * (len(s) - 1)))))
    return s[idx]


def measure_idle(key):
    m = MODELS[key]
    # 预热：首个请求会触发权重页/图编译，必须丢弃，否则 TTFT 被冷启动污染
    for _ in range(WARMUP):
        try:
            _post_stream(m["host"], m["id"], TINY_TEXT)
        except Exception as e:
            print("  %-7s warmup error %s" % (key, e), flush=True)
            time.sleep(1)
    ttfts, e2es, cts, blocking = [], [], [], []
    for _ in range(REPEAT):
        try:
            t, e, c = _post_stream(m["host"], m["id"], TINY_TEXT)
            ttfts.append(t)
            e2es.append(e)
            cts.append(c)
        except Exception as e:
            print("  %-7s stream error %s" % (key, e), flush=True)
        try:
            blocking.append(_post_blocking(m["host"], m["id"], TINY_TEXT))
        except Exception as e:
            print("  %-7s blocking error %s" % (key, e), flush=True)
        time.sleep(0.4)
    if not ttfts:
        return None
    return {
        "ttft_ms": round(statistics.median(ttfts), 1),
        "ttft_p95_ms": round(p95(ttfts), 1),
        "e2e_short_ms": round(statistics.median(e2es), 1),
        "e2e_blocking_ms": round(statistics.median(blocking), 1) if blocking else None,
        "completion_tokens": round(statistics.median(cts), 1) if cts else None,
        "samples": len(ttfts),
    }


def measure_concurrent(label, keys):
    """两路同时发同一条实时请求，各自记录 TTFT。"""
    box = {}
    lock = threading.Lock()

    def worker(k):
        m = MODELS[k]
        try:
            t, e, _ = _post_stream(m["host"], m["id"], TINY_TEXT)
            r = {"ttft_ms": round(t, 1), "e2e_ms": round(e, 1)}
        except Exception as e:
            r = {"error": str(e)[:160]}
        with lock:
            box[k] = r

    ths = [threading.Thread(target=worker, args=(k,)) for k in keys]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    print("  %-14s %s" % (label, {k: box.get(k, {}).get("ttft_ms") for k in keys}),
          flush=True)
    return {k: box.get(k) for k in keys}


def main():
    result = {
        "schema": 1,
        "method": {
            "prompt_chars": len(TINY_TEXT),
            "max_tokens": MAX_TOKENS,
            "repeat": REPEAT,
            "warmup": WARMUP,
            "ttft": "流式首个非空 delta（content/reasoning/tool_calls）到达时间",
            "e2e_short": "同一条短请求的完整流式结束时间",
            "concurrency": "两路并发 TTFT；flash 最多出现一次（gmlx MTP 不支持自身并发）",
            "thinking": "disabled",
        },
        "models": {},
        "concurrency": {},
    }
    print("=== 响应时间实测（TTFT / 短输出 e2e）===", flush=True)
    sel = selected()
    for key in sel:
        row = measure_idle(key)
        result["models"][key] = row
        if row:
            print("  %-7s ttft=%7.1fms (p95 %7.1f) e2e=%7.1fms blocking=%7s ms"
                  % (key, row["ttft_ms"], row["ttft_p95_ms"], row["e2e_short_ms"],
                     row["e2e_blocking_ms"]), flush=True)
        time.sleep(1.5)

    print("=== 并发 TTFT（两路）===", flush=True)
    # flash 只在自己那组出现一次
    for label, keys in (("light+mid", ["light", "mid"]),
                        ("gptoss+flash", ["gptoss", "flash"])):
        if not all(k in sel for k in keys):     # 只测子集时跳过不完整的并发组
            continue
        result["concurrency"][label] = measure_concurrent(label, keys)
        time.sleep(2)

    path = HERE / "latency.json"
    if path.exists() and len(sel) < len(MODELS):
        try:
            prev = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            prev = {}
        pm = prev.get("models") or {}
        pm.update(result["models"])
        result["models"] = pm
        pc = prev.get("concurrency") or {}
        pc.update(result.get("concurrency") or {})
        result["concurrency"] = pc
    path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print("saved", path, flush=True)


if __name__ == "__main__":
    main()
