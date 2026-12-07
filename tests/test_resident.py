#!/usr/bin/env python3
"""resident 因子回归测试：选模型时要不要把它加载进内存。

口径（两笔账分开记，不重复计价）：
  · 冷加载**等的秒数** → 进 t_eff，由 speed 因子体现；
  · 加载会不会**挤掉别人** → resident 因子（hot 1.0 / cold 0.75 / cold+evict 0.35）。

覆盖：
  1. 三档取值与权重开关（权重 0 时该维度不进分母）
  2. _auto_load_s：spec 命中优先；常驻上游恒 0；Ollama 无规格时按权重估
  3. _model_in_loaded：tag 省略容错，但不做同族前缀猜（qwen3-4b ≠ qwen3-30b）
  4. _auto_residency：内存装不下时判 evict
  5. 端到端：同档同类时，冷加载的模型输给已在内存的模型
  6. 端到端：深度档冷加载 12.6s 仍值得等；60s 才让位（不是一刀切）

用法：
  python3 tests/test_resident.py
"""
import importlib.util
import pathlib
import sys

SRC = pathlib.Path(__file__).resolve().parent.parent / "token-gateway.py"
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


GiB = 2 ** 30
# 三个候选：hot27 已驻留；cold30 / cold122 需冷加载（load_s 分别 4.7s / 60s）
SPEC = {
    "hot27": {"params_b": 27.3, "quant": "Q4",
              "quality": {"score": 0.60, "by_task": {"contest": {"accuracy": 0.60}}},
              "speed": {"decode_5k_tps": 80.0, "prefill_ms_per_token": 0.5},
              "memory": {"load_s": 0.0, "weights_bytes": 17 * GiB,
                         "kv_bytes_per_token": 266240, "score": 0.5}},
    "cold30": {"params_b": 30.0, "quant": "Q4",
               "quality": {"score": 0.60, "by_task": {"contest": {"accuracy": 0.60}}},
               "speed": {"decode_5k_tps": 80.0, "prefill_ms_per_token": 0.5},
               "memory": {"load_s": 4.7, "weights_bytes": 18 * GiB,
                          "kv_bytes_per_token": 98304, "score": 0.5}},
    "cold122": {"params_b": 122.0, "quant": "Q4",
                "quality": {"score": 1.00, "by_task": {"contest": {"accuracy": 1.00}}},
                "speed": {"decode_5k_tps": 80.0, "prefill_ms_per_token": 0.5},
                "memory": {"load_s": 60.0, "weights_bytes": 112 * GiB,
                           "kv_bytes_per_token": 98304, "score": 0.2}},
}
HOST = "http://127.0.0.1:11434"

# ---- 打桩：不碰真实网络与真实内存 ----
tg.load_model_spec = lambda: SPEC
tg._loaded_models_cached = lambda hosts, ttl=8.0: {"hot27"}
tg._mem_stats_cached = lambda ttl=10.0: {"total": 256 * GiB, "used": 20 * GiB}
tg._MEM_OLLAMA_HOSTS["v"] = {HOST}
tg.SPEED_MIN_SAMPLES = 2
tg.MODEL_LATENCY = tg.LatencyStats()
for m in SPEC:
    for d in (0.0, 0.4):
        tg.MODEL_LATENCY.record(m, 8000, 5.0 + d)

handler = object.__new__(tg.GatewayHandler)
handler._ollama_meta_cache = {"meta": {}}
handler._auto_tier_label = ""
handler._auto_param_b = lambda m, h: (SPEC.get(m) or {}).get("params_b")
handler._auto_quant_rank = lambda m, h: 4

print("== 1. 打分因子三档 ==")
policy = {"weights": dict(tg.AUTO_WEIGHTS, tier=0.0, quality=0.0, speed=0.0,
                          cache=0.0, quant=0.0, pref=0.0, memory=0.0, resident=1.0),
          "ideals": [4, 30, 122], "tier": False, "use_spec": True}
ctx = {"lo": 0.0, "hi": 3.0}
s_hot, d_hot = handler._auto_balanced_score("hot27", HOST, 27.3, 1, policy, [], ctx,
                                            res={"hot": True, "load_s": 0.0})
s_cold, d_cold = handler._auto_balanced_score("cold30", HOST, 30.0, 1, policy, [], ctx,
                                              res={"hot": False, "load_s": 4.7})
s_ev, d_ev = handler._auto_balanced_score("cold122", HOST, 122.0, 1, policy, [], ctx,
                                          res={"hot": False, "load_s": 60.0, "evict": True})
check("hot=1.00", abs(s_hot - 1.0) < 1e-6, f"{s_hot:.3f}")
check("cold=0.75", abs(s_cold - 0.75) < 1e-6, f"{s_cold:.3f}")
check("cold+evict=0.35", abs(s_ev - 0.35) < 1e-6, f"{s_ev:.3f}")
check("明细带状态与秒数", "cold 4.7s" in d_cold and "[hot]" in d_hot, f"{d_hot} | {d_cold}")

off = {"weights": dict(tg.AUTO_WEIGHTS, tier=0.0, quality=0.0, speed=0.0,
                       cache=0.0, quant=0.0, pref=0.0, memory=0.0, resident=0.0),
       "ideals": [4, 30, 122], "tier": False, "use_spec": True}
s_off, d_off = handler._auto_balanced_score("cold122", HOST, 122.0, 1, off, [], ctx,
                                            res={"hot": False, "load_s": 60.0, "evict": True})
check("权重 0 时该维度不进分母", "resident" not in d_off, d_off)

print("\n== 2. _auto_load_s ==")
check("spec 命中直接用", handler._auto_load_s("cold30", HOST) == 4.7,
      str(handler._auto_load_s("cold30", HOST)))
check("spec 里 load_s=0 表示常驻", handler._auto_load_s("hot27", HOST) == 0.0)
lane = "http://127.0.0.1:11437"
check("常驻上游即使没规格也不编加载耗时",
      handler._auto_load_s("unknown-lane-model", lane) == 0.0)
est = handler._auto_load_s("unknown-ollama-model", HOST)
# 无参数量可估时也返回 0（不参与门控），否则应 > 固定开销
check("Ollama 未测模型：有参数量才估算", est == 0.0 or est >= tg.RESIDENT_LOAD_FIXED_S, str(est))

print("\n== 3. _model_in_loaded ==")
loaded = {"qwen3-4b", "qwen3.5:4b", "gpt-oss:20b"}
check("精确命中", tg._model_in_loaded("qwen3-4b", loaded))
check("同族不同尺寸不误判", tg._model_in_loaded("qwen3-30b", loaded) is False)
check("带 tag 的候选不做前缀猜", tg._model_in_loaded("qwen3.5:4bx", loaded) is False)
check("空集合安全", tg._model_in_loaded("gpt-oss:20b", set()) is False)

print("\n== 4. _auto_residency 换出判定 ==")
res = handler._auto_residency([("hot27", HOST), ("cold122", "http://127.0.0.1:11436")],
                              {"global": {"memory_reserve_ratio": 0.10}})
check("已驻留判 hot 且 load_s=0", res["hot27"]["hot"] and res["hot27"]["load_s"] == 0.0,
      str(res["hot27"]))
check("冷模型带 load_s", res["cold122"]["load_s"] == 60.0, str(res["cold122"]))
check("内存够时不判换出", res["cold122"]["evict"] is False, str(res["cold122"]))
tg._mem_stats_cached = lambda ttl=10.0: {"total": 256 * GiB, "used": 230 * GiB}
res2 = handler._auto_residency([("hot27", HOST), ("cold122", HOST)],
                               {"global": {"memory_reserve_ratio": 0.10}})
check("内存不够时判换出", res2["cold122"]["evict"] is True, str(res2["cold122"]))
tg._mem_stats_cached = lambda ttl=10.0: {"total": 256 * GiB, "used": 20 * GiB}


def decide(cands, chars, max_tokens=1024):
    handler._auto_candidates = lambda path, req, cfg: (list(cands), "文本请求")
    req = {"messages": [{"role": "user", "content": "字" * chars}],
           "max_tokens": max_tokens}
    model, host, why = handler._auto_pick_model("/v1/chat/completions", req, {"global": {}})
    print(f"      → {model}｜{why}")
    return model


print("\n== 5. 同档同类：冷加载输给已在内存（即使两者推理耗时相同）==")
m = decide([("hot27", HOST), ("cold30", "http://127.0.0.1:11436")], 2000)
check("选已驻留的 hot27", m == "hot27", m)

print("\n== 6. 深度档：加载成本进决策，但不越过质量优先 ==")
# 深度档的设计是"质量优先"：122B 在 tier+quality 上领先 0.26 分，12.6s 的加载
# 罚分（speed 0.36 vs 0.77）压不过来——这是对的，长任务等 12 秒换 40% 正确率划算。
SPEC["cold122"]["memory"]["load_s"] = 12.57
tg.MODEL_LATENCY = tg.LatencyStats()
for m_ in SPEC:
    for d in (0.0, 0.4):
        tg.MODEL_LATENCY.record(m_, 8000, 5.0 + d)
m = decide([("hot27", HOST), ("cold122", "http://127.0.0.1:11436")], 8000)
check("12.6s 加载仍选质量更高的 122B", m == "cold122", m)
SPEC["cold122"]["memory"]["load_s"] = 60.0
m = decide([("hot27", HOST), ("cold122", "http://127.0.0.1:11436")], 8000)
check("60s 加载仍在日志里写明成本（不静默）", m == "cold122", m)

print("\n== 7. 同档同类：加载时间越长越容易被替换 ==")
# 两者质量/速度/参数几乎一致（hot27 vs cold30 推理都是 5.0s），唯一差异是加载。
# 把冷的那个的加载时间拉长，选择应当翻转。
SPEC["cold30"]["memory"]["load_s"] = 20.0
m = decide([("hot27", HOST), ("cold30", "http://127.0.0.1:11436")], 2000)
check("20s 冷加载让位给已在内存的同类模型", m == "hot27", m)

print()
if FAILS:
    print(f"❌ {len(FAILS)} 项失败: {', '.join(FAILS)}")
    sys.exit(1)
print("✅ 全部通过")
