#!/usr/bin/env python3
"""日志体检发现项回归测试（key 脱敏 / 探测降级 / 恒定维度）。

覆盖：
  1. _key_id：幂等、保留可读前缀（够 startswith 过滤）、同前缀不同 key 可区分
  2. 配额口径：record/check_quota/restore 用同一个 id，重启后日额度不清零
  3. cache 整池为 0 时不进分母（分数不再被恒定压掉 11.5%）
  4. cache 有命中时仍然参与（不能把有效区分项也剔掉）
  5. GatewayHandler 类级默认值：do_GET 路径不会 AttributeError
  6. _loaded_models_cached 探测失败（degraded）时保留上次答案，不把 Ollama 的
     /v1/models（全部已安装）当成"已驻留"

用法：
  python3 tests/test_audit_fixes.py
"""
import importlib.util
import json
import pathlib
import sys
import tempfile
import urllib.error

SRC = pathlib.Path(__file__).resolve().parent.parent / "token-gateway.py"
spec = importlib.util.spec_from_file_location("tg_audit_under_test", SRC)
tg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tg)

FAILS = []


def check(name, cond, detail=""):
    if cond:
        print(f"  ✅ {name}")
    else:
        print(f"  ❌ {name}  {detail}")
        FAILS.append(name)


# 假 key：只用来看脱敏函数的形状。**不要**在测试里放真 key——仓库是公开的，
# 历史提交删不掉，一次误提交等于永久泄露（密钥扫描就是因此拦下过一次）。
KEY = "sk-ollama-" + "0123456789abcdef" * 2

print("== 1. _key_id 脱敏 ==")
kid = tg._key_id(KEY)
print("   ", kid)
check("不含完整 key", KEY not in kid, kid)
check("保留前 12 位（够 startswith(key[:8]) 过滤）", kid.startswith(KEY[:12]), kid)
check("幂等", tg._key_id(kid) == kid, tg._key_id(kid))
check("空 key 有稳定值", tg._key_id("") == "anon" == tg._key_id(None))
K2 = KEY[:-1] + ("e" if KEY[-1] != "e" else "f")
check("同前缀不同 key 可区分", tg._key_id(K2) != kid, f"{tg._key_id(K2)} vs {kid}")
check("短 key 也能归一", len(tg._key_id("abc")) < 12 and "…" in tg._key_id("abc"))

print("\n== 2. 配额口径一致（重启后不清零）==")
tracker = tg.UsageTracker.__new__(tg.UsageTracker)
import collections
tracker.daily = collections.defaultdict(lambda: collections.defaultdict(int))
tracker.monthly = collections.defaultdict(lambda: collections.defaultdict(int))
tracker.req_count = collections.defaultdict(lambda: collections.defaultdict(int))
tracker.lock = None
# record 会写文件，这里只验证内存键口径：直接调用内部归一后的分支
kid2 = tg._key_id(KEY)
tracker.daily[kid2][tg.get_today()] = 1234
ok, why = tracker.check_quota(KEY, {"daily_tokens": 1000}, 100)
check("以真实 key 查配额能看见归一后的用量", not ok and "1234" in why, why)
ok2, _ = tracker.check_quota(KEY, {"daily_tokens": 5000}, 100)
check("未超限时放行", ok2)

print("\n== 3/4. cache 恒定维度剔除 ==")
h = object.__new__(tg.GatewayHandler)
h._auto_tier_fit = lambda pb, tier, ideals: 0.9
h._auto_param_b = lambda m, host="": 20.0
h._auto_quant_rank = lambda m, host="": 4
h._auto_quant_score = lambda m, host="": 0.17
h._auto_mem_score = lambda m, host="": 0.9
h._auto_spec_speed = lambda m: 0.9
tg.load_model_spec = lambda: {}
policy = {"ideals": {1: 20.0}, "weights": {}, "use_spec": False}
ctx = {"lo": 1.0, "hi": 100.0, "task": None}
sc0, d0 = h._auto_balanced_score("m", "http://h", 20.0, 1, policy, [], ctx,
                                 speed=0.9, lat=None, cache=0.0, drop={"cache"})
sc1, d1 = h._auto_balanced_score("m", "http://h", 20.0, 1, policy, [], ctx,
                                 speed=0.9, lat=None, cache=0.0, drop=set())
print("   剔除 cache:", round(sc0, 3), "|", d0)
print("   保留 cache:", round(sc1, 3), "|", d1)
check("剔除后明细里没有 cache", "cache=" not in d0, d0)
check("剔cache 分数 ≥ 保留", sc0 >= sc1, f"{sc0:.3f} < {sc1:.3f}")
check("cache 默认权重 0（不重复计价）", tg.AUTO_WEIGHTS.get("cache", -1) == 0.0,
      tg.AUTO_WEIGHTS.get("cache"))
sc2, d2 = h._auto_balanced_score("m", "http://h", 20.0, 1, policy, [], ctx,
                                 speed=0.9, lat=None, cache=0.55, drop=set())
check("权重 0 时即使有命中也不进明细", "cache=" not in d2, d2)
# 显式配回权重才生效（保留开关，便于回滚）
p2 = dict(policy)
p2["weights"] = {"quality": 0.3, "speed": 0.3, "cache": 0.15}
sc3, d3 = h._auto_balanced_score("m", "http://h", 20.0, 1, p2, [], ctx,
                                 speed=0.9, lat=None, cache=0.55, drop=set())
check("显式配置 cache 权重后仍然可用", "cache=" in d3, d3)

print("\n== 5. do_GET 不再 AttributeError ==")
check("类级 _auto_resolved 默认存在", tg.GatewayHandler._auto_resolved is None)
inst = object.__new__(tg.GatewayHandler)
check("实例未赋值时读到类默认（不会 AttributeError）", inst._auto_resolved is None)
inst._auto_resolved = "b"
check("实例赋值覆盖类默认", inst._auto_resolved == "b")
check("实例赋值不污染类", tg.GatewayHandler._auto_resolved is None)
check("类级也有 _auto_tier_label / _auto_dec",
      tg.GatewayHandler._auto_tier_label == "" and tg.GatewayHandler._auto_dec is None)

print("\n== 6. 探测降级不污染驻留集合 ==")
# 模拟：上一轮已知 gpt-oss 在内存；这一轮 /api/ps 超时
tg._MEM_LOADED.update({"t": 1.0, "v": {"gpt-oss:20b"},
                       "key": frozenset({"http://127.0.0.1:11436"})})
tg._port_open = lambda host: True
tg._MEM_OLLAMA_HOSTS.update({"t": 0, "v": set()})


def _boom(req, timeout=0):
    raise TimeoutError("simulated /api/ps timeout")


_real_open = tg.urllib.request.urlopen
tg.urllib.request.urlopen = _boom
try:
    got = tg._loaded_models_cached({"http://127.0.0.1:11436"}, ttl=8.0)
finally:
    tg.urllib.request.urlopen = _real_open
check("超时后仍记得上一轮驻留（不白算 1.8s 冷加载）", "gpt-oss:20b" in got, got)
check("降级结果短 TTL：3s 内不重探、8s 前会重探",
      tg._MEM_LOADED["t"] > 1.0, tg._MEM_LOADED["t"])

# 模拟：/api/ps 返回 404（真的是 llama-server）→ 可以回落 /v1/models
tg._MEM_LOADED.update({"t": 0.0, "v": set(), "key": frozenset()})


class _Resp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()

    def read(self, *a):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _dispatch(req, timeout=0):
    url = req.full_url if hasattr(req, "full_url") else str(req)
    if url.endswith("/api/ps"):
        raise urllib.error.HTTPError(url, 404, "not found", {}, None)
    return _Resp({"data": [{"id": "qwen3-4b"}]})


tg.urllib.request.urlopen = _dispatch
try:
    got2 = tg._loaded_models_cached({"http://127.0.0.1:11438"}, ttl=0.0)
finally:
    tg.urllib.request.urlopen = _real_open
check("404 才回落 /v1/models", "qwen3-4b" in got2, got2)

# 模拟：Ollama 超时但 /v1/models 可达（会返回全部已安装）→ 绝不能采用
tg._MEM_LOADED.update({"t": 0.0, "v": set(), "key": frozenset()})


def _timeout_but_models(req, timeout=0):
    url = req.full_url if hasattr(req, "full_url") else str(req)
    if url.endswith("/api/ps"):
        raise TimeoutError("busy")
    return _Resp({"data": [{"id": "a"}, {"id": "b"}, {"id": "c"}]})


tg.urllib.request.urlopen = _timeout_but_models
try:
    got3 = tg._loaded_models_cached({"http://127.0.0.1:11436"}, ttl=0.0)
finally:
    tg.urllib.request.urlopen = _real_open
check("超时不回落（否则整池都被当已驻留）", got3 == set(), got3)

print()
if FAILS:
    print("❌ %d 项失败: %s" % (len(FAILS), FAILS))
    sys.exit(1)
print("✅ 全部通过")
