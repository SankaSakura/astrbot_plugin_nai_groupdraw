import re
from dataclasses import dataclass, field
from html import escape

from .admin_menu import NAVIGATION, PREFILL_USAGE
from .drawing import DIRECTIONS, Drawing

ENTRY = r"^[/／]?(额度|取消排队|管理|画室管理|服务器状态|图库统计|群管理|开通画室|导出全部图库|清空全部图片|清空全部记录|领取备份|领取管理备份|公布领取|取消清理|备份收齐|个人取消清理|管理取消清理|复制提示词|标识|绑定群|当前绑定|解绑群|导出私聊图库|清空个人图库|图库权限|预设|画图|草稿|出图|测试引用|清空个人记录|原设置重画|我的预设重画|再出一张|再来一张|查看提示词|覆盖草稿|删除角色|清空群聊图库|导出图库|清空群聊记录|清空草稿|清空|取消画图)(?=\s|$)"
LABEL = r"(画面正向|画面负向|画面|正向|正面|负面|负向|反向|角色([1-6])(正向|正面|负面|负向|反向)?)"
FIELD = re.compile(LABEL + r"(?:[：:]\s*|\s+|$)([\s\S]*)")
MULTILINE_EDIT = re.compile(LABEL + r"[ \t]+")
HELP_GROUPS = {
    "绘图": [
        ("/画图", "编辑草稿"),
        ("/预设", "选择或编辑预设"),
        ("/出图", "用草稿生成 NAI 图片，可附图或回复图片"),
        ("/再来一张", "按上次的 NAI 设置重画"),
        ("/清空草稿", "清空当前草稿，保留历史记录"),
    ],
    "DeepSeek": [
        ("/ds提问 问题", "可附图或回复消息"),
        ("/ds整理 要求", "调整草稿或预设"),
        ("/ds出图 描述", "生成提示词并用 NAI 出图"),
    ],
    "常用操作": [
        ("/额度", "查看近 24 小时的用量和剩余名额"),
        ("/取消排队", "取消当前会话中自己的等待任务"),
        ("/导出图库", "私聊导出本人原图，群管理员可导出群聊原图"),
        ("/绑定群", "在群内绑定或续期，私聊有效期 48 小时"),
        ("/标识", "查看群标识或私聊标识"),
        ("/管理", "总管理员私聊使用"),
        ("/帮助", "查看常用指令"),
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
        text, _ = self.text(f"草稿提示词 · {self.direction}", preview=False)
        if not self.presets:
            return text
        lines = [text, "", "出图预设"]
        for preset in self.presets:
            lines.append(f"{preset['key']} · {preset['name']}")
            for side, label in (("positive", "正向"), ("negative", "负向")):
                if preset[side]:
                    lines.append(f"{label}：{preset[side]}")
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
        suffix = f"的草稿 · {self.direction}"
        title = (display_name or "你") + suffix
        md_title = None
        if not display_name and mention_id:
            md_title = f'<qqbot-at-user id="{escape(str(mention_id), quote=True)}" />' + suffix
        return (*self.text(title, preview=preview, markdown_title=md_title), rows)

def plain_commands(rows):
    """Show command arguments when QQ buttons are unavailable."""
    commands = []
    for row in rows:
        for _, command in row:
            if len(rows) > 1 and command.startswith(("/预设 启用 ", "/预设 停用 ", "/预设 详情 ")):
                command = command.rsplit(" ", 1)[0] + " 编号"
            command = PREFILL_USAGE.get(command, command)
            if command not in commands:
                commands.append(command)
    return "\n".join(commands)


def prompt_buttons(code):
    return [("查看提示词", f"/查看提示词 {code}"), ("覆盖草稿", f"/覆盖草稿 {code}")]


def _send_on_tap(label, command):
    if command in NAVIGATION or command in ("/额度", "/取消排队", "/导出图库 全部", "/导出私聊图库"):
        return True
    if command.startswith("/取消排队 ") and len(command.split()) == 2:
        return True
    if command.startswith(("/查看提示词 ", "/导出全部图库 ")):
        return True
    if command.startswith("/预设") and label not in ("新建预设", "编辑预设"):
        return True
    return label in ("重下本包", "下一包", "删除", "按原设置重画", "用我的预设重画",
                     "查看提示词", "覆盖草稿", "上一页", "下一页")


def button_payload(rows):
    return {"content": {"rows": [{"buttons": [
        {"id": f"draw_{i}_{j}", "render_data": {"label": label, "visited_label": label, "style": 1},
         "action": {"type": 2, "permission": {"type": 2}, "data": command,
                    "enter": _send_on_tap(label, command), "unsupport_tips": "请发送对应指令"}}
        for j, (label, command) in enumerate(row)]} for i, row in enumerate(rows)]}}
