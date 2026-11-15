#!/usr/bin/env python3
"""端到端验证：截短后的前缀稳定性 —— 追加一轮必须命中 APC 前缀缓存。

不变量：截短一次之后，接下来几轮只是**追加**消息，前缀逐字节不变，
上游 cached_tokens 应该接近 prompt_tokens，ttft 从 40s 量级掉到 2s 量级。

对照组是"每次只删到刚好装下"（target_ratio=1.0）：那样每轮都再删一轮，
前缀每轮都变，cached_tokens 恒为 0。这一点已在 2026-11-15 的线上日志里观测到
（p=16402 / p=32542 两条 cached=0，而同会话未截短时 p=142474 cached=141942）。
"""
import json
import os
import re
import sys
import time
import urllib.request

urllib.request.getproxies = lambda: {}

GW = "http://127.0.0.1:3000"
CFG = os.path.expanduser("~/.ollama-token-gateway/config.json")
GMLX_LOG = "/Users/claw/.cache/gmlx/server-127-0-0-1-8090.log"
KEY = next(iter(json.load(open(CFG))["keys"]))
NONCE = "run-%d" % int(time.time())

BLOCK = ("这是用于撑大上下文的占位历史内容，包含中文说明与代码片段。" * 300)


def base_msgs(turns=8):
    msgs = [{"role": "system", "content": "你是执行任务的助手。批次=" + NONCE}]
    for i in range(turns):
        msgs.append({"role": "user", "content": "[第%d轮] %s" % (i, BLOCK)})
        msgs.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": "c%d" % i, "type": "function",
             "function": {"name": "run", "arguments": json.dumps({"i": i})}}]})
        msgs.append({"role": "tool", "tool_call_id": "c%d" % i, "content": "ok %d" % i})
        msgs.append({"role": "assistant", "content": "第%d轮完成。" % i})
    return msgs


def send(msgs):
    body = {"model": "qwen3.8-flash-next", "messages": msgs, "stream": True,
            "max_tokens": 2048,
            "tools": [{"type": "function", "function": {
                "name": "run", "description": "run",
                "parameters": {"type": "object", "properties": {}}}}]}
    req = urllib.request.Request(
        GW + "/v1/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode(),
        headers={"Authorization": "Bearer " + KEY, "Content-Type": "application/json"},
        method="POST")
    t0 = time.time()
    ttft = None
    with urllib.request.urlopen(req, timeout=300) as r:
        for raw in r:
            s = raw.decode("utf-8", "replace").strip()
            if not s.startswith("data:"):
                continue
            if ttft is None:
                ttft = time.time() - t0
            if s[5:].strip() == "[DONE]":
                break
    return ttft, time.time() - t0


def last_prefills(n=2):
    pat = re.compile(r"Prefill completed: request=(\w+) prompt_tokens=(\d+) cached_tokens=(\d+)")
    out = []
    for ln in open(GMLX_LOG, errors="replace"):
        m = pat.search(ln)
        if m:
            out.append((int(m.group(2)), int(m.group(3))))
    return out[-n:]


def main():
    msgs = base_msgs()
    chars = sum(len(m["content"]) for m in msgs if isinstance(m.get("content"), str))
    print("会话 %d 条，字符 ≈ %d（份额够大，必触发截短）" % (len(msgs), chars), flush=True)

    t1, tot1 = send(msgs)
    print("第1轮：ttft=%.1fs 总=%.1fs（首次，截短后前缀全新，命中 0 属正常）" % (t1, tot1), flush=True)

    # 追加一轮（模拟 dsh 下一步）——前缀必须一字节不变
    msgs.append({"role": "user", "content": "接着处理下一项"})
    msgs.append({"role": "assistant", "content": "好的"})
    msgs.append({"role": "user", "content": "只回复两个字：完成"})
    t2, tot2 = send(msgs)
    print("第2轮：ttft=%.1fs 总=%.1fs（应命中缓存）" % (t2, tot2), flush=True)

    pf = last_prefills(2)
    print("\n上游 prefill 记录（prompt / cached / 命中率）：")
    for p, c in pf:
        print("  p=%-7d cached=%-7d %5.1f%%" % (p, c, 100.0 * c / p if p else 0))

    ok = len(pf) >= 2 and pf[-1][0] > 0 and (pf[-1][1] / pf[-1][0]) >= 0.8
    print("\n%s 第二轮命中率 ≥80%%（前缀稳定，APC 生效）" % ("✅" if ok else "❌"))
    print("%s 第二轮 ttft=%.1fs %s" % ("✅" if t2 < 10 else "⚠️", t2,
                                      "(应 <10s)" if t2 < 10 else "(未达预期)"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
