"""Group preset catalog, member selections, and QQ commands."""
import json
import re
from dataclasses import asdict, dataclass, replace

from .menu import markdown_text, tag_markdown


@dataclass(frozen=True)
class Preset:
    key: str
    name: str
    positive: str
    negative: str


HEAVY = ("lowres, artistic error, film grain, scan artifacts, worst quality, bad quality, jpeg artifacts, "
         "very displeasing, chromatic aberration, dithering, halftone, screentone, multiple views, logo, "
         "too many watermarks, negative space, blank page")
OFFICIAL = {p.key: p for p in (
    Preset("N1", "正向轻量", "very aesthetic, amazing quality, no text,", ""),
    Preset("N2", "正向标准", "very aesthetic, masterpiece, no text,", ""),
    Preset("N3", "反向轻量", "", "lowres, bad hands, bad anatomy, artistic error, sepia, white haze, "
           "worst quality, very displeasing, jpeg artifacts, 0::ai-generated::,"),
    Preset("N4", "反向重度", "", HEAVY + ","),
    Preset("N5", "人物向", "", HEAVY + ", @_@, mismatched pupils, glowing eyes, bad anatomy,"),
    Preset("N6", "兽人向", "", "{worst quality}, distracting watermark, unfinished, bad quality, {widescreen}, "
           "upscale, {sequence}, {{grandfathered content}}, blurred foreground, chromatic aberration, sketch, "
           "everyone, [sketch background], simple, [flat colors], ych (character), outline, multiple scenes, "
           "[[horror (theme)]], comic,"),
)}


def parse_fields(lines):
    fields = {}
    current = None
    for line in lines:
        match = re.match(r"^\s*(昵称|名称|(?:画面)?正向|(?:画面)?[负反]向)\s*[:：](.*)$", line)
        if match:
            label, value = match.groups()
            current = "name" if label in ("昵称", "名称") else ("positive" if "正" in label else "negative")
            if current in fields:
                raise ValueError(f"「{label}」重复，请合并后重发。")
            fields[current] = value
        elif current in ("positive", "negative"):
            fields[current] += "\n" + line
        elif line.strip():
            raise ValueError("请另起一行填写「正向：提示词」或「反向：提示词」。")
    return {k: v.strip() for k, v in fields.items()}


class Presets:
    def __init__(self, transaction):
        self.transaction = transaction
        with transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS preset_selection (owner TEXT PRIMARY KEY, keys TEXT NOT NULL)")
            columns = {row[1] for row in db.execute("PRAGMA table_info(group_preset)")}
            if "id" in columns:
                db.execute("ALTER TABLE group_preset RENAME TO group_preset_before_local_numbers")
            db.execute("CREATE TABLE IF NOT EXISTS group_preset (scope TEXT NOT NULL, local_no INTEGER NOT NULL "
                       "CHECK(local_no > 0), name TEXT NOT NULL, positive TEXT NOT NULL, negative TEXT NOT NULL, "
                       "PRIMARY KEY(scope,local_no), UNIQUE(scope,name))")
            if "id" in columns:
                self.migrate_numbers(db, assigned="local_no" in columns)
                db.execute("DROP TABLE group_preset_before_local_numbers")
            # Issued P numbers remain visible on old QQ cards after deletion.
            # Seed existing scopes once and never roll their counters back.
            db.execute("CREATE TABLE IF NOT EXISTS group_preset_sequence ("
                       "scope TEXT PRIMARY KEY, last_no INTEGER NOT NULL CHECK(last_no > 0))")
            db.execute("INSERT INTO group_preset_sequence(scope,last_no) "
                       "SELECT scope,MAX(local_no) FROM group_preset GROUP BY scope "
                       "ON CONFLICT(scope) DO UPDATE SET last_no=excluded.last_no "
                       "WHERE excluded.last_no>group_preset_sequence.last_no")

    @staticmethod
    def migrate_numbers(db, *, assigned):
        # Both the catalog and every member's selection are changed under BEGIN IMMEDIATE.
        numbering = "local_no,legacy_no" if assigned else "NULL,id"
        rows = db.execute(f"SELECT scope,name,positive,negative,{numbering} "
                          "FROM group_preset_before_local_numbers ORDER BY scope,id")
        old_keys = {}
        for scope, name, pos, neg, number, old in rows:
            mapping = old_keys.setdefault(scope, {})
            if not assigned:
                number = len(mapping) + 1
            db.execute("INSERT INTO group_preset(scope,local_no,name,positive,negative) VALUES (?,?,?,?,?)",
                       (scope, number, name, pos, neg))
            if old is not None:
                mapping[f"G{old}"] = f"P{number}"

        for owner, encoded in db.execute("SELECT owner,keys FROM preset_selection").fetchall():
            keys = json.loads(encoded)
            if not any(k.startswith("G") for k in keys):
                continue
            platform, bot, group, _ = json.loads(owner)
            scope = json.dumps([platform, bot, group], ensure_ascii=False)
            mapping = old_keys.get(scope, {})
            if any(k.startswith("G") and k not in mapping for k in keys):
                raise ValueError("旧预设开关与群目录不一致，迁移已回滚。")
            converted = [mapping.get(k, k) for k in keys]
            db.execute("UPDATE preset_selection SET keys=? WHERE owner=?", (json.dumps(converted), owner))

    @staticmethod
    def catalog(db, member):
        presets = dict(OFFICIAL)
        for number, name, pos, neg in db.execute(
                "SELECT local_no,name,positive,negative FROM group_preset WHERE scope=? ORDER BY local_no",
                (member.group_scope,)):
            key = f"P{number}"
            presets[key] = Preset(key, name, pos, neg)
        return presets

    @staticmethod
    def selection(db, member):
        row = db.execute("SELECT keys FROM preset_selection WHERE owner=?", (member.draft_key,)).fetchone()
        return json.loads(row[0]) if row else []

    def snapshot(self, member):
        with self.transaction() as db:
            catalog = self.catalog(db, member)
            keys = self.selection(db, member)
            return [asdict(catalog[key]) for key in keys]

    def command(self, member, body):
        lines = body.splitlines() or [""]
        verb, *rest = lines[0].split(maxsplit=1) or [""]
        arg = rest[0].strip() if rest else ""
        with self.transaction() as db:
            catalog = self.catalog(db, member)
            selected = self.selection(db, member)
            page = 1
            notice = ""
            if not arg and (verb == "详情" or (verb == "删除" and member.studio)):
                raise ValueError(f"用法：/预设 {verb} 编号")
            if verb=="删除" and member.studio:
                preset = self.lookup(catalog,arg)
                if preset.key in OFFICIAL:
                    raise ValueError("官方预设不能删除，请选择自建预设。")
                self.update_selection(db,member,selected,"停用",[preset.key])
                db.execute("DELETE FROM group_preset WHERE scope=? AND local_no=?",(member.group_scope,preset.key[1:]))
                return self.panel(self.catalog(db,member),self.selection(db,member),1,
                                  studio=True, notice=f"已删除预设 {preset.key}「{preset.name}」。")
            if verb in ("新建", "修改"):
                if member.bound_private:
                    raise ValueError(f"请在绑定群中发送 /预设 {verb}。")
                if verb == "修改" and not arg:
                    raise ValueError("用法：/预设 修改 编号\n正向：新提示词")
                changes = parse_fields(lines[1:])
                preset = self.save_group_preset(db, member, catalog, arg if verb == "修改" else None, arg, changes)
                return self.detail(preset, selected, verb=verb if preset != catalog.get(preset.key) else "")
            if len(lines) > 1:
                raise ValueError("每次只能发送一条预设指令，请分开发送。")
            if verb == "详情":
                return self.detail(self.lookup(catalog, arg), selected, private=member.bound_private)
            if verb in ("启用", "停用", "全关"):
                keys = [self.lookup(catalog, k).key for k in re.split(r"[\s,，]+", arg) if k]
                if (verb == "全关" and keys) or (verb != "全关" and not keys):
                    raise ValueError("用法：/预设 全关" if verb == "全关" else f"用法：/预设 {verb} 编号")
                selected = self.update_selection(db, member, selected, verb, keys)
                notice = f"已{verb}预设 " + "、".join(dict.fromkeys(keys)) + "。" if keys else "已停用全部预设。"
                if keys:
                    page = list(catalog).index(keys[-1]) // 4 + 1
            elif verb:
                if arg or not re.fullmatch(r"[1-9][0-9]{0,8}", verb):
                    if verb == "删除":
                        raise ValueError("仅可在个人画室删除自建预设。")
                    raise ValueError("预设指令无效，请发送 /预设 查看列表。")
                page = int(verb)
            return self.panel(catalog, selected, page, private=member.bound_private,
                              studio=member.studio, notice=notice)

    @staticmethod
    def save_group_preset(db, member, catalog, key, name, changes):
        if member.bound_private:
            raise ValueError("请在绑定群中编辑共享预设。")
        if key is None:
            preset = Preset("", name, "", "")
        else:
            preset = Presets.lookup(catalog, key)
            if preset.key in OFFICIAL:
                raise ValueError("官方预设只读，请复制提示词后新建预设。")
        preset = replace(preset, **changes)
        if not preset.name or not (preset.positive or preset.negative):
            if key is None:
                raise ValueError("用法：/预设 新建 昵称\n正向：提示词\n反向：提示词\n正向、反向至少填一项。")
            raise ValueError("请填写昵称，正向、反向提示词至少填一项。")
        if any(p.name == preset.name and p.key != preset.key for p in catalog.values()):
            raise ValueError("预设名称已存在，请换个名称。")
        if preset.key:
            db.execute("UPDATE group_preset SET name=?,positive=?,negative=? WHERE scope=? AND local_no=?",
                       (preset.name, preset.positive, preset.negative, member.group_scope, preset.key[1:]))
        else:
            # Manual and DS creation share this transaction with the preset insert.
            db.execute("INSERT INTO group_preset_sequence(scope,last_no) VALUES (?,1) "
                       "ON CONFLICT(scope) DO UPDATE SET last_no=last_no+1", (member.group_scope,))
            number, = db.execute("SELECT last_no FROM group_preset_sequence WHERE scope=?",
                                 (member.group_scope,)).fetchone()
            db.execute("INSERT INTO group_preset(scope,local_no,name,positive,negative) VALUES (?,?,?,?,?)",
                       (member.group_scope, number, preset.name, preset.positive, preset.negative))
            preset = replace(preset, key=f"P{number}")
        return preset

    @staticmethod
    def update_selection(db, member, selected, verb, keys):
        if verb == "启用":
            selected = list(dict.fromkeys(selected + keys))
        elif verb == "停用":
            selected = [key for key in selected if key not in keys]
        elif verb == "全关":
            selected = []
        else:
            raise ValueError("预设操作无效，请发送 /预设 查看列表。")
        db.execute("INSERT OR REPLACE INTO preset_selection VALUES (?,?)",
                   (member.draft_key, json.dumps(selected)))
        return selected

    @staticmethod
    def lookup(catalog, key):
        preset = catalog.get(key.upper())
        if not preset:
            raise ValueError("未找到该预设，请发送 /预设 核对编号。")
        return preset

    @staticmethod
    def detail(preset, selected, private=False, verb=""):
        enabled = preset.key in selected
        action = "停用" if enabled else "启用"
        title = (f"已{verb}预设 {preset.key}「{preset.name}」。" if verb else f"{preset.key} · {preset.name}")
        status = "已启用" if enabled else "未启用"
        plain = [title]
        md = [markdown_text(title)]
        for label, value in (("正向", preset.positive), ("反向", preset.negative)):
            plain.append(label + "：" + (value or "（空）"))
            md.append(label + "：" + (tag_markdown(value) if value else "（空）"))
        row = [(action, f"/预设 {action} {preset.key}"), ("预设列表", "/预设")]
        if preset.key not in OFFICIAL and not private:
            row.append(("编辑预设", f"/预设 修改 {preset.key}\n昵称：{preset.name}\n"
                        f"正向：{preset.positive}\n反向：{preset.negative}"))
        return "\n".join(plain + [status]), "\n\n".join(md + [status]), [row]

    @staticmethod
    def panel(catalog, selected, page, private=False, *, studio=False, notice=""):
        total = (len(catalog) + 3) // 4
        if page > total:
            raise ValueError(f"预设共 {total} 页，请发送 /预设 页码 查看。")
        title = "画室预设" if studio else "本群预设"
        lines = [notice] if notice else []
        lines.append(f"{title} · {page}/{total}")
        lines.append("启用顺序：" + " → ".join(selected) if selected else "未启用预设")
        rows = []
        for p in list(catalog.values())[(page-1)*4:page*4]:
            action = "停用" if p.key in selected else "启用"
            source = "官方" if p.key in OFFICIAL else "自建" if studio else "共享"
            lines.append(f"{p.key} · {p.name}（{source}）")
            rows.append([(action + " " + p.key, f"/预设 {action} {p.key}"),
                         ("详情 " + p.key, f"/预设 详情 {p.key}")])
        nav = [("新建预设", "/预设 新建 我的画风\n正向：\n反向："), ("全关", "/预设 全关")]
        if private:
            nav = nav[1:]
        if page > 1:
            nav.append(("上一页", f"/预设 {page-1}"))
        if page < total:
            nav.append(("下一页", f"/预设 {page+1}"))
        rows.append(nav)
        text = "\n".join(lines)
        return text, markdown_text(text), rows
