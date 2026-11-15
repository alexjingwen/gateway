#!/usr/bin/env python3
"""流式对照：真实失败请求全是 stream=true。这里把 stream / tools / image 拆开测。

用法: python3 stream-test.py [text_chars] [image:0|1] [tools:0|1]
"""
import base64
import json
import sys
import time
import urllib.error
import urllib.request

GW = "http://127.0.0.1:3000/v1/chat/completions"
CFG = "/Users/claw/.ollama-token-gateway/config.json"
IMG = "/Users/claw/.dsh/data/dsh-gateway/inbox/29-IMG_9251.png"
SESS = ("/Users/claw/.dsh/sessions/--Users-claw-WorkBuddy-2026-11-02-22-33-32--/"
        "session-b9db8657-3d05-4d40-a3a4-2293e2aaa341/session.v4.jsonl.zstd")

n = int(sys.argv[1]) if len(sys.argv) > 1 else 60000
use_img = (sys.argv[2] if len(sys.argv) > 2 else "1") == "1"
use_tools = (sys.argv[3] if len(sys.argv) > 3 else "1") == "1"

cfg = json.load(open(CFG))
key = next(k for k, v in cfg["keys"].items() if v.get("active"))
HDR = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}

tools = []
if use_tools:
    import subprocess
    raw = subprocess.run(["zstd", "-dc", SESS], capture_output=True).stdout.decode("utf-8", "replace")
    for ln in raw.splitlines():
        if '"request/header"' in ln:
            try:
                tools = json.loads(ln)["data"]["header"].get("tools") or []
            except Exception:
                pass
print(f"tools={len(tools)} names={[t.get('name') for t in tools][:8]}", flush=True)

filler = ("历史记录：用户在调试 florr.io 自动打怪，网关串行锁被长请求占满，"
          "dsh 的 iMessage 通道因此在 300s 空闲超时后重试。")
TEXT = (filler * (n // len(filler) + 1))[:n]

msgs = [{"role": "system", "content": "你是助手，只回答一个字。"}]
if use_img:
    b64 = base64.b64encode(open(IMG, "rb").read()).decode()
    msgs.append({"role": "tool", "content": [
        {"type": "text", "text": "较早一轮工具结果里的截图（历史遗留）"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}},
    ]})
msgs.append({"role": "user", "content": TEXT + "\n\n忽略历史。只回答一个字：好"})

body = {"model": "auto", "messages": msgs, "max_tokens": 32768,
        "stream": True, "temperature": 0}
if tools:
    body["tools"] = tools
    body["tool_choice"] = "auto"

print(f"=== stream=true chars={n} image={use_img} tools={use_tools} ===", flush=True)
req = urllib.request.Request(GW, data=json.dumps(body).encode(), headers=HDR, method="POST")
t0 = time.time()
chunks = 0
try:
    with urllib.request.urlopen(req, timeout=420) as r:
        for line in r:
            if line.startswith(b"data:"):
                payload = line[5:].strip()
                if payload == b"[DONE]":
                    break
                chunks += 1
                if chunks <= 2:
                    print("  first:", payload[:160], flush=True)
    print(f"[STREAM] OK {time.time()-t0:.1f}s chunks={chunks}", flush=True)
except urllib.error.HTTPError as e:
    print(f"[STREAM] HTTP {e.code} {time.time()-t0:.1f}s {e.read().decode('utf-8','replace')[:300]}", flush=True)
except Exception as e:
    print(f"[STREAM] FAIL {time.time()-t0:.1f}s {type(e).__name__}: {e} chunks={chunks}", flush=True)
