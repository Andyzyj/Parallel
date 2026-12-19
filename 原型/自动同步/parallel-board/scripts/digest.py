"""Reduce one Stop reply to local, fixed-vocabulary board hints."""

import re
from itertools import islice


_DEFAULT = "本轮已有回复，请到原会话查看"
_PRIVATE = re.compile(
    r"密码|密钥|私钥|口令|验证码|令牌|凭证|凭据|邮箱|电话|手机号码?|地址|账号|机密|保密|隐私|未公开|未发布"
    r"|secret|password|api[ _-]?key|token|bearer|authorization|cookie|ssh-|https?:|www\.|[0-9]{4}",
    re.I,
)
_QUOTED = re.compile(r"示例|举例|样例|例子|例如|比如|原文|提示词|用户说|聊天记录|系统提示|example|prompt|transcript", re.I)
_UNCERTAIN = re.compile(
    r"[?？不未没否]|待定|建议|准备|计划|假定|考虑|据称|据说|以为|请|撤回|作废|暂定|或许|"
    r"还需|仍需|需(?:要)?(?:你|您|用户)|待(?:你|您|用户)?(?:确认|选择|决定|批准)|下一步|接下来|演示"
)
_PLATFORMS = ("Windows", "macOS", "Mac", "iPhone", "iOS", "Android", "Linux", "手机端", "移动端", "桌面端", "浏览器", "离线", "本机", "本地")
_TOPICS = ("文档", "自动同步", "看板", "同步", "钩子", "会话", "登录", "布局", "界面", "导入", "导出", "时间轴", "配置", "安装", "脚本", "原型", "视频", "动画")
_WORK_TOPIC = re.compile(
    r"自动同步|性能测试|性能优化|回归测试|单元测试|集成测试|界面设计|交互设计|"
    r"构建|编译|打包|部署|安装|脚本|看板|测试|性能|界面|布局|原型|动画|视频|文档"
)
_NEXT = re.compile(r"^(?:建议)?(?:下一步(?:建议)?|接下来|后续计划|nextsteps?)[:：]?(.*)")
_ASK = re.compile(
    r"^(?:(?:(?:我|还|仍)?需要?|等待|等|待|请)(?:你|您|用户)(?:来|先|亲自)?(?:确认|决定|选择|批准|授权|同意|允许)"
    r"|请(?:你|您)?(?:在(?:codex(?:设置|应用)?|应用|设置|客户端)(?:里|中|内)?)?(?:批准|授权|选择)"
    r"|请确认(?:是否|选择|一下|下列|以下|[:：]|$)"
    r"|(?:please|canyou|couldyou)(?:confirm|approve|choose)|ineedyourapproval)"
)
_RESOLVED = re.compile(
    r"(?:无需|不用)(?:你|您|用户)?再?(?:确认|决定|选择|授权)|不再需要|不需要你|已收到你的确认|已确认完毕"
    r"|^(?:(?:这个|该)?问题)?已经?(?:解决|处理)(?:了)?$"
    r"|(?:确认|决定)[:：](?:暂时?)?(?:无|没有|无须)(?:待处理事项|待决事项|待确认事项|待办)?$"
)
_PREFIX = r"^(?:本轮|本次|这轮)?(?:进展|结果|摘要|测试结果|结论)?[:：]?"
_COUNT = re.compile(
    _PREFIX + r"(?:已?通过了?([1-9][0-9]{0,2})[项个](?:测试|检查|用例)"
    r"|([1-9][0-9]{0,2})[项个](?:测试|检查|用例)(?:已)?(?:全部|均)?通过"
    r"|([1-9][0-9]{0,2})testspassed)$"
)
_CHECK = r"(构建|编译|复测|测试|检查|验证|验收)"
_CHANGE = re.compile(r"^(本轮|本次|我)?(已经|已)?(修复|调整|更新|接入|完成|实现|新增|优化|解决|改进|生成|导出|安装)(了)?")
_ARTIFACT = r"(预览页|预览图|预览|封面|海报|图片|视频|动画|文档|报告|图标|页面|设计稿|原型|安装包|压缩包|源文件|应用)"
_DELIVERY = re.compile(r"[一-鿿a-z0-9]{0,12}?" + _ARTIFACT + r"已经?(导出|生成|更新|打包|交付)(?:成功|完毕)?")
_CONFIRMED = re.compile(_ARTIFACT + r"已经?确认")
_FIELD = (
    r"(?:(封面|页面|海报|按钮|图标|标题|正文|图片|视频|导出)的?)?"
    r"(底色|背景色?|主色|颜色|配色|版式|布局|格式)"
)
_CHOICE = re.compile(
    _FIELD + r"?(?:你|您)?(?:想|要)?(?:选用|选择|采用|用|选|是)?([一-鿿a-z]{2,5})还是(?:选|用)?([一-鿿a-z]{2,5})[？?]"
)
_SETTLED = re.compile(_FIELD + r"已经?(?:确定|确认|选定|决定|定|改|选择|采用)(?:为|用)?([一-鿿a-z]{2,5})")
_SERIES = re.compile(r"(?:([两二三23])([份个款张版项套组]))?" + _FIELD + r"已经?(?:确定|确认|选定|定)")
_NUMBERED = re.compile(r"第([一二三123])([份个款张版项套组])(?:采用|选择|选用|用|选|为)([一-鿿a-z]{2,5})")
_SETTING = r"(旧版入口|旧入口|新版入口|原入口|自动同步|自动更新|自动备份|兼容模式|离线模式|深色模式)"
_ACTION = r"(保留|取消|启用|停用|开启|关闭|移除)"
_DECIDED = r"(?:已经?(?:决定|确认|确定|选择|选定)?|决定|确定|(?:决定|结论|确认)[:：])"
_SETTING_FIRST = re.compile(_SETTING + _DECIDED + "?" + _ACTION)
_ACTION_FIRST = re.compile(_DECIDED + _ACTION + _SETTING)
_PLAN = re.compile(r"(?:已经?(?:选择|采用|选定|选)|决定采用|选择了)(?:方案([一二三123])|第([一二三123])(?:种|个|套)?方案)")
_BINARY_QUESTIONS = {"旧版入口": "旧版入口要保留吗？", "旧入口": "旧入口要保留吗？", "自动同步": "要开启自动同步吗？"}
_COLORS = tuple(c + "色" for c in "红橙黄绿青蓝紫黑白灰粉金银棕深浅")
_LAYOUTS = ("横版", "竖版", "横向", "纵向", "单栏", "双栏")
_FORMATS = ("PNG", "JPG", "JPEG", "SVG", "PDF", "WEBP", "GIF")


# Only these common nouns and finite predicates can appear in a finding.
# A document name, Markdown label, code span or path is never an object.
_OBJECTS = (
    "单元测试", "回归测试", "集成测试", "自动化测试", "冒烟测试", "性能测试", "端到端测试",
    "编译", "构建", "测试", "检查", "验收", "复测", "实测", "验证", "校验", "签名",
    "登录", "注册", "权限", "连接", "网络", "访问", "数据", "数据库", "索引", "缓存",
    "自动同步", "同步", "回调", "钩子", "会话", "项目", "摘要", "消息", "未读", "状态", "记录",
    "亮色", "深色", "主题", "布局", "样式", "入口", "界面", "显示", "交互", "导航", "首页", "列表",
    "卡片", "页面", "窗口", "图标", "菜单", "按钮", "筛选", "排序", "搜索", "看板", "面板", "预览",
    "导入", "导出", "上传", "下载", "保存", "读取", "写入", "备份", "迁移", "启动", "加载", "运行",
    "配置", "设置", "依赖", "脚本", "代码", "分支", "版本", "仓库", "提交", "推送", "部署", "打包", "安装",
    "发布", "更新", "应用", "服务", "客户端", "插件", "工具", "接口", "安装包", "压缩包", "文件", "文档",
    "图片", "素材", "内容", "报告", "表格", "原型", "样张", "封面", "视频", "动画", "模型", "场景", "渲染",
    "音频", "字幕", "时间轴", "剪辑", "画面", "镜头", "文案", "设计稿", "方案", "兼容性", "稳定性",
    "交付物", "资源包", "图形", "画质", "颜色", "细节", "外观", "角色", "动效", "字体",
    "提示", "说明", "通知", "准备", "手册", "指南", "清单", "目录", "文件夹", "参数", "快捷键", "草稿", "标记", "标注",
    "桌面", "桌面端", "移动端", "电脑", "程序", "系统", "环境", "图层", "素材库", "播放器", "地图",
    "资源占用", "内存", "性能", "开销", "耗时", "延迟", "卡顿", "闪退", "崩溃", "报错", "超时",
)
_LONGEST = sorted(_OBJECTS, key=len, reverse=True)
_NAMES = re.compile("|".join(_LONGEST))
_TEST_KIND = r"(?:单元|回归|集成|自动化|冒烟|性能|端到端)?测试|检查|构建|编译|验收|复测|实测|校验|验证|签名"
_TESTS = re.compile(_TEST_KIND)
_OUTCOME = re.compile(
    r"(?:(?P<fail>没有通过|未能通过|没通过|未通过|未成功|失败|没成功|不通过|不正常|无法通过)"
    r"|(?P<ok>(?:(?:全部|全都|均|都|也|已|已经|顺利|成功|现已)){0,4}"
    r"(?:通过了?|成功了?|过了|正常)))$"
)
_TEST_SCOPE = r'(?:本轮|本次|本地|本机|手机端|移动端|桌面端|浏览器|真机|实机|模拟(?:器|环境)?|自动化|手动|离线|macos|mac|iphone|ios|android|windows|linux|已确认|端到端|所有|全部|版)'
_CHECKED = re.compile(
    rf'(?P<scope>{_TEST_SCOPE}{{0,4}})(?P<name>{_TEST_KIND})'
    rf'(?:(?:、|和|与|及|以及)(?P<other>{_TEST_KIND}))?(?:用例|任务|项|结果|流程)?'
    r'(?:(?P<passed>[1-9][0-9]{0,2})/(?P<total>[1-9][0-9]{0,2}))?'
)
_NOT_FACTUAL = re.compile(
    r'计划|预[计期]|目标|要求|必须|才能|待办|验收(?:条件|标准)|策略是|拟定|预设|如果|如需|假[如设定]|若|只有|仅当|'
    r'可能|上次|上版|上一版|上轮|前提|一旦|只要|以为|宣称|尚不确定|无法确认|不能确认|未必|'
    r'不准确|不代表|不意味|并非|无法证明|不能说|希望|误报|误判|回滚|回退|已撤回|撤销了|'
    r'据称|据说|被误认为|文档里|写(?:[了道着][:：]|的是|着)|引用|写道|记载|记录为|摘录|文案[：:]|别急|要是|宣传|引述|说[：:]|写的是|期望|理想状态|情况是|'
    r'明天|后天|将来|将要|晚点|稍后|下一轮|会把|会先|我会|将把|将再|等我|先把|记得|请把|请将|操作指南|步骤如下|^(?:请先|请你先|步骤[一二三])|占位符|控制台提示|根本没|其实没|并未执行|后来发现|更正[：:]|后来证实|发现没有|引述|转述|日志(?:中|里|显示)|'
    r'^(?:等|待|当(?!前)|直到|先等).{0,50}(?:再|就|以后|后面|才能|[，,])|'
    r'后再|后才|之后再|之前再|并未通过|其实没|事实并非|说法有误|旧问题是|待执行|预案|未证实|不保证|有望|'
    r'^(?:我)?(?:建议|推荐|下一步|接下来|后续)[，,]'
)
_UNSAFE_HEADING = re.compile(
    r'^(?:以下是|本轮|本次|后续)?(?:下一步计划|计划|预期|目标|草稿|模拟演示|假设|示范|建议|验收(?:条件|标准)|待办|需求|要求|'
    r'安装步骤|操作步骤|操作指南|操作方法|操作示例|建议步骤|步骤|使用方法|说明书|教程|旧版|此前|历史|预案|后续|待执行|原始要求|预计|拟定|下一步|接下来|未验证|待验证|未测试|未测|未完成|待完成|预期效果|期望|期望行为|理想状态|期望结果)(?:如下|清单|结果|事项)?[:：]?$'
)
_HYPOTHESIS = re.compile(
    r"[?？]|可能|应该|预期|预计|如果|也许|假[如设定]|若|希望|目标|打算|准备|计[划画]|争取|一旦|"
    r"是否|有望|误以为|以为|据说|据称|拟定|计划|预设|尚待确认|无法确认|不能说|不代表|并非|"
    r"未证实|别把|不能确认|无法证明|不意味着|声称|误报|写着|提到|之前的|上[次轮版]|原先|此前|"
    r"文案[为是]|曾经|按理|要求|请|等你|预案|待办|理论上|将会|即将|接下来|下一步|随后|看起来|"
    r"例外|已撤销|需要先|还需再|需要你|建议|推荐|优先考虑|考虑先|可以先|暂定|或许|不要|尚不清楚"
)
_NEG = re.compile(r"[未没不无否别勿]|暂缓|失败|问题仍|取消|禁止|拒绝|停止|中止|放弃|缺少|待定|尚待|仍需|还需|计划")
_MARKUP = re.compile(r"!?\[[^\]\n]{0,300}\]\([^\n)]{1,500}\)|`+[^`\n]+`+|<[^>\n]{1,320}>|\*\*|~~[^~\n]+~~")
_LEAD = re.compile(r"^(?:(?:本轮|本次|这次)?(?:验证结果|进展|结果|结论|交付|检查结果|测试结果|修复内容|当前状态|更新|完成情况|本机验证)[:：])?")
_CHANGE_VERB = re.compile(r"修改|更改|改成|改为|完善|完成|加上|移除|删除|整理|制作|创建|写入|合并|核查|调研|分析|排查|修复|修好|修正|修了|解决|改好|调整|改进|优化|更新|替换|切换|新增|增加|添加|加入|补上|补齐|接入|配置|部署|发布|安装|打包|推送|提交|导出|生成|交付|上传|同步|迁移|启用|停用|关闭|开启|启动|保存|恢复|验证|检查|核对|测试")
_ISSUE = re.compile(r"卡顿|闪退|崩溃|报错|错位|异常|错误|故障|卡死|超时|缺失|重复|问题|失败")
_PENDING_CHECK = re.compile(
    r"(?:尚未|暂未|还未|还没|未曾|没有|未做|没做|未|没|待|仍待|尚需|仍需|还需要?)(?:完成|做过?|进行|能|经过|运行|实机|真机|手动|重新|实际|的|过|再|覆盖|在|上|端|[a-z]|本机|本地|手机|桌面){0,12}"
    r"(测试|复测|检查|验证|验收|实测|测过?|构建|编译|部署|安装|打包|发布|提交|推送|上线)"
)
_COMPLETED_OPERATIONS = frozenset(("提交","打包","安装","导出","部署","推送","发布","同步","上传","迁移","启动","构建","编译","备份","下载","导入"))
_SEMANTIC = {
    "修好":"修复", "修了":"修复", "修正":"修复", "解决":"修复", "改好":"调整",
    "添加":"新增", "增加":"新增", "加入":"新增", "补上":"补充", "补齐":"补充",
}
_GENERIC_NOUN = frozenset(("项目","应用","代码","界面","显示","工具","版本","文件","程序","内容"))
_DOMAIN = frozenset(("布局","样式","入口","首页","按钮","图标","未读","同步","自动同步","导入","导出",
                     "登录","摘要","搜索","排序","筛选","启动","预览","安装包","压缩包","卡顿","崩溃","闪退"))


def _noun(part, omit=''):
    choices = [m[0] for m in _NAMES.finditer(part) if m[0] != omit]
    if choices and choices[-1] in ('文档','脚本','提示','通知','报告','说明','方案','手册','指南','清单','动画','按钮','图标','样式','文件'):
        return choices[-1]
    if '布局' in choices:
        return '布局'
    return next((s for s in choices if s in _DOMAIN),
                next((s for s in choices if s not in _GENERIC_NOUN), choices[0] if choices else ''))


def _scope(part):
    if '模拟' in part:
        return '模拟环境'
    return _platform(part)


_AREAS = (
    (r'真机|实机|实物|实体设备|真实设备', '真机'),
    (r'手动|人工|手工|真人|实际操作|用户操作|交互操作|点击|双击|鼠标|键盘', '手动操作'),
    (r'实地|现实|实际环境|真实环境|真实场景|实际场景', '实际环境'),
    (r'启动过程|启动流程|启动路径|启动步骤', '启动流程'),
    (r'端到端|完整流程|关键流程|完整链路|全流程', '流程'),
    (r'性能|占用|开销|延迟|耗时|响应时间|资源消耗|功耗|耗电', '性能'),
    (r'线上|生产环境|正式环境|正式服务器', '线上环境'),
    (r'实测|运行时|运行情况|实际运行|实际启动|运行效果', '运行情况'),
    (r'外部|对外|外部系统|联网|外网', '外部连接'),
    (r'各平台|跨平台|多平台', '多平台'),
    (r'界面|视觉|画面|渲染|页面显示', '界面显示'),
)


def _verification(part):
    platform = _scope(part)
    tests = [m[0] for m in _TESTS.finditer(part)]
    match = _PENDING_CHECK.search(part)
    if match and not re.search(
            r'未必|还需要证明|不需要|无需|未发现|没有发现|不代表|没有问题|通过|成功|结果|失败|并非|不再|不必|不做|不是|不确定', part):
        action = match[1]
        target = part[match.end():]
        if target:
            if (match.start() == 0 and action not in ('测','测过') and len(target) <= 36
                    and not re.search(r'有|的|已|了|结果|前|后|没|未|不|必|详见|报告|文案|事项|说明|提示|标记|脚本|文档|方案|编号|准备|等同|原因|命令|问题|失败|异常|错误|之前|申请|请求|信息|权限|记录|脚本|范围外|表示|导致|环境中|情况下|再|就|说明', target)):
                if action in ('测试','验证','检查','实测','复测','验收'):
                    area = next((label for pattern, label in _AREAS if re.search(pattern, target)), '')
                    if not area:
                        area = _subject(target) or _noun(target)
                    if area == '外部连接' and not re.search(r'连接|联网|访问|上传|下载|通信',target):
                        area = ''
                    if area in ('测试','检查','验证','实测','复测','验收'):
                        area = ''
                    if area and area not in platform:
                        return platform + area + '仍待' + action
                    return platform + action + '仍待完成' if platform else ''
                if action in ('提交','发布','部署','上传','安装','推送','打包','上线'):
                    return platform + '本轮尚未' + action
            if not re.fullmatch(r'(?:了|过|好)?(?:[:：])?(?:到|在|的|实际|手动|真实|本地|本机|线上|全部|各|任何)?(?:[a-z一-鿿]{1,24})', target) or re.search(
                    r'可能|是否|不|未|没|示例|结论|原因|还要|相关|范围|说明|文档|脚本|报告|流程|问题|已|可以|需要|要求|计划|功能|情况下|情况是|结束|成功|之前|准备|才',target):
                return ''
            noun = _noun(target)
            if not noun or noun in ('文档','测试','验证','文件','任务','检查','说明','部署','提交','打包','应用','项目'):
                return ''
            if action in ('测试','测','测过','验证','检查','实测','复测','验收'):
                return platform + noun + '仍待验证'
            if noun not in ('代码','变更','安装包','服务','版本','脚本','配置','原型','插件','补丁'):
                return ''
            return platform + noun + '尚未' + action
        if action in ('测','测过'):
            action = tests[0] if tests else '验证'
        return platform + action + '仍待完成'
    if tests and re.search(r'(?:尚未|还没|未|没有)(?:做|进行|覆盖|执行|完成|跑|测)(?:过|完|了)?$', part):
        return platform + tests[0] + '仍待完成'
    unfinished = re.fullmatch(r'(?:线上|正式|本机|本地)?(打包|部署|推送|发布|安装|提交|编译|构建|上传)(?:尚未|还没|没有|还未|并未)(?:做|完成|执行|开始)', part)
    if unfinished:
        return platform + unfinished[1] + '仍待完成'
    if not tests:
        return ''
    outcome = _OUTCOME.search(part)
    if not outcome:
        return ''
    check = _CHECKED.fullmatch(part[:outcome.start()])
    if not check:
        return ''
    if check['passed']:
        if (check['passed'] != check['total'] or check['other'] or not outcome['ok']
                or check['name'] not in ('检查', '验证', '验收') and not check['name'].endswith('测试')):
            return ''
        return platform + check['passed'] + ' 项' + check['name'] + '通过'
    name = check['name'] + ('和' + check['other'] if check['other'] else '')
    return platform + name + ('未通过' if outcome['fail'] else '已通过')


_METRIC = re.compile(
    r'(?:实测|本地|本轮|优化后|当前|实际|现在|平均|总|峰值){0,3}'
    r'(内存占用|内存|cpu占用|cpu使用率|资源占用|启动耗时|启动时间|延迟|帧率|耗时|响应时间|开销|性能|速度|体积|大小)'
    r'(?:和之前相比|比之前|相比之前|比原来|现已|已经?|基本|明显|有所|大幅|略有){0,3}'
    r'(上升|提升|提高|下降|降低|减少|增加|缩短|变短|变长|变快|更快|更慢|更低|更高|持平|不变)'
    r'(?:了|到|至)?(?:约?[0-9]{1,3}(?:%|％|秒|毫秒|ms|mb|倍))?$'
)
_UNCHANGED = re.compile(
    r'^(?:我|我这边|本次|本轮|这次|并|仍|也|只读检查|实际|目前|此轮){0,3}'
    r'(?:没有|没有再|没|未|未曾)(?:修改|改动|更改|调整|变更|改|动)'
    r'(?:过|到|任何|原有|现有|本地|本机|你的|用户的|项目的?|里的|其他){0,4}'
    r'(代码|配置|文件|设置|数据|布局|接口|权限|脚本|内容|版本|仓库|系统设置|源码|项目文件|原文件|源文件|原图)(?:$|和|、)'
)


def _observation(part):
    match = _UNCHANGED.match(part)
    if match:
        return match[1] + '未改动'
    metric = _METRIC.fullmatch(part)
    if metric:
        key = metric[1].replace('cpu', 'CPU')
        return ('实测' if '实测' in part else '观察到') + key + metric[2]
    action = re.fullmatch(
        r'(?:当前|现在|暂时|还|本地|本机|浏览器|手机端|移动端|桌面端|真机|服务|应用|程序|客户端){0,3}'
        r'(已经支持|现已支持|目前不支持|暂不支持|不支持|暂时无法|目前无法|无法|不能)'
        r'(?:直接|自动|正常|批量|在本地|在线|离线)?'
        r'(访问|加载|连接|启动|运行|使用|安装|编译|导入|导出|写入|读取|保存|验证|上传|下载|同步|登录|预览|打开|播放|渲染)'
        r'(?:素材|图片|视频|文件|数据|页面|应用|程序|服务|文档)?', part)
    if action:
        return _scope(part) + action[2] + ('已获支持' if action[1].startswith(('已','现已')) else '受限')
    return ''


# Subjects are public categories. Use the head noun next to a predicate, not
# the first keyword in a title ("测试报告" and "测试" mean different things).
_WORK = frozenset(_OBJECTS) | frozenset("""
草图 草稿 插画 立绘 美术 素材包 参考图 效果图 贴图 渲染图 配图 图片 视频 短片 成片 样片 海报 预览图 预览页
照片 截图 首图 缩略图 设计 设计稿 徽标 片头 片尾 画面 背景 前景 底图 主图 色彩 配色 构图 光照 灯光
材质 网格 骨骼 贴纸 纹理 分镜 脚本 字幕 旁白 录音 配音 音轨 音乐 配乐 音效 声音 混音 节奏 转场 特效
片段 影片 录像 剧本 故事 剧情 台词 对白 镜头 分支剧情 演示 演示版 试玩版 可执行文件 游戏 包体
关卡 地图 规则 技能 道具 难度 玩法 存档 碰撞 判定 控制器 玩家 敌人 角色 场景 动画 操作 交互流程
表单 菜单 样式 交互稿 布局 排版 排列 文本 标题 副标题 文案 文稿 稿件 正文 初稿 文章 内容 段落 章节
目录 要点 大纲 纪要 会议纪要 记录 笔记 资料 材料 文件 附件 备份 副本 压缩包 包 安装文件 补丁
简历 演示文稿 幻灯片 汇总 数据表 表单 表格 工作表 图表 图示 清单 报表 对账单 账单 订单 预算 发票 合同
字段 条目 列表 表头 公式 格式 数据集 样本 数据库 资源 结果 报告 结论 对照表 方案 选项 建议 对比 调研 分析
校对 翻译 校验 排查 评估 审查 复核 测量 统计 排序 原图 原件 需求 日志 功能 组件 模块 应用程序 逻辑
环境 依赖项 链接 按钮 流程 路径 界面 操作面板 菜单栏 工程 源码 仓库 本地版本 构建版本 安装程序 更新包
测试包 发布包 变更 改动 修复 进程 任务 定时任务 后台 库 测试报告 验证脚本 错误提示 错误信息 回调
回放 预览 预览窗口 启动动画 动效 同步提示 通知 权限 提醒 订阅 消息 弹窗 文字 对话框 列表页 登录页
首页 详情页 详情 登录页面 主界面 主窗口 链路 通道 接口 网络连接 网络请求 远端 本机 设备 外设
""".split())
_VERBS = {
    word: group[0] for group in (line.split() for line in """
整理 整理完
汇总 汇集 汇总完 合在一起
修复 修好 修正 解决 修补 修
替换 换 换好
保存 存 存好
删除 删掉 移除
补充 补全 补齐 补上 补 增补
新增 加上 添加 加入 增加
调整 改好 改 改动 改进 修改 调整好 调好
导出 导出完
检查 核查 检查完
生成 生成好
渲染 渲染完毕 渲染完
制作 做 做好 做完 制作完
绘制 画 画完 画好
剪辑 剪完 剪 剪好
排版 排好版
录制 录完
""".strip().splitlines()) for word in group
}
# These predicates carry distinct meanings and must never be conflated.
for _verb in """
压缩 归档 打包 编辑 制作 渲染 录制 剪辑 转换 转码 压制 录入 导入 导出 整合 同步 导出
校对 翻译 对齐 统一 上色 合成 绘制 重做 排版 建模 绑定 烘焙 创建 新建 完成 确认 定稿 拆分
分离 合并 移动 迁移 保存 上传 下载 备份 清理 整理 分类 统计 计算 更新 优化 配置 设置 接入 安装
上线 部署 编译 构建 提交 推送 验收 复核 检查 验证 测试 对比 调研 分析 处理 修复 跑通 通过
""".split():
    _VERBS[_verb] = _verb
_HEADS = re.compile('(' + '|'.join(sorted(_WORK, key=lambda s: (-len(s), s))) + r')(?:功能|任务)?$')
_PREDICATES = re.compile('|'.join(sorted(_VERBS, key=lambda s: (-len(s), s))))
_PAST = re.compile(r'(?:我|我们|这边|这次|现在|当前|目前|本次|本轮|刚刚|刚|也|都|一起|全都|已|已经|现已|全部|均|重新|顺利|成功|再次|在本地|在本机|正式|先|又|的|：|:){1,6}$')
_ENDING = re.compile(r'(?:完毕|成功|好了|完成|完了|好|完|过|了){0,2}')
_HARD_STOP = re.compile(r'据称|显示为|不等于|引用|写[了道着]|表示|记载|误[称写]|传闻|据说|仅当|要是|等到|无须|待确认|好像|建议|预计|之前|然后再|还没确定|承诺|声称|假设|宣称|原来|将要|先要|提醒|据报道|旧版|疑似|尚待|尚需|马上|才算|听说|一旦|似乎|不能|是否|若|希望|不确定|好像|原本|以为|万一|否则|打算|观察到的|说法|模拟了|宣告|先决|需要|以后|之前|命令|申请|举例|的风险|初步认为|条件|要求|必须|准备|正在|理想|计划|期望|可能|下一步|[?？]')


def _subject(raw):
    if len(raw) > 35 or re.search(r'还要|就会|之后|以前|使得|以后|一旦|并非|用于|失败|错误地|假如|如果|预期|的说法|建议|以便|以为|仍将|[没否]|未(?!读)', raw):
        return ''
    match = _HEADS.search(raw)
    if match and match[1] not in ('问题', '结果', '处理', '功能', '内容', '操作', '任务', '更新', '包', '应用程序'):
        return match[1]
    return ''


def _stated(part):
    """Anchor one assertion on a finite verb plus its object or subject."""
    s = _LEAD.sub('', part, count=1)
    if not 3 <= len(s) <= 65 or _HARD_STOP.search(s) or _HYPOTHESIS.search(s):
        return ''
    probe = re.fullmatch(r'(.{1,34}?)(?:仍然|仍|还是|目前|当前|暂时|现在)?(不可用|无法使用|无法打开|无法运行|未生效|未解决|未恢复|不正常|会闪退|会崩溃|尚未恢复|已生效|已恢复|已启用|已停用|已可用|恢复正常)了?', s)
    if probe:
        obj = _subject(probe[1])
        if obj and not re.search(r'不|没|未(?!读)|假|想|请|无|别|要|待',probe[1]):
            return obj + '目前' + probe[2]
    for match in _PREDICATES.finditer(s):
        raw = match[0]
        verb = _VERBS[raw]
        left, right = s[:match.start()], s[match.end():]
        if not left and not right:
            continue
        if right in ('失败', '失败了', '未成功', '没成功', '出错', '受阻', '超时', '未通过'):
            subject = _subject(left)
            if subject and not re.search(r'不|未|没有|无需|待|避免|请|别|撤销|取消|想', left):
                suffix = right.removesuffix('了')
                return subject + verb + ('出现' if suffix in ('错误', '超时') else '结果为') + suffix
            continue
        neg = re.search(r'(?:还没有|尚未|暂未|仍未|还未|还没|未能|没有|并未|没|未)$',left)
        if neg and not right:
            obj = _subject(left[:neg.start()])
            if obj and not re.search(r'不|无需|并非',left):
                return obj + '还没有' + verb
            continue
        if re.search(r'[不没无别勿否]|未(?!读)|待|失败|暂停|禁止|取消|错把|仅仅|出错|中断|撤回|要|尝试|似乎|试图|应该|请|仍需|已经过时|一旦|再次出现|才能|想|刚才说|不建议|可能|需要|希望',s):
            continue
        if verb in ('确认','完成','通过') and right:
            continue
        # A completed transitive action can precede or follow its object.
        if _ENDING.fullmatch(right):
            predicate = _PAST.search(left)
            subj = left[:predicate.start()] if predicate else left
            obj = _subject(subj)
            if not obj:
                continue
            if not (re.search('了|完毕|过|成功|完成', right) or (predicate and re.search(r'已|成功|刚', predicate[0])) or
                    re.search(r'我已|已把|已将|已经把|已经将',left) or s.endswith(('跑通','定稿','完毕'))):
                continue
        else:
            if not re.fullmatch(r'(?:我|我们|这次|这边|本轮|本次|现在|已经|刚刚|刚|已|也|刚才|现已|成功|重新|在本地|在本机){0,5}',left):
                continue
            suffix = re.match(r'^(?:好了|好|完了|了|过|完)',right)
            if not (suffix and suffix[0] in ('好了','完了','了','过') or '已' in left or '刚' in left or '成功' in left):
                continue
            target = right[suffix.end():] if suffix else right
            if len(target) > 22 or re.search(r'后|再|就|才|时|为|给|关于|且|然后|到|之后|让|关于|从|前|中的|对|请求|步骤|的可能|导致|来|前提|目标|考虑|打算|条件|会|等|需要', target):
                continue
            obj = _subject(target)
            if not obj or target.startswith(('的', '过的','完的','后的','一次')):
                continue
            if verb in ('删除','移除','清理','停用','覆盖','发布','部署','安装','上传','推送','提交','迁移','替换') and not target.endswith(obj):
                continue
            if verb == '修复' and obj not in _ANCILLARY:
                issue = re.search(r'卡顿|闪退|崩溃|报错|超时', target)
                if issue:
                    obj = issue[0]
        if verb == '通过':
            continue
        if obj == verb or obj in ('启动','安装','推送','提交','测试') and verb in ('安装','启动','生成','发布','打包'):
            continue
        if verb in ('修复','调整') and obj in ('报告','文档','脚本','动画','图标','布局','格式','素材','内容','文稿') and '的' in right:
            continue
        if verb == '修复' and obj in _ANCILLARY and _ISSUE.search(s):
            continue
        if verb in ('确认','完成') and obj in _GENERIC_NOUN:
            continue
        if obj in ('崩溃', '超时', '闪退', '报错') and verb == '修复' and '的' in left:
            owner = _subject(left.split('的', 1)[0])
            if owner:
                return owner + obj + '已修复'
        return _scope(s) + obj + '已' + verb
    return ''


# Short text has no dependency parser. Restrict the two sides of the verb
# independently and only surface named categories and the attested predicate.
_ACTIONS = {
    canonical: tuple(forms.split()) for canonical, forms in (
        ('修复', '修复 修好 修正 修掉 排除 解决 纠正 处理好 修补 修复好'),
        ('优化', '优化 精简 加速'),
        ('调整', '调整 修改 改动 更改 调好 改好 改完 挪动 改为 改成 调成 调到'),
        ('新增', '加入 加入到 新增 增加 添加 加进 做出 增设'),
        ('移除', '移除 删掉 删除 去掉 拿掉 去除'),
        ('合并', '合并 合成一份 合在一起 整合到 合到 并到 并入'),
        ('整理', '整理 梳理 理清 理顺 归整 整理出 理好'),
        ('设计', '设计 设计好 设计出'),
        ('重做', '重做 重写 重绘 重新制作 重新做 重新画'),
        ('补充', '补全 补齐 补上 增补 补充 加上 补进 添上 完善 完善好 填好 填完 填上'),
        ('绘制','绘制 画好 画完 画出 画出来 做出 绘出'),
        ('生成','生成 产出 生成完 产出好'),
        ('制作','做好 做完 制作 制作出 创建 做成'),
        ('导出','导出 导出好 导出完 导出来 导出了'),
        ('替换','更换 替换 换成 替换成 换好 换掉'),
        ('压缩','压缩 压到 压成'), ('剪辑','剪辑 剪好 剪完 剪成 剪出'),
        ('保存','保存 保存在 保存到 另存为 存下 存好 存到 存成 放到 放进 写入'),
        ('发布','发布 上线 上架'), ('推送','推送 推到 推上去 推上'),
        ('核对','核对 对照 比对 核验 核实 对比 查验 复核'),
        ('检查','检查 排查 核查 查过 查完 检查完'),
        ('测试','测试 实测 测试过 测完 跑完 复测 试过 跑过'),
        ('分析','分析 评估 统计 调研 调查 查阅 研究 评测 测量'),
        ('验证','验证 验证过 复验 校验'),
        ('接入','接入 接好 集成 连上 接通'),
        ('迁移','迁移 移到 搬到 迁到 转移'),
        ('打包','打包 打包好 打成 打出'),
        ('转换','转成 转换 转为 转换成'),
    )
}
_CANON = {v: k for k, forms in _ACTIONS.items() for v in forms}
_CANON.update({v:v for v in (
    '录制 编译 发布 上线 归档 提交 导入 导出 检测 安装 部署 配置 重启 绘制 重绘 烘焙 合成 替换 停用 '
    '拍摄 上传 下载 交付 修复 分离 拆分 对比 评估 验证 校对 总结 汇总 统计 调研 分析 实测 复核 复测 '
    '运行 测量 更新 清理 备份 建立 推送 解绑 移除 实现 生成 渲染 保存 录入 合并 移动 重写 制作 整理 调试 '
    '解压 计算 添加 绘制 接入 迁移 转码 剪辑 排版 导出 建模 制作 翻译 缩放 裁剪 压缩 补齐 插入 对齐 '
    '标注 测试 接入 排查 清除 检查 构建 重新制作 调整 修改 导出 适配 整合 配置'
).split()})
_OBSERVED = re.compile('|'.join(sorted(_CANON, key=lambda x: (-len(x), x))))
_CATEGORY = re.compile('|'.join(sorted(_WORK | frozenset(("""
修复包 测试结果 双语字幕 预览图 效果图 效果 样稿 缩略图 初版 小样 照片 音量 画布 段落
预告片 开场 标识 图像 画稿 动作 动作片段 道具 布景 服装 表情 立绘 背景图 音乐 背景音
阴影 色调 光影 光源 灯光 轮廓 对比度 比例 对白 特效 录音 节奏 时长 分辨率 尺寸
摄像机 相机 转场 场景切换 碰撞 移动速度 操作方式 数值 伤害 奖励 存档点 物品 敌人
进度条 开始界面 结算界面 暂停菜单 新手教程 教程 排行榜 操作说明 难度曲线 关卡选择
片尾 字体字号 间距 文字 导航 模版 模板 界面 布局 样式 排版 订单 任务列表 消息列表
摘要 目录 标题页 封底 封面 层级 索引 色板 透明背景 插画 标点 页码 水印 曲线 版面 文案
对照 方案 说明书 使用说明 书稿 原稿 内容 提纲 手稿 草案 初稿 会议记录 要点 结论 建议
来源 数据 数据源 数据表 数据库 数据集 图示 场景 资源 图片 文档 文章 材料 研究 资料
清单 报表 明细 收支 费用 价格 数量 项目表 表头 单位 排期 预算表 列名 结果表 统计表
脚本 请求 接口 脚本 测试用例 用例 自动测试 压测 基准测试 性能 性能测试 开销 延迟 内存
更新包 安装包 包体 文件包 数据包 本地版本 开发版 桌面版 网页版 移动版 前端 后端 登录页
设置页 入口 工作区 存储 备份 警告 异常 崩溃 卡顿 闪退 错位 重叠 遮挡 偏移 延迟 失效 报错
""").split()), key=lambda x: (-len(x),x))))
_COMPLETION = re.compile(r'^(?:出来了|好了|完毕|完了|过了|完成|成功|好了|过|了|完|好)')
_QUALIFIER = re.compile(r'(?:(?:我|我们|我这边|这边|已经?|刚刚?|刚才|目前|现已|还|也|重新|顺手|分别|都|先|再|手动|就|成功|这次|本次|本轮|又|并且|全部|都已|最后|现在|同时|主要|单独|另外|另外还|本地|在本机|本机|实际|新|一共|并|以及|和|：|:)){0,9}')


_ANCILLARY = frozenset('提示 提醒 提示语 提示信息 说明 报告 测试报告 记录 文案 错误信息 错误提示 通知 方案 日志 文档 指南 文本 测试用例 按钮 脚本 示例 配置'.split())


def _object_near(phrase, action):
    if len(phrase)>40 or re.search(r'时候|以前|之后|为什么|下次|再说|如何|都要|的前提|指的是|怎么|之后再|这句话|出错时|尝试|必须|之后|文案写|确认能否',phrase):
        return ''
    objs = [m for m in _CATEGORY.finditer(phrase) if m[0] != action]
    if not objs:
        return ''
    head = objs[-1]
    if len(phrase) - head.end() > 7 or re.search(r'之后|之前|的话|了再|就|前的|前先|申请|指令|条件|动作|理由|过程|建议|意向|能否|方面|想法|方案|希望|仍|计划|检测中|步骤|命令|准备', phrase[head.end():]):
        return ''
    if head[0] in _ANCILLARY and action in ('修复','解决'):
        return ''
    if action in ('移除', '删除', '提交', '推送', '发布', '部署', '上传', '安装', '替换', '迁移', '清理'):
        if head.end() != len(phrase) or head[0] in _ANCILLARY:
            return ''
    if action in ('修复','解决') and head[0] not in _ANCILLARY:
        subject = next((m[0] for m in objs if m[0] in ('崩溃','卡顿','闪退','超时','失败','报错','错位','重叠','遮挡','偏移')), '')
        if subject:
            return subject
    if head[0] in ('操作','对象','功能','更新','任务','处理','内容','完成','结果','建议','管理','问题','技术','项目','测试','状态','运行','工作','修复','使用','记录','文件','数据','程序','效果','活动','显示'):
        return ''
    return head[0]


def _action_frame(part):
    s = _LEAD.sub('', part, count=1)
    if not 4 <= len(s) <= 85 or _HARD_STOP.search(s) or _HYPOTHESIS.search(s):
        return ''
    if re.search(r'[不没无别勿否想请？?]|未(?!读)|[要待]|取消|试图|看能|疑似|准备|错误地|失败|若|之前|正在|以后|之后|一旦|表示|预案|暂缓|出错|撤销|忽略|不确定|尚需|似乎|推测|模拟|示意|条件|任务是|提到|成功率|生效前|如下假定',s):
        return ''
    for word in _OBSERVED.finditer(s):
        stem,verb = word[0],_CANON[word[0]]
        left,right = s[:word.start()], s[word.end():]
        if verb in ('启动','停用','运行','同步') or right.startswith(('申请','任务','命令','的','请求','前','后','条件','过的','的建议','的方案','说明','机制','记录','按钮','权限','历史','流程','是否','下一步','时','脚本','报告','提醒','结果')):
            continue
        done = _COMPLETION.match(right)
        marked = bool(done and done[0] not in ('完', '好') or re.search(r'已|刚刚|刚才|我刚|成功',left) or stem.endswith('了'))
        if not marked:
            continue
        tail = right[done.end():] if done else right
        if re.search(r'^(?:再|后|以前|的|就|才|一[次遍轮]失败|一[次遍轮]错误)', tail):
            continue
        if _QUALIFIER.fullmatch(left):
            # Verb-object order. Split off destinations, then keep a single
            # short nominal phrase, never the text after another predicate.
            target = re.split(r'并|然后|以及|到|至|和|同时|以及|、|并且|用于|放进|之后|给|作为',tail,1)[0]
            if not target or re.search(r'再|才|就|请|先|让|成为|你|以下|暂时|将|会|原来|支持|能否|排除|帮助|决定|要求|同意|状态|可以|试试|如果|验证能',target):
                continue
            if verb in ('上传','推送','提交','发布','部署','安装','移除','停用','删除') and re.search(r'到|申请|请求|确认|权限|步骤|配置|方案|文档|计划|依赖|准备|说明|命令|工具|脚本|程序|日志|通知|提示',target):
                continue
        elif (not tail or re.match(r'^(?:在|到|成|为|至|并且|并|共|一[遍轮次份]|两[遍轮次份]|[0-9]+[遍轮次份])',tail)):
            # The object can also precede the verb, including 把/将.
            target = re.split(r'把|将|对',left)[-1]
            target = re.sub(r'(?:已|全部|都|已经|目前|也|现在|成功|重新|一起|又|刚刚|顺手|刚才|先|另外|这次|本次|这边|我|我们|分别|从头|手动|再次|重头|单独|同步|一次|再){1,5}$','',target)
            if tail and verb in ('提交','安装','上线','移除','删除','生成','渲染','替换') and not tail.startswith(('到','在','至')):
                continue
        else:
            continue
        obj = _object_near(target,verb)
        if not obj or obj==verb or (verb in ('制作','生成') and obj in ('检查','更新','优化','改动','调整','对比','测试')):
            continue
        if verb in ('测试','复测','验证','调研','测量','评估','排查','实测','统计','对比','分析','检查','核对','复核','检测'):
            return _scope(s) + '已' + verb + obj
        return obj + '已' + verb
    return ''


def _finding(part):
    part = _LEAD.sub('', part, count=1)
    if not part or len(part)>110 or re.search(r'[?？]|举例|包含示例|未经确认|仅供参考',part):
        return ''
    recommendation = re.fullmatch(r'(?:我|更)?(?:建议|推荐)(?:你|您)?(?:先|优先)?(修复|解决|优化|检查|验证|测试|保留|关闭|开启|使用|采用|调整|升级|更新|部署)(.{1,32})',part)
    if recommendation and not _NEG.search(recommendation[2]):
        issue = re.search(r'卡顿|闪退|崩溃|超时|错位|报错', recommendation[2])
        obj = issue[0] if issue else _noun(recommendation[2])
        if obj:
            return '建议' + recommendation[1] + obj
    if _HYPOTHESIS.search(part):
        return ''
    blocked = re.fullmatch(
        r'(?:本机|目前|现在|当前|暂时|还是|仍|仍然)?(?:卡在|停在|受阻于|阻塞在)(.{1,16}?)(?:步骤|环节|那里|这一步|阶段)?(?:上|了)?',part)
    if blocked and (stage := _subject(blocked[1])):
        return stage + '环节受阻'
    observation = _observation(part)
    if observation:
        return observation
    failure = re.fullmatch(r'(?:本机|本地|目前|仍然|仍|这次|当前)?(视频导出|图片导出|网络连接|数据库连接|资源加载|服务启动|登录|导出|编译|构建|安装|同步|导入|上传|下载|连接|启动|加载|部署|打包|提交|推送|发布)(?:目前|时|依然|还是|仍然|仍|已)?(失败|超时|报错|异常|受阻|未通过|未成功|没成功|无法完成)(?:了)?',part)
    if failure:
        return failure[1] + ('出现' if failure[2] in ('异常','报错','超时') else '结果为') + failure[2]
    if re.search(r'未(?!读)|[没不无否勿别]|中断|取消|放弃|撤销|疑似|可能|等待|预计|待定|本来|看似|先要|打算|准备|例子|考虑|能否|需要|要求|计划|保证|必须|尝试|打算|希望|应该|好像|怀疑|仅有|待处理|还要|拟|想要|需要|只要|才能|的说法|且仅当|算作',part):
        return ''
    normal = re.fullmatch(r'(?:我在|在|目前|现在|已|当前|本机|本地)?(?:本机|本地)?(预览(?:页|页面)?|网页|页面|应用|服务|窗口|登录|界面|入口|客户端|程序|测试环境)(?:现在|目前|已经?|可以|能|已能|现已|现可|恢复|能够|可|都|重新|均){0,4}(正常打开|正常运行|正常使用|正常显示|正常登录|正常加载|正常启动|打开成功|启动成功|运行正常|恢复正常|可用)(?:了)?',part)
    if normal:
        return _scope(part) + normal[1] + ('可正常' + normal[2][2:] if normal[2].startswith('正常') else '已' + normal[2])
    status = re.fullmatch(r'(?:我|我们|这次|本次|本轮)?(?:已经?|现已|成功)(?:重新)?(提交|打包|安装|导出|部署|推送|发布|同步|上传|迁移|构建|编译|备份|下载|导入)(?:了|完毕|完成|成功)?', part)
    if status:
        return '完成了' + status[1]
    if part.endswith('已完成') and part[:-3] in _COMPLETED_OPERATIONS:
        return '完成了' + part[:-3]
    if _ISSUE.search(part) and re.search(r'文案|记录|日志|提示|通知|语句|信息|说明|报告|指示|文本|指南|文档|步骤|测试用例',part):
        return ''
    if _ISSUE.search(part) and not re.search(r'修复|解决|已修|修好了|改好|修正|优化|修了',part):
        return ''
    if re.search(r'已(?:经)?(?:把|将)?.{0,12}(?:代码|改动|变更|提交)?推送(?:了|到|至|完成|成功|$)',part) and re.search(r'仓库|远端|分支|代码|变更|提交|改动|git',part):
        return '变更已推送到仓库' if '仓库' in part else '变更已推送'
    if re.search(r'^(?:我|我们)?已(?:经)?(?:将|把)?.{0,12}(?:改动|变更|代码)提交(?:了|到|至|完成|成功|$)',part):
        return '代码变更已提交'
    if re.search(r'正在|尚待|尚需|待审|暂缓|申请|文案|任务是|错误信息|的报告|的说明|样例|据报道|模拟了|模拟的|声称|以便|确认是否|观测到|日志', part):
        return ''
    for op in _CHANGE_VERB.finditer(part):
        verb = op[0]
        left, right = part[:op.start()], part[op.end():]
        if (left.endswith(('将', '把', '的')) or
                right.startswith(('了的','完的','之后','功能','权限','相关','模块','按钮','选项','程序','包','工具','进程','过程','任务','历史'))):
            continue
        marked = re.search(r'(?:已|已经|完成|已完成|成功|刚刚|现已|已经完成|顺利)(?:了|过|好|完|为|重新|做了|了对)?$',left)
        suffixed = re.match(r'(?:了|完毕|成功|好了|好|完了|完成|过了)',right)
        if not marked and not suffixed and verb != '修了':
            continue
        if re.search(r'职责|方案是|出错|发生|仍然|出问题|失败了|无效|有问题|中断|错误地|误以为|以便|用来|用于|确认过|是否|还原|回退|撤回|失败的|失败时|要做|要把|的可能|的前提',part):
            continue
        if not marked and left and not (re.search(r'已|刚|本轮|本次|这次|^我',left) or _NAMES.match(left)):
            continue
        if right.startswith(('了再','了之后','了才','了就','好了再','完成后','成功后','后','的','时','前','方案','申请','请求','建议','流程','说明','计划','命令','条件','一次','步骤','记录','结果','验证','问题','配置','失败','异常','错误','测试','报错')):
            continue
        if len(right) > 32 or re.search(r'之后|之前|以后|过去|已经过时|算是|才会|的话|一旦|看上去|会不会|希望|表示|必须|取决于|正在',left + right):
            continue
        noun = _noun(right if right and (marked or not left) else left,verb)
        if not noun and left and (not right or suffixed):
            noun = _noun(left,verb)
        if not noun:
            continue
        if verb in ('开启','启用','停用','关闭','切换','恢复','启动'):
            target = (right.removeprefix('了') if right and right not in ('完毕','了','好了','成功','完成') else
                      re.sub(r'(?:已经?|现已|刚刚)$','',left))
            if target in _OBJECTS:
                noun = target
            elif marked and not right and len(left) <= 32:
                subject = re.sub(r'(?:也|当前|目前|均|都|全部|已经?|现已|刚刚|顺利|刚刚|被|成功|仍|正式|重新|彻底){1,5}$', '', left)
                ending = next((x for x in _LONGEST if subject.endswith(x)), None)
                if ending:
                    noun = ending
                elif re.search(r'提示|动画|方案|申请|步骤|记录|方式|文档|报告|测试|脚本|起草|示例|通知|开关|设置|界面|窗口|按钮|任务|问题|报错|文案|说明|工作流|命令|存在|内容|仅|失败|图标', subject):
                    continue
                else:
                    # Do not assume a whole feature changed when only a
                    # related object is known. Keep the explicit predicate.
                    return '已' + verb + '（涉及' + noun + '）'
            else:
                continue
        if verb in ('改成','改为'):
            if not left or not marked or not _noun(left):
                continue
            return _noun(left) + '已调整'
        if verb == '完成':
            if not _CHECKED.fullmatch(right.removeprefix('了')):
                continue
            if noun in ('回归测试','集成测试','单元测试','性能测试','实测','检查','验证','构建','复测','验收','测试'):
                return _scope(part) + noun + '已执行'
            continue
        if verb in ('验证','检查','核对','测试','核查','调研','分析','排查'):
            return '已对' + noun + '做' + verb
        if verb in ('修复','修了','修好','解决','修正'):
            if noun in _ANCILLARY:
                continue
            return noun + '问题已修复' if noun not in ('闪退','卡顿','崩溃','报错','超时') else '已修复' + noun
        if verb in ('修改','更改','加上','移除','删除','完善','整理','制作','创建','写入','合并'):
            if verb in ('移除', '删除', '合并', '创建') and right.strip('了') not in _OBJECTS and left.rstrip('已') not in _OBJECTS:
                continue
            return noun + '已' + ('新增' if verb == '加上' else verb)
        if verb in ('调整','改进','改好','优化','更新','替换','新增','增加','添加','加入','补齐','补上','接入','配置','停用','启用','关闭','开启','切换','恢复'):
            return noun + '已' + _SEMANTIC.get(verb,verb)
        if verb in ('提交','推送','部署','发布','安装','打包','导出','生成','交付','上传','同步','迁移','启动','保存'):
            if verb in ('提交','推送','部署','发布','安装','上传','迁移') and right and not (right.endswith(noun) or right in ('了','成功','完成','好了','好')):
                continue
            if noun in ('安装包','压缩包') and verb=='安装' or '申请' in right:
                continue
            return noun + '已' + verb
    return ''


def _clauses(text):
    fence = heading = ""
    suppress = False
    for line in text.splitlines():
        row = line.strip()
        if fence:
            if row.startswith(fence):
                fence = ""
            continue
        if row.startswith(("```", "~~~")):
            fence = row[:3]
            continue
        if (not row or len(row) > 900 or line.startswith(("    ", "\t"))
                or row.startswith((">", "＞"))):
            heading = ""
            continue
        # Remove formatting. Treat links, source code and quoted spans as
        # boundaries so their contents cannot become facts or instructions.
        row = _MARKUP.sub(lambda m: "" if m[0] == "**" else "□", row)
        quote = _QUOTED.search(row)
        if quote:
            # Do not carry a quoted example into another list item.
            if row.endswith(("：", ":")) or quote.start() == 0:
                suppress = True
            continue
        if _PRIVATE.search(row):
            heading = ""
            continue
        if row.startswith('#'):
            suppress = False
        row = re.sub(r"^\s*(?:[-+*#•]+|[0-9]{1,2}[.、)])\s*", "", row)
        row = row.lstrip("✓✅✔️ ").replace(" ", "").lower()
        if (_UNSAFE_HEADING.fullmatch(row) or
                row.endswith(("：", ":")) and re.search(
                    r"目标|要求|条件|之后|预期|期望|预计|准备|待办|草案|计划|清单举例|待执行|假设|下一步|如果|可能|建议|拟定", row)):
            suppress = True
            heading = ""
        if suppress:
            if row.rstrip("：:") in ("实际结果","结果","本次结果","实测","结论","已经完成","已完成","交付","验证结果","测试结果"):
                suppress = False
            continue
        row = row.replace("｜","|")
        if row.count("|") == 1:
            row = "|" + row + "|"
        if row.startswith("|") and row.endswith("|"):
            fields = row.strip("|").split("|")
            if len(fields) == 2 and re.fullmatch(r"(?:成功|通过|失败|未通过|未测|未验证|已[一-鿿]{2,5})", fields[1]):
                row = "".join(fields)
            else:
                continue
        if row.rstrip(":：") in ("下一步", "待你确认", "待你决定", "未验证", "通过"):
            heading = row.rstrip(":：") + "："
            continue
        if re.fullmatch(r'(?:' + _TEST_KIND + r')[:：](?:已通过|通过|失败|未通过|未做|未测|未验证)[。.]?', row):
            row = row.replace('：', '').replace(':','')
        for sentence in re.split(r"[。.!！;；]|(?<=[?？])", row):
            check = re.sub(r'^(你|您|封面|页面|海报|图片|标题|导出|格式|版式|布局|视频|声音)希望(?=.{1,26}[?？]$)', r'\1', sentence)
            if (_NOT_FACTUAL.search(check) or re.search(
                    r'^(?:等待|等到|先等|一旦|等(?!你|您|用户)|当(?!前)|直到|待(?!你|您|用户))[^，,]{0,44}(?:完了|好了|过了|已|再|后|[，,])|'
                    r'无需(?:你|您|用户)?(?:再)?(?:确认|决定|选择|同意|批准)|不需要(?:你|您|用户)|不用(?:你|您|用户)|'
                    r'你问我|你问过|用户问|之前问|没必要|不必(?:你|您)?(?:决定|确认)|曾经问|你[的]问题|只是想问|已经决定|已取消|作废',
                    sentence) and sentence.endswith(('？','?'))):
                heading = ""
                continue
            if not sentence or re.search(r"[`<>“”‘’「」『』\\\[\]\x22|@#]|\b[a-z]+://|\w/[^0-9]|\.\.", sentence):
                continue
            if "还是" in sentence and _RESOLVED.match(sentence):
                sentence = re.split(r"[，,]", sentence, maxsplit=1)[0]
            parts = re.split(r"[，,]", sentence)
            if (len(parts) >= 2 and parts[-1].endswith(("?","？")) and "还是" in parts[-1]
                    and re.search(r"需要你|请你|由你|等你|你希望|你想|请确认|请决定|你选|请选|请定|你来定",parts[-2])):
                parts[-1] = "请你选择：" + parts[-1]
            uncertain = heading or _UNCERTAIN.search(sentence)
            for i, part in enumerate(parts):
                # An omitted source reference at the start is never a noun,
                # a decision or an instruction. Keep only a complete status.
                if part.startswith("□") and part.count("□") == 1 and not uncertain:
                    after = part[1:].lstrip("：:")
                    if re.fullmatch(r"[一-鿿a-z]{0,20}已经?[一-鿿a-z]{1,24}", after):
                        yield after, None
                    continue
                if "□" in part or re.search(r"[^一-鿿a-z0-9，,：:。.!！?？;；*、（）()％%\-/]", part):
                    heading = ""
                    continue
                if part:
                    yield heading + part, None if uncertain else _decision(parts, i)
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
        return _BINARY_QUESTIONS["旧版入口"]
    if part.endswith("是否保留旧入口"):
        return _BINARY_QUESTIONS["旧入口"]
    if part.endswith("是否启用自动同步"):
        return _BINARY_QUESTIONS["自动同步"]
    if part.endswith("是否继续"):
        return "是否继续下一步？"
    if "选择" in part or "还是" in part or "choose" in part:
        return "请回到原会话选择方案"
    if re.search("批准|授权|approve|approval", part):
        return "请回到原会话核对授权请求"
    return "请回到原会话确认待定事项"


def _options(field):
    if field == "格式":
        return _FORMATS
    return _LAYOUTS if field in ("版式", "布局") else _COLORS


def _decision(parts, i):
    part = parts[i]
    match = _SETTING_FIRST.fullmatch(part)
    if match:
        subject, action = match.groups()
        return subject, "决定" + action + subject
    match = _ACTION_FIRST.fullmatch(part)
    if match:
        action, subject = match.groups()
        return subject, "决定" + action + subject
    confirmed = _CONFIRMED.fullmatch(part)
    if confirmed:
        return confirmed[1], confirmed[1] + "已获确认"
    plan = _PLAN.fullmatch(part)
    if plan:
        ordinal = (plan[1] or plan[2]).translate(str.maketrans("123", "一二三"))
        return "方案", "选定第" + ordinal + "种方案"
    single = _SETTLED.fullmatch(part)
    if single and single[3].upper() in _options(single[2]):
        subject = (single[1] or "") + single[2]
        return subject, subject + "已定（" + single[3].upper() + "）"
    head = _SERIES.fullmatch(part)
    if not head:
        return
    # Only bind consecutive, in-order options to their heading in this sentence.
    count, unit, item, field = head.groups()
    values = []
    for clause in parts[i + 1:i + 5]:
        if not clause.startswith("第"):
            break
        option = _NUMBERED.fullmatch(clause)
        if not option or len(values) == 3:
            return
        n = len(values)
        ordinal = "一二三"[n]
        unit = unit or option[2]
        value = option[3].upper()
        if option[1] not in (ordinal, str(n + 1)) or unit != option[2] or value not in _options(field):
            return
        values.append("第" + ordinal + unit + value)
    if len(values) >= 2 and (not count or count in ("两二2" if len(values) == 2 else "三3")):
        subject = (item or "") + field
        return subject, subject + "已定（" + "、".join(values) + "）"


# Option groups are closed sets. Never attach arbitrary names, ids or labels.
_OPTIONS = tuple(frozenset(words.upper().split()) for words in (
    '横版 竖版 方版 横屏 竖屏 横向 纵向 方形 正方形 长方形',
    '高清 标清 超清 原画 原图 压缩版 原版 精简版 完整版 高清版',
    '单选 多选 单人 双人 多人 第一人称 第三人称',
    '卡通 动漫 写实 风格化 水彩 手绘 扁平 像素 极简 复古',
    '彩色 黑白 暖色 冷色 暖色调 冷色调 透明 白底 黑底 透明底 透明背景',
    '宽屏 竖屏 标准 横屏 横构图 竖构图 横向 纵向',
    '有 无 保留 不保留 开启 关闭',
    '有字幕 无字幕 中文字幕 英文字幕 双语字幕 原声 配乐 旁白 配音',
    '实时 手动 自动 定时 定期 按需 自动更新 手动更新',
    '左边 右边 左侧 右侧 中间 居中 顶部 底部 上方 下方 左上角 右上角 左下角 右下角',
    '现在 稍后 立即 今天 明天 继续 暂停 暂缓',
    '开 启用 关 关闭 打开 开启 停用 禁用 开着 关掉',
    '浅色 深色 亮色 暗色 浅色模式 深色模式 跟随系统 明亮 暗黑',
    '单栏 双栏 三栏 左右 上下 居中 左对齐 右对齐 靠左 靠右',
    '列表 网格 卡片 表格 列表视图 卡片视图 时间线',
    '长版 短版 长文 短文 精简版 详细版 简版 完整版 详细 简洁 简短 详细说明',
    '写实 卡通 扁平 手绘 像素风 写实风 卡通风 极简 简约 复古',
    '方案A 方案B 方案C A版 B版 C版 版本A 版本B 版本C 方案一 方案二 方案三 第一版 第二版 第三版 第一种 第二种 第三种 第一套 第二套 第三套',
    '本地 线上 本机 云端 远端 桌面端 移动端 网页版 桌面版 手机版 电脑端 手机端',
    '新版本 旧版本 新版 旧版 当前版本 上一版 原版 新方案 旧方案',
    '保留 移除 删除 去掉 替换 清空 覆盖 重做 取消 恢复',
    '直接发布 暂缓发布 先预览 先测试 先验证 现在发布 稍后发布 继续 暂停',
    '自动 手动 自动同步 手动同步 自动保存 手动保存',
    '简单 普通 困难 困难模式 普通模式 单人 双人 多人 单人模式 多人模式',
    '有声 无声 静音 开启声音 关闭声音 中文 英文 中英双语 双语 简体 繁体',
    'MP3 WAV AAC FLAC OGG M4A', 'MP4 WEBM MOV MKV AVI GIF',
    'CSV TSV XLSX JSON XML', 'PDF DOCX PPTX HTML TXT MARKDOWN MD',
    'PNG JPG JPEG WEBP GIF SVG PDF TIFF BMP', 'ZIP TAR GZIP RAR 7Z'
)) + (frozenset(_COLORS),)
_DECISION_ACTION = r'(保留|移除|删除|取消|开启|关闭|启用|停用|允许|禁用|继续|发布|上线|部署|提交|推送|合并|覆盖|替换|回滚|打包|导出|上传|安装|生成|添加|增加|重做|重试|创建|调整|更新|清空|使用|执行|采用|改用|切换|接入|显示|恢复|批准|升级|同步)'
_DECISION_PREFIX = re.compile(
    r'^(?:还有|最后|另外|还剩|只剩|接下来|这里|现在|最后还|现在还|现在只|这次|这一步|剩下)?(?:有)?(?:一[个件]问题|一[件个]事|一个选择|一点|一项)?'
    r'(?:还|仍|请|得|想请|需要|需|要|等|等待|请问|希望|麻烦|想让|由){0,3}(?:你|您|用户|你来|您来)?'
    r'(?:来|再|帮忙|帮我|先|亲自)?(?:确认|确定|选择|选一下|定一下|决定|拍板|批准|同意|授权|定夺|挑选|选一个|选|定)'
    r'(?:一下|的是|下|一项|一个|一件事|一件事情|一项选择|一个问题|一件小事|一处)?[：:]?'
)
_QUESTION_NOUN = _WORK | frozenset("""
访问权限 读取权限 写入权限 授权 旧入口 旧版入口 旧版本 旧文件 新版本 新版 旧版 历史记录 分支 这次改动 当前版本
自动更新 自动备份 自动保存 自动播放 背景音乐 配乐 脚注 页码 水印 封面图 背景色 透明背景 横版 竖版 版本选择
默认值 默认设置 选项 初稿 风格 版式 方向 颜色 主题 布局 字体 配色 字号 标题 动画 难度 模式 画幅 尺寸 比例 画质
格式 文件格式 图片格式 导出格式 输出格式 音频格式 视频格式 显示方式 展示方式 排列方式 位置 导航栏 方案 语言 质量
预览版 测试版 正式版 发布版 旧方案 新方案 导出文件 原文件 原始文件 调试信息 日志 开场 片尾 选项 功能开关 排行榜
""".split())


def _question_subject(s):
    s = s.strip(':：').removeprefix('这次').removeprefix('这个').removeprefix('你希望')
    if s in _QUESTION_NOUN:
        return s
    for suffix in ('难度','语言','声音','播放方式','导出格式','背景色','格式','配色','样式','方向','数量','颜色','尺寸','大小','画幅','风格','模式','位置','版式','布局','主题','比例'):
        if s.endswith(suffix):
            prefix = s[:-len(suffix)].removesuffix('的')
            if prefix in _QUESTION_NOUN:
                return prefix + suffix
    return ''


def _natural_question(part):
    if (len(part) > 64 or not part.endswith(('？','?')) or re.search(
            r'以为|过去|以前|当时|已|作废|例如|提到|无人|(?<!需)不需要|无需|不用|别|(?<!要)不要|没|不再|担心|尚未|建议|推荐|原先|我能否|说过|不确定|想知道|关心|之后|曾经|可否说明|为什么|怎么|回顾|解释', part)):
        return ''
    trimmed = _DECISION_PREFIX.sub('', part, count=1).lstrip(':：')
    match = re.fullmatch(
        r'(?:你|您)?(?:希望|想|能否请你|能否|是否|可否|要不要|需不需要|要|需要|允许我|要我|让我|可以|可以让我|现在|确认|再|继续|直接|先|我|帮你|帮您){0,6}'
        + _DECISION_ACTION + r'(.{0,16}?)(?:吗|么|呢|好吗|可以吗|行吗|好不好)?[?？]', trimmed)
    if not match:
        prefixed = re.fullmatch(r'(.{1,12}?)(?:你|您)?(?:要不要|是否|要|需要|可以|能否|可否)' +
                                 _DECISION_ACTION + r'(.{0,12}?)(?:吗|么|呢|好吗|可以吗|行吗)?[?？]', trimmed)
        if not prefixed or not _question_subject(prefixed[1]):
            return ''
        obj, action, raw = prefixed.groups()
        if raw and not _question_subject(raw):
            return ''
        return _question_subject(obj) + '是否' + action + _question_subject(raw) + '？'
    action, raw = match.groups()
    if (trimmed == part and not re.search(r'^(?:你|您|我|能否|要不要|需不需要|可否|是否|要我|让我|可以|需要)|(?:可以|行|好|吗|么)[？?]$', part)):
        return ''
    subject = _question_subject(raw)
    if not subject and raw and re.fullmatch(r'(?:新版|老版|旧版|当前|现有|原有|已有|默认|之前|这份|这个|新的|旧的|当前的|现在的|之前的){1,2}[一-鿿]{1,10}', raw):
        subject = _subject(raw)
    if not subject and (raw or action not in ('继续','发布','部署','打包','导出','提交','推送','重试','上传','合并','上线')):
        return ''
    if subject in _BINARY_QUESTIONS and (action, subject) in (
            ('保留','旧版入口'), ('保留','旧入口'), ('启用','自动同步')):
        return _BINARY_QUESTIONS[subject]
    if action == '继续' and subject in ('发布','部署','推送','打包','导出','安装'):
        return '是否继续' + subject + '？'
    if action == '继续' and not subject:
        return '是否继续下一步？'
    return '是否' + action + subject + '？'


def _choose_known(part):
    if re.search(r'无需|不用|不需要|已|别|下次|回顾|提到|不确定|推荐|建议|可能|举例|提问|假设|说过|原来|过去|没|不要|不再',part):
        return
    trimmed = _DECISION_PREFIX.sub('', part, count=1).lstrip(':：')
    if '还是' not in trimmed:
        return
    ask, _, b = trimmed[:-1].partition('还是')
    for prefix in ('使用','采用','用','选','保留','做成','导出为','放在','改成','改为','设为','要','做'):
        if b.startswith(prefix) and len(b) > len(prefix):
            b = b[len(prefix):]
            break
    b = re.sub(r'(?:比较好|更好|合适|呢)$','',b).upper()
    group = next((g for g in _OPTIONS if b in g and any(ask.upper().endswith(v) for v in g)), None)
    if not group:
        return
    a = next((x for x in sorted(group,key=len,reverse=True) if ask.upper().endswith(x)), '')
    if not a or a == b:
        return
    noun = ask[:-len(a)]
    subject = re.sub(r'(?:你|您)?(?:想|要|倾向|希望)?(?:是用|使用|选用|选择|采用|用|选|是|做成|导出为|放在|改成|改为|设为|定为|保存为|存成|保存成|选取|输出为|输出|导出|取|按|走|要|做|[:：])?$', '', noun)
    if subject in ('音频导出','视频导出','图片导出','文档导出','表格导出'):
        subject = subject[:-2] + '格式'
    if subject and not _question_subject(subject):
        subject = _subject(subject)
        if not subject or not _question_subject(subject):
            return
    if not subject and trimmed == part and not re.match(r'^(?:你|您|要选|选|用|是用|是选|想用|采用)',part):
        return
    return _question_subject(subject) or '方案', '', a, b


def _choice(part):
    if "还是" not in part or not part.endswith(("？", "?")):
        return
    pair = _CHOICE.fullmatch(_ASK.sub("", part, count=1).lstrip("：:"))
    if not pair or not (pair[1] or pair[2]):
        return _choose_known(part)
    item, field, left, right = pair.groups()
    options = _options(field)
    left, right = left.upper(), right.upper()
    if left != right and left in options and right in options:
        return item or "", field or "", left, right
    return _choose_known(part)


def _answered(part, choice):
    if not choice:
        return _RESOLVED.search(part)
    item, field, left, right = choice
    part = part.removeprefix(item).removeprefix(field)
    if _RESOLVED.match(part):
        return True
    answer = re.fullmatch(
        r"(?:我们?)?已经?(?:按(?:你|您)(?:说的|的要求))?"
        r"(?:确定|确认|决定|选择|选定|采用|改为|选|定|使用|用|按)(?:采用|使用|选择|选|为|用)?了?"
        r"([一-鿿a-z0-9]{1,8}?)(?:处理)?", part)
    return answer and answer[1].upper() in (left, right)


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
    if re.search(r"[?？不]|是否|计划|准备|建议|无需|取消|未确定|未确认|无法|等待|并非|意味着|代表|证明|暂定|尚未完成|已修复的|尚待确认|声称|请求|尝试|方案是|考虑|不能|预期", part):
        return ""
    count = _COUNT.fullmatch(part)
    if count:
        kind = "检查" if "检查" in part else "测试"
        return next(g for g in count.groups() if g) + " 项" + kind + "通过"
    platform = _scope(part)
    verified = _verification(part)
    if verified:
        return verified
    check = re.search(_CHECK, part)
    # A positive phrase at the end of a comparison is not evidence of success.
    status = re.sub(_PREFIX, "", part, count=1)
    if status.startswith(("通过：", "通过:")):
        status = status[3:] + "通过"
    if status != part:
        verified = _verification(status)
        if verified:
            return verified
    direct = re.fullmatch(r"已?通过了?(?:所有|全部)?" + _CHECK, status)
    if direct:
        return direct[1] + "已通过"
    if re.search("受阻|阻碍|阻塞|中止|遇到困难|尚未|未能|行不通|停止|没能|存在问题", part):
        return ""
    delivery = _DELIVERY.fullmatch(status)
    if delivery and not re.search("请|需|确认|以为|认为|声称|据说|据称|误|未|没|否|失败|撤销", status):
        # A preceding project or asset name must never reach the board.
        return delivery[1] + delivery[2] + "完成"
    change = _CHANGE.match(part)
    if change and not re.search(r"文案|提示|通知|日志|说明|测试报告|错误信息|未|没|问题仍|失败|仍然|打算|想要|取消|申请|计划|请求|假定|发生|报错信息|之后|之前|以后",part) and (change[2] or change[4]):
        if change[3] == "完成" and check:
            return ""
        topic = next((name for name in _TOPICS if name in part), "")
        if topic:
            if change[3] in ("修复", "解决"):
                return "本轮修复了" + topic + "相关问题"
            return topic + ("已有更新" if change[3] == "更新" else "有新进展")
    return ""


def _add_topics(topics, part):
    if len(topics) >= 2 or re.search(r"[?？不未没否]|建议|计划|准备|无需|取消|失败|据称|以为|等待|无法|请确认", part):
        return
    for match in _WORK_TOPIC.finditer(part):
        if match[0] not in topics:
            topics.append(match[0])
            if len(topics) == 2:
                return


def summarize(text) -> tuple[str, str, str]:
    """Return summary, next step, and an explicit user decision if present."""
    if not isinstance(text, str) or len(text) > 32768 or not text.strip():
        return _DEFAULT, "", ""
    results = {}
    topics = []
    todo = question = ""
    choice = None
    for part, decision in islice(_clauses(text), 160):
        step = _NEXT.match(part)
        request = step[1] if step else part
        if decision:
            subject, hint = decision
            if subject in results and results[subject] != hint:
                results[subject] = ""
            elif len(results) < 3:
                results[subject] = hint
            if (question == _BINARY_QUESTIONS.get(subject)
                    or (choice and subject == choice[0] + choice[1] and any(c in hint for c in choice[2:]))):
                question = ""
                choice = None
        elif _answered(request, choice):
            question = ""
            choice = None
        elif not step and (not question or question.startswith("请回到原会话")) and (choice := _choice(request)):
            item, field, left, right = choice
            question = f"{item}{field}选哪种？{left} / {right}"
        elif not step and not question and (direct := _natural_question(request)):
            question = direct
        elif _ASK.match(request) or (not step and re.match(
                r'^(?:(?:现在|还|仍|只|尚|希望|这里|最后|接下来|麻烦|另请){0,2})(?:请|需要|等|等着|待|由|需|留给|想请|麻烦)(?:你|您|用户)(?:亲自|帮我|来|再|先)?(?:定一下|选一下|确定|决定|选定|选择|拍板|确认|批准|授权|定夺)',
                request) and not re.search(r'不必|无需|不用|已经|不再|作废|原本|下次|以后|跳过|本来|例子|[不未没]想',request)):
            question = question or _question(request)
        elif step and request:
            todo = todo or _next_step(request)
        elif len(results) < 3:
            result = _result(part) if not _HYPOTHESIS.search(part) else ""
            if not result or result.endswith(("有新进展", "已有结果", "已有更新")):
                result = _stated(part) or result
            if not result or result.endswith(("有新进展", "已有结果", "已有更新")):
                result = _finding(part) or _action_frame(part) or result
            if result:
                if question and not choice:
                    pending = re.fullmatch('(?:.{1,10}?)?是否' + _DECISION_ACTION + '(.{0,12})？', question)
                    if pending and ((not pending[2] and result == '完成了' + pending[1]) or
                            pending[2] and result in (pending[2] + '已' + pending[1], pending[2] + pending[1] + '完成')):
                        question = ''
                results[result] = result
            elif not results:
                _add_topics(topics, part)
    # Never forward free text, even when a reply looks like a safe short status.
    summary = "，".join(filter(None, results.values())) or ("回复涉及" + "、".join(topics) if topics else _DEFAULT)
    original = text.strip().rstrip("。！？.!?").replace(" ", "")
    if summary.replace(" ", "") == original:
        if _COUNT.fullmatch(original):
            summary = "通过了 " + summary[:-2]
        elif summary.startswith("决定"):
            summary = "选定方案为" + summary[2:]
        elif len(results) == 1 and summary.endswith("已通过"):
            summary = "通过了" + summary[:-3]
        elif len(results) == 1 and "已" in summary and not summary.startswith("已"):
            summary = "本轮" + summary
        else:
            summary = "原会话有新回复"
    if todo and todo.replace(" ", "") == original:
        todo = "后续安排请查看原会话"
    if question and question.rstrip("？") == original:
        if '是否' in question and len(question) > 3:
            question = question[:-1].replace('是否', '要', 1) + '吗？'
        else:
            question = "原会话有事项待你确认"
    return summary, todo, question
