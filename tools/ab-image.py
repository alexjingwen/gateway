#!/usr/bin/env python3
"""A/B 对照：同一条大 prompt，纯文本 vs 带一张图，看是否只有带图路径会炸。

用法: python3 ab-image.py [text_chars]
结果打到 stdout，逐行以 [A] / [B] 开头，便于 grep。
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

n = int(sys.argv[1]) if len(sys.argv) > 1 else 30000

cfg = json.load(open(CFG))
key = next(k for k, v in cfg["keys"].items() if v.get("active"))
hdr = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}

# 造一段与真实会话同量级的文本负载
filler = ("历史记录：用户在调试 florr.io 自动打怪，网关串行锁被长请求占满，"
          "dsh 的 iMessage 通道因此在 300s 空闲超时后重试。")
text = (filler * (n // len(filler) + 1))[:n]

base_msgs = [
    {"role": "system", "content": "你是助手，只回答一个字。"},
    {"role": "user", "content": text + "\n\n上面是历史，忽略它。请只回答一个字：好"},
]


def call(tag, msgs, timeout=240):
    body = {"model": "auto", "messages": msgs, "max_tokens": 32, "stream": False,
            "temperature": 0}
    req = urllib.request.Request(GW, data=json.dumps(body).encode(),
                                 headers=hdr, method="POST")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
        dt = time.time() - t0
        try:
            j = json.loads(raw)
            txt = (j.get("choices") or [{}])[0].get("message", {}).get("content", "")
            usage = j.get("usage", {})
        except Exception:
            txt, usage = raw[:200], {}
        print(f"[{tag}] OK {dt:.1f}s prompt_tokens={usage.get('prompt_tokens')} out={txt!r}", flush=True)
        return True
    except urllib.error.HTTPError as e:
        dt = time.time() - t0
        body = e.read().decode("utf-8", "replace")[:400]
        print(f"[{tag}] HTTP {e.code} {dt:.1f}s {body}", flush=True)
        return False
    except Exception as e:
        dt = time.time() - t0
        print(f"[{tag}] FAIL {dt:.1f}s {type(e).__name__}: {e}", flush=True)
        return False


b64 = base64.b64encode(open(IMG, "rb").read()).decode()
img_msgs = [
    {"role": "system", "content": "你是助手，只回答一个字。"},
    {"role": "tool", "content": [
        {"type": "text", "text": "较早一轮工具结果里的截图（历史遗留）"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}},
    ]},
    {"role": "user", "content": text + "\n\n上面是历史，忽略它。请只回答一个字：好"},
]

print(f"=== text_chars={n} img_bytes={len(b64)//1024}KB(base64) ===", flush=True)
a = call("A-纯文本", base_msgs)
b = call("B-带旧图", img_msgs)
print(f"=== summary text_ok={a} image_ok={b} ===", flush=True)
