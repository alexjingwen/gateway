#!/usr/bin/env python3
"""routability-audit.py 的单元测试 —— 合成账本数据验证三种裁定。

跑法：python3 tests/test_routability_audit.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
from routability_audit import audit  # noqa: E402


def _rec(task: str, model: str, q: float) -> dict:
    return {"task": task, "model": model, "scores": {"quality": q}}


def test_not_routable_single_dominant():
    # 单模型全主导 + 其余样本不足 → NOT_ROUTABLE
    recs = [_rec("contest", "gpt-oss:20b", 0.84) for _ in range(20)]
    res = audit(recs, eps=0.05, min_n=5)
    assert res["verdict"].startswith("NOT_ROUTABLE"), res["verdict"]
    assert res["tasks"]["contest"]["dominant_share"] == 1.0
    print("PASS not_routable_single_dominant")


def test_not_routable_tied_best():
    # 两模型分数相同（tied-best）→ 无差异可利用 → NOT_ROUTABLE
    recs = ([_rec("chat", "m1", 0.9) for _ in range(10)]
            + [_rec("chat", "m2", 0.9) for _ in range(10)])
    res = audit(recs, eps=0.05, min_n=5)
    assert res["verdict"].startswith("NOT_ROUTABLE"), res["verdict"]
    assert len(res["tasks"]["chat"]["tied_best"]) == 2
    print("PASS not_routable_tied_best")


def test_routable_clear_separation():
    # 两模型分数差异显著且样本充足 → ROUTABLE
    recs = ([_rec("code", "weak", 0.4) for _ in range(10)]
            + [_rec("code", "strong", 0.9) for _ in range(10)])
    res = audit(recs, eps=0.05, min_n=5)
    assert res["verdict"].startswith("ROUTABLE"), res["verdict"]
    assert res["tasks"]["code"]["best"] == "strong"
    print("PASS routable_clear_separation")


def test_partially_routable():
    # 一类 task 可路由、另一类不可路由 → PARTIALLY_ROUTABLE
    recs = ([_rec("code", "weak", 0.4) for _ in range(10)]
            + [_rec("code", "strong", 0.9) for _ in range(10)]
            + [_rec("chat", "m1", 0.9) for _ in range(12)])
    res = audit(recs, eps=0.05, min_n=5)
    assert res["verdict"].startswith("PARTIALLY_ROUTABLE"), res["verdict"]
    assert res["routable_pairs"] == 1 and res["total_pairs"] == 2
    print("PASS partially_routable")


def test_insufficient_samples_excluded():
    # 样本不足的模型不参与评比（min_n 门控）
    recs = ([_rec("chat", "m1", 0.9) for _ in range(10)]
            + [_rec("chat", "m2", 0.1) for _ in range(2)])   # n=2 < min_n=5
    res = audit(recs, eps=0.05, min_n=5)
    assert res["tasks"]["chat"]["eligible"] == 1
    assert res["tasks"]["chat"]["best"] == "m1"
    print("PASS insufficient_samples_excluded")


if __name__ == "__main__":
    test_not_routable_single_dominant()
    test_not_routable_tied_best()
    test_routable_clear_separation()
    test_partially_routable()
    test_insufficient_samples_excluded()
    print("\n5/5 全绿")
