#!/usr/bin/env python3
"""稳定性增强回归测试（2026-12-17）：指数退避+抖动、分层健康端点。

借鉴 LiteLLM / AWS 建行指南 / K8s 探针的成熟实践。覆盖：
  A. 退避函数
     1. attempt=0 上界 = min(cap, base)=1s，与旧固定 sleep(1) 上界一致（不回归）
     2. full jitter：返回值落在 [0, ceil]，且随 rng 变化（不是常数）
     3. 高 attempt 被 cap 夹住，指数增长有界
     4. 非法/负 attempt 不炸，ceil<=0 返回 0
     5. 环境变量可配置 base/cap（默认 1.0/2.0）
     6. 源码里连接重试已改用 _retry_backoff_delay，不再有裸 sleep(1)
  B. 分层健康端点
     7. /livez 存在、只返回活性字段、不含 watchdog/依赖检查
     8. /readyz 存在、含 active/max、按在飞 < 上限决定 200/503
     9. /health 语义未变（仍含 watchdog 快照）
    10. liveness 分支在 readiness 之前，且不调用任何依赖探测函数

用法：
  TG_SRC=/path/to/token-gateway.py python3 tests/test_resilience.py
"""
import importlib.util
import os
import pathlib
import re

SRC = pathlib.Path(os.environ.get(
    "TG_SRC",
    pathlib.Path(__file__).resolve().parent.parent / "token-gateway.py",
))
SOURCE = SRC.read_text(encoding="utf-8")

spec = importlib.util.spec_from_file_location("tg_resilience", SRC)
tg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tg)

FAILS = []


def check(name, cond, detail=""):
    if cond:
        print(f"  ✅ {name}")
    else:
        print(f"  ❌ {name}  {detail}")
        FAILS.append(name)


class FixedRng:
    """确定性随机源：返回固定比例，便于断言 full jitter 的边界。"""
    def __init__(self, ratio):
        self.ratio = ratio

    def uniform(self, lo, hi):
        return lo + (hi - lo) * self.ratio


print("── A. 指数退避 + full jitter ──")

base = tg.RETRY_BACKOFF_BASE_S
cap = tg.RETRY_BACKOFF_CAP_S
check("默认 base=1.0 / cap=2.0",
      abs(base - 1.0) < 1e-9 and abs(cap - 2.0) < 1e-9,
      f"base={base} cap={cap}")

ceil0 = min(cap, base * (2 ** 0))
check("attempt=0 上界=1s（与旧固定 sleep(1) 不回归）",
      abs(ceil0 - 1.0) < 1e-9, f"ceil0={ceil0}")

check("full jitter 下界：rng=0 → 0s",
      tg._retry_backoff_delay(0, FixedRng(0.0)) == 0.0)
check("full jitter 上界：rng=1 → ceil",
      abs(tg._retry_backoff_delay(0, FixedRng(1.0)) - ceil0) < 1e-9)
check("full jitter 中段：rng=0.5 → ceil/2",
      abs(tg._retry_backoff_delay(0, FixedRng(0.5)) - ceil0 / 2) < 1e-9)

vals = [tg._retry_backoff_delay(0, FixedRng(r / 10)) for r in range(11)]
check("抖动生效：不同 rng 产生不同延时（非固定值）",
      len(set(round(v, 6) for v in vals)) > 5, f"vals={vals[:4]}")

check("指数被 cap 夹住：attempt=10 仍 <= cap",
      tg._retry_backoff_delay(10, FixedRng(1.0)) <= cap + 1e-9)
check("attempt=1 上界=min(cap, 2*base)=2s",
      abs(tg._retry_backoff_delay(1, FixedRng(1.0)) - min(cap, 2 * base)) < 1e-9)
check("负 attempt 不炸（按 0 处理）",
      0.0 <= tg._retry_backoff_delay(-3, FixedRng(0.5)) <= ceil0 + 1e-9)

old_cap = (tg.RETRY_BACKOFF_BASE_S, tg.RETRY_BACKOFF_CAP_S)
try:
    tg.RETRY_BACKOFF_BASE_S, tg.RETRY_BACKOFF_CAP_S = 0.0, 0.0
    check("ceil<=0 返回 0（配置极值安全）", tg._retry_backoff_delay(0, FixedRng(0.5)) == 0.0)
finally:
    tg.RETRY_BACKOFF_BASE_S, tg.RETRY_BACKOFF_CAP_S = old_cap

check("连接重试已改用退避函数（无裸 sleep(1)）",
      "_delay = _retry_backoff_delay(attempt)" in SOURCE
      and "time.sleep(1)" not in SOURCE)
check("退避常量可被环境变量配置",
      'TG_RETRY_BACKOFF_BASE' in SOURCE and 'TG_RETRY_BACKOFF_CAP' in SOURCE)

print("\n── B. 分层健康端点 ──")

check("/livez 分支存在", 'if path == "/livez":' in SOURCE)
check("/readyz 分支存在", 'if path == "/readyz":' in SOURCE)

livez_block = SOURCE.split('if path == "/livez":', 1)[1].split("return", 1)[0]
check("/livez 不含 watchdog/依赖检查",
      "_wd_snapshot" not in livez_block and "watchdog" not in livez_block)
check("/livez 含 status/uptime",
      '"status": "alive"' in livez_block and "uptime" in livez_block)

readyz_block = SOURCE.split('if path == "/readyz":', 1)[1].split("return", 2)[0]
check("/readyz 读在飞数与并发上限",
      "active_concurrency" in readyz_block and "_conc_limit()" in readyz_block)
check("/readyz 不查上游依赖",
      "_wd_snapshot" not in readyz_block and "urlopen" not in readyz_block)
check("/readyz 满负荷返回 503、否则 200",
      "200 if _ready else 503" in SOURCE)
check("/readyz 用 active<max 判定就绪", "_ready = _active < _max" in SOURCE)

health_block = SOURCE.split('if path == "/health" or path == "/healthz":', 1)[1].split("return", 1)[0]
check("/health 语义未变（仍含 watchdog 快照）", "_wd_snapshot()" in health_block)
check("liveness 分支位于 readiness 之前",
      SOURCE.index('if path == "/livez":') < SOURCE.index('if path == "/readyz":'))

print("\n" + "=" * 48)
if FAILS:
    print(f"失败 {len(FAILS)} / {len(FAILS) + sum(1 for _ in [])}")
    for f in FAILS:
        print("  -", f)
    raise SystemExit(1)
print("全部通过")
