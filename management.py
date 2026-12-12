"""Configuration and identity transitions for private studios and the single operator."""
import json
import re
import secrets
import time

from .admin_menu import GROUP_USAGE, STUDIO_USAGE
from .bindings import Binding
from .drafts import GroupMember
from .menu import identifiers
from .quota import matching_groups, studio_entries


def operator(config):
    ids = identifiers(config.get("global_admins"))
    return next(iter(ids)) if len(ids)==1 else None


def studio_entry(platform, dm):
    return {"__template_key": "studio", "user_id": dm, "platform": platform, "nickname": "",
            "limit": ""}


def display_cap(entry):
    return str(entry.get("limit", "")).strip() or "默认"


def cap_summary(entry):
    return f"NAI 上限 {display_cap(entry)}"


def studio_list(config, platform) -> str:
    """List configured studios for this bot, without mixing in group grants."""
    entries = studio_entries(config.get("groups", []), platform)
    lines = [f"个人画室 · {len(entries)} 个（近 24 小时）"]
    for entry in entries:
        name = entry.get("nickname") or "未命名"
        lines.append(f"{name} {entry['user_id'].strip()}　{cap_summary(entry)}")
    lines.extend(["", "发送 /画室管理 调整额度或授权。"])
    return "\n".join(lines)


def configured_cap(value):
    if value == "默认":
        return ""
    if not re.fullmatch(r"[0-9]{1,8}", value):
        raise ValueError("额度格式有误，请填 1 至 8 位非负整数或「默认」。")
    return value


def save_entries(config, entries):
    previous = config.get("groups", [])
    config["groups"] = entries
    try:
        config.save_config()
    except Exception as exc:
        config["groups"] = previous
        raise ValueError("绘图白名单保存失败，请重试。") from exc


class Accounts:
    def __init__(self, drafts, config):
        self.config = config
        self.tx = drafts.transaction
        with self.tx() as db:
            db.execute("CREATE TABLE IF NOT EXISTS studio (platform TEXT, dm TEXT, status TEXT, revision TEXT, PRIMARY KEY(platform,dm))")
            db.execute("CREATE TABLE IF NOT EXISTS history_clear (token TEXT PRIMARY KEY, platform TEXT, dm TEXT, ids TEXT, expires INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS cleared_recipe (id TEXT, scope TEXT, owner TEXT, private INTEGER)")

            # Before v1.23 SQLite held both permission and activation state.
            # Import those permissions only once so UI removals stay revoked.
            db.execute("CREATE TABLE IF NOT EXISTS studio_migration (version INTEGER PRIMARY KEY)")
            if not db.execute("SELECT 1 FROM studio_migration WHERE version=1").fetchone():
                entries = list(config.get("groups", []))
                for platform, dm in db.execute("SELECT platform,dm FROM studio WHERE status IN ('on','pending')"):
                    if dm != operator(config) and not studio_entries(entries, platform, dm):
                        entries.append(studio_entry(platform, dm))
                if entries != config.get("groups", []):
                    save_entries(config, entries)
                db.execute("INSERT INTO studio_migration VALUES (1)")
            for platform, dm in db.execute("SELECT platform,dm FROM studio").fetchall():
                self.state(db, platform, dm, config)

    def state(self, db, platform, dm, config):
        if not dm or not platform:
            return "off", ""
        if dm == operator(config):
            return "on", "operator"
        row = db.execute("SELECT status,revision FROM studio WHERE platform=? AND dm=?", (platform, dm)).fetchone()
        if studio_entries(config.get("groups", []), platform, dm):
            if row and row[0] in ("pending", "on"):
                return row
            bound = db.execute("SELECT 1 FROM dm_binding WHERE platform=? AND dm=? AND expires>?",
                               (platform, dm, time.time())).fetchone()
            status = "pending" if bound else "on"
        else:
            if not row or row[0] == "off":
                return "off", ""
            status = "off"
        revision = secrets.token_hex(8)
        db.execute("INSERT OR REPLACE INTO studio VALUES (?,?,?,?)", (platform, dm, status, revision))
        return status, revision

    def independent(self, db, platform, dm):
        return self.state(db, platform, dm, self.config)[0] == "on"

    def status(self, platform, dm, config):
        with self.tx() as db:
            return self.state(db, platform, dm, config)

    def grant(self, platform, dm, enable, config):
        entries = config.get("groups", [])
        matches = studio_entries(entries, platform, dm)
        if enable and not matches:
            save_entries(config, [*entries, studio_entry(platform, dm)])
        elif not enable and matches:
            save_entries(config, [entry for entry in entries if entry not in matches])
        status, _ = self.status(platform, dm, config)
        if status == "pending":
            return "已授权。请对方在私聊中发送 /开通画室，切换后将解除原群绑定。"
        return "已开通个人画室。" if enable else "已冻结个人画室，原数据已保留。"

    def studio(self, platform, dm, config):
        status,revision = self.status(platform,dm,config)
        if status=="on":
            return Binding(GroupMember.personal_studio(platform, dm),0,revision)

    def activate(self, platform, dm, config, bindings, receipt):
        with self.tx() as db:
            status, _ = self.state(db, platform, dm, config)
            if status not in ("pending", "on"):
                raise ValueError("个人画室未授权，请联系总管理员。")
            bindings.once(db,receipt)
            db.execute("DELETE FROM dm_binding WHERE platform=? AND dm=?", (platform,dm))
            if status == "pending":
                db.execute("UPDATE studio SET status='on',revision=? WHERE platform=? AND dm=?",
                           (secrets.token_hex(8), platform, dm))
        return "已启用个人画室，原群绑定已解除。"

    def manage(self, platform, body, config):
        args = body.split()
        groups = config.get("groups",[])
        if not args:
            listed = [g for g in groups if isinstance(g, dict) and
                      g.get("__template_key", "group") == "group" and g.get("group_id")]
            lines = [f"白名单群 · {len(listed)} 个（近 24 小时）"]
            for entry in listed:
                name = entry.get("nickname") or "未命名"
                lines.append(f"{name} {entry['group_id']}　{cap_summary(entry)}")
            lines.extend(["", "NAI 上限填 0 暂停，填「默认」恢复默认上限。"])
            return "\n".join(lines)
        if len(args)==2 and args[0] in ("授权","撤销"):
            if args[1]==operator(config):
                raise ValueError("总管理员的个人画室无需授权，也无法撤销。")
            return self.grant(platform,args[1],args[0]=="授权",config)
        action = args[0].upper()
        if action in ("授权", "撤销"):
            raise ValueError(f"用法：{STUDIO_USAGE[action]}")
        if action == "个人额度":
            if len(args) != 3:
                raise ValueError(f"用法：{STUDIO_USAGE['额度']}")
            dm, value = args[1:]
            updated = [dict(entry) if isinstance(entry, dict) else entry for entry in groups]
            matches = studio_entries(updated, platform, dm)
            if not matches:
                if dm == operator(config):
                    raise ValueError("请先在 WebUI 中添加总管理员的个人画室。")
                raise ValueError(f"个人画室未授权，请先发送 /画室管理 授权 {dm}。")
            if len(matches) > 1:
                raise ValueError("个人画室配置重复，请在 WebUI 中只保留一条。")
            matches[0]["limit"] = configured_cap(value)
            save_entries(config, updated)
            return f"已将 {dm} 的画室 NAI 上限设为 {value}。"
        if len(args)<3 or action not in ("添加","额度","备注"):
            raise ValueError(f"用法：{GROUP_USAGE.get(action, '/群管理')}")
        group,value = args[1:3]
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}",group):
            raise ValueError("群标识有误，请在群内发送 /标识。")
        updated = [dict(g) if isinstance(g, dict) else g for g in groups]
        matches = matching_groups({"groups": updated}, group)
        if action=="添加" and not matches:
            g = {"__template_key":"group","group_id":group,"nickname":" ".join(args[3:]),
                 "limit":"","gallery_admins":""}
            updated.append(g)
        elif action!="添加" and len(matches)==1:
            g = matches[0]
        else:
            raise ValueError("本群未加入绘图白名单。" if not matches else
                             "本群已加入绘图白名单。" if len(matches) == 1 else
                             "本群配置重复，请在绘图白名单中只保留一条。")
        previous = display_cap(g)
        if action=="备注":
            g["nickname"] = " ".join(args[2:])[:80]
        else:
            g["limit"] = configured_cap(value)
        save_entries(config, updated)
        name = f"「{g.get('nickname') or group}」"
        return {
            "添加": f"已将{name}加入绘图白名单，{cap_summary(g)}。",
            "备注": f"已将群 {group} 的备注改为{name}。",
            "额度": f"已调整{name}的 NAI 上限，{previous} → {display_cap(g)}。",
        }[action]

    def history(self, platform, dm, body, now):
        with self.tx() as db:
            db.execute("DELETE FROM history_clear WHERE expires<=?",(now,))
            if not body:
                ids = [r[0] for r in db.execute("SELECT id FROM recipe")]
                token = secrets.token_hex(6)
                db.execute("INSERT INTO history_clear VALUES (?,?,?,?,?)",(token,platform,dm,json.dumps(ids),now+300))
                return f"将永久清除全部 {len(ids)} 条提示词和重画记录。请在 5 分钟内发送以下指令确认。\n/清空全部记录 确认 {token}"
            row = db.execute("SELECT ids FROM history_clear WHERE token=? AND platform=? AND dm=?",
                             (body.removeprefix("确认 "),platform,dm)).fetchone()
            if not body.startswith("确认 ") or not row:
                raise ValueError("确认已失效，请重新发送 /清空全部记录。")
            count = 0
            for ident in json.loads(row[0]):
                db.execute("INSERT INTO cleared_recipe SELECT id,group_scope,owner,private FROM recipe WHERE id=?",(ident,))
                count += db.execute("DELETE FROM recipe WHERE id=?",(ident,)).rowcount
            db.execute("DELETE FROM history_clear WHERE token=?",(body[3:],))
        return f"已清除 {count} 条提示词和重画记录。"

