#!/usr/bin/env python3
"""异构合批对照：一个大请求 + 若干个 13-token 小探针同时/交错打到 :3000。

真实日志的形态是——iMessage 那条 116k 的请求在跑时，网关 60s 一次的心跳探针
（P:13,C:1）照样打上游，两个请求被上游合进同一 batch（B=2），随后一起 500：
Cannot broadcast array of shape (1,2,2) into shape (3,2,1)

用法: python3 het-test.py [text_chars] [probe_every_s] [probe_n]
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

n = int(sys.argv[1]) if len(sys.argv) > 1 else 60000
every = float(sys.argv[2]) if len(sys.argv) > 2 else 2.0
probe_n = int(sys.argv[3]) if len(sys.argv) > 3 else 8

cfg = json.load(open(CFG))
key = next(k for k, v in cfg["keys"].items() if v.get("active"))
HDR = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}

filler = ("历史记录：用户在调试 florr.io 自动打怪，网关串行锁被长请求占满，"
          "dsh 的 iMessage 通道因此在 300s 空闲超时后重试。")
TEXT = (filler * (n // len(filler) + 1))[:n]
B64 = base64.b64encode(open(IMG, "rb").read()).decode()

log_lines = []
lk = threading.Lock()


def say(s):
    with lk:
        print(s, flush=True)


def post(body, timeout=420, stream=False):
    req = urllib.request.Request(GW, data=json.dumps(body).encode(),
                                 headers=HDR, method="POST")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if stream:
                chunks = 0
                for line in r:
                    if line.startswith(b"data:"):
                        chunks += 1
                return f"OK {time.time()-t0:.1f}s chunks={chunks}"
            raw = r.read().decode("utf-8", "replace")
        return f"OK {time.time()-t0:.1f}s {raw[:80]}"
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code} {time.time()-t0:.1f}s {e.read().decode('utf-8','replace')[:260]}"
    except Exception as e:
        return f"FAIL {time.time()-t0:.1f}s {type(e).__name__}: {e}"


def big():
    msgs = [
        {"role": "system", "content": "你是助手，只回答一个字。"},
        {"role": "tool", "content": [
            {"type": "text", "text": "较早一轮工具结果里的截图（历史遗留）"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + B64}},
        ]},
        {"role": "user", "content": TEXT + "\n\n忽略历史。只回答一个字：好"},
    ]
    say("[BIG] " + post({"model": "auto", "messages": msgs, "max_tokens": 32,
                         "stream": True, "temperature": 0}, stream=True))


def probes():
    for i in range(probe_n):
        time.sleep(every)
        say(f"[P{i}] " + post({"model": "auto",
                               "messages": [{"role": "user", "content": "ping"}],
                               "max_tokens": 1, "stream": False, "temperature": 0},
                              timeout=420))


say(f"=== big_chars={n} probe_every={every}s probe_n={probe_n} ===")
tb = threading.Thread(target=big)
tp = threading.Thread(target=probes)
tb.start(); tp.start()
tb.join(); tp.join()
say("=== done ===")
