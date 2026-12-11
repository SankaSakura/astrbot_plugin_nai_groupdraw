"""Configuration and identity transitions for private studios and the single operator."""
import json
import re
import secrets

from .bindings import Binding
from .drafts import GroupMember
from .menu import identifiers


def operator(config):
    ids = identifiers(config.get("global_admins"))
    return next(iter(ids)) if len(ids)==1 else None


class Accounts:
    def __init__(self, drafts):
        self.tx = drafts.transaction
        with self.tx() as db:
            db.execute("CREATE TABLE IF NOT EXISTS studio (platform TEXT, dm TEXT, status TEXT, revision TEXT, PRIMARY KEY(platform,dm))")
            db.execute("CREATE TABLE IF NOT EXISTS history_clear (token TEXT PRIMARY KEY, platform TEXT, dm TEXT, ids TEXT, expires INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS cleared_recipe (id TEXT, scope TEXT, owner TEXT, private INTEGER)")

    def status(self, platform, dm, config):
        with self.tx() as db:
            row = db.execute("SELECT status,revision FROM studio WHERE platform=? AND dm=?", (platform,dm)).fetchone()
        if dm and dm==operator(config):
            return "on","operator"
        return row or ("off","")

    def grant(self, platform, dm, enable, bindings):
        old = bindings.get(platform,dm)
        status = ("pending" if old else "on") if enable else "off"
        with self.tx() as db:
            db.execute("INSERT OR REPLACE INTO studio VALUES (?,?,?,?)",(platform,dm,status,secrets.token_hex(8)))
        if enable and old:
            return "已授权。请对方私聊发送 /开通画室，核对原绑定群后确认切换。"
        return "已开通个人画室。" if enable else "已冻结个人画室，原有数据保留。"

    def studio(self, platform, dm, config):
        status,revision = self.status(platform,dm,config)
        if status=="on":
            return Binding(GroupMember(platform,"studio",dm,dm,True,True),0,revision)

    def activate(self, platform, dm, config, bindings, confirmation, receipt):
        status,_ = self.status(platform,dm,config)
        if status=="off":
            raise ValueError("尚未获准使用独立画室。")
        old = bindings.get(platform,dm)
        if old and confirmation != "确认 "+old.revision:
            return (f"原绑定群标识 {old.owner.group}。可先用 /导出图库 领取旧图。旧图仍归原群。"
                    f"确认切换请发送 /开通画室 确认 {old.revision}")
        with self.tx() as db:
            bindings.once(db,receipt)
            if old and not db.execute("DELETE FROM dm_binding WHERE platform=? AND dm=? AND revision=?",(platform,dm,old.revision)).rowcount:
                raise ValueError("绑定已经变化，请重新确认。")
            db.execute("DELETE FROM dm_pair WHERE platform=? AND dm=?", (platform,dm))
            db.execute("INSERT OR REPLACE INTO studio VALUES (?,?,?,?)",(platform,dm,"on",secrets.token_hex(8)))
        return "已启用独立个人画室，旧图归属保留。"

    def manage(self, platform, body, config, bindings):
        args = body.split()
        groups = config.get("groups",[])
        if not args:
            lines = [f"{g.get('nickname') or '未命名'} {g['group_id']}　上限 {g.get('limit') or '默认'}" for g in groups]
            return "\n".join(lines+["/群管理 添加 群标识 上限或默认 群备注（可省略）",
                                    "/群管理 额度 群标识 上限或默认","/群管理 备注 群标识 新备注",
                                    "/群管理 授权 私聊用户标识","/群管理 撤销 私聊用户标识"])
        if len(args)==2 and args[0] in ("授权","撤销"):
            if args[1]==operator(config):
                raise ValueError("总管理员默认拥有独立画室。")
            return self.grant(platform,args[1],args[0]=="授权",bindings)
        if len(args)<3 or args[0] not in ("添加","额度","备注"):
            raise ValueError("发送 /群管理 查看用法。")
        action,group,value = args[:3]
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}",group):
            raise ValueError("请填写群内 /标识 提供的群标识。")
        updated = [dict(g) for g in groups]
        matches = [g for g in updated if g.get("group_id")==group]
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
            if value!="默认" and not re.fullmatch(r"\d{1,8}",value,re.ASCII):
                raise ValueError("额度请填非负整数或「默认」。")
            g["limit"] = "" if value=="默认" else value
        config["groups"] = updated
        try:
            config.save_config()
        except Exception:
            config["groups"] = groups
            raise ValueError("保存群配置失败。")
        return f"已保存「{g.get('nickname') or group}」 {group}，24 小时上限 {previous} → {g['limit'] or '默认'}。"

    def history(self, platform, dm, body, now):
        with self.tx() as db:
            db.execute("DELETE FROM history_clear WHERE expires<=?",(now,))
            if not body:
                ids = [r[0] for r in db.execute("SELECT id FROM recipe")]
                token = secrets.token_hex(6)
                db.execute("INSERT INTO history_clear VALUES (?,?,?,?,?)",(token,platform,dm,json.dumps(ids),now+300))
                return f"将清除 {len(ids)} 条重画记录。五分钟内发送 /清空全部重画记录 确认 {token}"
            row = db.execute("SELECT ids FROM history_clear WHERE token=? AND platform=? AND dm=?",
                             (body.removeprefix("确认 "),platform,dm)).fetchone()
            if not body.startswith("确认 ") or not row:
                raise ValueError("确认已失效。")
            count = 0
            for ident in json.loads(row[0]):
                db.execute("INSERT INTO cleared_recipe SELECT id,group_scope,owner,private FROM recipe WHERE id=?",(ident,))
                count += db.execute("DELETE FROM recipe WHERE id=?",(ident,)).rowcount
            db.execute("DELETE FROM history_clear WHERE token=?",(body[3:],))
        return f"已清除 {count} 条重画记录。"

