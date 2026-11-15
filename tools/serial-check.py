#!/usr/bin/env python3
"""串行闸门验收：两个大请求同时发，看是"排队串行"（T2≈2×T1）还是"真并发"（T1≈T2）。

刻意用互不相同的正文，避免 gmlx 的 APC 前缀缓存命中把耗时压平。
"""
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

GW = "http://127.0.0.1:3000/v1/chat/completions"
CFG = "/Users/claw/.ollama-token-gateway/config.json"
n = int(sys.argv[1]) if len(sys.argv) > 1 else 40000

cfg = json.load(open(CFG))
key = next(k for k, v in cfg["keys"].items() if v.get("active"))
HDR = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}

filler = ("历史记录：用户在调试 florr.io 自动打怪，网关串行锁被长请求占满，"
          "dsh 的 iMessage 通道因此在 300s 空闲超时后重试。")
res = {}
lk = threading.Lock()


def one(i):
    # 每路都插一段唯一噪声，确保前缀缓存不命中
    noise = "".join(f"[{i}-{k}]" for k in range(n // 8))
    body = {"model": "auto", "max_tokens": 32, "stream": False, "temperature": 0,
            "messages": [{"role": "user",
                          "content": noise + "\n" + filler * 50 + "\n只回答一个字：好"}]}
    req = urllib.request.Request(GW, data=json.dumps(body).encode(), headers=HDR, method="POST")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            raw = r.read().decode("utf-8", "replace")
        j = json.loads(raw)
        pt = (j.get("usage") or {}).get("prompt_tokens")
        out = f"OK {time.time()-t0:.1f}s pt={pt}"
    except urllib.error.HTTPError as e:
        out = f"HTTP {e.code} {time.time()-t0:.1f}s {e.read().decode('utf-8','replace')[:200]}"
    except Exception as e:
        out = f"FAIL {time.time()-t0:.1f}s {type(e).__name__}: {e}"
    with lk:
        res[i] = out
    print(f"[w{i}] started@+{t0-ORIGIN:.1f}s -> {out}", flush=True)


print(f"=== serial-gate check chars={n} x2 ===", flush=True)
ORIGIN = time.time()
ts = [threading.Thread(target=one, args=(i,)) for i in range(2)]
for t in ts:
    t.start()
for t in ts:
    t.join()
d = [float(v.split()[1].rstrip("s")) for v in res.values() if v.startswith("OK")]
if len(d) == 2:
    verdict = "串行（第二路明显更慢）" if max(d) > 1.6 * min(d) else "并发（两路几乎同长）"
    print(f"=== durations={[round(x,1) for x in d]} ratio={max(d)/min(d):.2f} -> {verdict} ===")
else:
    print("=== 有失败，无判定 ===")
