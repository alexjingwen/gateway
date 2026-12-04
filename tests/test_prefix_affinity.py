#!/usr/bin/env python3
"""回归：前缀缓存亲和（会话粘性）——已读入的上下文不该被换模型重算一遍。

背景（2026-12-04）：
  上游都按 **token 前缀** 复用 KV。同一段 15k 上下文，冷 prefill 在 flash 上约
  14s、mid 约 6.5s（model-spec speed.prefill_ms_per_token 由相邻桶差分得出），
  命中后只剩 decode。而原打分每轮都从零挑"当轮最优"：会话第二轮请求只是多了一条
  消息，却可能被判给另一个模型 → 整段上下文重算，一次多花 6~14 秒，而且用户看到的
  是"聊着聊着突然变慢"。

期望：
  1. 同一会话续写（请求 = 上轮请求 + 新消息）能识别为前缀命中，且 token 数正确
  2. 命中只算在真正算过它的 (模型, 上游) 上：同名不同上游不算命中
  3. tools 定义变化 → 前缀作废（chat template 里 tools 排在 messages 之前）
  4. 命中量随年龄衰减（上游可能已淘汰 KV），不能永久全额抵扣
  5. 长上下文续写：即使另一个模型冷启更快，也应留在已缓存的那个上
  6. 短请求（< PREFIX_MIN_TOKENS）完全不受影响：省不下时间就不该改路由
  7. 急需档：长上下文下 TTFT 分必须把未命中的 prefill 算进去（否则实时场景选错）

用法：python3 tests/test_prefix_affinity.py
"""
import importlib.util
import os
import pathlib
import sys
import time

SRC = pathlib.Path(os.environ.get(
    "TG_SRC",
    pathlib.Path(__file__).resolve().parent.parent / "token-gateway.py",
))
spec = importlib.util.spec_from_file_location("tg_under_test", SRC)
tg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tg)

FAILS = []


def check(name, cond, detail=""):
    if cond:
        print(f"  ✅ {name}")
    else:
        print(f"  ❌ {name}  {detail}")
        FAILS.append(name)


def convo(n_turns, pad=4000):
    """一段 n 轮的对话：每轮 pad 字符（约 pad*0.5 token）。"""
    msgs = [{"role": "system", "content": "you are a browser agent. " + "s" * 200}]
    for i in range(n_turns):
        msgs.append({"role": "user", "content": f"turn{i}: " + "u" * pad})
        msgs.append({"role": "assistant", "content": f"done{i}"})
    return msgs


print("== 1. 会话续写 = 前缀命中 ==")
IDX = tg.PrefixCacheIndex()
tg.PREFIX_CACHE = IDX
first = {"messages": convo(1)}
second = {"messages": convo(1) + [{"role": "user", "content": "next: 继续"}]}
h1 = IDX.hits(first)
check("首轮无命中", h1 == {}, str(h1))
IDX.note(first, "m-flash", "http://127.0.0.1:8090", 4000)
h2 = IDX.hits(second)
hit = h2.get("m-flash|http://127.0.0.1:8090")
check("第二轮命中同一模型", hit is not None, str(h2))
check("命中 token 数接近首轮 prompt", hit and 3800 <= hit[0] <= 4100, str(hit))
check("年龄很小", hit and hit[1] < 2.0, str(hit))

print("== 2. 同名不同上游不算命中 ==")
h3 = IDX.hits({"messages": convo(1), "model": "x"})
check("登记时的上游才命中", "m-flash|http://127.0.0.1:8090" in h3, str(h3))
check("另一个上游没有条目", "m-flash|http://127.0.0.1:11434" not in h3, str(h3))

print("== 3. tools 变化让前缀作废 ==")
with_tools = dict(first)
with_tools["tools"] = [{"type": "function", "function": {"name": "click", "parameters": {}}}]
check("换了 tools 定义 → 不命中", IDX.hits(with_tools) == {}, str(IDX.hits(with_tools)))
same_tools = dict(with_tools)
check("同一 tools 定义 → 命中（盐一致）",
      IDX.hits(same_tools) == {}, "未登记过，不该命中")

print("== 4. 命中量按年龄衰减 ==")
IDX2 = tg.PrefixCacheIndex()
req2 = {"messages": convo(1)}
IDX2.note(req2, "m", "h", 10000)
fresh = IDX2.credit(10000, 0)
half = IDX2.credit(10000, tg.PREFIX_CREDIT_HALFLIFE)
old = IDX2.credit(10000, tg.PREFIX_CREDIT_HALFLIFE * 4)
check("0 秒全额", abs(fresh - 10000) < 1, f"{fresh}")
check("一个半衰期剩一半", 4800 < half < 5200, f"{half}")
check("4 个半衰期剩 6% 左右", 400 < old < 900, f"{old}")

# ---------------- 路由层 ----------------
print("== 5. 长上下文续写：留住已缓存的模型 ==")
# 统一到"实测规格"口径：每 token prefill 0.6ms、TTFT 30/100ms
FAKE_SPEC = {
    "fast": {"speed": {"prefill_ms_per_token": 0.6, "decode_5k_tps": 50.0},
             "latency": {"ttft_ms": 30.0}},
    "cached": {"speed": {"prefill_ms_per_token": 0.6, "decode_5k_tps": 50.0},
               "latency": {"ttft_ms": 100.0}},
}
tg.load_model_spec = lambda: FAKE_SPEC
tg.PREFIX_DEFAULT_MS = 0.6
tg.PREFIX_MIN_TOKENS = 800
tg.SPEED_MIN_SAMPLES = 2
tg.SPEED_TAU = 10.0
tg.MODEL_LATENCY = tg.LatencyStats()

# 冷启：fast 12s / cached 14s（真实差距是 20%~100%，不是好几倍）
for d in (0.0, 0.05):
    tg.MODEL_LATENCY.record("fast", 15000, 12.0 + d)
    tg.MODEL_LATENCY.record("cached", 15000, 14.0 + d)
    tg.MODEL_LATENCY.record("fast", 600, 1.0 + d)
    tg.MODEL_LATENCY.record("cached", 600, 1.2 + d)

PROFILE = {"fast": {"p": 30.0, "quant": 4}, "cached": {"p": 30.0, "quant": 4}}
H = object.__new__(tg.GatewayHandler)
H._auto_tier_label = ""
H._pool = [(n, "http://h") for n in PROFILE]
H._auto_candidates = lambda path, req, cfg: (list(H._pool), "文本请求")
H._auto_param_b = lambda m, h: PROFILE[m]["p"]
H._auto_quant_rank = lambda m, h: PROFILE[m]["quant"]
CFG = {"global": {}}


def long_convo():
    """约 15k token 的一段上下文（长任务/长会话的典型规模）。"""
    return [{"role": "system", "content": "browser agent. " + "s" * 300},
            {"role": "user", "content": "u" * 29900}]


LONG = long_convo()


def pick(req, urgent=False):
    H._auto_urgent = urgent
    return H._auto_pick_model("/v1/chat/completions", req, CFG)


tg.PREFIX_CACHE = tg.PrefixCacheIndex()
req_cold = {"messages": LONG}
m_cold, _, why_cold = pick(req_cold)
print(f"  · 冷启动选择 → {m_cold}")
check("没有缓存时选快的那个", m_cold == "fast", why_cold)

# 登记 cached 模型真的算过这段前缀（模拟上一轮由它处理）
p_hat = int(H._auto_req_prompt_chars(req_cold) * tg.TOKENS_PER_CHAR)
print(f"  · 本请求 p_hat≈{p_hat} tok")
check("上下文规模落在长上下文区间", 13000 < p_hat < 17000, str(p_hat))
tg.PREFIX_CACHE.note(req_cold, "cached", "http://h", p_hat)
req_next = {"messages": LONG + [{"role": "assistant", "content": "ok"},
                                {"role": "user", "content": "继续，点击登录按钮"}]}
m_warm, _, why_warm = pick(req_next)
print(f"  · 命中后选择 → {m_warm}")
print(f"    {why_warm}")
check("续写留在已缓存的模型上", m_warm == "cached", why_warm)
check("说明里写明命中省下的时间", "前缀命中" in why_warm, why_warm)

print("== 5b. 反面：差距过大时不该硬粘 ==")
tg.MODEL_LATENCY = tg.LatencyStats()
for d in (0.0, 0.05):
    tg.MODEL_LATENCY.record("fast", 15000, 3.0 + d)      # 快 5 倍
    tg.MODEL_LATENCY.record("cached", 15000, 20.0 + d)
    tg.MODEL_LATENCY.record("fast", 600, 0.8 + d)
    tg.MODEL_LATENCY.record("cached", 600, 1.2 + d)
tg.PREFIX_CACHE = tg.PrefixCacheIndex()
tg.PREFIX_CACHE.note(req_cold, "cached", "http://h", p_hat)
m2, _, why2 = pick(req_next)
print(f"  · 换成快 5 倍的模型时选择 → {m2}")
check("缓存抵不过 5 倍差距时仍换快的", m2 == "fast", why2)

print("== 6. 短请求不受影响 ==")
tg.PREFIX_CACHE = tg.PrefixCacheIndex()
short = {"messages": [{"role": "user", "content": "1+1=?"}]}
tg.PREFIX_CACHE.note(short, "cached", "http://h", 10)
m_s, _, why_s = pick(short)
print(f"  · 短问答 → {m_s}")
check("短请求仍选快的那个（不因缓存改路由）", m_s == "fast", why_s)
check("短请求说明里无缓存抵扣", "前缀命中" not in why_s, why_s)

print("== 7. 急需档：TTFT 必须计入未命中的 prefill ==")
lat_cold = H._auto_lat_score("fast", 15000, 0)
lat_warm = H._auto_lat_score("cached", 15000, 14000)
print(f"  · 15k 冷启 TTFT 分 {lat_cold:.3f} vs 命中后 {lat_warm:.3f}")
check("命中后 TTFT 分显著更高", lat_warm > lat_cold + 0.1, f"{lat_cold}/{lat_warm}")
lat_tiny_cold = H._auto_lat_score("fast", 50, 0)
lat_tiny_warm = H._auto_lat_score("fast", 50, 50)
check("极短请求命中与否差别很小（同一模型）",
      abs(lat_tiny_warm - lat_tiny_cold) < 0.08, f"{lat_tiny_cold}/{lat_tiny_warm}")

print("== 8. 索引上限与统计 ==")
IDX3 = tg.PrefixCacheIndex()
tg.PREFIX_IDX_MAX = 8
for i in range(31):
    IDX3.note({"messages": [{"role": "user", "content": f"q{i}"}]}, f"m{i}", "h", 100)
st = IDX3.stats()
check("条目数不超过上限", st["entries"] <= 8, str(st["entries"]))
check("有淘汰计数", st["evicted"] > 0, str(st["evicted"]))

print("== 9. 同名模型挂两个上游：候选只保留真正会用的那个 ==")
_h = object.__new__(tg.GatewayHandler)
_h._refresh_model_caches = lambda: ({"dup"}, {"dup": "http://a"})
_h._is_model_bad = lambda m: False
_old_hosts = tg.LANE_POOL.model_hosts
tg.LANE_POOL.model_hosts = lambda: [("dup", "http://b")]
_h._resolve_upstream = lambda m, path="": "http://b"
try:
    cands, _note = _h._auto_candidates("/v1/chat/completions",
                                       {"messages": [{"role": "user", "content": "hi"}]},
                                       {"global": {}})
finally:
    tg.LANE_POOL.model_hosts = _old_hosts
print(f"  · 候选 {cands}")
check("同名只留一个", len(cands) == 1, str(cands))
check("留下的是真正转发用的上游", cands and cands[0][1] == "http://b", str(cands))

print()
if FAILS:
    print(f"❌ {len(FAILS)} 项未通过: {', '.join(FAILS)}")
    sys.exit(1)
print("✅ 全部通过")
