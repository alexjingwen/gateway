#!/usr/bin/env python3
"""回归：上下文预算裁剪（_est_msg_tokens / _drop_oldest_turn / _fit_messages_to_budget）。

背景（2026-11-15 08:02 真实故障）：
  会话涨到 139332 token，gateway 的 _MODEL_CONTEXT_WINDOWS 没有 qwen3.8-flash-next
  条目 → 回落到 "*": 262144 → 判定"远未超限"：
    · 一条历史都没删（日志却打了"截短历史"，误导）
    · 反而把工具请求的 max_tokens 从 8192 压到 328
  而上游 prefill 实测 ~796 tok/s，139332 token 需要 ~175s，
  客户端 122.7s 就断开 → 永远拿不到回复，还占住串行锁 104~214s。

本测试锁住四条不变量：
  ① 估算不能高估到失真（旧版 len*1.1 对英文/代码高估 1.85 倍）
  ② 裁剪必须**按轮**，不能切断 assistant.tool_calls 与 role=tool 结果
  ③ 裁剪必须先删历史、保住输出预算，不能一上来就把 max_tokens 压到几百
  ④ 只剩当前轮还超限时才压输出，且不低于 256
"""

import ast
import json
import os
import sys
from typing import Dict, List

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "token-gateway.py")

PASS = 0
FAIL = 0


def check(name, got, expect):
    global PASS, FAIL
    ok = got == expect
    if ok:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name}: got={got!r} expect={expect!r}")


def check_true(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")


def load_module(src_path):
    """从源码抽真实函数定义后 exec（不是复制逻辑），保证测的是要上线的那份代码。"""
    tree = ast.parse(open(src_path, encoding="utf-8").read())
    wanted = {"_est_msg_tokens", "_est_text_tokens", "_est_tools_tokens",
              "_drop_oldest_turn", "_fit_messages_to_budget"}
    nodes = [n for n in tree.body
             if isinstance(n, ast.FunctionDef) and n.name in wanted]
    found = {n.name for n in nodes}
    missing = wanted - found
    if missing:
        raise SystemExit(f"源码里找不到这些定义：{sorted(missing)}")
    ns = {"json": json, "Dict": Dict, "List": List}
    for n in nodes:
        exec(compile(ast.Module(body=[n], type_ignores=[]), "<gateway>", "exec"), ns)
    return ns


NS = load_module(SRC)
est = NS["_est_msg_tokens"]
fit = NS["_fit_messages_to_budget"]

print("① token 估算（旧版 len*1.1 高估 1.85~2.1 倍）")
# 纯 ASCII 英文：约 3.8 char/token
_en = "a" * 3800
check("3800 ASCII chars ≈ 1000 token", est({"content": _en}), 1001)
# 纯 CJK：约 1.7 char/token
_cn = "中" * 1700
check("1700 CJK chars ≈ 1000 token", est({"content": _cn}), 1001)
# 空与非法内容不炸
check("空内容", est({"content": ""}), 1)
# 图片块按 1024 token 计（旧版 join 成空串后算 1，等于预算里不存在）
check("纯图片块 ≈ 1024 token", est({"content": [{"type": "image"}]}), 1024)
check("图 + 文本累加", est({"content": [{"type": "image"},
                                        {"type": "text", "text": "a" * 3800}]}), 2025)
# 用两条真实线上数据标定：估算与上游真实 prompt_tokens 的偏差必须在 ±20% 内
#   08:02 会话：234291 字符 → 上游 139332 token
#   08:15 验证：26448 字符 → 上游 13227 token
for _chars, _real, _label in ((234291, 139332, "08:02 线上会话"),
                              (26448, 13227, "08:15 验证请求")):
    _e = est({"content": "中" * _chars})
    _r = _e / _real
    check_true(f"{_label} 估算偏差 ±20%（est={_e} real={_real} ratio={_r:.2f}）",
               0.8 <= _r <= 1.2)

print("\n② 按轮裁剪：不切断 tool_calls 与 tool 结果")
def build_session(turns, pad=0):
    """造一个带工具调用的会话：system + N 轮 (user / assistant.tool_calls / tool / assistant)。"""
    msgs = [{"role": "system", "content": "sys"}]
    for i in range(turns):
        msgs.append({"role": "user", "content": ("问题%d " % i) * 50 + "x" * pad})
        msgs.append({"role": "assistant", "content": "",
                     "tool_calls": [{"id": "c%d" % i, "type": "function",
                                     "function": {"name": "f", "arguments": "{}"}}]})
        msgs.append({"role": "tool", "tool_call_id": "c%d" % i,
                     "content": "y" * (200 + pad)})
        msgs.append({"role": "assistant", "content": "答复%d" % i})
    return msgs

msgs = build_session(10, pad=8000)
res = fit(msgs, 49152, 8192, 8192)
check_true("触发裁剪", res["truncated"] and res["dropped_turns"] > 0, res)
check_true("system 保留在 index 0", msgs[0]["role"] == "system")
check_true("最后一条（当前轮）保留", msgs[-1]["content"] == "答复9")
# 关键不变式：不存在"孤儿 tool 消息"（role=tool 的前一条必须是带 tool_calls 的 assistant）
orphan = []
for i, m in enumerate(msgs):
    if m.get("role") == "tool":
        prev = msgs[i - 1] if i else {}
        if not (prev.get("role") == "assistant" and prev.get("tool_calls")):
            orphan.append(i)
check("无孤儿 tool 消息", orphan, [])
# 反向：也不存在"tool_calls 没有结果"的悬空 assistant
dangling = []
for i, m in enumerate(msgs):
    if m.get("role") == "assistant" and m.get("tool_calls"):
        nxt = msgs[i + 1] if i + 1 < len(msgs) else {}
        if nxt.get("role") != "tool":
            dangling.append(i)
check("无悬空 tool_calls", dangling, [])

print("\n③ 先删历史，保住输出预算（旧版会把 8192 压到 328）")
msgs = build_session(10)
res = fit(msgs, 49152, 8192, 8192)
check_true("工具请求 max_tokens 仍是 8192（未被挤）", res["max_tokens"] == 8192, res)
check_true("未触发压输出", not res["squeezed"], res)
check_true("prompt 估算已落到 48k 以内", res["prompt_tokens"] <= 49152, res)

print("\n④ 只剩当前轮仍超限 → 压输出，且不低于 256")
# 单轮但最后一问本身巨大（无法再删历史）
huge = [{"role": "system", "content": "s"},
        {"role": "user", "content": "z" * 400000},
        {"role": "assistant", "content": "ok"}]
res = fit(huge, 49152, 8192, 8192)
check_true("历史删无可删 → 压输出预算", res["squeezed"], res)
check_true("压输出不低于 256", res["max_tokens"] >= 256, res)
check_true("messages 未被删空", len(huge) == 3, len(huge))

print("\n⑤ 未超限时不得改动请求")
small = [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"},
         {"role": "assistant", "content": "hello"}]
res = fit(small, 49152, 4096, 0)
check("未超限：truncated=False", res["truncated"], False)
check("未超限：max_tokens 原样", res["max_tokens"], 4096)
check("未超限：消息条数不变", len(small), 3)

print("\n⑥ 真实故障回归：139k 上下文 + 48k 上限")
# 复刻 08:02：约 234k 字符（旧估算 257720）的混合会话，10 轮工具调用
fault = build_session(10, pad=8000)
_res = fit(fault, 49152, 8192, 8192)
check_true("prompt 被裁到 48k 预算内", _res["prompt_tokens"] + 8192 + 4096 <= 49152 + 4096, _res)
check_true("max_tokens 保住 8192", _res["max_tokens"] == 8192, _res)
check_true("发生裁剪", _res["dropped_turns"] > 0, _res)
# 估算的 prefill 时延必须落在客户端耐心（122s）以内：796 tok/s
_secs = _res["prompt_tokens"] / 796
check_true(f"预计 prefill {_secs:.1f}s < 122s 客户端耐心", _secs < 122)

print("\n⑦ 前缀稳定性：一次删到位，之后只追加（APC 命中的前提）")
# 上游 APC 是前缀缓存：追加消息不改变前缀，删消息才会。
# 若每轮只删到"刚好装下"，下一轮必再删一轮 → 前缀每轮都变 → cached_tokens 恒为 0。
# 实测（2026-11-15）：截短后的两条请求 p=16402 / p=32542 全部 cached=0，
# 而截短前同会话 p=142474 cached=141942（99.6%）。
msgs = build_session(12, pad=8000)
res1 = fit(msgs, 49152, 8192, 8192)
check_true("首轮触发裁剪", res1["truncated"], res1)
kept_after_first = [dict(m) for m in msgs]          # 截短后保留的完整列表
prefix = kept_after_first[:-1]                       # 除最后一条外都是"前缀"
# 追加一整轮新对话（模拟 dsh 下一轮）
msgs.append({"role": "user", "content": "下一个问题"})
msgs.append({"role": "assistant", "content": "答复"})
res2 = fit(msgs, 49152, 8192, 8192)
check("追加一轮不应再次触发裁剪", res2["truncated"], False)
check_true("前缀逐条未变（缓存可命中）", msgs[:len(prefix)] == prefix,
           f"len(prefix)={len(prefix)} len(msgs)={len(msgs)}")

# 滞回的直接效果：裁剪后水位必须落在 70% 以内，才留得出"接下来几轮只追加"的余量
check_true("裁剪后 prompt+输出+冗余 ≤ 70% 水位",
           res1["prompt_tokens"] + 8192 + 4096 <= int(49152 * 0.7),
           res1)
# 对照：关掉滞回（target_ratio=1.0）时会多留历史、水位更高 → 下一轮更容易再次裁剪
m_loose = build_session(12, pad=8000)
fit(m_loose, 49152, 8192, 8192, target_ratio=1.0)
check_true("无滞回时保留更多历史（水位更贴近上限）", len(m_loose) >= len(prefix),
           f"loose={len(m_loose)} hysteretic={len(prefix)}")

print("\n⑤ tools 固定开销必须计入预算（2026-11-15 后续修正）")
est_tools = NS["_est_tools_tokens"]
# 造一份与 dsh 同量级的工具表：235 个工具，每个约 320 字符 schema。
# 这是实测反推出来的规模：dsh 带 235 个工具时，上游 prompt 比 messages 估算多出
# 约 20000 token（65020~72648 的实测值减去 messages 部分）。
def build_tools(n, per=324):
    out = []
    for i in range(n):
        params = {"type": "object",
                  "properties": {"arg": {"type": "string", "description": "d" * 40}},
                  "required": ["arg"]}
        name = "tool_%03d" % i
        desc = ("Do something useful number %d for the caller. " % i) * 2
        # 用 description 补齐到 per 字符附近，贴近真实 schema 的体量
        pad = max(0, per - len(name) - len(desc) - 120)
        out.append({"type": "function",
                    "function": {"name": name, "description": desc + "x" * pad,
                                 "parameters": params}})
    return out

_tools = build_tools(235)
_t_tok = est_tools(_tools)
check_true(f"235 个工具估算 {_t_tok} token，落在 12000~32000（实测约 20000）",
           12000 <= _t_tok <= 32000, f"est={_t_tok}")
check("空 tools → 0", est_tools(None), 0)
check("空列表 → 0", est_tools([]), 0)
check("非法类型不炸 → 0", est_tools("not-a-list"), 0)

# 关键：同一份会话，计入 tools 后必须裁得更狠，且总量真的收敛到上限内
m_no = build_session(12, pad=8000)
r_no = fit(m_no, 49152, 8192, 8192, tool_tokens=0)
m_yes = build_session(12, pad=8000)
r_yes = fit(m_yes, 49152, 8192, 8192, tool_tokens=_t_tok)
check_true("计入 tools 后保留的历史更少", len(m_yes) < len(m_no),
           f"with_tools={len(m_yes)} without={len(m_no)}")
check_true("计入 tools 后总占用真的收敛到上限内",
           r_yes["prompt_tokens"] + r_yes["tool_tokens"] + r_yes["max_tokens"] + 4096 <= 49152,
           f"{r_yes['prompt_tokens']}+{r_yes['tool_tokens']}+{r_yes['max_tokens']}+4096")
check("avail = context - tool_tokens", r_yes["avail"], 49152 - _t_tok)

# 旧行为的对照：不计 tools 时，留给 messages 的空间仍是整个上限，
# 于是"上限"就管不住真实发了多少 —— 实际总量会超出一个工具表的量（这正是要修的 bug）。
# 这里断言的是**被授予的空间**而不是某个 fixture 的实际占用：按整轮删历史会向下
# 过冲，实际 prompt 未必顶到上限，但闸门放行的天花板确实被突破了。
check("不计 tools 时留给 messages 的空间 = 整个上限", r_no["avail"], 49152)
check_true("不计 tools 时天花板被突破工具表那么多（复现原缺陷）",
           r_no["avail"] + _t_tok > 49152,
           f"avail={r_no['avail']}+tools={_t_tok}")

# 极端兜底：工具表比上限还大时不能算出负数 max_tokens
m_odd = build_session(4, pad=2000)
r_odd = fit(m_odd, 49152, 8192, 8192, tool_tokens=60000)
check_true("工具表超过上限时仍给出可用的 max_tokens（≥256）", r_odd["max_tokens"] >= 256, r_odd)
check_true("工具表超过上限时不抛异常且有 avail 下限", r_odd["avail"] >= 4096 + 512, r_odd)

print(f"\n{'=' * 50}\n通过 {PASS} / 失败 {FAIL}")
sys.exit(1 if FAIL else 0)
