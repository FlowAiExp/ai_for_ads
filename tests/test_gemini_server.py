"""Tests for DSH-free Google Gemini client, skill loader, pipeline, and FastAPI web service."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import production
import run_pipeline
from skill_loader import load_stage_skills
from server.store import Store


class SkillLoaderTests(unittest.TestCase):
    def test_loads_host_outfit_location_and_writer_director_docs(self):
        sel = {"主播": "Z001", "穿搭": "C002", "场地": "P001"}
        writer_ctx = load_stage_skills(ROOT, "step2", sel, include_host=True)
        self.assertIn("主播档案（Z001）", writer_ctx)
        self.assertIn("主播基础穿搭档案（Z001/C002）", writer_ctx)
        self.assertIn("拍摄场地档案（P001）", writer_ctx)
        self.assertIn("编剧 Skill：SKILL.md", writer_ctx)

        director_ctx = load_stage_skills(ROOT, "step4", sel, include_host=True)
        self.assertIn("导演 Skill：SKILL.md", director_ctx)
        self.assertIn("director-handbook.md", director_ctx)


class GeminiPipelineFlowTests(unittest.TestCase):
    def test_anchor_end_to_end_text_stages_without_dsh(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            case_dir = tmp_path / "case"
            (case_dir / "images").mkdir(parents=True)
            img = case_dir / "images" / "shoe.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
            input_data = {
                "创作要求": "展示舒适与轻便",
                "搭配要求": "",
                "商品详情": "商品名称：测试鞋\n轻便透气通勤鞋",
                "补充文件": [],
                "客户指定主播": "Z001",
                "客户指定主播基础穿搭": "C002",
                "场地名字": "P001",
                "是否人脸遮盖": "否",
                "制作参数": {
                    "视频时长": 10,
                    "清晰度": "720p",
                    "画幅": "9:16",
                    "语音语言": "英文",
                    "是否生成音频": "是",
                    "主播是否出镜": "是",
                },
            }
            (case_dir / "input.json").write_text(json.dumps(input_data, ensure_ascii=False), encoding="utf-8")
            case_json = case_dir / "case.json"
            case_json.write_text(
                json.dumps({"input": "input.json", "images": ["images/shoe.png"], "matching_images": []}),
                encoding="utf-8",
            )

            runs_dir = tmp_path / "runs"

            responses = [
                # step0
                json.dumps({"状态": "正常", "客户信息整理": {"商品资料": ["轻便"], "创作要求": ["舒适"], "商品操作流程": []}, "images": [{"index": 1, "faces": []}]}, ensure_ascii=False),
                # step1
                json.dumps({"商品": {"名称": "测试鞋", "卖点": ["轻便透气"]}}, ensure_ascii=False),
                # step2 draft
                json.dumps({"状态": "正常", "本片设定": {"片长": 10}, "本片展示搭配": [], "制作参数调整": {}, "镜头": [{"镜号": 1}]}, ensure_ascii=False),
                # step3 review
                json.dumps({"状态": "正常", "本片设定": {"片长": 10}, "本片展示搭配": [], "制作参数调整": {}, "镜头": [{"镜号": 1, "已审修": True}]}, ensure_ascii=False),
                # step4 director
                json.dumps({"详细分镜剧本": "### 镜头01｜0-10秒\n- 画面：鹿鹿展示测试鞋全貌。", "创作资产补充建议": []}, ensure_ascii=False),
            ]
            call_idx = {"n": 0}

            class FakeGemini:
                def generate(self, **kwargs):
                    txt = responses[call_idx["n"]]
                    call_idx["n"] += 1
                    return {"model": kwargs["model"], "text": txt, "usage": {"total_tokens": 100}, "finish_reason": "STOP"}
                def close(self):
                    pass

            with mock.patch.dict(os.environ, {"RUNS_DIR": str(runs_dir), "GEMINI_API_KEY": "test-key"}), \
                 mock.patch.object(run_pipeline, "GeminiClient", FakeGemini):
                rc = run_pipeline.main(["init", "--case", str(case_json), "--prompt-set", "lean_20261201"])
                self.assertEqual(rc, 0)
                run_dirs = [p for p in runs_dir.iterdir() if p.is_dir()]
                self.assertEqual(len(run_dirs), 1)
                rid = run_dirs[0].name

                for st in ("step0", "step1", "step2", "step4"):
                    self.assertEqual(run_pipeline.main(["run", rid, st]), 0)

                state = json.loads((run_dirs[0] / "state.json").read_text(encoding="utf-8"))
                self.assertEqual(state["engine"], "gemini-direct")
                self.assertEqual(state["steps"]["step2"]["review"]["status"], "completed")
                self.assertTrue((run_dirs[0] / state["steps"]["step2"]["effective_production"]).is_file())
                director_md = run_dirs[0] / state["steps"]["step4"]["attempt"] / "director.md"
                self.assertTrue(director_md.is_file())
                self.assertIn("鹿鹿展示测试鞋全貌", director_md.read_text(encoding="utf-8"))
                self.assertEqual(call_idx["n"], 5)


class StoreAndProductionTests(unittest.TestCase):
    def test_anchor_production_defaults(self):
        norm = production.normalize_production(
            {"视频时长": 15, "清晰度": "720p", "画幅": "9:16", "语音语言": "英文"}
        )
        self.assertEqual(norm["是否生成音频"], "是")
        self.assertEqual(norm["主播是否出镜"], "是")
        self.assertEqual(norm["主播是否穿戴"], "自动")

    def test_store_crud_and_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            asset = store.create_asset(
                kind="image", filename="a.jpg", content_type="image/jpeg",
                size_bytes=10, sha256="abc", file_path=str(Path(tmp) / "assets" / "a.jpg"),
            )
            prod = store.create_product(name="商品A", detail="详情", image_asset_ids=[asset["id"]])
            run = store.create_run(
                mode="anchor", chain="lean", chain_version="v20261201", product_id=prod["id"],
                inputs={"product_id": prod["id"]},
                stages=[{"name": "step0", "status": "running", "started_at": "2026-12-05T00:00:00Z", "finished_at": None}],
                video={"status": "none"},
            )
            store.update_run(run["id"], status="running")
            store.recover_inflight_runs()
            after = store.get_run(run["id"])
            self.assertEqual(after["status"], "paused")
            self.assertEqual(after["display_status"], "queued")


if __name__ == "__main__":
    unittest.main()
