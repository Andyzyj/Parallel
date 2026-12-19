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
            "预览已导出吗？", "封面底色选黑色还是白色。",
            "示例：预览已导出。封面底色选黑色还是白色？", "密码：预览已导出。封面底色选黑色还是白色？",
            "```\n预览已导出。封面底色选黑色还是白色？\n```", "封面底色选白色还是白色？",
            "封面底色选星空还是白色？", "封面底色选红色还是PDF？", "联络人选甲方还是乙方？",
        ):
            with self.subTest(text=text):
                self.assertEqual(summarize(text), unknown)

    def test_explicit_negative_results_only(self):
        for reply, terms in (("预览导出失败。", ("预览", "导出", "失败")), ("预览尚未生成。", ("预览", "没", "生成"))):
            summary, step, question = summarize(reply)
            for term in terms:
                self.assertIn(term, summary)
            self.assertNotRegex(summary, "完成|已生成|已导出|成功")
            self.assertFalse(step or question)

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
        self.assertEqual(summarize("预览已生成。封面底色已确定为白色。")[0], "预览生成完成，封面底色已定（白色）")
        for text in ("封面底色已确定为星云色。", "封面底色已确定为横版。", "封面底色已确定为白色吗？",
                     "假设封面底色已确定为白色。", "秘密项目的封面底色已确定为白色。"):
            self.assertNotIn("已定", summarize(text)[0])

    def test_numbered_choices_and_an_independent_decision(self):
        self.assertEqual(summarize("两份封面底色已确定，第一份用白色，第二份用蓝色，旧版入口保留。"),
                         ("封面底色已定（第一份白色、第二份蓝色），决定保留旧版入口", "", ""))
        self.assertEqual(summarize("海报版式已确认，第一版选横版，第二版用竖版。")[0],
                         "海报版式已定（第一版横版、第二版竖版）")
        self.assertEqual(summarize("3 个导出格式已定，第1个选 PNG，第2个用 JPG，第3个采用 PDF。")[0],
                         "导出格式已定（第一个PNG、第二个JPG、第三个PDF）")
        settled = "两份封面底色已确定，第一份用白色，第二份用蓝色，旧版入口保留。"
        self.assertFalse(summarize("封面底色用白色还是蓝色？" + settled)[2])
        self.assertTrue(summarize("按钮底色用白色还是蓝色？" + settled)[2])
        self.assertEqual(summarize("封面背景选青色还是白色？封面背景已确定为白色。"),
                         ("封面背景已定（白色）", "", ""))
        for prefix in ("暂定，", "或许，", "还需讨论，", "待你确认，", "需要你确认，", "下一步", "例子：", "这是演示，"):
            with self.subTest(prefix=prefix):
                self.assertNotRegex(summarize(prefix + settled)[0], "决定|已定")

    def test_no_implicit_or_cross_subject_numbering(self):
        for text in (
            "如果两份封面底色已确定，第一份用白色，第二份用蓝色。",
            "两份封面底色尚未确定，第一份用白色，第二份用蓝色。", "两份底色已定，第一份用白色，第二份用蓝色？",
            "两份底色已定，第一份用白色，第二页用蓝色。", "两份底色已定，第一份用白色，第一份用蓝色。",
            "两份底色已定，第一份用白色，第二份用自定义色。", "两份底色已定，第一份用白色，第二份采用横版。",
            "两份底色已定，标题已改，第一份用白色，第二份用蓝色。", "两份底色已定。第一份用白色，第二份用蓝色。",
            "两份底色已定，第一份用白色，第二份用蓝色，密码已设置。", "第一份用白色，第二份用蓝色。",
        ):
            with self.subTest(text=text):
                self.assertNotRegex(summarize(text)[0], "白色|蓝色|自定义色|横版")

    def test_explicit_decisions_and_deliverables(self):
        self.assertEqual(summarize("已确定取消自动更新。安装包已经生成。")[0],
                         "决定取消自动更新，安装包生成完成")
        self.assertEqual(summarize("结论：保留旧入口。")[0], "决定保留旧入口")
        self.assertEqual(summarize("旧版入口决定保留。")[0], "决定保留旧版入口")
        self.assertEqual(summarize("页面布局已确认用双栏。")[0], "页面布局已定（双栏）")
        self.assertEqual(summarize("设计稿已确认。")[0], "设计稿已获确认")
        self.assertEqual(summarize("封面底色已确定为白色，旧入口保留。")[0], "封面底色已定（白色），决定保留旧入口")
        self.assertEqual(summarize("已选择方案二。")[0], "选定第二种方案")
        self.assertEqual(summarize("结论：安装包已生成。")[0], "安装包生成完成")
        self.assertNotIn("张三", summarize("张三的安装包已生成。")[0])
        self.assertFalse(summarize("需要你决定：是否保留旧入口？旧入口保留。")[2])
        self.assertTrue(summarize("需要你决定：是否保留旧入口？自动更新取消。")[2])
        self.assertTrue(summarize("封面底色选青色还是白色？旧版入口保留。")[2])
        for text in ("是否保留旧入口？", "我建议，旧入口保留。", "并未决定保留旧入口。", "请确认是否保留旧入口。",
                     "旧入口保留，但还没确认。", "旧入口取消？", "旧入口保留，旧入口取消。", "假设旧入口保留。",
                     "备用秘密名称已确认。", "私人方案决定取消。", "未发布的安装包已经生成。", "计划生成安装包。"):
            with self.subTest(text=text):
                self.assertNotRegex(summarize(text)[0], "决定|已获确认|生成完成")


if __name__ == "__main__":
    unittest.main()
