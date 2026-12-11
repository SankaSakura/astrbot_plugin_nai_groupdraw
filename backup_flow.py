import asyncio
import os
import re
import secrets
import json
import time
from urllib.parse import quote

from .inventory import digest, display_name
from .management import operator
from .quota import matching_groups
from .menu import button_payload, identifiers, markdown_text
from .qq_gallery import field, qq_request, require_group_admin, send_archive


ARCHIVE_PART_BYTES = 32 * 1024**2
ARCHIVE_TITLES = {"all": "全部图库", "group": "本群图库", "mine": "私聊图库", "member": "个人图库"}


def part_end(entries, start):
    end, size = start, 0
    while end < len(entries) and (end == start or size + entries[end][2] <= ARCHIVE_PART_BYTES):
        size += entries[end][2]
        end += 1
    return end


def split_parts(entries):
    parts = []
    start = 0
    while start < len(entries):
        end = part_end(entries, start)
        parts.append(entries[start:end])
        start = end
    return parts


class BackupFlow:
    async def refresh_names(self, api, group, scope):
        if not api or not group:
            return
        members = self.inventory.members(scope)
        async def lookup(member):
            result = await qq_request(api,"GET",f"/v2/groups/{quote(group,safe='')}/members/{quote(member,safe='')}")
            if field(result,"member_openid") not in (None,member):
                return
            name = display_name(field(result,"card"),field(result,"nickname"),field(result,"nick"),field(result,"username"),exclude=(member,))
            if name:
                with self.drafts.transaction() as db:
                    db.execute("UPDATE gallery_member SET name=? WHERE scope=? AND member=?",(name,scope,member))
        async def refresh():
            for member,_ in members:
                try:
                    await lookup(member)
                except Exception:
                    continue
        try:
            await asyncio.wait_for(refresh(),timeout=4)
        except asyncio.TimeoutError:
            pass

    async def named_parts(self, api, rows, global_export=False):
        async def refresh():
            for scope in sorted({row[1] for row in rows}):
                await self.refresh_names(api, self.scope_group(scope), scope)
        try:
            await asyncio.wait_for(refresh(), timeout=4)
        except asyncio.TimeoutError:
            pass
        title, entries = self.inventory.filenames(rows, self.config, global_export=global_export)
        return title, split_parts(entries)

    async def send_part(self, event, dm, title, token, parts, number, authorize, command):
        api = getattr(getattr(event, "bot", None), "api", None)
        mid = event.message_obj.message_id
        if not api or not mid:
            raise ValueError("未取得 QQ 文件接口或消息标识。")
        filename = f"{title}-{token}-第{number}包-共{len(parts)}包.zip"
        authorize()
        with await asyncio.to_thread(self.inventory.pack, parts[number-1]) as output:
            authorize()
            try:
                await send_archive(api, event.get_group_id() or "", mid, output, os.fstat(output.fileno()).st_size,
                                   filename, dm=dm, authorize=authorize)
            except Exception as exc:
                authorize()
                raise ValueError(f"QQ 未确认第 {number} 包送达，原图仍在图库中。可重试 {command} {number}。") from exc

    async def part_notice(self, event, dm, number, total, command, *, extra=(), note=""):
        buttons = [("重下本包", f"{command} {number}")]
        if number < total:
            buttons.append(("下一包", f"{command} {number+1}"))
        if extra:
            buttons.extend(extra)
        text = f"已发送第 {number}/{total} 包。" + note
        await self.backup_notice(event, dm, text, [buttons])

    async def export_gallery(self, event, owner, dm, action, body, binding=None):
        global_export = action == "导出全部图库"
        scope = None if global_export else digest(owner.group_scope)
        who, private = None, None
        if global_export:
            kind = "all"
        elif dm:
            kind = "mine" if action == "导出私聊图库" else "member"
            who = digest(owner.user)
            private = True if kind == "mine" else None
        else:
            kind, private = "group", False

        def authorize():
            if global_export:
                if (event.get_group_id() or not dm or self.dm_id(event)!=dm or operator(self.config)!=dm
                        or dm in identifiers(self.config.get("blocked_users"))):
                    raise ValueError("请由唯一总管理员在私聊中执行。")
            elif dm:
                self.check_binding(binding, dm)
            elif (not matching_groups(self.config, owner.group)
                    or owner.user in identifiers(self.config.get("blocked_users"))):
                raise ValueError("当前群或账号没有绘图权限。")

        authorize()
        audience = json.dumps(["export",owner.platform,action,scope,dm or owner.user,"dm" if dm else "group"])
        if self.exporting is not None:
            raise ValueError("机器人正在导出图库，请稍后再试。")
        self.exporting = owner.group_scope
        try:
            if body:
                match = re.fullmatch(r"([0-9a-f]{12})\s+([1-9][0-9]{0,8})", body)
                if not match:
                    raise ValueError(f"分包指令无效，请单独发送 /{action}。")
                token, number = match[1], int(match[2])
                saved = self.inventory.archive_parts(token, audience)
                if not saved:
                    raise ValueError(f"分包指令无效或已过期，请重新发送 /{action}。")
                title, parts = saved
                if number > len(parts):
                    raise ValueError(f"分包指令无效或已过期，请重新发送 /{action}。")
            else:
                await asyncio.to_thread(self.inventory.scan, scope)
                rows = self.inventory.select(scope, who, private)
                if not rows:
                    raise ValueError("图库是空的。")
                title, parts = await self.named_parts(getattr(getattr(event,"bot",None),"api",None), rows, global_export)
                token, number = secrets.token_hex(6), 1
                self.inventory.archive_parts(token, audience, parts, title=title)
            command = f"/{action} {token}"
            await self.send_part(event, dm, title or ARCHIVE_TITLES[kind], token, parts, number, authorize, command)
            authorize()
            try:
                await self.part_notice(event, dm, number, len(parts), command)
            except Exception as exc:
                raise ValueError(f"第 {number} 包已发送，可重下：{command} {number}。" +
                                 (f"下一包：{command} {number+1}。" if number<len(parts) else "")) from exc
        except OSError as exc:
            raise ValueError(f"清单中的原图不可读取或无法创建 ZIP，请重新发送 /{action}。") from exc
        finally:
            self.exporting = None

    async def start_cleanup(self,event,kind,owner,dm):
        scope = digest(owner.group_scope) if kind!="all" else None
        who = digest(owner.user) if kind=="mine" else None
        label = "个人画室" if owner.studio else self.group_name(owner.group)
        cutoff = time.time_ns()
        await asyncio.to_thread(self.inventory.scan,scope)
        rows = self.inventory.select(scope,who,True if who else None)
        rows = [r for r in rows if not r[6] or r[5]<=cutoff]
        ident = await asyncio.to_thread(self.clean.create,kind,scope,dm if kind=="mine" else "",label,owner.platform,rows)
        if kind=="group":
            await event.send(event.plain_result(f"清理任务 {ident}，共 {len(rows)} 张原图。管理员请私聊 /领取管理备份 {ident}。"
                                               f"成员可私聊 /领取备份 {ident}。管理员确认并在群内公布后开始 24 小时领取期。"))
        else:
            await self.backup_command(event,owner,dm,"领取管理备份" if kind=="all" else "领取备份",ident)

    async def backup_notice(self,event,dm,text,rows):
        api = getattr(getattr(event,"bot",None),"api",None)
        mid = event.message_obj.message_id
        if not api or not mid:
            raise ValueError("无法发送领取说明，原图已保留。")
        async def post(payload):
            if dm:
                path = "/v2/users/"+quote(dm,safe="")+"/messages"
                return await qq_request(api,"POST",path,json=payload)
            return await api.post_group_message(group_openid=event.get_group_id(), **payload)

        if rows and self.config.get("buttons",True):
            try:
                res = await post({"msg_type":2,"msg_id":mid,"msg_seq":2,"markdown":{"content":markdown_text(text)},
                                  "keyboard":button_payload(rows)})
                if field(res,"id"):
                    return
            except Exception:
                pass
        commands = [f"{label}：{command}" for row in rows for label,command in row]
        res = await post({"msg_type":0,"msg_id":mid,"msg_seq":3,"content":"\n".join([text,*commands])})
        if not field(res,"id"):
            raise ValueError("QQ 未确认领取说明送达。")

    async def backup_command(self,event,owner,dm,action,body):
        args = body.split()
        if not args:
            raise ValueError("请填写清理任务号。")
        ident = args[0]
        job = self.clean.job(ident,owner.platform)
        group_job = job["kind"]=="group"
        is_root = bool(dm and dm==operator(self.config))
        say = lambda text:event.send(event.plain_result(text))
        if not dm:
            if not group_job or digest(owner.group_scope)!=job["scope"]:
                raise ValueError("请在任务所属群操作。")
            if action not in ("领取管理备份","公布领取","取消清理"):
                raise ValueError("请私聊机器人操作。")
            await require_group_admin(event,owner.group,owner.user,matching_groups(self.config, owner.group),operator(self.config))
            if action=="公布领取":
                if job["state"]!="ready":
                    raise ValueError("请先领取并确认完整管理备份。")
                now = time.time()
                text = (f"任务 {ident} 领取截止 {self.expiry(now+86400)}。请私聊 /领取备份 {ident} 领取本人私聊原图。"
                        f"未领取的原图到期清理。如未收到，请私聊 /个人取消清理 {ident}。")
                try:
                    result = await event.bot.api.post_group_message(group_openid=owner.group,
                        msg_id=event.message_obj.message_id,msg_seq=1,msg_type=0,content=text)
                except Exception as exc:
                    raise ValueError("群公告未确认送达，倒计时尚未开始。") from exc
                if not field(result,"id"):
                    raise ValueError("群公告未确认送达，倒计时尚未开始。")
                self.clean.announce(ident,now)
            elif action=="取消清理":
                self.clean.cancel(ident)
                await say("已取消余下清理。")
            elif len(args)==2:
                with self.drafts.transaction() as db:
                    row = db.execute("SELECT dm FROM backup_proof WHERE job=? AND platform=? AND token=? AND expires>?",
                                     (ident,owner.platform,args[1],time.time())).fetchone()
                if not row or (row[0]!=owner.user and self.clean.who(job,row[0])!=digest(owner.user)):
                    raise ValueError("请使用本人私聊取得的口令。")
                self.clean.prove(ident,owner.platform,args[1])
                await say(f"身份已核验，请私聊 /领取管理备份 {ident}。")
            else:
                raise ValueError(f"请先私聊 /领取管理备份 {ident} 获取口令。")
            return
        if job["kind"]=="all" and not is_root or job["kind"]=="mine" and job["owner"]!=dm:
            raise ValueError("没有此任务的权限。")
        if action=="取消清理":
            if not (is_root or job["kind"]=="mine" and job["owner"]==dm):
                raise ValueError("请在任务所属群由管理员操作。")
            self.clean.cancel(ident)
            await say("已取消余下清理。")
            return
        full = action in ("领取管理备份","备份收齐","管理取消清理")
        if job["kind"]=="mine" and full or job["kind"]=="all" and not full:
            raise ValueError("请选择对应的个人或管理备份。")
        def authorize():
            self.clean.check_delivery(ident,owner.platform,None if full else part)
            if dm != self.dm_id(event) or dm in identifiers(self.config.get("blocked_users")):
                raise ValueError("备份领取权限已变化。")
            if full and not (dm==operator(self.config) or group_job and self.clean.authorized_admin(job,dm)):
                raise ValueError("管理身份验证已过期，请重新领取管理备份。")
        if full and not is_root and not self.clean.authorized_admin(job,dm):
            if action!="领取管理备份":
                authorize()
            token = self.clean.challenge(ident,owner.platform,dm)
            await say(f"请本人在任务所属群发送 /领取管理备份 {ident} {token}，再回私聊发送 /领取管理备份 {body}。")
            return
        part = "full" if full else self.clean.who(job,dm)
        if not part:
            raise ValueError("无法核实原图归属。请先在目标群验证身份并重新领取。")
        if action in ("个人取消清理","管理取消清理"):
            if full:
                self.clean.cancel(ident)
            else:
                self.clean.object(job,dm,part)
            if job["kind"]=="mine":
                text = "已取消本次个人图库清理，图片已保留。"
            elif full:
                text = "已取消整个清理任务。如需清理，请重新发起。"
            else:
                label = job["label"]
                text = (f"已取消本次对你在「{label}」下私聊原图的删除，图片已保留。\n\n"
                        f"如需自行清理，请先私聊发送 /当前绑定，确认绑定的是「{label}」后，再发送 /清空个人图库。")
            await say(text)
            return
        if action=="备份收齐":
            self.clean.acknowledge(job,dm)
            await say(f"已确认。请管理员在群里发送 /公布领取 {ident}。" if group_job else "已删除本次完整备份清单内的原图。")
            return
        if action not in ("领取备份","领取管理备份"):
            raise ValueError("请选择领取备份操作。")
        if len(args)>2 or (len(args)==2 and not re.fullmatch(r"[1-9][0-9]{0,8}",args[1])):
            raise ValueError("分包编号无效，请使用下载说明中的指令。")
        requested = int(args[1]) if len(args)==2 else None
        audience = "cleanup:"+part
        saved = self.inventory.archive_parts(ident, audience)
        if saved is None:
            rows = [r for r in job["manifest"] if full or r[3] and r[2]==part]
            if not rows:
                raise ValueError("本次任务中没有可领取的本人原图。")
            title, parts = await self.named_parts(getattr(getattr(event,"bot",None),"api",None), rows, job["kind"]=="all")
            if group_job:
                parts = [[(f".backup-data/{ident}/{path}",name,size) for path,name,size in batch] for batch in parts]
            saved = self.inventory.archive_parts(ident, audience, parts, job=ident, title=title)
        title, parts = saved
        number, end, replay = self.clean.begin(job, dm, part, parts, requested)
        command = f"/{action} {ident}"
        kind = job["kind"] if full else "mine"
        last = number == len(parts)
        cancel = "管理取消清理" if full else "个人取消清理"
        extra = [(cancel, f"/{cancel} {ident}")]
        note = ""
        if last and full:
            extra.append(("备份已收齐",f"/备份收齐 {ident}"))
            note = "请核对备份后再确认。"
        elif last and job["kind"]=="mine":
            note = "首次收齐后 5 分钟内可取消清理。"
        try:
            await self.send_part(event, dm, title or ARCHIVE_TITLES[kind], ident, parts, number, authorize, command)
            authorize()
            await self.part_notice(event, dm, number, len(parts), command, extra=extra, note=note)
            if not replay:
                self.clean.sent(job, dm, part, end, last)
        except Exception as exc:
            if not replay:
                self.clean.object(job,dm,part)
                raise ValueError("备份或领取说明未送达，相关原图已保留。") from exc
            authorize()
            raise ValueError(f"本包重下未完成，可重试 {command} {number}。如需取消清理，发送 /{cancel} {ident}。") from exc
