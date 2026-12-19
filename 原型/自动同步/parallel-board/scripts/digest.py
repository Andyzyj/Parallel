"""Reduce one Stop reply to local, fixed-vocabulary board hints."""

import re
from itertools import islice


_DEFAULT = "本轮已有回复，请到原会话查看"
_PRIVATE = re.compile(
    r"密码|密钥|私钥|口令|验证码|令牌|凭证|凭据|邮箱|电话|手机号码?|地址|账号|机密|保密|隐私|未公开|未发布"
    r"|secret|password|api[ _-]?key|token|bearer|authorization|cookie|ssh-|https?:|www\.|[0-9]{4}",
    re.I,
)
_QUOTED = re.compile(r"示例|举例|样例|例如|原文|提示词|用户说|聊天记录|系统提示|example|prompt|transcript", re.I)
_PLATFORMS = ("Windows", "macOS", "Mac", "iPhone", "iOS", "Android", "Linux", "手机端", "移动端", "桌面端", "浏览器", "离线", "本机", "本地")
_TOPICS = ("文档", "自动同步", "看板", "同步", "钩子", "会话", "登录", "布局", "界面", "导入", "导出", "时间轴", "配置", "安装", "脚本", "原型", "视频", "动画")
_NEXT = re.compile(r"^(?:建议)?(?:下一步(?:建议)?|接下来|后续计划|nextsteps?)[:：]?(.*)")
_ASK = re.compile(
    r"^(?:(?:(?:我|还|仍)?需要?|等待|等|待|请)(?:你|您|用户)(?:来|先|亲自)?(?:确认|决定|选择|批准|授权|同意|允许)"
    r"|请(?:你|您)?(?:在(?:codex(?:设置|应用)?|应用|设置|客户端)(?:里|中|内)?)?(?:批准|授权|选择)"
    r"|请确认(?:是否|选择|一下|下列|以下|[:：]|$)"
    r"|(?:please|canyou|couldyou)(?:confirm|approve|choose)|ineedyourapproval)"
)
_RESOLVED = re.compile(
    r"无需(?:你|您|用户)?(?:再)?(?:确认|决定|授权)|不再需要|不需要你|已收到你的确认|已确认完毕"
    r"|(?:确认|决定)[:：](?:暂时?)?(?:无|没有|无须)(?:待处理事项|待决事项|待确认事项|待办)?$"
)
_PREFIX = r"^(?:本轮|本次|这轮)?(?:进展|结果|摘要|测试结果)?[:：]?"
_COUNT = re.compile(
    _PREFIX + r"(?:已?通过了?([1-9][0-9]{0,2})[项个](?:测试|检查|用例)"
    r"|([1-9][0-9]{0,2})[项个](?:测试|检查|用例)(?:已)?(?:全部|均)?通过"
    r"|([1-9][0-9]{0,2})testspassed)$"
)
_CHECK = r"(构建|编译|复测|测试|检查|验证|验收)"
_SCOPE = re.compile("|".join(_PLATFORMS + _TOPICS) + r"|实机|真机|全部|所有|回归|单元|集成|冒烟|自动化|手动|已确认|端到端|版", re.I)
_CHANGE = re.compile(r"^(本轮|本次|我)?(已经|已)?(修复|调整|更新|接入|完成|实现|新增|优化|解决|改进|生成|导出|安装)(了)?")


def _clauses(text):
    fence = heading = ""
    for line in text.splitlines():
        row = line.strip()
        if fence:
            if row.startswith(fence):
                fence = ""
            continue
        if row.startswith(("```", "~~~")):
            fence = row[:3]
            continue
        if _QUOTED.search(row):
            break
        if (not row or len(row) > 400 or line.startswith(("    ", "\t"))
                or _PRIVATE.search(row)
                or re.search(r"[^一-鿿A-Za-z0-9 ，,：:。.!！?？;；*、（）()\-]", row)):
            heading = ""
            continue
        row = row.lstrip("*- ").replace("**", "").replace(" ", "").lower()
        if row.rstrip(":：") in ("下一步", "待你确认", "待你决定", "未验证", "通过"):
            heading = row.rstrip(":：") + "："
            continue
        for sentence in re.split(r"[。.!！;；]|(?<=[?？])", row):
            if re.search(r"如果|如需|假设|倘若|只有|预计|预期|可能|目标|计划是", sentence):
                heading = ""
                continue
            for part in re.split(r"[，,]", sentence):
                if part:
                    yield heading + part
                    heading = ""


def _platform(part):
    name = next((p for p in _PLATFORMS if p.lower() in part), "")
    if name.isascii() and name:
        name += " "
    if "真机" in part or "实机" in part:
        name += "真机"
    return name


def _question(part):
    part = part.rstrip("？?")
    if part.endswith(("已解决", "已处理", "已经解决", "已经处理")):
        return ""
    if part.endswith("是否保留旧版入口"):
        return "旧版入口要保留吗？"
    if part.endswith("是否保留旧入口"):
        return "旧入口要保留吗？"
    if part.endswith("是否启用自动同步"):
        return "要开启自动同步吗？"
    if part.endswith("是否继续"):
        return "是否继续下一步？"
    if "选择" in part or "还是" in part or "choose" in part:
        return "请回到原会话选择方案"
    if re.search("批准|授权|approve|approval", part):
        return "请回到原会话核对授权请求"
    return "请回到原会话确认待定事项"


def _next_step(part):
    if re.search(r"[不无勿禁别未没否停缓]|取消|避免|跳过|放弃|推迟|撤回|等待|考虑", part):
        return ""
    platform = _platform(part)
    action = next((a for a in ("复测", "测试", "验证", "检查", "核对", "验收") if a in part), "")
    if action:
        prefix = "在 " if platform[:1].isascii() else "在"
        return prefix + platform + "上" + action if platform else "继续" + action
    return "下一步安排见原会话"


def _result(part):
    if re.search(r"[?？不]|是否|计划|准备|建议|无需|取消|未确定|未确认|无法|等待|并非|意味着|代表|证明", part):
        return ""
    count = _COUNT.fullmatch(part)
    if count:
        kind = "检查" if "检查" in part else "测试"
        return next(g for g in count.groups() if g) + " 项" + kind + "通过"
    platform = _platform(part)
    pending = re.search(r"(?:还需|仍需|待|尚未|还未|未做|未进行|未)(?:重新)?" + _CHECK, part)
    if pending:
        return platform + "仍待" + pending[1]
    check = re.search(_CHECK, part)
    if part.endswith(("失败", "未通过", "未成功")):
        if not check:
            return ""
        return platform + check[1] + ("失败" if part.endswith("失败") else "未通过")
    # A positive phrase at the end of a comparison is not evidence of success.
    status = re.sub(_PREFIX, "", part, count=1)
    if status.startswith(("通过：", "通过:")):
        status = status[3:] + "通过"
    passed = re.search(_CHECK + r"(?:已)?(?:全部|均)?(?:通过|成功)$", status)
    if passed and not _SCOPE.sub("", status[:passed.start()]):
        return platform + passed[1] + "已通过"
    direct = re.fullmatch(r"已?通过了?(?:所有|全部)?" + _CHECK, status)
    if direct:
        return direct[1] + "已通过"
    if re.search("受阻|阻碍|阻塞|中止|遇到困难|尚未|未能|行不通|停止|没能|存在问题", part):
        return ""
    change = _CHANGE.match(part)
    if change and (change[1] in ("本轮", "本次") or change[2] or change[4]):
        if change[3] == "完成" and check:
            return platform + check[1] + "已有结果"
        topic = next((name for name in _TOPICS if name in part), "")
        if topic:
            if change[3] in ("修复", "解决"):
                return "本轮修复了" + topic + "相关问题"
            return topic + ("已有更新" if change[3] == "更新" else "有新进展")
    return ""


def summarize(text) -> tuple[str, str, str]:
    """Return summary, next step, and an explicit user decision if present."""
    if not isinstance(text, str) or len(text) > 32768 or not text.strip():
        return _DEFAULT, "", ""
    results = []
    todo = question = ""
    for part in islice(_clauses(text), 160):
        step = _NEXT.match(part)
        request = step[1] if step else part
        if _RESOLVED.search(request):
            question = ""
        elif _ASK.match(request):
            question = question or _question(request)
        elif step and request:
            todo = todo or _next_step(request)
        elif len(results) < 3:
            result = _result(part)
            if result and result not in results:
                results.append(result)
    # Never forward free text, even when a reply looks like a safe short status.
    summary = "，".join(results) or _DEFAULT
    original = text.strip().rstrip("。！？.!?").replace(" ", "")
    if summary.replace(" ", "") == original:
        if _COUNT.fullmatch(original):
            summary = "通过了 " + summary[:-2]
        elif len(results) == 1 and summary.endswith("已通过"):
            summary = "通过了" + summary[:-3]
        else:
            summary = "原会话有新回复"
    if todo and todo.replace(" ", "") == original:
        todo = "后续安排请查看原会话"
    if question and question.rstrip("？") == original:
        question = "原会话有事项待你确认"
    return summary, todo, question
