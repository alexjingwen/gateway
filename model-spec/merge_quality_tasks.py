"""把 quality_tasks.json 的分族质量结果外科式合并进 model-spec.json。

## 为什么不用 run_spec.py

`run_spec.py` 会按 `spec_common.MODELS` 全量重建 spec。本机运行时 `spec_common`
只有 4 个候选（flash/gptoss/mid/light），而现网 `model-spec.json` 有 7 个
（另含 gemma4 / qwen38 / qwen25vl）——直接重建会把这三个从 spec 里抹掉，
网关随即失去它们的实测规格、退回启发式打分。扩题重测只该动质量分，
所以这里只替换 `quality.by_task` / `quality.task_accuracy` 与对应的方法说明。

## 保证

  - 只动上面两处 + method.quality_by_task 的计数与说明；
  - speed / memory / latency / capabilities / quality.score（混合总分）一律保留；
  - 写前备份 model-spec.json.bak-<时间戳>；
  - 幂等：同一份 quality_tasks.json 重复执行结果一致。
"""
import json
import pathlib
import shutil
import time

from quality_snapshot import failed_groups, revision, save_snapshot

HERE = pathlib.Path(__file__).parent
SPEC = HERE / "model-spec.json"
TASKS = HERE / "quality_tasks.json"


def _validate(key, rec, method, target):
    by_task, accuracy = rec.get("by_task"), rec.get("task_accuracy")
    if (not isinstance(by_task, dict) or not isinstance(accuracy, dict)
            or set(by_task) != {"contest", "code", "agent_text", "agent_ocr"}
            or set(by_task) != set(accuracy)
            or any(not isinstance(row, dict) or row.get("accuracy") != accuracy[task]
                   for task, row in by_task.items())):
        raise ValueError(f"{key} 分族结果不完整，已取消合并")
    failed = failed_groups(rec.get("detail") or [])
    if failed:
        raise ValueError(f"{key} 的 {', '.join(failed)} 全部请求失败，已取消合并")
    # 旧版把未测 OCR 也记为 skipped，不能据此擦除已有分数。
    if by_task["agent_ocr"].get("skipped"):
        quality = target.get("quality") or {}
        old_ocr = (quality.get("by_task") or {}).get("agent_ocr") or {}
        if ((target.get("capabilities") or {}).get("vision") is True
                or old_ocr.get("total") or old_ocr.get("accuracy") is not None
                or (quality.get("task_accuracy") or {}).get("agent_ocr") is not None):
            raise ValueError(f"{key} 的 agent_ocr 不可跳过，请核对视觉能力并补测")
    # 首次只跑一组可以保存明细，但不能用半个题组覆盖规格中的完整分数。
    expected = dict(method.get("per_task_by_family") or {})
    if "per_task_ocr" in method:
        expected["agent_ocr"] = method["per_task_ocr"]
    for task, row in by_task.items():
        if task == "agent_ocr" and row.get("skipped"):
            continue
        count = row.get("total", 0) + row.get("errors", 0)
        if not row.get("total") or accuracy[task] is None or count != expected.get(task, count):
            raise ValueError(f"{key} 的 {task} 题量不完整，请补齐后合并")


def main():
    original = revision(SPEC)
    spec = json.loads(SPEC.read_text(encoding="utf-8"))
    qt = json.loads(TASKS.read_text(encoding="utf-8"))

    spec_models = spec.get("models") or {}
    qt_models = qt.get("models") or {}
    if not qt_models or qt.get("schema", 2) != 2:
        raise ValueError("评测快照为空或格式不兼容，已取消合并")
    changed = []
    for key, rec in qt_models.items():
        target = spec_models.get(key)
        if not target:
            print("  跳过 %s：model-spec.json 里没有这个模型" % key)
            continue
        q = target.setdefault("quality", {})
        before = ((q.get("by_task") or {}).get("agent_text") or {}).get("accuracy")
        _validate(key, rec, qt.get("method") or {}, target)
        by_task, accuracy = rec["by_task"], rec["task_accuracy"]
        # 增量快照中的时间属于实际重跑的模型，旧记录不能套用本次合并时间。
        when = rec.get("updated_at")
        if not when and q.get("by_task") == by_task and q.get("task_accuracy") == accuracy:
            continue
        q["by_task"] = by_task
        q["task_accuracy"] = accuracy
        q["by_task_source"] = "quality_tasks.json"
        if when:
            groups = ", ".join(rec.get("updated_groups") or ())
            q["by_task_source"] += f"（{when} 更新 {groups}）"
        after = ((q.get("by_task") or {}).get("agent_text") or {}).get("accuracy")
        changed.append((key, before, after))

    # 方法说明同步：题目计数、checker、limitation 都以 quality_tasks.json 为准
    mq = spec.setdefault("method", {}).setdefault("quality_by_task", {})
    if isinstance(qt.get("method"), dict):
        src = qt["method"]
        for k in ("tasks", "per_task", "per_task_by_family", "per_task_agent_text_short", "per_task_agent_instr",
                  "per_task_ocr", "ocr_scope", "score", "checker", "limitation",
                  "thinking", "fixtures", "bank_validation", "per_task_total"):
            if k in src:
                mq[k] = src[k]

    spec["quality_tasks_generated_at"] = qt.get("generated_at")
    bak = SPEC.with_name(f"model-spec.json.bak-{time.time_ns()}")
    shutil.copy2(SPEC, bak)
    save_snapshot(SPEC, spec, original)

    print("已合并 %d 个模型（备份 %s）" % (len(changed), bak.name))
    print("  %-8s %-12s %s" % ("模型", "agent_text", "变化"))
    for key, before, after in changed:
        print("  %-8s %-12s %s" % (key, after, "" if before == after else
                                   "%.4f -> %.4f" % (before or 0, after or 0)))
    print("  （quality.score 混合总分、speed / memory / latency 均未改动）")


if __name__ == "__main__":
    main()
