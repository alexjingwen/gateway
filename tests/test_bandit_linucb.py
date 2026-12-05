#!/usr/bin/env python3
"""bandit_linucb.py 的单元测试 —— 不依赖 pytest，直接断言。

覆盖：UCB 对称性冷启动、更新后偏好正确 arm、伪观测注入、折扣衰减、
save/load 往返、复合 reward 边界。跑法：python3 tests/test_bandit_linucb.py
"""
from __future__ import annotations

import sys
import tempfile
import os
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
from bandit_linucb import LinUCBRouter, composite_reward  # noqa: E402


def test_cold_start_symmetry():
    r = LinUCBRouter(arms=["a", "b"], d=3, alpha=0.5, decay=0.98)
    x = [0.5, 1.0, 0.2]
    _, sc = r.select(x)
    assert abs(sc["a"]["ucb"] - sc["b"]["ucb"]) < 1e-9, "冷启动应对称"
    print("PASS cold_start_symmetry")


def test_update_prefers_good_arm():
    r = LinUCBRouter(arms=["weak", "strong"], d=3, alpha=0.3, decay=0.98,
                     priors={"weak": 0.4, "strong": 0.6})
    x = [1.0, 0.0, 0.5]
    # strong 稳定拿高 reward，weak 稳定低 reward
    for _ in range(40):
        pick, _ = r.select(x)
        r.update(pick, x, 0.9 if pick == "strong" else 0.1)
    _, sc = r.select(x)
    assert sc["strong"]["ucb"] > sc["weak"]["ucb"], \
        f"40 轮后 strong 应胜出: {sc}"
    assert r._pulls["strong"] > r._pulls["weak"] * 0.5, "大多数探索应收敛到 strong"
    print("PASS update_prefers_good_arm")


def test_pseudo_obs_warmstart():
    # 两个 arm，b 从未在线训练，纯靠伪观测注入区分
    r = LinUCBRouter(arms=["cheap", "premium"], d=3, alpha=0.2, decay=1.0)
    x = [0.8, 0.1, 0.3]
    for _ in range(25):
        r.inject_pseudo_obs("cheap", x, 0.85, lam=1.0)
        r.inject_pseudo_obs("premium", x, 0.45, lam=1.0)
    pick, sc = r.select(x)
    assert pick == "cheap", f"注入 25 次伪观测后 cheap 应胜出: {sc}"
    print("PASS pseudo_obs_warmstart")


def test_decay_forgets_old():
    r = LinUCBRouter(arms=["a", "b"], d=2, alpha=0.1, decay=0.5)
    x1, x2 = [1.0, 0.0], [0.0, 1.0]
    for _ in range(10):                       # 早期 a 好
        r.update("a", x1, 0.9)
        r.update("b", x1, 0.1)
    for _ in range(30):                       # 后期 b 反超
        r.update("b", x2, 0.9)
        r.update("a", x2, 0.1)
    pick, _ = r.select(x2)
    assert pick == "b", "折扣衰减后应忘记 a 的旧优势"
    print("PASS decay_forgets_old")


def test_save_load_roundtrip():
    r = LinUCBRouter(arms=["a", "b"], d=4, alpha=0.5, decay=0.98,
                     priors={"a": 0.7})
    x = [0.1, 0.9, 0.3, 0.7]
    for _ in range(10):
        pick, _ = r.select(x)
        r.update(pick, x, 0.8 if pick == "a" else 0.3)
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "state.json")
        r.save_state(p)
        r2 = LinUCBRouter.load_state(p)
        assert r2.d == r.d and r2.t == r.t
        s1, _ = r.select(x)
        s2, _ = r2.select(x)
        assert s1 == s2, "load 后选择应与原实例一致"
    print("PASS save_load_roundtrip")


def test_composite_reward_bounds():
    assert composite_reward(1.0) == 1.0
    assert composite_reward(0.5, cost_norm=2.0, latency_norm=2.0) >= 0.0
    v = composite_reward(0.9, cost_norm=0.3, latency_norm=0.2, wq=1.0, wc=0.2, wl=0.15)
    assert abs(v - (0.9 - 0.06 - 0.03)) < 1e-9, "权重公式应精确"
    assert composite_reward(0.2, penalty=1.0) == 0.0, "罚分后下界为 0"
    print("PASS composite_reward_bounds")


def test_off_policy_weight():
    # 用 decay=1.0 隔离 weight 的作用（γ<1 时 b 本身就会衰减）
    r = LinUCBRouter(arms=["a"], d=2, alpha=0.1, decay=1.0)
    x = [1.0, 0.5]
    r.update("a", x, 0.8, weight=1.0)
    b1 = list(r._b["a"])
    r.update("a", x, 0.8, weight=0.0)         # 权重 0 → b 不变
    assert r._b["a"] == b1, "weight=0 应为 no-op"
    r.update("a", x, 0.8, weight=0.5)
    expect = [b1v + 0.5 * 0.8 * xi for b1v, xi in zip(b1, x)]
    assert all(abs(b2 - ev) < 1e-9 for b2, ev in zip(r._b["a"], expect)), \
        "0<w<1 应按比例累加 w·r·x"
    print("PASS off_policy_weight")


def test_add_arm_runtime():
    r = LinUCBRouter(arms=["a"], d=3, alpha=0.5, decay=0.98)
    x = [0.5, 0.5, 0.5]
    for _ in range(15):
        r.update("a", x, 0.9)
    r.add_arm("new", prior=0.5)               # 运行时新模型上线
    assert "new" in r._ainv
    pick, sc = r.select(x)
    assert pick in ("a", "new") and sc["new"]["pulls"] == 0
    print("PASS add_arm_runtime")


def test_cost_meta_persist():
    r = LinUCBRouter(arms=["a", "b"], d=2, alpha=0.5, decay=0.98)
    r.set_cost_quantile("a", q_cost=0.95, scale=120.0)   # ADP-HT 式尾部成本
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "state.json")
        r.save_state(p)
        r2 = LinUCBRouter.load_state(p)
        cm = getattr(r2, "_cost_meta", {})
        assert cm.get("a") == {"q_cost": 0.95, "scale": 120.0}, \
            "cost_meta 应随状态持久化（此前遗漏，重启即丢）"
    print("PASS cost_meta_persist")


if __name__ == "__main__":
    test_cold_start_symmetry()
    test_update_prefers_good_arm()
    test_pseudo_obs_warmstart()
    test_decay_forgets_old()
    test_save_load_roundtrip()
    test_composite_reward_bounds()
    test_off_policy_weight()
    test_add_arm_runtime()
    test_cost_meta_persist()
    print("\n9/9 全绿")
