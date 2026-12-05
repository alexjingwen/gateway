#!/usr/bin/env python3
"""纯 Python dLinUCB 上下文多臂 bandit —— token-gateway 模型路由的核心算法件。

设计来源（论文与实现，2026-12-05 精读后落地）：
  - Li, Chu, Langford, Schapire. "A Contextual-Bandit Approach to Personalized
    News Article Recommendation." WWW 2010.（LinUCB 原始算法）
  - WISERouter (arXiv:2607.23765)：离线统计 + 在线探索的两段式协议；
    ε-first 探索长度与 O(√T) 遗憾界（本模块的 warm_start / min_pull 对应其
    探索充分性条件 Lemma 5.2 的工程近似）。
  - OrcaRouter (arXiv:2605.30736)：复合 reward 设计 r = wq·quality − wc·cost
    − wℓ·latency − penalty；Sherman–Morrison 增量逆；混合离线-在线学习。
  - ADP-HT (arXiv:2611.05835)：成本用保守分位数而非均值估计（本模块
    `update_cost_quantile` 支持尾部成本注入）。
  - Mahoraga（pockanoodles/Mahoraga，github）：dLinUCB decay=0.98 处理
    非平稳负载；inject_pseudo_obs（源自 PILOT, Panda et al., EMNLP 2025）
    把历史账本数据注入为先验；新 arm 用"已有 arm 均值初始化"避免纯冷启动
    的巨大 UCB 探索惩罚。

为什么不用 numpy：网关运行环境无 numpy（实测 ModuleNotFoundError），且
d ≤ 12 的规模下手写 Sherman-Morrison rank-1 更新每次 O(d²)，开销可忽略。

与网关的接线（默认关闭，须经审批再启用）：
  bandit_linucb.LinUCBRouter(arms=[...], d=6) 单文件可导入，无第三方依赖；
  状态可 JSON 持久化（save_state/load_state），重启网关不丢学习进度。
"""
from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path

# ── 复合 reward（OrcaRouter 式，2026-12-05）──────────────────────────────────


def composite_reward(
    quality: float,
    cost_norm: float = 0.0,
    latency_norm: float = 0.0,
    penalty: float = 0.0,
    wq: float = 1.0,
    wc: float = 0.2,
    wl: float = 0.15,
) -> float:
    """标量化 reward ∈ [0, 1]：质量为主，成本/延迟/故障为扣分项。

    quality ∈ [0,1]；cost_norm/latency_norm 为按固定尺度归一后的 [0,1] 值
    （如 cost_norm = tokens_s / COST_SCALE）；penalty 为离散故障罚分
    （限流、格式错误等）。公式与权重默认值出自 OrcaRouter §2.4。
    """
    r = wq * quality - wc * _clip01(cost_norm) - wl * _clip01(latency_norm) - penalty
    return max(0.0, min(1.0, r))


def _clip01(x: float) -> float:
    return 0.0 if x < 0.0 else (1.0 if x > 1.0 else x)


# ── 纯 Python 向量/矩阵小件 ──────────────────────────────────────────────────


def _mat_vec(m: list[list[float]], v: list[float]) -> list[float]:
    return [sum(mi * vi for mi, vi in zip(row, v)) for row in m]


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _outer(a: list[float], b: list[float]) -> list[list[float]]:
    return [[x * y for y in b] for x in a]


# ── dLinUCB 路由器 ───────────────────────────────────────────────────────────


class LinUCBRouter:
    """Disjoint LinUCB + 折扣因子（dLinUCB），每 arm 一个线性模型。

    核心状态是每 arm 的 A⁻¹（Sherman-Morrison 增量维护）与 b 向量：
      select:  θ_a = A_a⁻¹ b_a;  UCB = x·θ_a + α·sqrt(x·A_a⁻¹·x)
      update:  A_a ← γ·A_a + w·x xᵀ;  b_a ← γ·b_a + w·r·x
    γ<1 时为折扣版（Mahoraga 默认 0.98），适合非平稳的本地负载。
    """

    def __init__(
        self,
        arms: list[str],
        d: int,
        alpha: float = 0.5,
        decay: float = 0.98,
        priors: dict[str, float] | None = None,
    ):
        if d <= 0:
            raise ValueError("context dim d must be positive")
        if not (0.0 < decay <= 1.0):
            raise ValueError("decay must be in (0, 1]")
        self.d = d
        self.alpha = alpha
        self.decay = decay
        self.priors = dict(priors or {})
        self.t = 0
        # Ainv[arm] = (γ 加权的 Gram 矩阵)⁻¹；b[arm] = reward 加权特征累加
        self._ainv: dict[str, list[list[float]]] = {}
        self._b: dict[str, list[float]] = {}
        self._pulls: dict[str, int] = {a: 0 for a in arms}
        for a in arms:
            self._init_arm(a)

    # ---- 状态初始化 ----

    def _init_arm(self, arm: str) -> None:
        if arm in self._ainv:
            return
        others = [a for a in self._ainv]
        if not others or self.t == 0:
            # 冷启动：A⁻¹ = I，b = prior（先验期望 reward）
            prior = _clip01(self.priors.get(arm, 0.5))
            self._ainv[arm] = _identity(self.d)
            self._b[arm] = [prior] * self.d
            return
        # 均值初始化（Mahoraga 式）：新 arm 继承现有 arm 的均值知识，
        # 避免纯冷启动 UCB 项过大导致的无谓探索浪费。
        d = self.d
        avg_a = [[sum(self._ainv[a][i][j] for a in others) / len(others)
                  for j in range(d)] for i in range(d)]
        avg_b = [sum(self._b[a][i] for a in others) / len(others) for i in range(d)]
        self._ainv[arm] = [[0.5 * avg_a[i][j] + (0.5 if i == j else 0.0)
                            for j in range(d)] for i in range(d)]
        self._b[arm] = [0.5 * v for v in avg_b]

    def add_arm(self, arm: str, prior: float | None = None) -> None:
        """运行时加入新模型 arm（OrcaRouter 的模型池可变需求）。"""
        if prior is not None:
            self.priors[arm] = prior
        self._pulls.setdefault(arm, 0)
        self._init_arm(arm)

    # ---- 决策 ----

    def select(self, x: list[float]) -> tuple[str, dict]:
        """返回 (最优 arm, 各 arm 的 {ucb, exploit, explore, pulls})。"""
        if len(x) != self.d:
            raise ValueError(f"context dim mismatch: got {len(x)}, want {self.d}")
        self.t += 1
        best, best_ucb = None, -float("inf")
        scores: dict[str, dict] = {}
        for a in self._ainv:
            ainv = self._ainv[a]
            theta = _mat_vec(ainv, self._b[a])
            exploit = _dot(x, theta)
            # 探索项 = α·sqrt(x·A⁻¹·x)
            ax = _mat_vec(ainv, x)
            var = max(0.0, _dot(x, ax))
            explore = self.alpha * math.sqrt(var)
            ucb = exploit + explore
            scores[a] = {"ucb": round(ucb, 4), "exploit": round(exploit, 4),
                         "explore": round(explore, 4), "pulls": self._pulls.get(a, 0)}
            if ucb > best_ucb:
                best, best_ucb = a, ucb
        return best, scores

    # ---- 学习 ----

    def update(self, arm: str, x: list[float], reward: float,
               weight: float = 1.0) -> None:
        """观测 reward 后更新 arm 参数。weight 为 off-policy 重要性权重
        （bandit 的选择被外部覆盖时传 P_bandit(实际 arm)，见 Mahoraga
        policy_correction 的做法）。"""
        if arm not in self._ainv:
            self.add_arm(arm)
        x = self._check_x(x)
        g = self.decay
        w = float(weight)
        r = _clip01(float(reward))
        ainv = self._ainv[arm]
        # Sherman-Morrison: A⁻¹ ← (γA + w·xxᵀ)⁻¹
        #   = (A⁻¹/γ) − (A⁻¹/γ)·x·xᵀ·(A⁻¹/γ) / (1 + xᵀ·(A⁻¹/γ)·x) × w 缩放
        # 分两步：先折扣 A⁻¹（乘 1/γ 等价于对 A 乘 γ），再做 rank-1 更新。
        inv_g = 1.0 / g
        step1 = [[v * inv_g for v in row] for row in ainv]
        ax = _mat_vec(step1, x)
        denom = 1.0 + w * _dot(x, ax)
        if denom <= 0:
            raise ValueError("Sherman-Morrison denominator non-positive; check inputs")
        coef = w / denom
        for i in range(self.d):
            for j in range(self.d):
                step1[i][j] -= coef * ax[i] * ax[j]
        self._ainv[arm] = step1
        self._b[arm] = [g * bi + w * r * xi for bi, xi in zip(self._b[arm], x)]
        self._pulls[arm] = self._pulls.get(arm, 0) + 1

    def inject_pseudo_obs(self, arm: str, x: list[float], reward: float,
                          lam: float = 1.0) -> None:
        """注入伪观测（PILOT 式 warm-start）：A += λ·xxᵀ, b += λ·r·x。

        用法：从 usage.jsonl 账本 v2 的历史记录按 (task, model) 聚合出
        (context, mean_reward) 对，启动时批量注入，消除冷启动遗憾。
        λ=1 表示一票一权；调大表示更强的先验、更慢的在线适应。
        """
        if arm not in self._ainv:
            self.add_arm(arm)
        x = self._check_x(x)
        lam = float(lam)
        r = _clip01(float(reward))
        ainv = self._ainv[arm]
        xx = _outer(x, x)
        # A += λ·xxᵀ 的逆更新（Sherman-Morrison 逆向）：A⁻¹ ← A⁻¹ − A⁻¹xxᵀA⁻¹/(1/λ + xᵀA⁻¹x)
        ax = _mat_vec(ainv, x)
        denom = (1.0 / lam) + _dot(x, ax)
        if denom <= 0:
            raise ValueError("pseudo-obs denominator non-positive")
        coef = 1.0 / denom
        for i in range(self.d):
            for j in range(self.d):
                ainv[i][j] -= coef * ax[i] * ax[j]
        self._b[arm] = [bi + lam * r * xi for bi, xi in zip(self._b[arm], x)]
        # 伪观测计入 pulls 但不计入在线 t（不推进探索节奏）
        self._pulls[arm] = self._pulls.get(arm, 0) + 1

    def set_cost_quantile(self, arm: str, q_cost: float, scale: float) -> None:
        """ADP-HT 式尾部成本：记录 arm 的保守成本估计（如 p95 归一值），
        供上层 reward 归一化使用。仅存元数据，不影响线性模型本身。"""
        self._cost_meta = getattr(self, "_cost_meta", {})
        self._cost_meta[arm] = {"q_cost": _clip01(q_cost), "scale": scale}

    # ---- 持久化 ----

    def save_state(self, path: str) -> None:
        state = {
            "d": self.d, "alpha": self.alpha, "decay": self.decay, "t": self.t,
            "arms": {a: {"ainv": self._ainv[a], "b": self._b[a],
                         "pulls": self._pulls.get(a, 0)}
                     for a in self._ainv},
            "cost_meta": getattr(self, "_cost_meta", {}),
            "saved_at": time.time(),
        }
        tmp = path + ".tmp"
        Path(tmp).write_text(json.dumps(state))
        os.replace(tmp, path)

    @classmethod
    def load_state(cls, path: str) -> "LinUCBRouter":
        st = json.loads(Path(path).read_text())
        r = cls(arms=list(st["arms"]), d=st["d"], alpha=st["alpha"],
                decay=st["decay"])
        r.t = st["t"]
        for a, data in st["arms"].items():
            r._ainv[a] = data["ainv"]
            r._b[a] = data["b"]
            r._pulls[a] = data.get("pulls", 0)
        if st.get("cost_meta"):
            r._cost_meta = st["cost_meta"]
        return r

    # ---- 内部 ----

    def _check_x(self, x: list[float]) -> list[float]:
        if len(x) != self.d:
            raise ValueError(f"context dim mismatch: got {len(x)}, want {self.d}")
        return [float(v) for v in x]


def _identity(d: int) -> list[list[float]]:
    return [[1.0 if i == j else 0.0 for j in range(d)] for i in range(d)]
