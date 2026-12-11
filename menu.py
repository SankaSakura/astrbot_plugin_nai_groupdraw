import re
from dataclasses import dataclass, field
from html import escape

from .drawing import DIRECTIONS, Drawing

ENTRY = r"^[/／]?(群管理|开通画室|导出全部图库|清空全部图片|清空全部记录|领取备份|领取管理备份|公布领取|取消清理|备份收齐|个人取消清理|管理取消清理|复制提示词|标识|绑定群|当前绑定|解绑群|导出私聊图库|清空个人图库|图库权限|预设|画图|草稿|出图|测试引用|清空个人记录|原设置重画|我的预设重画|再出一张|再来一张|查看提示词|覆盖草稿|删除角色|清空群聊图库|导出图库|清空群聊记录|清空草稿|清空|取消画图)(?=\s|$)"
LABEL = r"(画面正向|画面负向|画面|正向|正面|负面|负向|反向|角色([1-6])(正向|正面|负面|负向|反向)?)"
FIELD = re.compile(LABEL + r"(?:[：:]\s*|\s+|$)([\s\S]*)")
MULTILINE_EDIT = re.compile(LABEL + r"[ \t]+")
HELP_GROUPS = {
    "群绑定和私聊": [
        ("/绑定群", "在白名单群 @机器人发送。首次绑定、在同群续期 48 小时，或切换到此群"),
        ("/当前绑定", "绑定后私聊发送，核对群名和到期时间，再用 /出图"),
        ("/解绑群", "私聊发送，解除当前绑定"),
        ("/导出图库", "私聊可下载本人在绑定群的群聊和私聊原图；群内供管理员导出全群群聊原图"),
        ("/导出私聊图库", "在私聊下载本人归属当前绑定群的私聊原图 ZIP"),
        ("/开通画室", "已获独立画室资格时，私聊发送即解除原群绑定并切换"),
        ("/领取备份", "私聊发送任务号，领取本人的私聊原图。可用 /个人取消清理 任务号 保留自己的原图"),
        ("/清空个人图库", "私聊发齐 ZIP 后 5 分钟无异议才删除，可点「个人取消清理」保留原图"),
        ("/清空个人记录", "在私聊清除本人归属当前绑定群的私聊提示词和重画记录"),
    ],
    "绘图与个人设置": [
        ("/画图", "打开你的绘图草稿，也可发送 /草稿"),
        ("/测试引用", "回复本群的图片，验证能否读取参考图"),
        ("/出图", "用当前草稿出图，可直接附图或回复本群图片"),
        ("/再来一张", "无需找回图卡，按本人在当前群聊或私聊最近一次出图的设置重新生成"),
        ("/预设", "选择画风和质量预设，或编辑本群预设"),
        ("/标识", "群内查看群标识，私聊查看本人的用户标识"),
        ("/图库权限", "查看你在本群的图库管理权限"),
    ],
    "DeepSeek 指令（DS 大小写均可）": [
        ("/ds提问", "空格后填写问题，可以附图或引用图片。支持联网核查，只读，不扣出图额度"),
        ("/ds整理", "修改个人草稿、开关预设或编辑本群预设。例如 /ds整理 在画面正向加上 solo 和 1girl"),
        ("/ds出图", "只给主体即可出图，默认竖图、不套预设。例如 /ds出图 画海边的拉菲，使用 N2 N4 预设"),
        ("--联网", "核对角色、服饰和提示词；N/P 编号只查本群预设。放在任一 DS 指令后、正文前"),
        ("--思考", "本次启用深度思考，可单用或组合。例如 /ds出图 --联网 --思考 画碧蓝航线的拉菲"),
    ],
    "管理员指令": [
        ("/群管理", "唯一总管理员私聊开通群、授权或冻结画室、调整群或个人的 24 小时上限"),
        ("/导出全部图库", "唯一总管理员私聊导出所有群聊、绑定群私聊和独立画室原图，图库保留"),
        ("/清空全部图片", "总管理员私聊收齐完整备份后确认删除"),
        ("/清空全部记录", "总管理员私聊确认清除全部历史提示词和重画记录"),
        ("/清空群聊图库", "管理员私聊领取含群聊和私聊原图的完整备份，确认并公布后开放领取 24 小时。私聊 /管理取消清理 任务号 可终止整个任务"),
        ("/清空群聊记录", "清除本群所有人的提示词和重画记录，保留原图和草稿"),
    ],
}


def help_text(markdown=False):
    sections = []
    for title, commands in HELP_GROUPS.items():
        lines = ["## " + title if markdown else title]
        if markdown:
            lines.append("")
        for command, explanation in commands:
            label = f"- `{command}`" if markdown else command
            lines.append(f"{label}　{explanation}")
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


HELP = help_text()
HELP_MARKDOWN = help_text(markdown=True)

def identifiers(value):
    if isinstance(value, (list, tuple)):
        return {str(item).strip() for item in value if str(item).strip()}
    return set(re.findall(r"[^\s,，;；]+", str(value or "")))

def field_key(label, number, polarity):
    if number:
        return f"角色{number}" + ("负向" if polarity in ("负面","负向","反向") else "正向")
    return "画面负向" if label in ("负面","负向","反向","画面负向") else "画面正向"

def markdown_text(value):
    return re.sub(r"([\\`*_~\[\]|])", r"\\\1", escape(value, quote=False))


def tag_markdown(value, *, indent=""):
    """Keep prompt syntax literal inside QQ Markdown, including multiline prompts."""
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    if "\n" not in value and "`" not in value:
        # Inline code strips one space from both ends when both are present.
        if value.startswith(" ") and value.endswith(" ") and value.strip(" "):
            value = " " + value + " "
        return "`" + value + "`"
    longest = max((len(run) for run in re.findall(r"`+", value)), default=0)
    fence = "`" * max(3, longest + 1)
    return "\n" + "\n".join(indent + line for line in [fence, *value.split("\n"), fence])

@dataclass
class Draft:
    direction: str = "竖图"
    fields: dict = field(default_factory=dict)
    # Populated on a generation snapshot only. Editable drafts keep their base text.
    presets: list = field(default_factory=list)
    original_request: dict | None = None

    def effective(self):
        fields = self.fields.copy()
        for key, side in (("画面正向", "positive"), ("画面负向", "negative")):
            value = fields.get(key, "")
            for preset in self.presets:
                addition = preset[side]
                if addition:
                    value = value.rstrip()
                    separator = " " if value.endswith((",", "，")) else ", "
                    value = value + separator + addition if value else addition
            if value:
                fields[key] = value
        return Draft(self.direction, fields)

    def history_text(self):
        text, _ = self.text(f"草稿提示词（原图：{self.direction}）", preview=False)
        lines = [text, "", "预设提示词（出图时）"]
        for preset in self.presets:
            lines.append(f"{preset['key']} · {preset['name']}")
            for side, label in (("positive", "正向"), ("negative", "负向")):
                if preset[side]:
                    lines.append(f"{label}：{preset[side]}")
        if not self.presets:
            lines.append("无")
        return "\n".join(lines)

    def roles(self):
        return [i for i in range(1, 7) if any(
            self.fields.get(f"角色{i}{p}") for p in ("正向","负向"))]

    def drawing(self):
        return Drawing(self.direction, self.fields.get("画面正向", ""), self.fields.get("画面负向", ""),
                       [(self.fields.get(f"角色{i}正向",""), self.fields.get(f"角色{i}负向","")) for i in self.roles()])

    def text(self, title, *, preview, markdown_title=None):
        lines = [title]
        heading = "## " + (markdown_title or markdown_text(title))
        items = []
        for key in ["画面正向","画面负向"] + [f"角色{i}{p}" for i in self.roles() for p in ("正向","负向")]:
            value = self.fields.get(key, "")
            if preview:
                value = " ".join(value.split())
                if not value:
                    continue
                if len(value) > 36:
                    value = value[:35] + "…"
            else:
                value = value or "（空）"
            lines.append(f"{key}：{value}")
            continuation = tag_markdown(value, indent="  ")
            label = key + "：" if preview else f"**{key}：** "
            items.append(f"- {label}{continuation}")
        if not items:
            return title, heading
        return "\n".join(lines), heading + "\n\n" + "\n".join(items)

    def panel(self, display_name, *, mention_id=None, preview=True, page=1, edited_role=None):
        def edit(label):
            command = "负面" if label == "画面负向" else label
            return label.removeprefix("画面"), f"/画图 {command} {self.fields.get(label, '')}"
        first = [edit("画面正向"), edit("画面负向"), ("预设", "/预设")]
        roles = self.roles()
        vacant = next((i for i in range(1, 7) if i not in roles), None)
        if vacant is not None:
            first.append(("添加角色", f"/画图 角色{vacant}正向 "))
        if edited_role in roles:
            page = 1 + roles.index(edited_role) // 3
        start = 3 if page == 2 and len(roles) > 3 else 0
        rows = [first]
        for i in roles[start:start+3]:
            rows.append([edit(f"角色{i}正向"), edit(f"角色{i}负向"), ("删除", f"/删除角色 {i}")])
        target = "横图" if self.direction == "竖图" else "竖图"
        rows.append([(target, "/画图 " + target),
                     ("出图", "/出图 参考模式：角色"), ("清空", "/清空草稿")])
        if len(roles) > 3:
            rows[-1].append(("上一页", "/草稿 1") if start else ("下一页", "/草稿 2"))
        suffix = f"的草稿：{self.direction}"
        title = (display_name or "你") + suffix
        md_title = None
        if not display_name and mention_id:
            md_title = f'<qqbot-at-user id="{escape(str(mention_id), quote=True)}" />' + suffix
        return (*self.text(title, preview=preview, markdown_title=md_title), rows)

def prompt_buttons(code):
    return [("查看提示词", f"/查看提示词 {code}"), ("覆盖草稿", f"/覆盖草稿 {code}")]


def button_payload(rows):
    return {"content": {"rows": [{"buttons": [
        {"id": f"draw_{i}_{j}", "render_data": {"label": label, "visited_label": label, "style": 1},
         "action": {"type": 2, "permission": {"type": 2}, "data": command,
                    "enter": command.startswith(("/查看提示词 ", "/导出全部图库 ")) or (command.startswith("/预设") and label not in ("新建预设", "编辑预设"))
                    or label in ("重下本包", "下一包", "删除", "按原设置重画", "用我的预设重画", "查看提示词", "覆盖草稿", "上一页", "下一页"), "unsupport_tips": "请发送对应指令"}}
        for j, (label, command) in enumerate(row)]} for i, row in enumerate(rows)]}}
