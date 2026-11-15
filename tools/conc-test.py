#!/usr/bin/env python3
"""并发对照：N 个请求同时打到 :3000，看上游是否在 B>=2 合批时报
"Cannot broadcast array of shape (1,2,2) into shape (3,2,1)"。

用法: python3 conc-test.py [workers] [text_chars] [image:0|1]
"""
import base64
import json
import sys
import threading
import time
import urllib.error
import urllib.request

GW = "http://127.0.0.1:3000/v1/chat/completions"
CFG = "/Users/claw/.ollama-token-gateway/config.json"
IMG = "/Users/claw/.dsh/data/dsh-gateway/inbox/29-IMG_9251.png"

workers = int(sys.argv[1]) if len(sys.argv) > 1 else 2
n = int(sys.argv[2]) if len(sys.argv) > 2 else 60000
use_img = (sys.argv[3] if len(sys.argv) > 3 else "1") == "1"

cfg = json.load(open(CFG))
key = next(k for k, v in cfg["keys"].items() if v.get("active"))
HDR = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}

filler = ("历史记录：用户在调试 florr.io 自动打怪，网关串行锁被长请求占满，"
          "dsh 的 iMessage 通道因此在 300s 空闲超时后重试。")
TEXT = (filler * (n // len(filler) + 1))[:n]
B64 = base64.b64encode(open(IMG, "rb").read()).decode() if use_img else None

results = {}
lock = threading.Lock()


def one(i):
    msgs = [{"role": "system", "content": "你是助手，只回答一个字。"}]
    if B64:
        msgs.append({"role": "tool", "content": [
            {"type": "text", "text": "较早一轮工具结果里的截图（历史遗留）"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + B64}},
        ]})
    msgs.append({"role": "user",
                 "content": TEXT + f"\n\n忽略历史。只回答一个字：好（编号{i}）"})
    body = {"model": "auto", "messages": msgs, "max_tokens": 32,
            "stream": False, "temperature": 0}
    req = urllib.request.Request(GW, data=json.dumps(body).encode(),
                                 headers=HDR, method="POST")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=420) as r:
            raw = r.read().decode("utf-8", "replace")
        dt = time.time() - t0
        j = json.loads(raw)
        txt = (j.get("choices") or [{}])[0].get("message", {}).get("content", "")
        pt = (j.get("usage") or {}).get("prompt_tokens")
        out = f"OK {dt:.1f}s pt={pt} out={txt!r}"
    except urllib.error.HTTPError as e:
        out = f"HTTP {e.code} {time.time()-t0:.1f}s {e.read().decode('utf-8','replace')[:300]}"
    except Exception as e:
        out = f"FAIL {time.time()-t0:.1f}s {type(e).__name__}: {e}"
    with lock:
        results[i] = out
    print(f"[w{i}] {out}", flush=True)


print(f"=== workers={workers} text_chars={n} image={use_img} ===", flush=True)
ts = [threading.Thread(target=one, args=(i,)) for i in range(workers)]
for t in ts:
    t.start()
for t in ts:
    t.join()
bad = [v for v in results.values() if not v.startswith("OK")]
print(f"=== summary ok={len(results)-len(bad)}/{len(results)} bad={len(bad)} ===", flush=True)
