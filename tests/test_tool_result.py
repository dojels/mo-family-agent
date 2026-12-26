"""工具结果的内联预算与落盘取回(2026-12-03,D193,照 DSH 的 spill)。

以前超 4,000 字符就只剩"前 3,600 字":页脚、"原文共 N 字"都被切掉,全文也没有地方可取。
现在要求:头尾都在、全文落盘、路径与续读提示一起给。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from la import config
from la.agent.tool_result import inline_tool_result, save_spill, spill_dir


class ToolResultInlineCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self._original = config.DATA_DIR
        config.DATA_DIR = self.root

    def tearDown(self) -> None:
        config.DATA_DIR = self._original
        self._tmp.cleanup()

    def _decoded(self, text: str) -> dict:
        return json.loads(text)

    def test_small_result_is_untouched(self) -> None:
        payload = {"ok": True, "text": "短结果"}
        self.assertEqual(
            inline_tool_result("web", payload, session_id="s1"),
            json.dumps(payload, ensure_ascii=False),
        )

    def test_string_results_stay_raw_text(self) -> None:
        """file/web 这类结果是**正文**,不该被包成 JSON 字符串(换行会变成 \\n)。"""
        text = "文件:长文.txt\n1| 第一行\n2| 第二行"
        self.assertEqual(inline_tool_result("file", text, session_id="s1"), text)

    def test_big_result_keeps_both_ends_and_saves_the_whole_thing(self) -> None:
        payload = {"text": "甲" * 20000 + "尾巴上的页脚"}
        encoded = json.dumps(payload, ensure_ascii=False)
        result = self._decoded(inline_tool_result("web", payload, session_id="s1"))
        self.assertTrue(result["truncated"])
        self.assertGreater(result["omitted_chars"], 0)
        self.assertTrue(result["preview_head"].startswith('{"text": "甲'))
        self.assertIn("尾巴上的页脚", result["preview_tail"], "尾巴必须保留 —— 页脚在那")
        path = Path(result["full_result_path"])
        self.assertTrue(path.exists(), "全文必须落盘")
        self.assertEqual(path.read_text(encoding="utf-8"), encoded, "落盘的必须是完整结果")

    def test_file_gets_a_wider_budget_than_other_tools(self) -> None:
        """file 一页装得下 8,000 字;web 还是 4,000 —— 预算是按工具给的。"""
        payload = {"text": "甲" * 6500}
        self.assertNotIn("truncated", self._decoded(inline_tool_result("file", payload, session_id="s1")))
        self.assertTrue(self._decoded(inline_tool_result("web", payload, session_id="s1"))["truncated"])

    def test_spill_failure_is_reported_not_silent(self) -> None:
        """盘写不进去时,结果仍是合法 JSON,而且如实说"没存下来"。"""
        payload = {"text": "乙" * 20000}
        original = config.DATA_DIR
        (self.root / "file.txt").write_text("x", encoding="utf-8")  # 拿文件当目录:mkdir 必失败
        try:
            config.DATA_DIR = self.root / "file.txt"
            result = self._decoded(inline_tool_result("web", payload, session_id="s1"))
        finally:
            config.DATA_DIR = original
        self.assertTrue(result["truncated"])
        self.assertNotIn("full_result_path", result)
        self.assertIn("没能落盘", result["hint"])

    def test_spill_files_live_under_the_data_dir_and_are_tool_named(self) -> None:
        path = save_spill("member:1", "file", "{}")
        self.assertIsNotNone(path)
        assert path is not None
        self.assertEqual(path.parent, spill_dir("member:1"))
        self.assertTrue(str(path).startswith(str(self.root)))
        self.assertIn("file", path.name)


if __name__ == "__main__":
    unittest.main()
