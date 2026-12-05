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

HERE = pathlib.Path(__file__).parent
SPEC = HERE / "model-spec.json"
TASKS = HERE / "quality_tasks.json"


def main():
    spec = json.loads(SPEC.read_text(encoding="utf-8"))
    qt = json.loads(TASKS.read_text(encoding="utf-8"))

    bak = SPEC.with_name("model-spec.json.bak-%s" % time.strftime("%Y%m%d-%H%M%S"))
    shutil.copy2(SPEC, bak)

    spec_models = spec.get("models") or {}
    qt_models = qt.get("models") or {}
    changed = []
    for key, rec in qt_models.items():
        target = spec_models.get(key)
        if not target:
            print("  跳过 %s：model-spec.json 里没有这个模型" % key)
            continue
        q = target.setdefault("quality", {})
        before = ((q.get("by_task") or {}).get("agent_text") or {}).get("accuracy")
        q["by_task"] = rec.get("by_task") or {}
        q["task_accuracy"] = rec.get("task_accuracy") or {}
        q["by_task_source"] = "quality_tasks.json（%s 重测）" % (
            (qt.get("generated_at") or time.strftime("%Y-%m-%dT%H:%M:%S")))
        after = ((q.get("by_task") or {}).get("agent_text") or {}).get("accuracy")
        changed.append((key, before, after))

    # 方法说明同步：题目计数、checker、limitation 都以 quality_tasks.json 为准
    mq = (spec.get("method") or {}).get("quality_by_task")
    if mq and isinstance(qt.get("method"), dict):
        src = qt["method"]
        for k in ("tasks", "per_task", "per_task_by_family", "per_task_agent_text_short", "per_task_agent_instr",
                  "per_task_ocr", "ocr_scope", "score", "checker", "limitation",
                  "thinking", "fixtures"):
            if k in src:
                mq[k] = src[k]

    spec["quality_tasks_generated_at"] = qt.get("generated_at")
    SPEC.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("已合并 %d 个模型（备份 %s）" % (len(changed), bak.name))
    print("  %-8s %-12s %s" % ("模型", "agent_text", "变化"))
    for key, before, after in changed:
        print("  %-8s %-12s %s" % (key, after, "" if before == after else
                                   "%.4f -> %.4f" % (before or 0, after or 0)))
    print("  （quality.score 混合总分、speed / memory / latency 均未改动）")


if __name__ == "__main__":
    main()
