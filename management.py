"""Configuration and identity transitions for private studios and the single operator."""
import json
import re
import secrets
import time

from .bindings import Binding
from .drafts import GroupMember
from .menu import identifiers
from .quota import matching_groups, studio_entries


def operator(config):
    ids = identifiers(config.get("global_admins"))
    return next(iter(ids)) if len(ids)==1 else None


def studio_entry(platform, dm):
    return {"__template_key": "studio", "user_id": dm, "platform": platform, "nickname": "", "limit": ""}


def configured_cap(value):
    if value == "默认":
        return ""
    if not re.fullmatch(r"[0-9]{1,8}", value):
        raise ValueError("额度请填非负整数或「默认」。")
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
            return "已授权。请对方私聊发送 /开通画室，立即解除原绑定并切换。"
        return "已开通个人画室。" if enable else "已冻结个人画室，原有数据保留。"

    def studio(self, platform, dm, config):
        status,revision = self.status(platform,dm,config)
        if status=="on":
            return Binding(GroupMember(platform,"studio",dm,dm,True,True),0,revision)

    def activate(self, platform, dm, config, bindings, receipt):
        with self.tx() as db:
            status, _ = self.state(db, platform, dm, config)
            if status not in ("pending", "on"):
                raise ValueError("尚未获准使用独立画室。")
            bindings.once(db,receipt)
            db.execute("DELETE FROM dm_binding WHERE platform=? AND dm=?", (platform,dm))
            if status == "pending":
                db.execute("UPDATE studio SET status='on',revision=? WHERE platform=? AND dm=?",
                           (secrets.token_hex(8), platform, dm))
        return "已启用独立个人画室，原群绑定已解除，旧图仍归原群。"

    def manage(self, platform, body, config):
        args = body.split()
        groups = config.get("groups",[])
        if not args:
            lines = [f"{g.get('nickname') or '未命名'} {g['group_id']}　上限 {g.get('limit') or '默认'}" for g in groups
                     if isinstance(g, dict) and g.get("__template_key", "group") == "group" and g.get("group_id")]
            for entry in studio_entries(groups, platform):
                cap = str(entry.get("limit", "")).strip() or "默认"
                lines.append(f"个人画室　{entry['user_id'].strip()}　{entry.get('nickname') or ''}　上限 {cap}")
            return "\n".join(lines+["/群管理 添加 群标识 上限或默认 群备注（可省略）",
                                    "/群管理 额度 群标识 上限或默认","/群管理 备注 群标识 新备注",
                                    "/群管理 授权 私聊用户标识","/群管理 撤销 私聊用户标识",
                                    "/群管理 个人额度 私聊用户标识 上限或默认"])
        if len(args)==2 and args[0] in ("授权","撤销"):
            if args[1]==operator(config):
                raise ValueError("总管理员默认拥有独立画室。")
            return self.grant(platform,args[1],args[0]=="授权",config)
        if args[0] == "个人额度":
            if len(args) != 3:
                raise ValueError("用法：/群管理 个人额度 私聊用户标识 上限或默认")
            dm, value = args[1:]
            updated = [dict(entry) if isinstance(entry, dict) else entry for entry in groups]
            matches = studio_entries(updated, platform, dm)
            if not matches:
                if dm == operator(config):
                    raise ValueError("总管理员默认使用个人画室默认上限。如需单独设限，请在 WebUI 添加本人的个人画室条目。")
                raise ValueError("此人尚未加入个人画室白名单，请先授权。")
            if len(matches) > 1:
                raise ValueError("此人有多条适用的画室配置，请在 WebUI 中只保留一条。")
            matches[0]["limit"] = configured_cap(value)
            save_entries(config, updated)
            return f"已保存 {dm} 的个人画室上限：{value}。"
        if len(args)<3 or args[0] not in ("添加","额度","备注"):
            raise ValueError("发送 /群管理 查看用法。")
        action,group,value = args[:3]
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}",group):
            raise ValueError("请填写群内 /标识 提供的群标识。")
        updated = [dict(g) if isinstance(g, dict) else g for g in groups]
        matches = matching_groups({"groups": updated}, group)
        if action=="添加" and not matches:
            g = {"__template_key":"group","group_id":group,"nickname":" ".join(args[3:]),"limit":"","gallery_admins":""}
            updated.append(g)
        elif action!="添加" and len(matches)==1:
            g = matches[0]
        else:
            raise ValueError("请核对群标识，确保该群只有一条配置。")
        previous = g.get("limit") or "默认"
        if action=="备注":
            g["nickname"] = " ".join(args[2:])[:80]
        else:
            g["limit"] = configured_cap(value)
        save_entries(config, updated)
        return f"已保存「{g.get('nickname') or group}」 {group}，24 小时上限 {previous} → {g['limit'] or '默认'}。"

    def history(self, platform, dm, body, now):
        with self.tx() as db:
            db.execute("DELETE FROM history_clear WHERE expires<=?",(now,))
            if not body:
                ids = [r[0] for r in db.execute("SELECT id FROM recipe")]
                token = secrets.token_hex(6)
                db.execute("INSERT INTO history_clear VALUES (?,?,?,?,?)",(token,platform,dm,json.dumps(ids),now+300))
                return f"将清除 {len(ids)} 条提示词和重画记录。五分钟内发送 /清空全部记录 确认 {token}"
            row = db.execute("SELECT ids FROM history_clear WHERE token=? AND platform=? AND dm=?",
                             (body.removeprefix("确认 "),platform,dm)).fetchone()
            if not body.startswith("确认 ") or not row:
                raise ValueError("确认已失效。")
            count = 0
            for ident in json.loads(row[0]):
                db.execute("INSERT INTO cleared_recipe SELECT id,group_scope,owner,private FROM recipe WHERE id=?",(ident,))
                count += db.execute("DELETE FROM recipe WHERE id=?",(ident,)).rowcount
            db.execute("DELETE FROM history_clear WHERE token=?",(body[3:],))
        return f"已清除 {count} 条提示词和重画记录。"

