"""用当前判据重放已落盘的明细，重算分族准确率。

只对"非 toolcall"行重新判分（toolcall 的判据是工具调用本身，不在 precise_check 里）。
这是改判据后的**离线重算**：answer 是模型当时的原始输出，只换判分口径，
不重新生成——避免为了一个判据 bug 再花 40 分钟跑 4 个模型，也避免采样噪声混进来。

前提：detail 的 answer 足够完整。上一轮起存 ans[:1200]，若某行 len == 1200
说明仍可能被截断，脚本会单独列出，供人工确认。

用法：python3 replay_judge.py [--write]
"""
import json
import pathlib
import shutil
import sys
import time

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))
import bench_quality_tasks as B  # noqa: E402
from precise_check import check  # noqa: E402
from quality_snapshot import revision, save_snapshot  # noqa: E402

CAP = 1200


def main():
    qt_path = HERE / "quality_tasks.json"
    original = revision(qt_path)
    qt = json.loads(qt_path.read_text(encoding="utf-8"))

    kinds = {r[0]: r[3] for r in B.TASKS}
    kinds.update({r[0]: r[4] for r in B.OCR_TASKS})
    kinds.update({r[0]: r[3] for r in B.AGENT_INSTR_TASKS})
    # 题库改过答案（例如修正错键）时，明细里的 expected 会过期：以题库为准
    exp_of = {r[0]: r[2] for r in B.TASKS}
    exp_of.update({r[0]: r[3] for r in B.OCR_TASKS})  # OCR 元组是 (id, 图, 题干, 答案, kind)

    trunc, flips = [], []
    for mk, mv in qt["models"].items():
        for r in mv["detail"]:
            if r.get("error"):
                continue
            kind = kinds.get(r["id"])
            if kind is None or kind == "toolcall":
                continue
            ans = r.get("answer") or ""
            r["expected"] = exp_of.get(r["id"], r["expected"])
            new = bool(check(ans, r["expected"], kind))
            if len(ans) >= CAP:
                trunc.append((mk, r["id"], r["ok"], new))
            if new != bool(r["ok"]):
                flips.append((mk, r["id"], r["ok"], new, r["expected"], ans[:140]))
            r["ok"] = new
        # 离线重判沿用旧记录的适用范围。没有图片明细也可能只是尚未补测。
        old_ocr = (mv.get("by_task") or {}).get("agent_ocr") or {}
        mv["by_task"] = B._family_counts(mv["detail"], skip_ocr=old_ocr.get("skipped") is True)
        mv["task_accuracy"] = {t: mv["by_task"][t]["accuracy"] for t in B.TASK_NAMES}
        print("  %-7s contest=%s code=%s agent_text=%s agent_ocr=%s" % (
            mk, *(("%.2f" % mv["task_accuracy"][t])
                  if mv["task_accuracy"][t] is not None else "n/a"
                  for t in B.TASK_NAMES)), flush=True)

    print("\n翻转 %d 行：" % len(flips))
    for f in flips:
        print("  [%s %-12s] %s → %s exp=%r  %r" % f)
    if trunc:
        still = [t for t in trunc if t[2] != t[3]]
        print("\nanswer 达到 %d 字上限的行 %d 条，其中判定变化 %d 条：%s"
              % (CAP, len(trunc), len(still), still[:10]))

    if "--write" in sys.argv:
        shutil.copy2(qt_path, qt_path.with_name(
            f"quality_tasks.json.bak-{time.time_ns()}"))
        save_snapshot(qt_path, qt, original)
        print("\nwritten", qt_path)


if __name__ == "__main__":
    main()
