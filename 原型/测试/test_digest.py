"""Exercise the same fixed-vocabulary filter used on a final reply."""
from pathlib import Path
import runpy
import unittest


scripts = Path(__file__).resolve().parents[1] / "自动同步/parallel-board/scripts"
summarize = runpy.run_path(str(scripts / "capture.py"))["result"]


class Digest(unittest.TestCase):
    def test_delivery_and_choice_keep_only_public_categories(self):
        self.assertEqual(summarize("青柠预览已导出。封面底色你选青色还是白色？"),
                         ("预览导出完成", "", "封面底色选哪种？青色 / 白色"))
        self.assertEqual(summarize("预览已生成。封面背景用蓝色还是紫色？"),
                         ("预览生成完成", "", "封面背景选哪种？蓝色 / 紫色"))
        self.assertEqual(summarize("**甲乙预览页**已经更新。导出格式选 PNG 还是 PDF？"),
                         ("预览页更新完成", "", "导出格式选哪种？PNG / PDF"))
        self.assertEqual(summarize("请你决定：海报版式用横版还是竖版？")[2],
                         "海报版式选哪种？横版 / 竖版")
        self.assertEqual(summarize("需要你决定：封面用红色还是黑色？")[2],
                         "封面选哪种？红色 / 黑色")

    def test_decision_must_be_a_current_question(self):
        question = "封面底色选青色还是白色？"
        self.assertIn("青色 / 白色", summarize(question)[2])
        for answer in ("我已选白色。", "已按你说的选白色。", "已采用白色。", "已改为白色。", "已确认用白色。",
                       "已确认选择白色。", "封面已选白色。", "已按白色处理。", "封面底色已确定为青色。",
                       "不用你再决定。", "无需再选择。", "这个问题已经解决。", "已处理。", "无需你再确认。"):
            with self.subTest(answer=answer):
                self.assertFalse(summarize(answer)[2])
                self.assertFalse(summarize(question + answer)[2])
        for unrelated in ("按钮已选白色。", "按钮底色已确认选青色。", "按钮无需你决定。", "已选红色。"):
            self.assertTrue(summarize(question + unrelated)[2])

    def test_uncertain_private_or_unknown_content(self):
        unknown = summarize("请查看原会话。")
        for text in (
            "若预览已生成，页面布局用横版还是竖版？", "请确认预览已导出。", "误以为报告已生成。",
            "假如预览已生成，封面底色选黑色还是白色？", "据称预览已导出。", "旧问题是，封面底色选黑色还是白色？",
            "无需你决定，封面底色选黑色还是白色？", "比如预览已生成。封面底色选黑色还是白色？",
            "预览导出失败。", "预览尚未生成。", "预览已导出吗？", "封面底色选黑色还是白色。",
            "示例：预览已导出。封面底色选黑色还是白色？", "密码：预览已导出。封面底色选黑色还是白色？",
            "```\n预览已导出。封面底色选黑色还是白色？\n```", "封面底色选白色还是白色？",
            "封面底色选星空还是白色？", "封面底色选红色还是PDF？", "联络人选甲方还是乙方？",
        ):
            with self.subTest(text=text):
                self.assertEqual(summarize(text), unknown)

    def test_legacy_result_and_decision(self):
        self.assertEqual(summarize("3 项检查全部通过。下一步在 Mac 上复测。需要你决定：是否保留旧版入口？"),
                         ("3 项检查通过", "在 Mac 上复测", "旧版入口要保留吗？"))

    def test_topics_are_capped_and_only_replace_an_unknown_summary(self):
        text = "Canary 的自动同步逻辑如下。还有自动同步、性能测试和界面设计。"
        self.assertEqual(summarize(text), ("回复涉及自动同步、性能测试", "", ""))
        self.assertEqual(summarize(text + "请确认是否继续？")[2], "是否继续下一步？")
        self.assertEqual(summarize(text + "3 项检查通过。")[0], "3 项检查通过")
        self.assertEqual(summarize("界面设计包含两个方案。")[0], "回复涉及界面设计")
        for text in ("如果要做性能测试。", "自动同步尚未开启。", "自动同步是否生效？", "计划做回归测试。",
                     "凭据用于自动同步。", "示例：界面设计和脚本。", "登录与个人信息。"):
            with self.subTest(text=text):
                self.assertEqual(summarize(text), summarize("请看原会话。"))

    def test_only_fixed_choices_can_be_stated_as_settled(self):
        self.assertEqual(summarize("封面底色已确定为白色。"), ("封面底色已定（白色）", "", ""))
        self.assertEqual(summarize("海报版式已选定为横版。")[0], "海报版式已定（横版）")
        self.assertEqual(summarize("预览已生成。封面底色已确定为白色。")[0], "预览生成完成")
        for text in ("封面底色已确定为星云色。", "封面底色已确定为横版。", "封面底色已确定为白色吗？",
                     "假设封面底色已确定为白色。", "秘密项目的封面底色已确定为白色。"):
            self.assertNotIn("已定", summarize(text)[0])


if __name__ == "__main__":
    unittest.main()
