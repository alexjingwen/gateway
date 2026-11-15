#!/usr/bin/env python3
"""端到端验证：qwen3.8-flash-next 的 48k 操作上限是否真的把长上下文截短了。

复刻 2026-11-15 08:02 的真实故障形态：多轮工具会话 + 十几万 token 上下文。
关注三点：
  1. 网关日志是否出现「截短历史消息：删 N 轮 → ... (context=49152)」
  2. 首字延迟（TTFT）是否落回 dsh 的 122s 耐心以内
  3. 工具调用是否仍然完整（max_tokens 没被压到几百）
"""
import json
import os
import sys
import time
import urllib.request

urllib.request.getproxies = lambda: {}

GW = "http://127.0.0.1:3000"
CFG = os.path.expanduser("~/.ollama-token-gateway/config.json")
KEY = next(iter(json.load(open(CFG))["keys"]))

BLOCK = "这是用于撑大上下文的占位历史内容，包含一段中文说明与若干代码片段。" * 400


def build_msgs(turns=8, with_tools=True):
    msgs = [{"role": "system", "content": "你是一个执行任务的助手。"}]
    for i in range(turns):
        msgs.append({"role": "user", "content": "[第%d轮] %s" % (i, BLOCK)})
        msgs.append({
            "role": "assistant", "content": "",
            "tool_calls": [{"id": "call_%d" % i, "type": "function",
                            "function": {"name": "run", "arguments": json.dumps({"i": i})}}],
        })
        msgs.append({"role": "tool", "tool_call_id": "call_%d" % i,
                     "content": "ok %d" % i})
        msgs.append({"role": "assistant", "content": "第%d轮完成。" % i})
    msgs.append({"role": "user", "content": "现在只回复两个字：完成"})
    return msgs


def main():
    chars = 0
    msgs = build_msgs()
    for m in msgs:
        c = m.get("content")
        if isinstance(c, str):
            chars += len(c)
    body = {
        "model": "qwen3.8-flash-next",
        "messages": msgs,
        "stream": True,
        "max_tokens": 4096,
        "tools": [{"type": "function",
                   "function": {"name": "run", "description": "run",
                                "parameters": {"type": "object", "properties": {}}}}],
    }
    print("消息 %d 条，字符总量 ≈ %d" % (len(msgs), chars), flush=True)

    req = urllib.request.Request(
        GW + "/v1/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode(),
        headers={"Authorization": "Bearer " + KEY, "Content-Type": "application/json"},
        method="POST")
    t0 = time.time()
    ttft = None
    out = []
    try:
        with urllib.request.urlopen(req, timeout=240) as r:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                if ttft is None:
                    ttft = time.time() - t0
                try:
                    d = json.loads(payload)
                except Exception:
                    continue
                for ch in d.get("choices") or []:
                    c = (ch.get("delta") or {}).get("content")
                    if c:
                        out.append(c)
    except Exception as e:
        print("❌ 请求失败 %.1fs: %s: %s" % (time.time() - t0, type(e).__name__, e))
        return 1

    total = time.time() - t0
    print("首字 %s，总耗时 %.1fs" % ("%.1fs" % ttft if ttft else "无", total))
    print("回复:", ("".join(out))[:80])
    ok = ttft is not None and ttft < 122 and total < 240
    print("✅ 首字在 122s 客户端耐心以内" if ok else "❌ 仍超出客户端耐心")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
