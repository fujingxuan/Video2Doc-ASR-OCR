"""无需第三方库。运行 python -B test_cleaner.py。用临时文件，不读取个人字幕。"""

from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from unittest.mock import patch
from contextlib import redirect_stdout, redirect_stderr
import io

import SubtitleCleaner as sc


class CleanerTest(unittest.TestCase):
    def setUp(self):
        f = TemporaryDirectory()
        self.addCleanup(f.cleanup)
        self.root = Path(f.name)

    def write(self, text, name="输入 (1).txt", enc="utf-8"):
        path = self.root / name
        path.write_bytes(text.encode(enc))
        return path

    def draft(self, text, name="输入.txt", encoding="utf-8", terms=(), mode="smart", clock="auto"):
        src = sc.load_source(self.write(text, name, encoding), clock)
        return sc.clean(src, terms, mode)

    def test_srt_in_txt_and_numeric_body(self):
        d = self.draft(
            "1\r\n00:00:00,040 --> 00:00:01,940\r\n2026\r\n\r\n2\r\n00:00:01,940 --> 00:00:03,040\r\n年，保留 8000 字。"
        )
        self.assertEqual(d.raw, "2026\n年，保留 8000 字。")
        self.assertIn("SRT", d.source.kind)
        self.assertEqual(d.source.cues[1].end, 3.04)

    def test_utf16_multiline_without_blank(self):
        d = self.draft(
            "1\n00:02 --> 00:04\n<b>第一</b>\n行\n2\n00:04 --> 00:07\n3.14", "测试.SRT", "utf-16"
        )
        self.assertEqual(d.raw, "第一行\n3.14")
        self.assertTrue(d.source.notes)
        self.assertEqual(d.source.encoding, "utf-16")

    def test_gb18030(self):
        d = self.draft("[00:01] 解决\n[00:02] 问题。\n2026", "课件.txt", "gb18030")
        self.assertEqual(d.body, "解决问题。\n\n2026")
        self.assertEqual(d.source.encoding, "gb18030")

    def test_vtt_metadata_and_voice(self):
        d = self.draft(
            "WEBVTT\nLanguage: zh\n\nSTYLE\n::cue {}\n\nREGION\nid:r\n\nNOTE ignore\n00:00 --> 00:05\nignore\n\nid A\n00:00.010 --> 00:02.300 align:start line:90%\n<v 甲><c.accent>甲 &amp; 乙</c><00:01.234>的 x &lt; 9</v>\n",
            "讲座.vtt",
            "utf-8-sig",
        )
        self.assertEqual(d.raw, "【甲】甲 & 乙的 x < 9")
        self.assertEqual(d.source.encoding, "utf-8-sig")

    def test_literal_formula_and_code(self):
        d = self.draft("00:01 --> 00:02\n若 a < b > c 且 a<b>c，$a<b>c$。\n", "课.srt")
        self.assertEqual(d.raw, "若 a < b > c 且 a<b>c，$a<b>c$。")

    def test_bad_timestamps(self):
        for s in ["00:02 --> 00:01", "27:78 --> 33:10", "oops --> 00:00:01", "00:00:02,340 --> 2"]:
            with self.subTest(s=s), self.assertRaises(ValueError):
                self.draft(s + "\n文字", "坏.srt")

    def test_stray_content(self):
        with self.assertRaises(ValueError):
            self.draft("1\n00:01 --> 00:02\n一段\n\n一段不能丢失的文字", "坏.srt")

    def test_reject_empty_and_binary(self):
        for s in ("", "   \n", "\x00bad", "[00:01]\n[00:02]"):
            with self.subTest(s=s), self.assertRaises(ValueError):
                self.draft(s)

    def test_limit(self):
        with patch.object(sc, "MAX_SUBTITLE_BYTES", 4), self.assertRaises(ValueError):
            self.draft("abcde")

    def test_refuse_urls(self):
        with self.assertRaises(ValueError):
            sc.load_source("https://example.invalid/file.srt")
        with self.assertRaises(ValueError):
            sc.load_source(self.write("test", "sample.ass"))

    def test_txt_times(self):
        d = self.draft(
            "[00:04.120] 今天 12:30 开会\n【00:06】请准时。\n00:08:20,050 结束\n[00:09:00 - 00:09:03] 复习\n（10:00）完"
        )
        self.assertEqual(d.raw, "今天 12:30 开会\n请准时。\n结束\n复习\n完")
        self.assertEqual(d.source.cues[3].end, 543.0)

    def test_plain_clock_options(self):
        self.assertEqual(self.draft("12:30 吃饭").raw, "12:30 吃饭")
        self.assertEqual(self.draft("12:30 吃饭", clock="all").raw, "吃饭")
        self.assertEqual(self.draft("[12:30] 吃饭", clock="off").raw, "[12:30] 吃饭")
        self.assertEqual(self.draft("00:01 first\n00:02 second").body, "first second")
        self.assertEqual(self.draft("00:03\n请注意").body, "请注意")

    def test_clocks_embedded_in_body(self):
        self.assertEqual(
            self.draft("明天 09:30 集合，1:2 是比例。\n2024\n2025").body,
            "明天 09:30 集合，1:2 是比例。\n\n2024 2025",
        )

    def test_asr_rolling(self):
        d = self.draft(
            "WEBVTT\n\n00:00.100 --> 00:02.000\n先看线性代数\n\n00:02.000 --> 00:03.000\n先看线性代数的例子\n\n00:03.000 --> 00:05.000\n线性代数的例子很重要。",
            "滚动.vtt",
        )
        self.assertEqual(d.body, "先看线性代数的例子很重要。")
        self.assertEqual(len(d.events), 2)

    def test_safe_duplication(self):
        d = self.draft(
            "[00:01] 这是一个例子\n[00:02] 这是一个例子\n[00:12] 这是一个例子\n[00:13] 好\n[00:14] 好\n[00:15] 12345\n[00:16] 12345"
        )
        self.assertEqual(d.body.count("这是一个例子"), 2)
        self.assertEqual(d.body.count("好"), 2)
        self.assertEqual(d.body.count("12345"), 2)
        self.assertEqual(len(d.source.cues), 7)

    def test_dedup_modes(self):
        t = "[00:00] 这里有很多人\n[00:01] 这里有很多人\n[00:02] 这里有很多人到场。"
        for mode, total in [("off", 3), ("exact", 2), ("smart", 1)]:
            d = self.draft(t, mode=mode)
            self.assertEqual(d.body.count("这里有很多人"), total)
            self.assertEqual(d.raw.count("这里有很多人"), 3)

    def test_no_fuzzy_and_no_distant_removal(self):
        t = "考试要得 85 分。\n考试要得 86 分。\n\n考试要得 86 分。"
        d = self.draft(t)
        self.assertEqual(len(d.events), 0)
        self.assertEqual(d.body.count("86"), 2)

    def test_numeric_prefix_not_cut(self):
        d = self.draft("[00:01] 总数达到202\n[00:02] 总数达到2026人。")
        self.assertEqual(d.events, [])
        self.assertIn("2026", d.body)

    def test_input_order(self):
        d = self.draft("[00:09] 第一段。\n[00:01] 第二段。")
        self.assertEqual(d.raw, "第一段。\n第二段。")
        self.assertTrue(d.source.notes)

    def test_spacing_and_pause(self):
        d = self.draft(
            "00:00 --> 00:01\nHello\nworld\n\n00:03 --> 00:05\n这里是\n第二段", "样例.srt"
        )
        self.assertEqual(d.body, "Hello world\n\n这里是第二段")

    def test_name_protection_and_terms(self):
        d = self.draft("今天黎曼与陶哲轩讨论黎曼猜想。", terms=("黎曼", "陶哲轩"))
        self.assertFalse(sc.check_edit(d, d.body.replace("黎曼", "黎明", 1)).ok)
        self.assertFalse(sc.check_edit(d, "今天陶哲轩与黎曼讨论黎曼猜想。").ok)

    def test_guard_tokens(self):
        for old, new in [
            ("-12.5%", "+12.5%"),
            ("1.8e-5", "1.8e5"),
            ("5 米", "5 秒"),
            ("12 和 13", "13 和 12"),
            ("0.3", "0.3 与 3"),
            ("2026 2026", "2026"),
            ("x²+y²=z²", "x²-y²=z²"),
            ("E=mc²", "E=mv²"),
            ("面积=长×宽", "面积=宽×宽"),
            ("α+β", "β+α"),
            ("OpenAI", "OpenAl"),
            ("AI", "ai"),
            ("《浮生》", "《复生》"),
            ("\x60x <= 3\x60", "\x60x >= 3\x60"),
            (r"\(\frac{a}{b}\)", r"\(\frac{b}{a}\)"),
        ]:
            with self.subTest(old=old):
                d = self.draft("今天学习 " + old + " 这个内容。")
                self.assertFalse(sc.check_edit(d, d.body.replace(old, new)).ok)

    def test_guard_large_cuts(self):
        d = self.draft("请完整保留这篇文章的内容和论证顺序。")
        self.assertFalse(sc.check_edit(d, "保留这篇。").ok)
        self.assertTrue(sc.check_edit(d, "请完整保留这篇文章的内容与论证顺序！").ok)

    def test_wrong_file(self):
        d = self.draft("今天讲线性代数与几何。" * 6)
        self.assertFalse(sc.check_edit(d, "定冠词用法及发音注意事项。" * 5).ok)

    def test_short_overlapping_caption(self):
        d = self.draft("00:01 --> 00:03\n你好\n\n00:02 --> 00:04\n你好", "课.srt")
        self.assertEqual(d.body, "你好")
        self.assertEqual(d.raw, "你好\n你好")

    def test_sidecar_and_timestamp_diff(self):
        d = self.draft("00:03: 请观察\n00:07: 这个图。")
        out, _ = sc.export(d)
        self.assertEqual(d.raw, "请观察\n这个图。")
        self.assertIn("-00:03:", (out / "去时间戳.diff").read_text("utf-8"))
        trace = json.loads((out / "核对记录.json").read_text("utf-8"))
        self.assertEqual(trace["cues"][1]["start"], 7.0)
        self.assertEqual(trace["map"][0]["to_cue"], 2)

    def test_local_terms_no_cascade(self):
        d = self.draft("请做列题，复习黎曼与 E=mc²。", terms=("黎曼",))
        val, events = sc.replace_local(d, {"列题": "例题", "例题": "习题", "黎": "梨", "mc": "mv"})
        self.assertEqual(val, "请做例题，复习黎曼与 E=mc²。")
        self.assertEqual([e["blocked"] for e in events], [False, True, True])
        self.assertTrue(sc.check_edit(d, val).ok)

    def test_rules_parsing(self):
        self.assertEqual(sc.parse_rules("# 说明\n列题\t例题\n"), {"列题": "例题"})
        for s in ("无分隔符", "空\t", "甲\t乙\n甲\t丙"):
            with self.subTest(s=s), self.assertRaises(ValueError):
                sc.parse_rules(s)

    def test_export_paths_diffs_and_backup(self):
        d = self.draft("[00:01] 请练习列题。\n[00:02] 再复习。", "A B.txt", "gb18030")
        old = d.source.path.read_bytes()
        first, _ = sc.export(d, candidate=d.body.replace("列题", "例题"))
        second, _ = sc.export(d)
        self.assertNotEqual(first, second)
        self.assertEqual(d.source.path.read_bytes(), old)
        self.assertEqual((first / "原件" / "原字幕.txt").read_bytes(), old)
        self.assertEqual(
            (first / "04_校对稿.txt").read_text("utf-8").strip(), d.body.replace("列题", "例题")
        )
        self.assertIn("例题", (first / "校对.diff").read_text("utf-8"))
        self.assertIn("<del>列</del>", (first / "00_差异对照.html").read_text("utf-8"))
        self.assertIn(d.body, (first / "03_纠错提示词和正文.txt").read_text("utf-8"))
        self.assertFalse((second / "04_校对稿.txt").exists())

    def test_reject_changed_source(self):
        d = self.draft("原稿")
        d.source.path.write_text("新的稿子", encoding="utf-8")
        with self.assertRaises(ValueError):
            sc.export(d)
        self.assertEqual(d.source.path.read_text("utf-8"), "新的稿子")

    def test_failed_review_never_adopted(self):
        d = self.draft("数据为 37.9 亿元。")
        out, check = sc.export(d, candidate="数据为 3.79 亿元。")
        self.assertFalse(check.ok)
        self.assertTrue((out / "04_候选待核.txt").exists())
        self.assertFalse((out / "04_校对稿.txt").exists())
        self.assertEqual((out / "02_合并稿.txt").read_text("utf-8").strip(), d.body)
        self.assertEqual(
            json.loads((out / "核对记录.json").read_text("utf-8"))["adopted"], "02_合并稿.txt"
        )

    def test_escaped_report(self):
        d = self.draft("<script>alert(1)</script> & 正文。")
        report = sc.report(d, d.body, sc.check_edit(d, d.body), [])
        self.assertNotIn("<script>", report)
        self.assertIn("&lt;script&gt;", report)

    def test_real_cli(self):
        src = self.write("金额为 900 元。")
        other = self.write("金额为 800 元。", "修改稿.txt")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(sc.main([str(src), "--review", str(other)]), 2)
            self.assertEqual(sc.main([str(src), str(other)]), 0)
            self.assertEqual(sc.main([str(self.root / "missing.srt")]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
