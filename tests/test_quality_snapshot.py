"""只用临时快照和模拟答复，禁止连接推理服务或加载本机配置。"""
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "model-spec"
sys.path.insert(0, str(SOURCE))
with patch.dict(os.environ, {"TG_API_KEY": "offline-test"}, clear=True):
    import bench_quality_tasks as bench
    import merge_quality_tasks as merge
    import quality_snapshot
    import replay_judge


class QualitySnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "quality_tasks.json"
        self.spec = self.root / "model-spec.json"
        for name in (self.path.name, self.spec.name, "capability.json"):
            shutil.copyfile(SOURCE / name, self.root / name)
        self.baseline = self.read()["models"]
        for cm in (patch.dict(os.environ, {"BENCH_ONLY": "qwen4omlx"}, clear=True),
                   patch.object(sys, "stdout", io.StringIO()),
                   patch.object(bench, "HERE", self.root),
                   patch.object(replay_judge, "HERE", self.root),
                   patch.object(merge, "TASKS", self.path),
                   patch.object(merge, "SPEC", self.spec),
                   patch.object(bench, "chat", side_effect=AssertionError("禁止联网"))):
            cm.start()
            self.addCleanup(cm.stop)
        fake = patch.object(bench, "ask", return_value=("42", "", []))
        self.ask = fake.start()
        self.addCleanup(fake.stop)

    def read(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def invoke(self, *args):
        with patch.object(sys, "argv", ["bench_quality_tasks.py", *args]):
            bench.main()

    def test_model_only_preserves_every_other_record(self):
        self.invoke()
        data = self.read()
        result = data["models"]
        self.assertEqual(list(result), list(self.baseline))
        for key in self.baseline.keys() - {"qwen4omlx"}:
            self.assertEqual(result[key], self.baseline[key])
        self.assertEqual(self.ask.call_count, 418)
        self.assertEqual(sum(len(v["detail"]) for v in result.values()), 2364)
        self.assertEqual(result["qwen4omlx"]["carried_rows"], 0)
        self.assertEqual(data["method"]["per_task_by_family"]["contest"], 120)
        self.assertIn("120 题", data["method"]["tasks"]["contest"])

    def test_model_and_group_only_preserve_other_half_of_family(self):
        self.invoke("--only", "agent_instr")
        new = self.read()["models"]["qwen4omlx"]
        old = self.baseline["qwen4omlx"]
        carried = [r for r in old["detail"] if not r["id"].startswith("agent_instr")]
        self.assertEqual(new["detail"][:358], carried)
        self.assertEqual(new["carried_rows"], 358)
        self.assertEqual(new["by_task"]["agent_text"]["total"], 150)
        self.assertEqual(new["updated_groups"], ["agent_instr"])
        self.assertEqual(len({r["id"] for r in new["detail"]}), 418)
        self.assertEqual(self.ask.call_count, 60)

    def test_group_only_covers_all_models_and_skips_text_only_for_ocr(self):
        os.environ.pop("BENCH_ONLY")
        self.invoke("--only", "agent_ocr")
        self.assertEqual(self.ask.call_count, 3 * 48)
        current = self.read()["models"]
        for key in ("gptoss", "light", "mid"):
            self.assertEqual(current[key], self.baseline[key])
        for key in ("flash", "qwen4", "qwen4omlx"):
            self.assertEqual(current[key]["carried_rows"], 370)

    def test_first_run_and_multi_model_selector(self):
        self.path.unlink()
        os.environ["BENCH_ONLY"] = "light,mid,light"
        self.invoke()
        result = self.read()["models"]
        self.assertEqual(list(result), ["light", "mid"])
        self.assertTrue(result["mid"]["by_task"]["agent_ocr"]["skipped"])
        self.assertEqual(self.ask.call_count, 740)

    def test_full_rebuild_ignores_outdated_records(self):
        os.environ.pop("BENCH_ONLY")
        self.path.write_text('{"models":{"retired":{}}}', encoding="utf-8")
        self.invoke()
        self.assertEqual(set(self.read()["models"]), set(bench.MODELS))
        self.assertEqual(self.ask.call_count, 2364)

    def test_invalid_selection_stops_before_inference(self):
        before = self.path.read_bytes()
        for value in ("", ",", "light,unknown-model"):
            with patch.dict(os.environ, BENCH_ONLY=value), self.assertRaises(SystemExit):
                self.invoke()
        for value in ("", ",", "agent_text,typo"):
            with self.assertRaises(SystemExit):
                self.invoke("--only", value)
        self.ask.assert_not_called()
        self.assertEqual(self.path.read_bytes(), before)

    def test_broken_baseline_is_not_overwritten(self):
        for raw in ('{', '{}', '{"models":[]}', '{"schema":99,"models":{}}'):
            self.path.write_text(raw, encoding="utf-8")
            with self.assertRaises(SystemExit):
                self.invoke()
            self.assertEqual(self.path.read_text(encoding="utf-8"), raw)
        self.ask.assert_not_called()

    def test_network_failures_do_not_replace_scores(self):
        before = self.path.read_bytes()
        self.ask.return_value = ("", "模拟超时", [])
        with self.assertRaisesRegex(SystemExit, "全部请求失败"):
            self.invoke("--only", "agent_text")
        self.assertEqual(self.ask.call_count, 150)
        self.assertEqual(self.path.read_bytes(), before)

    def test_one_failed_group_cannot_hide_behind_successful_requests(self):
        before = self.path.read_bytes()

        def selective_error(model, messages, **kwargs):
            image = isinstance(messages[0]["content"], list)
            tools = (kwargs.get("extra") or {}).get("tools")
            return ("", "模拟超时", []) if image or tools else ("42", "", [])

        self.ask.side_effect = selective_error
        for groups, failed in (("code,agent_ocr", "agent_ocr"), ("agent_text", "agent_instr")):
            with self.subTest(groups=groups), self.assertRaisesRegex(SystemExit, failed):
                self.invoke("--only", groups)
            self.assertEqual(self.path.read_bytes(), before)

    def test_isolated_failures_are_still_excluded_from_denominator(self):
        self.ask.side_effect = [("", "模拟超时", [])] + [("42", "", [])] * 47
        self.invoke("--only", "agent_ocr")
        merge.main()
        spec = json.loads(self.spec.read_text(encoding="utf-8"))
        row = spec["models"]["qwen4omlx"]["quality"]["by_task"]["agent_ocr"]
        self.assertEqual((row["total"], row["errors"]), (47, 1))

    def test_merge_rejects_legacy_snapshots_with_a_failed_group(self):
        before = self.spec.read_bytes()
        original = self.path.read_bytes()
        for prefix, failed in (("ocr", "agent_ocr"), ("agent_instr", "agent_instr")):
            raw = json.loads(original)
            rec = raw["models"]["qwen4omlx"]
            for row in rec["detail"]:
                if row["id"].startswith(prefix):
                    row.update(error="模拟超时", ok=False)
            rec["by_task"] = bench._family_counts(rec["detail"])
            rec["task_accuracy"] = {k: v["accuracy"] for k, v in rec["by_task"].items()}
            self.path.write_text(json.dumps(raw), encoding="utf-8")
            with self.subTest(group=failed), self.assertRaisesRegex(ValueError, failed):
                merge.main()
            self.assertEqual(self.spec.read_bytes(), before)

    def test_failed_rename_leaves_no_partial_file(self):
        before = self.path.read_bytes()
        with patch.object(quality_snapshot.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.invoke("--only", "code")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(list(self.root.glob(".quality_tasks.json.*")))

    def test_rejected_merge_keeps_existing_model_spec(self):
        before = self.spec.read_bytes()
        raw = self.read()
        del raw["models"]["qwen4omlx"]["by_task"]["code"]
        self.path.write_text(json.dumps(raw), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "分族结果不完整"):
            merge.main()
        self.assertEqual(self.spec.read_bytes(), before)

    def test_missing_vision_metadata_cannot_erase_previous_ocr(self):
        before = self.path.read_bytes()
        (self.root / "capability.json").unlink()
        with self.assertRaisesRegex(SystemExit, "视觉能力"):
            self.invoke()
        self.ask.assert_not_called()
        self.assertEqual(self.path.read_bytes(), before)

    def test_full_rebuild_requires_explicit_vision_flags_before_any_request(self):
        before = self.path.read_bytes()
        os.environ.pop("BENCH_ONLY")
        path = self.root / "capability.json"
        caps = json.loads(path.read_text(encoding="utf-8"))
        caps["models"]["qwen4omlx"]["vision"] = None
        unknown = json.dumps(caps)
        caps["models"]["qwen4omlx"]["vision"] = False
        path.unlink()
        for text in (None, "{", '{"models":[]}', unknown, json.dumps(caps)):
            if text is not None:
                path.write_text(text, encoding="utf-8")
            with self.assertRaisesRegex(SystemExit, "视觉能力"):
                self.invoke()
            self.ask.assert_not_called()
            self.assertEqual(self.path.read_bytes(), before)

    def test_text_rerun_can_carry_existing_ocr_without_capability_file(self):
        (self.root / "capability.json").unlink()
        os.environ["BENCH_ONLY"] = "light,qwen4omlx"
        self.invoke("--only", "code")
        merge.main()
        result = self.read()["models"]
        for key in ("light", "qwen4omlx"):
            self.assertEqual(result[key]["by_task"]["agent_ocr"],
                             self.baseline[key]["by_task"]["agent_ocr"])

    def test_text_only_model_can_finish_after_capability_file_is_restored(self):
        os.environ["BENCH_ONLY"] = "light"
        self.path.unlink()
        path = self.root / "capability.json"
        path.unlink()
        self.invoke("--only", "contest,code")
        self.assertFalse(self.read()["models"]["light"]["by_task"]["agent_ocr"]["skipped"])
        shutil.copyfile(SOURCE / path.name, path)
        self.invoke("--only", "agent_text")
        merge.main()
        self.assertTrue(self.read()["models"]["light"]["by_task"]["agent_ocr"]["skipped"])
        self.assertEqual(self.ask.call_count, 370)

    def test_vision_model_needs_ocr_even_after_completing_all_text_tasks(self):
        before = self.spec.read_bytes()
        self.path.unlink()
        self.invoke("--only", "contest,code,agent_text")
        with patch.object(sys, "argv", ["replay_judge.py", "--write"]):
            replay_judge.main()
        self.assertFalse(self.read()["models"]["qwen4omlx"]["by_task"]["agent_ocr"]["skipped"])
        with self.assertRaisesRegex(ValueError, "agent_ocr"):
            merge.main()
        self.assertEqual(self.spec.read_bytes(), before)
        self.invoke("--only", "agent_ocr")
        merge.main()
        spec = json.loads(self.spec.read_text(encoding="utf-8"))
        self.assertEqual(spec["models"]["qwen4omlx"]["quality"]["by_task"]["agent_ocr"]["total"], 48)
        self.assertEqual(self.ask.call_count, 418)

    def test_legacy_skipped_ocr_cannot_clear_a_vision_score(self):
        raw = self.read()
        rec = raw["models"]["qwen4omlx"]
        rec["detail"] = [r for r in rec["detail"] if r["task"] != "agent_ocr"]
        rec["by_task"]["agent_ocr"] = self.baseline["light"]["by_task"]["agent_ocr"]
        rec["task_accuracy"]["agent_ocr"] = None
        self.path.write_text(json.dumps(raw), encoding="utf-8")
        spec = json.loads(self.spec.read_text(encoding="utf-8"))
        target = spec["models"]["qwen4omlx"]
        for vision in (False, True):
            target["capabilities"]["vision"] = vision
            if vision:
                target.pop("quality")
            self.spec.write_text(json.dumps(spec), encoding="utf-8")
            before = self.spec.read_bytes()
            with self.subTest(vision=vision), self.assertRaisesRegex(ValueError, "agent_ocr"):
                merge.main()
            self.assertEqual(self.spec.read_bytes(), before)

    def test_partial_first_run_cannot_replace_complete_spec(self):
        before = self.spec.read_bytes()
        self.path.unlink()
        self.invoke("--only", "agent_instr")
        with self.assertRaisesRegex(ValueError, "题量不完整"):
            merge.main()
        self.assertEqual(self.spec.read_bytes(), before)

    def test_external_change_during_run_is_preserved(self):
        def replace_then_answer(*args, **kwargs):
            self.path.write_text("external edit", encoding="utf-8")
            self.ask.side_effect = None
            return self.ask.return_value
        self.ask.side_effect = replace_then_answer
        with self.assertRaisesRegex(RuntimeError, "已变更"):
            self.invoke("--only", "code")
        self.assertEqual(self.path.read_text(encoding="utf-8"), "external edit")

    def test_merge_and_replay_preserve_unrelated_scores_and_sources(self):
        self.invoke("--only", "agent_instr")
        with patch.object(sys, "argv", ["replay_judge.py", "--write"]):
            replay_judge.main()
        self.assertEqual(len(list(self.root.glob("quality_tasks.json.bak-*"))), 1)
        before = json.loads(self.spec.read_text(encoding="utf-8"))
        merge.main()
        first = self.spec.read_bytes()
        new = json.loads(first)
        self.assertEqual(new["method"]["quality_by_task"]["per_task_total"], 418)
        self.assertIn("agent_instr", new["models"]["qwen4omlx"]["quality"]["by_task_source"])
        for key, prev in before["models"].items():
            current = new["models"][key]
            self.assertEqual(current["quality"]["score"], prev["quality"]["score"])
            for field in ("speed", "capabilities", "memory", "latency"):
                self.assertEqual(current.get(field), prev.get(field))
            if key != "qwen4omlx":
                self.assertEqual(current["quality"].get("by_task_source"),
                                 prev["quality"].get("by_task_source"))
        merge.main()
        self.assertEqual(self.spec.read_bytes(), first)


if __name__ == "__main__":
    unittest.main()
