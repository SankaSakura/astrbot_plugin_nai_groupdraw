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


def part_status(number, total):
    return "已发送原图压缩包。" if total == 1 else f"已发送第 {number} 包，共 {total} 包。"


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
            raise ValueError("QQ 文件接口或消息标识缺失，请重新发送指令。")
        filename = f"{title}-{token}-第{number}包-共{len(parts)}包.zip"
        authorize()
        with await asyncio.to_thread(self.inventory.pack, parts[number-1]) as output:
            authorize()
            try:
                await send_archive(api, event.get_group_id() or "", mid, output, os.fstat(output.fileno()).st_size,
                                   filename, dm=dm, authorize=authorize)
            except Exception as exc:
                authorize()
                raise ValueError(f"QQ 未确认第 {number} 包送达，原图已保留。\n重下本包：{command} {number}") from exc

    async def part_notice(self, event, dm, number, total, command, *, extra=(), note=""):
        buttons = [("重下本包", f"{command} {number}")]
        if number < total:
            buttons.append(("下一包", f"{command} {number+1}"))
        if extra:
            buttons.extend(extra)
        text = part_status(number, total) + note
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
                    raise ValueError("仅限总管理员私聊使用。")
            elif dm:
                self.check_binding(binding, dm)
            elif (not matching_groups(self.config, owner.group)
                    or self.blocked_sender(event, owner.group, owner.user, None)):
                raise ValueError("本群或账号无绘图权限，请联系管理员。")

        authorize()
        audience = json.dumps(["export",owner.platform,action,scope,dm or owner.user,"dm" if dm else "group"])
        if self.exporting is not None:
            raise ValueError("图库正在导出，请稍后重试。")
        self.exporting = owner.group_scope
        try:
            if body:
                match = re.fullmatch(r"([0-9a-f]{12})\s+([1-9][0-9]{0,8})", body)
                if not match:
                    raise ValueError(f"用法：/{action} [分包口令 包号]")
                token, number = match[1], int(match[2])
                saved = self.inventory.archive_parts(token, audience)
                if not saved:
                    raise ValueError(f"分包口令无效或已过期，请重新发送 /{action}。")
                title, parts = saved
                if number > len(parts):
                    raise ValueError(f"包号超出范围，请填写 1 至 {len(parts)}。")
            else:
                await asyncio.to_thread(self.inventory.scan, scope)
                rows = self.inventory.select(scope, who, private)
                if not rows:
                    raise ValueError("图库为空。")
                title, parts = await self.named_parts(getattr(getattr(event,"bot",None),"api",None), rows, global_export)
                token, number = secrets.token_hex(6), 1
                self.inventory.archive_parts(token, audience, parts, title=title)
            command = f"/{action} {token}"
            await self.send_part(event, dm, title or ARCHIVE_TITLES[kind], token, parts, number, authorize, command)
            authorize()
            try:
                await self.part_notice(event, dm, number, len(parts), command)
            except Exception as exc:
                raise ValueError(part_status(number, len(parts)) + f"\n重下本包：{command} {number}" +
                                 (f"\n下一包：{command} {number+1}" if number<len(parts) else "")) from exc
        except OSError as exc:
            raise ValueError(f"原图读取或打包失败，请重新发送 /{action}。") from exc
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
        ident = await asyncio.to_thread(self.clean.create,kind,scope,dm if kind=="mine" else "",label,
                                        owner.platform,rows,opening=True)
        announced = False
        try:
            if kind=="group":
                text = (f"已创建清理任务 {ident}，共 {len(rows)} 张原图。管理员确认备份后在群内公布，公布满 24 小时后清理。\n"
                        f"管理员私聊领取完整备份（含私聊图）：/领取管理备份 {ident}\n"
                        f"成员私聊领取本人私聊图：/领取备份 {ident}")
                try:
                    result = await asyncio.wait_for(event.bot.api.post_group_message(
                        group_openid=owner.group, msg_id=event.message_obj.message_id,
                        msg_seq=1, msg_type=0, content=text), timeout=30)
                    if not field(result,"id"):
                        raise ValueError
                except Exception as exc:
                    raise ValueError("QQ 未确认清理通知送达，原图已保留。请重新发起清理。") from exc
            else:
                await self.backup_command(event,owner,dm,"领取管理备份" if kind=="all" else "领取备份",ident)
            announced = True
        finally:
            self.clean.finish_opening(ident,announced)

    async def backup_notice(self,event,dm,text,rows):
        api = getattr(getattr(event,"bot",None),"api",None)
        mid = event.message_obj.message_id
        if not api or not mid:
            raise ValueError("领取说明发送失败，原图已保留。请重新领取。")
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
            raise ValueError("QQ 未确认领取说明送达，请重新领取。")

    async def backup_command(self,event,owner,dm,action,body):
        args = body.split()
        if not args:
            raise ValueError(f"用法：/{action} 任务号")
        ident = args[0]
        job = self.clean.job(ident,owner.platform)
        group_job = job["kind"]=="group"
        is_root = bool(dm and dm==operator(self.config))
        say = lambda text:event.send(event.plain_result(text))
        if not dm:
            if not group_job or digest(owner.group_scope)!=job["scope"]:
                raise ValueError("请在任务所属群中操作。" if group_job else f"请在私聊中发送 /{action} {ident}。")
            if action not in ("领取管理备份","公布领取","取消清理"):
                raise ValueError(f"请在私聊中发送 /{action} {ident}。")
            await require_group_admin(event,owner.group,owner.user,matching_groups(self.config, owner.group),operator(self.config))
            if action=="公布领取":
                if job["state"]!="ready":
                    raise ValueError("管理备份尚未确认，请先在私聊中领齐并确认。")
                now = time.time()
                text = (f"任务 {ident} 的备份领取截止时间为 {self.expiry(now+86400)}。到期删除清单内原图，领取备份不会取消删除。\n"
                        f"私聊领取本人备份：/领取备份 {ident}\n"
                        f"私聊取消删除本人私聊图：/个人取消清理 {ident}")
                try:
                    result = await asyncio.wait_for(event.bot.api.post_group_message(group_openid=owner.group,
                        msg_id=event.message_obj.message_id,msg_seq=1,msg_type=0,content=text), timeout=30)
                except Exception as exc:
                    raise ValueError(f"群公告未确认送达，尚未开始计时。请重发 /公布领取 {ident}。") from exc
                if not field(result,"id"):
                    raise ValueError(f"群公告未确认送达，尚未开始计时。请重发 /公布领取 {ident}。")
                self.clean.announce(ident,time.time())
            elif action=="取消清理":
                self.clean.cancel(ident)
                await say("已取消剩余清理。")
            elif len(args)==2:
                with self.drafts.transaction() as db:
                    row = db.execute("SELECT dm FROM backup_proof WHERE job=? AND platform=? AND token=? AND expires>?",
                                     (ident,owner.platform,args[1],time.time())).fetchone()
                if not row or (row[0]!=owner.user and self.clean.who(job,row[0])!=digest(owner.user)):
                    raise ValueError(f"口令无效，请在私聊中发送 /领取管理备份 {ident}。")
                self.clean.prove(ident,owner.platform,args[1])
                await say(f"已确认管理员身份。请在私聊中发送 /领取管理备份 {ident}。")
            else:
                raise ValueError(f"需先获取口令。请在私聊中发送 /领取管理备份 {ident}。")
            return
        if job["kind"]=="all" and not is_root or job["kind"]=="mine" and job["owner"]!=dm:
            raise ValueError("仅限总管理员私聊使用。" if job["kind"]=="all" else "仅限任务发起人私聊使用。")
        if action=="取消清理":
            if not (is_root or job["kind"]=="mine" and job["owner"]==dm):
                raise ValueError(f"请群管理员在任务所属群中发送 /取消清理 {ident}。")
            self.clean.cancel(ident)
            await say("已取消剩余清理。")
            return
        full = action in ("领取管理备份","备份收齐","管理取消清理")
        if job["kind"]=="mine" and full or job["kind"]=="all" and not full:
            command = "领取备份" if job["kind"]=="mine" else "领取管理备份"
            raise ValueError(f"备份类型不符，请在私聊中发送 /{command} {ident}。")
        def authorize():
            self.clean.check_delivery(ident,owner.platform,None if full else part)
            if dm != self.dm_id(event) or dm in identifiers(self.config.get("blocked_users")):
                raise ValueError("领取权限已变更，请联系管理员。")
            if full and not (dm==operator(self.config) or group_job and self.clean.authorized_admin(job,dm)):
                raise ValueError(f"管理员验证已过期，请在私聊中发送 /领取管理备份 {ident}。")
        if full and not is_root and not self.clean.authorized_admin(job,dm):
            if action!="领取管理备份":
                authorize()
            token = self.clean.challenge(ident,owner.platform,dm)
            await say(f"验证口令 5 分钟内有效，请依次发送以下指令。\n"
                      f"任务所属群：/领取管理备份 {ident} {token}\n私聊：/领取管理备份 {body}")
            return
        part = "full" if full else self.clean.who(job,dm)
        if not part:
            raise ValueError("无法核实原图归属，请先在任务所属群确认身份。")
        if action in ("个人取消清理","管理取消清理"):
            if full:
                self.clean.cancel(ident)
            else:
                self.clean.object(job,dm,part)
            if job["kind"]=="mine":
                text = "已取消个人图库清理，原图已保留。"
            elif full:
                text = "已取消整个清理任务。"
            else:
                label = job["label"]
                text = f"已保留你在「{label}」的私聊原图，其他图片仍按计划清理。"
            await say(text)
            return
        if action=="备份收齐":
            if len(args)!=1:
                raise ValueError("用法：/备份收齐 任务号")
            authorize()
            await asyncio.to_thread(self.clean.acknowledge,job,dm)
            await say(f"已确认收齐管理备份。请管理员在任务所属群中发送 /公布领取 {ident}。" if group_job else "已删除本次备份清单内的全部原图。")
            return
        if action not in ("领取备份","领取管理备份"):
            raise ValueError(f"请在私聊中发送 /领取备份 {ident} 或 /领取管理备份 {ident}。")
        if len(args)>2 or (len(args)==2 and not re.fullmatch(r"[1-9][0-9]{0,8}",args[1])):
            raise ValueError(f"用法：/{action} 任务号 [包号]")
        requested = int(args[1]) if len(args)==2 else None
        audience = "cleanup:"+part
        saved = self.inventory.archive_parts(ident, audience)
        if saved is None:
            rows = [r for r in job["manifest"] if full or r[3] and r[2]==part]
            if not rows:
                raise ValueError("本次任务没有可领取的原图。")
            if group_job and not full:
                # An objection window can close while QQ refreshes nicknames.
                # Use the known name and reserve delivery before any network I/O.
                title, entries = self.inventory.filenames(rows, self.config)
                parts = split_parts(entries)
            else:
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
            note = ("请核对全部备份。确认后将立即删除清单内的全部原图。" if job["kind"]=="all"
                    else "请核对全部备份。确认后须在群内公布，公布满 24 小时后清理。")
        elif last and job["kind"]=="mine":
            note = "备份首次发完 5 分钟后删除私聊原图，到期前可取消。重下不延时。"
        elif group_job and not full:
            note = "按群公告到期清理。首次领取每包后至少有 5 分钟可取消，重下不延时。"
        async def deliver():
            await self.send_part(event, dm, title or ARCHIVE_TITLES[kind], ident, parts, number, authorize, command)
            authorize()
            await self.part_notice(event, dm, number, len(parts), command, extra=extra, note=note)
        try:
            await asyncio.wait_for(deliver(), timeout=240)
            if not replay:
                self.clean.sent(job, dm, part, end, last)
        except asyncio.CancelledError:
            if not replay:
                try:
                    self.clean.object(job,dm,part)
                except ValueError:
                    pass  # A concurrent cancellation already protected these files.
            raise
        except Exception as exc:
            if not replay:
                self.clean.object(job,dm,part)
                detail = "备份或领取说明发送失败，相关原图已保留。"
                if job["kind"]=="mine":
                    detail += "已取消本次清理。"
                elif job["state"]=="opening":
                    detail += "请重新发起清理。"
                elif full:
                    detail += f"请在私聊中重新发送 /领取管理备份 {ident}。"
                else:
                    detail += "已取消本次对你私聊原图的清理。"
                raise ValueError(detail) from exc
            authorize()
            raise ValueError(f"第 {number} 包重下失败。\n重下本包：{command} {number}\n取消清理：/{cancel} {ident}") from exc
