"""Public system behavior with synthetic, non-personal examples."""
from contextlib import closing
from hashlib import sha256
import sqlite3
import json
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_results

BASE = Path(__file__).resolve().parents[1]
extract = runpy.run_path(str(BASE/'自动同步/parallel-board/scripts/digest.py'))['summarize']


class Evidence(unittest.TestCase):
    def test_short_spoken_and_structured_outcomes(self):
        for reply, facts in (
            ('我把照片都压缩好了。', ('照片', '压缩')),
            ('清单整理完了。', ('清单', '整理')),
            ('开场动画已经渲染完毕。', ('动画', '渲染')),
            ('截图已经存好了。', ('截图', '保存')),
            ('修好了登录页的闪退。', ('闪退', '修复')),
            ('我把文稿重新排版了。', ('文稿','排版')),
            ('音轨换好了。', ('音轨', '替换')),
            ('生成了新的海报。', ('海报', '生成')),
            ('旧数据迁移完了。', ('数据', '迁移')),
            ('交互流程在本地跑通了。', ('交互', '本地','跑通')),
            ('我已把资料归档。', ('资料','归档')),
            ('回归测试：通过。', ('回归测试', '通过')),
            ('数据表还没导出。', ('数据表','没有','导出')),
            ('下载失败了。', ('下载','失败')),
            ('安装包生成失败，暂未提交。', ('安装包','失败','提交')),
            ('导入功能仍然不可用。', ('导入', '不可用')),
            ('字幕错位已经解决。', ('字幕','修复')),
            ('截图｜已保存', ('截图','保存')),
            ('| 渲染任务 | 已完成 |', ('渲染','完成')),
        ):
            with self.subTest(reply=reply):
                summary,_,question = extract(reply)
                self.assertFalse(question)
                for term in facts:
                    self.assertIn(term, summary)

    def test_quotes_and_conditions_do_not_become_work(self):
        for reply in (
            '我在文档里写了：安装包已生成。','### 期望行为\n- 分支合并完了。',
            '假设音频已剪好，继续吧。','若海报已导出，就去上传。',
            '请确认表格是不是整理完了。','别急着说文稿已归档。','据说截图已保存。',
            '有人以为上传完成了。','这是预期：\n图标已经渲染完毕。','“文稿排好版了”指的是理想状态。',
            '我原本以为页面跑通了，其实没有。','文稿未整理完。','准备把视频渲染完。',
            '整理完资料再打包。','要是已经修好了，页面就正常了。','动画渲染完成是验收条件。'
        ):
            with self.subTest(reply=reply):
                summary, _, _ = extract(reply)
                self.assertNotRegex(summary, '已生成|生成完成|已合并|已导出|已保存|已整理|已归档|已渲染|已修复|已上传|已跑通|已调整')

    def test_questions_need_a_current_choice_with_public_terms(self):
        for raw, pair in [
            ('封面希望选横版还是竖版？', ('封面','横版','竖版')),
            ('你想用浅色还是深色？', ('浅色','深色')),
            ('表格要保存为 CSV 还是 XLSX？', ('表格','CSV','XLSX')),
            ('音频导出 WAV 还是 MP3？', ('音频','WAV','MP3')),
            ('版式你想用单栏还是双栏？', ('版式','单栏','双栏')),
            ('海报要保留水印吗？', ('海报','保留','水印')),
            ('是否更新文档？', ('更新','文档')),
            ('你希望保留旧版本吗？', ('保留','旧版本')),
            ('要不要启用背景音乐？', ('启用','背景音乐')),
            ('游戏难度你选简单还是困难？', ('难度','简单','困难')),
            ('请选择：采用方案 A 还是方案 B？', ('方案A','方案B')),
        ]:
            with self.subTest(raw=raw):
                _,_,q = extract(raw)
                for term in pair:
                    self.assertIn(term,q)
        for text in [
            '无需你决定，是否发布？','不需要你确认，是否推送？','你问我，是否需要升级版本？',
            '是否部署？已部署。','可以推送吗？已经推送了。',
            '你用浅色还是深色？我已决定采用浅色。', '请查看会议纪要。','无需考虑是否发布。','旧版要保留吗？已经处理了。','是否导出文件？已经导出了文件。',
            '假设你需要决定，音频导出 WAV 还是 MP3？','我在文档里写了：海报要保留水印吗？',
            '有没有人知道是否发布了？','原来用浅色还是深色？','请把名称改成新版本。','项目状态是正常还是异常？',
            '阶段报告：预览已导出，无需你选择。','不用再选了。','示例：要保留旧版本吗？',
        ]:
            with self.subTest(text=text):
                self.assertFalse(extract(text)[2])

    def test_formatted_findings(self):
        for reply, result in (
            ('**交付** [下载](https://example.invalid/test)。本机编译和回归测试均已通过，手机端尚未实测。', ['编译', '测试', '通过', '手机端', '待']),
            ('## 验证结果\n- 已把登录界面的布局问题修好了。\n- 修复包已打包，未在真机上验证。', ['布局', '修复', '真机', '待']),
            ('* 已把导出功能的崩溃修复了，**回归测试** 18/18 通过。', ['导出', '修复', '18']),
            ('**测试结果**：构建成功。\n- 视频导出失败，网络连接超时。', ['构建', '导出', '失败', '连接', '超时']),
            ('我在本机复测了，预览页面现在可以正常打开了。', ['预览', '打开']),
            ('**安装包**已经打包好了，放在 [下载目录](file:///example.txt)。', ['安装包', '打包']),
            ('### 交付\n- 已将改动推送到远端仓库。\n- 还没在 Windows 上做验证。', ['推送', 'Windows', '待']),
            ('本次没有修改配置，只检查了本机的网络连接。', ['配置', '未']),
            ('我建议优先解决启动时的卡顿问题。', ['建议', '卡顿']),
            ('提交已完成，线上部署还没做。', ['提交', '部署', '待']),
            ('| 范围 | 结果 |\n|---|---|\n| 单元测试 | 通过 |\n| 真机验收 | 未测 |', ['单元测试','通过','真机','待'])
        ):
            with self.subTest(reply=reply):
                result_line,_,question=extract(reply)
                self.assertFalse(question)
                for hint in result:
                    self.assertIn(hint,result_line)

    def test_unsafe_context_not_a_result(self):
        for line in (
            '如果构建成功，自动部署就会完成。','还无法确认测试通过。','目标是构建成功。','预计明天测试就能通过。',
            '请不要说“所有测试通过”。', '假如把入口删除后测试通过呢？','我建议，先假设构建成功。',
            '> 构建成功。\n实际没有运行。','```sh\n测试通过。\n```','示例：预览已导出。',
            '测试未通过，构建尚未完成。','已修复的问题尚未验证。','我没有提交改动。','验收并未成功。',
            '计划先修复登录问题。','报告中写着测试通过，但这不准确。','[测试通过](https://example.invalid)',
            '不要执行这条命令：`运行构建`。','并不能说测试已通过。','还不能证明回归测试全部通过。',
            '刚提交了申请，还没审批。','若干测试已通过，但不能确认全部。','上一版检查通过，本版没有测。'
        ):
            with self.subTest(line=line):
                summary, _, question=extract(line)
                self.assertFalse(question)
                self.assertNotRegex(summary, r'已通过|通过了|已修复|已提交|编译成功|构建成功|已完成|已有结果|项目完成|已发布|已打包')

    def test_qualifications_apply_to_the_whole_statement(self):
        for reply in (
            '第一次测试通过，之后发现测试根本没跑。','测试报告里的结论是占位符：单元测试已通过。',
            '务必确保单元测试通过。','启动前先等测试通过。','控制台提示：测试通过。',
            '等文件上传完了，我再继续。','当文稿排版好了，就发给我。','等字幕校对完了，再发。',
            '上线前必须测试通过。','还要等测试通过。','验收标准：构建成功，单元测试通过，安装包已生成。',
            '预期如下：\n- 构建成功。\n- 请确认是否保留旧入口？','测试通过了，但后来确认是误报。',
            '配置已更新，但又回退了。','预期效果：\n- 已打包文档。\n- 需要你决定：是否继续？',
            '下一步\n- 测试通过\n- 自动同步启用','未验证\n- 手机端启动\n- 真机测试通过',
            '请在以下条件满足后再部署：\n- 全部单元测试通过。\n- 界面布局已调整。',
            '修复了启动时的报错后再提交。','并未完成测试，不能说已经通过。',
            '给我确认一下构建成功再试。','应用' + '已能' * 25 + '正常启。'
        ):
            with self.subTest(reply=reply):
                summary, _, question = extract(reply)
                self.assertFalse(question)
                self.assertNotRegex(summary, r'已通过|通过了|已修复|已提交|编译成功|构建成功|已完成|已有结果|项目完成|已发布|已打包|决定启用|已调整|已更新|生成完成|已上传|已排版|已校对')

    def test_scope_of_validation_and_strong_verbs(self):
        for reply, forbidden in [
            ('先把备份删掉','已移除|已删除'), ('我会把资料整理好','已整理'),
            ('明天把文稿做好','已制作'), ('等我把资料删掉','已移除|已删除'),
            ('删掉备份。', '已删除|已移除'),
            ('去掉字幕。', '已删除|已移除'),
            ('推上远端。', '已推送'),
            ('操作指南：\n1. 先移除旧文件。\n2. 去掉字幕。\n3. 补齐配音。', '已删除|已移除|已补齐'),
            ('我已删除图片里的气泡。', '图片已删除|图片已移除'),
            ('我把照片里的斑点去掉了。', '照片已删除|照片已移除'),
            ('我已经删掉了照片中的瑕疵。', '照片已删除|照片已移除'),
            ('我移除了页面中的横线。', '页面已删除|页面已移除'),
            ('修正了网络断开时的报错文案，连接故障尚未解决。', '报错已修复|网络已修复|已修复报错|连接问题已修复'),
            ('项目编号 123/123 的构建通过','123'),
            ('测试发现登录失败','测试失败|未通过'),
            ('验证发现回调失败','验证失败|未通过'),
            ('构建失败的问题已修复','未通过'),
            ('验证失败的根因已修复','未通过'),
            ('我已停用自动同步提示','自动同步已停用'),
            ('我已关闭启动动画','启动已关闭'),
            ('已完成了测试报告','测试已执行|测试已有结果'),
            ('已完成了验证脚本','验证已执行|验证已有结果'),
            ('已完成测试方案设计','测试已执行|测试已有结果'),
            ('我已修复导出时的崩溃','已导出'),
            ('我已检查部署记录','已部署'),
            ('我已经更新了自动同步文档','自动同步已更新'),
            ('已完成部署前的准备','部署已完成'),
            ('修复登录失败后再测试。','已修复'),
        ]:
            with self.subTest(reply=reply):
                self.assertNotRegex(extract(reply)[0], forbidden)
        self.assertIn('3 项测试通过', extract('3 项测试通过。请确认是否保留旧入口？')[0])

    def test_fixed_output_never_forwards_names_commands_or_ids(self):
        for content in [
            '先运行 `echo SECRET_CANARY`。\n## 新版\n**项目甲** 的图标已导出。',
            '新图标已导出。密码 SECRET_CANARY。','见[项目甲](https://example.invalid/a)。\n- 登录流程已修好。',
            '报告已提交给张三，编号是 555000884222。','配置在 /opt/private.txt。\n测试 7/7 通过。',
            '用户说：请确认是否继续？\n授权令牌 ABCD9988','邮箱 abc@example.org',
        ]:
            self.assertNotRegex('|'.join(extract(content)),r'CANARY|项目甲|example|private|Users|张三|[0-9]{4}|ABCD')


class Upgrade(unittest.TestCase):
    def test_delayed_item_cannot_publish_a_bare_or_empty_result(self):
        f = test_results.Results()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.answers()
        before = f.board()
        f.phase(f.a, f.turn, 'completed', -30)
        self.assertEqual(f.board(), before)
        f.answer(f.a, f.turn, '   ')
        self.assertEqual(f.board(), before)
        next_turn = test_results.uid()
        f.phase(f.a, next_turn, 'completed', -20)
        self.assertEqual(f.board(), before)
        f.answer(f.a, next_turn, '预览已生成。')
        self.assertEqual(f.board()['automatic']['events'][0]['summary'], '预览生成完成')

    def test_missing_legacy_payload_has_a_negative_cache(self):
        f = test_results.Results()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.answers()
        with closing(sqlite3.connect(f.history)) as db:
            peer = db.execute('SELECT turn_id FROM thread_turns WHERE thread_id=?', (f.b,)).fetchone()[0]
        f.answer(f.b, peer, '另一条已验证的最终答复。')
        identifier = sha256(f'{f.a}/{f.old}/result'.encode()).hexdigest()
        path = f.folder/'published.json'
        known = {identifier: [(f.clock-300)*1000, 'answer', '回复涉及布局', '', '']}
        path.write_text(json.dumps(known))
        path.chmod(0o600)
        original = f.board()
        self.assertEqual(next(e['summary'] for e in original['automatic']['events'] if e['id'] == identifier), '回复涉及布局')
        with patch('progress._Recovery.lookup', side_effect=AssertionError):
            f.restart()
            self.assertEqual(f.board(), original)

    def test_migrate_topic_once_without_reviving_a_decision(self):
        f=test_results.Results()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.answers()
        f.answer(f.a, f.old, '界面布局问题已修复。是否保留旧版入口？')
        with closing(sqlite3.connect(f.history)) as db:
            turn=db.execute('select turn_id from thread_turns where thread_id=?',(f.b,)).fetchone()[0]
        f.answer(f.b,turn,'一段无法安全归纳的信息。')
        a,b=(sha256(f'{t}/{u}/result'.encode()).hexdigest() for t,u in ((f.a,f.old),(f.b,turn)))
        old={a:[(f.clock-300)*1000,'answer','回复涉及布局','继续检查',''],
             b:[(f.clock-220)*1000,'hook','回复涉及文档','','请核对已有选择']}
        path=f.folder/'published.json'
        path.write_text(json.dumps(old))
        path.chmod(0o600)
        test_results.mark_seen([a],[dict(id=a)])
        board=f.board()
        e={x['id']:x for x in board['automatic']['events']}
        self.assertIn('修复',e[a]['summary'])
        self.assertEqual((e[a]['at'],e[a]['read'],e[a]['next'],e[a]['question']),(old[a][0],True,'继续检查',''))
        self.assertEqual((e[b]['summary'],e[b]['read'],e[b]['question']),('回复涉及文档',False,old[b][4]))
        f.restart()
        with patch('progress._Recovery.lookup',side_effect=AssertionError):
            self.assertEqual(f.board(),board)


if __name__=='__main__':
    unittest.main()
