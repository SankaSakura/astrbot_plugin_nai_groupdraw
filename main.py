import asyncio
import hashlib
import io
import json
import re
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools

from .admin_flow import ADMIN_ACTIONS, AdminFlow
from .backup_flow import BackupFlow
from .bindings import Bindings
from .cleanup import Cleanup
from .deepseek import DeepSeek
from .drafts import Drafts, GroupMember
from .draw_flow import DrawFlow
from .draw_queue import Activity, DrawQueue, NAI_ACTIONS, QueueFlow, Withdrawn
from .drawing import DIRECTIONS
from .inventory import Inventory, digest, display_name
from .management import Accounts, operator
from .menu import (Draft, ENTRY, FIELD, HELP, HELP_MARKDOWN, MULTILINE_EDIT,
                   button_payload, field_key, identifiers, markdown_text, plain_commands)
from .presets import Presets
from .qq_gallery import (field as message_field, qq_request, release_event_roles,
                         require_group_admin, retain_event_roles, send_archive, verified_sender)
from .quota import Budget, matching_groups, migrate_groups, personal_quota
from .references import inspect_quote, raw_message, reference_parameters


DS_ENTRY = r"^[/／](?i:DS)(整理|出图|提问)(?=\s|$)"
DS_CANDIDATE = r"^[/／]?(?i:DS)(?:整理|出图|提问)(?=\s|$)"
REPEAT_ENTRY = r"^[/／]?(?:原设置重画|再出一张|再来一张)(?=\s|$)"
NO_BINDING = "暂无有效绑定，请在目标群发送 /绑定群。"


class NovelAIGroupDraw(AdminFlow, QueueFlow, DrawFlow, BackupFlow, Star):
    def __init__(self, context: Context, config):
        super().__init__(context)
        self.config = config
        migrate_groups(config)
        self.started_at = time.monotonic()
        self.nai_queue = DrawQueue("NAI", config)
        self.activity = Activity()
        self.reference_probe = asyncio.Lock()
        self.seen = {}
        data = StarTools.get_data_dir("astrbot_plugin_nai_groupdraw")
        self.gallery_root = data / "gallery"
        self.gallery_root.mkdir(exist_ok=True, parents=True)
        self.exporting = None
        self.budget = Budget(data / "budget.sqlite3")
        self.drafts = Drafts(data / "drafts.sqlite3")
        self.bindings = Bindings(self.drafts.transaction)
        self.accounts = Accounts(self.drafts, config)
        self.bindings.independent = self.accounts.independent
        self.inventory = Inventory(self.gallery_root,self.drafts.transaction)
        self.clean = Cleanup(self.inventory)
        with self.drafts.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS gallery_route (scope TEXT PRIMARY KEY, grp TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS gallery_notice (platform TEXT, dm TEXT, PRIMARY KEY(platform,dm))")
            old = db.execute("SELECT platform,bot,grp,dm,member FROM dm_binding").fetchall()
            # Legacy gallery paths are one-way hashes. Only recover names/lookup IDs from
            # existing, scoped records, never infer authors by matching timestamps.
            known = db.execute("SELECT owner FROM draft").fetchall()
            for (encoded,) in known:
                try:
                    parts = json.loads(encoded)
                except (ValueError,TypeError):
                    continue
                if not isinstance(parts,list) or len(parts)!=4 or not all(isinstance(v,str) and v for v in parts):
                    continue
                member = GroupMember(*parts)
                scope = digest(member.group_scope)
                db.execute("INSERT OR IGNORE INTO gallery_route VALUES (?,?)",(scope,member.group))
                db.execute("INSERT OR IGNORE INTO gallery_member VALUES (?,?,?,'')",(scope,digest(member.user),member.user))
                db.execute("INSERT OR IGNORE INTO gallery_scope VALUES (?,?)",(scope,self.group_name(member.group)))
        for platform,bot,grp,dm,member in old:
            prior = GroupMember(platform,bot,grp,member)
            self.clean.identity(platform,digest(prior.group_scope),dm,digest(member))
            self.inventory.observe(prior.group_scope,self.group_name(grp),member)
        self.worker = None
        self.reference_worker = None
        self.qq_clients = {}
        self.presets = Presets(self.drafts.transaction)
        self.deepseek = DeepSeek(self.drafts)
        self.group_user_model = retain_event_roles()
        self.register_status_view(context)

    async def initialize(self):
        moved, discarded, unreadable = await asyncio.to_thread(self.drafts.initialize_references)
        if moved or discarded or unreadable:
            logger.info(f"groupdraw: legacy reference sets migrated={moved} discarded={discarded} unreadable={unreadable}")
        if unreadable:
            logger.warning("groupdraw: malformed legacy records need manual review")
        # Each export and cleanup builds a fresh, scoped index. A damaged
        # gallery must not disable drawings or reference expiry for other groups.
        await asyncio.to_thread(self.clean.tick,True)
        self.worker = asyncio.create_task(self.cleanup_worker())
        self.reference_worker = asyncio.create_task(self.reference_cleanup_worker())
        logger.info("groupdraw v1.28.0 initialized")

    async def reference_cleanup_worker(self):
        # No dependency on group backup deadlines or a connected QQ client.
        while True:
            try:
                await asyncio.to_thread(self.drafts.sweep_references)
            except (OSError, sqlite3.Error) as exc:
                logger.warning(f"groupdraw: reference cleanup failed ({type(exc).__name__})")
            await asyncio.sleep(60)

    async def cleanup_worker(self):
        while True:
            await asyncio.sleep(10)
            try:
                with self.drafts.transaction() as db:
                    platforms = [r[0] for r in db.execute("SELECT DISTINCT platform FROM cleanup WHERE state='active'")]
                offline = False
                for platform in platforms:
                    client = self.qq_clients.get(platform)
                    if client is None or (callable(getattr(client,"is_closed",None)) and client.is_closed()):
                        offline = True
                        break
                    try:
                        info = await asyncio.wait_for(qq_request(client.api,"GET","/users/@me"),timeout=5)
                        if not message_field(info,"id"):
                            offline = True
                    except Exception:
                        offline = True
                await asyncio.to_thread(self.clean.tick,offline=offline)
            except (OSError,sqlite3.Error,ValueError) as exc:
                logger.error(f"图库定时清理未完成 ({type(exc).__name__})")
            try:
                await asyncio.to_thread(self.clean.collect_backups)
            except (OSError,sqlite3.Error,ValueError) as exc:
                logger.error(f"过期备份回收未完成 ({type(exc).__name__})")

    def scope_group(self, scope):
        with self.drafts.transaction() as db:
            row = db.execute("SELECT grp FROM gallery_route WHERE scope=?", (scope,)).fetchone()
        return row[0] if row else None

    async def terminate(self):
        self.status_enabled = False
        self.nai_queue.close()
        for worker in (self.worker, self.reference_worker):
            if worker is None:
                continue
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass
        release_event_roles(self.group_user_model)
        self.group_user_model = None

    async def show_draft(self, event, owner, draft, **options):
        raw = getattr(event.message_obj, "raw_message", None)
        if isinstance(raw, dict):
            author = raw.get("d", raw).get("author") or {}
        else:
            author = getattr(raw, "author", None)
        def author_field(key):
            return author.get(key) if isinstance(author, dict) else getattr(author, key, None)

        user = str(event.get_sender_id())
        member = author_field("member_openid") or user
        get_name = getattr(event, "get_sender_name", None)
        name = None
        for candidate in (author_field("nickname"), author_field("username"), get_name() if get_name else None):
            if isinstance(candidate, str):
                candidate = " ".join(candidate.split())
                if (candidate and candidate not in (user, member, author_field("id"), author_field("union_openid"))
                        and candidate.lower() not in ("unknown", "unknown_user")
                        and not re.fullmatch(r"[a-fA-F0-9]{32}", candidate)):
                    name = candidate
                    break
        text, markdown, rows = draft.panel(name, mention_id=None if owner.private else member, **options)
        enabled = self.presets.snapshot(owner)
        if enabled:
            notice = "预设：" + " → ".join(p["name"] for p in enabled)
            text += "\n" + notice
            markdown += "\n\n" + markdown_text(notice)
        await self.menu(event, text, markdown, rows)

    async def menu(self, event, message, paragraphs, rows=None, *, draft_menu=True, all_commands=False,
                   seq=1, require_receipt=False):
        api = getattr(getattr(event, "bot", None), "api", None)
        group = event.get_group_id()
        dm = None if group else self.dm_id(event)
        mid = getattr(getattr(event, "message_obj", None), "message_id", None)
        if api and mid and (group or dm) and (rows is None or self.config.get("buttons", True)):
            markdown = {"content": paragraphs}
            if self.config.get("markdown_id"):
                markdown = {"custom_template_id": self.config["markdown_id"], "params": [
                    {"key": self.config.get("markdown_key") or "text", "values": [paragraphs]}]}
            extra = {}
            if rows:
                template = self.config.get("keyboard_id") if draft_menu else None
                extra["keyboard"] = {"id": template} if template else button_payload(rows)
            try:
                payload = dict(msg_type=2, msg_id=mid, msg_seq=seq, markdown=markdown, **extra)
                if dm:
                    result = await qq_request(api, "POST", f"/v2/users/{quote(dm, safe='')}/messages", json=payload)
                else:
                    result = await api.post_group_message(group_openid=group, **payload)
                if (seq != 1 or require_receipt) and not message_field(result, "id"):
                    raise ValueError("QQ 未确认操作卡片送达。")
                return
            except Exception as error:
                logger.info(f"QQ menu fallback ({type(error).__name__})")
        if all_commands:
            message += "\n\n" + plain_commands(rows)
        elif draft_menu and rows and "\n" not in message:
            message += "\n/画图 画面正向 提示词"
        elif not draft_menu:
            message += "\n\n" + rows[0][0][1]
        await event.send(event.plain_result(message))

    @filter.regex(r"(?i)^[/／]?(?:help|帮助)\s*$", priority=100)
    async def drawing_help(self, event: AstrMessageEvent):
        group = str(event.get_group_id() or "")
        if not group and not self.dm_id(event):
            return
        if event.message_str.strip().lower() in ("help", "帮助") and not event.is_at_or_wake_command:
            return
        event.should_call_llm(False)
        try:
            if not self.blocked_sender(event, group, str(event.get_sender_id()), None if group else self.dm_id(event)):
                await self.menu(event, HELP, HELP_MARKDOWN)
        finally:
            event.stop_event()

    @filter.regex(r"^[/／](?:管理备份没收到|没收到)\s+[a-f0-9]{12}$")
    async def legacy_objection(self, event: AstrMessageEvent):
        dm = self.dm_id(event)
        if event.get_group_id() or not dm:
            return
        command,ident = event.message_str.strip()[1:].split()
        with self.drafts.transaction() as db:
            if not db.execute("SELECT 1 FROM legacy_objections WHERE id=?", (ident,)).fetchone():
                return
        event.should_call_llm(False)
        try:
            action = "管理取消清理" if command=="管理备份没收到" else "个人取消清理"
            await self.handle(event,"",str(event.get_sender_id() or ""),action,ident)
        except (sqlite3.Error,ValueError) as error:
            await event.send(event.plain_result(str(error)))
        finally:
            event.stop_event()

    @filter.regex(ENTRY + "|" + DS_CANDIDATE
                  + r"|^\s*\[(?:图片|附件|引用消息)[\s\S]*?(?:原设置重画|再出一张|再来一张|测试引用|出图|(?i:DS)(?:整理|提问))")
    async def draw(self, event: AstrMessageEvent):
        group, user = str(event.get_group_id() or ""), str(event.get_sender_id() or "")
        text = event.message_str.strip()
        quoted = text.startswith("[引用消息")
        with_image = text.startswith(("[图片", "[附件"))
        repeat_attachment = re.match(REPEAT_ENTRY, text) and message_field(raw_message(event), "attachments")
        if quoted or with_image or re.match(DS_CANDIDATE, text) or repeat_attachment:
            # Only the sender's current command can trigger a generation. The rendered
            # outline includes quoted text, which can itself contain bot commands.
            current = message_field(raw_message(event), "content")
            if isinstance(current, str):
                text = re.sub(r"^(?:<@!?[^>]+>|<qqbot-at-user\b[^>]*?/>)\s*", "", current.strip())
            elif quoted:
                text = ""
            if quoted and not text:
                from astrbot.api.message_components import Plain
                text = "".join(p.text for p in event.message_obj.message if isinstance(p, Plain)).strip()
                if re.match(DS_ENTRY, text) or re.match(REPEAT_ENTRY, text):
                    return
            if not (re.match(DS_ENTRY, text) or re.match(REPEAT_ENTRY, text)
                    or re.match(r"^[/／]?(?:测试引用|出图)(?=\s|$)", text)):
                return
        ds = re.match(DS_ENTRY, text)
        match = ds or re.match(ENTRY, text)
        if not user or not match:
            return
        if not group and match.group(1) != "标识" and not self.dm_id(event):
            return
        event.should_call_llm(False)
        try:
            action = ("DS" if ds else "") + match.group(1)
            try:
                await self.handle(event, group, user, action, text[match.end():].strip())
            except ValueError as error:
                await event.send(event.plain_result(str(error)))
            except sqlite3.Error:
                await event.send(event.plain_result("绘图数据暂不可用，请稍后重试。"))
        finally:
            event.stop_event()

    @staticmethod
    def dm_id(event):
        if not getattr(event, "message_obj", None):
            return None
        value = message_field(message_field(raw_message(event), "author"), "user_openid")
        return value if isinstance(value, str) and value else None

    def group_name(self, group):
        rules = matching_groups(self.config, group)
        return (rules[0].get("nickname") if rules else None) or group

    @staticmethod
    def expiry(timestamp):
        return datetime.fromtimestamp(timestamp, timezone(timedelta(hours=8))).strftime("%m-%d %H:%M（北京时间）")

    def binding_notice(self, group, expires):
        return f"已绑定到「{self.group_name(group)}」，有效至 {self.expiry(expires)}。"

    def check_binding(self, binding, dm):
        owner = binding.owner
        blocked = identifiers(self.config.get("blocked_users"))
        if owner.studio:
            if dm in blocked or self.accounts.studio(owner.platform,dm,self.config)!=binding:
                raise ValueError("个人画室权限已变化。")
            return
        if (not matching_groups(self.config, owner.group) or dm in blocked or owner.user in blocked or
                self.bindings.get(owner.platform, dm) != binding):
            raise ValueError("绑定已失效，请在目标群重新发送 /绑定群。")

    def blocked_sender(self, event, group, user, dm):
        blocked = identifiers(self.config.get("blocked_users"))
        if user in blocked or dm in blocked:
            return True
        if not blocked or not group:
            return False
        raw = raw_message(event)
        author = message_field(raw, "author")
        member = message_field(author, "member_openid")
        if not member or message_field(raw, "group_openid") != group:
            return False
        if member in blocked or message_field(author, "id") in blocked:
            return True
        owner = GroupMember(event.get_platform_id(), str(event.get_self_id() or ""), group, user)
        with self.drafts.transaction() as db:
            return self.bindings.member_identity(db, owner, member) in blocked

    def claim_message(self, receipt):
        now = time.monotonic()
        self.seen = {key: until for key, until in self.seen.items() if until > now}
        if receipt in self.seen:
            return False
        self.seen[receipt] = now + 600
        return True

    async def handle(self, event, group, user, action, body):
        say = lambda message: event.send(event.plain_result(message))
        dm = None if group else self.dm_id(event)
        blocked = identifiers(self.config.get("blocked_users"))
        if self.blocked_sender(event, group, user, dm):
            return
        if action == "取消排队":
            mid = getattr(event.message_obj, "message_id", None) or message_field(raw_message(event), "id")
            if not mid and not body:
                raise ValueError("请点击排队消息里的取消按钮。")
            if mid and not self.claim_message(("cancel", event.get_platform_id(), str(event.get_self_id()),
                                                group, dm or user, str(mid))):
                return
            await self.cancel_waiting(event, dm, body)
            return
        if action == "标识":
            if group and body == "本人":
                member_id = message_field(message_field(raw_message(event), "author"), "member_openid")
                if not verified_sender(event, None) or not isinstance(member_id, str) or not member_id:
                    raise ValueError("无法读取群成员标识。")
                await say(f"群标识：{group}\n群成员标识：{member_id}")
                return
            if body:
                await event.send(event.plain_result("请单独发送 /标识。"))
                return
            if group:
                message = f"群标识：{group}"
            else:
                message = f"私聊标识：{dm}" if dm else "无法读取私聊标识。"
            await event.send(event.plain_result(message))
            return
        if action == "画图" and body in ("帮助", "help"):
            await self.menu(event, HELP, HELP_MARKDOWN)
            return
        origin = event.get_platform_id()
        if getattr(event,"bot",None) is not None:
            self.qq_clients[origin] = event.bot
        bot = str(event.get_self_id() or "")
        mid = getattr(event.message_obj, "message_id", None)
        owner = GroupMember(origin, bot, group, user)
        if not mid and action in ("出图", "原设置重画", "我的预设重画", "再来一张", "再出一张"):
            raise ValueError("缺少消息标识，请重发。")
        binding = None
        if not group and not dm:
            raise ValueError("无法核实 QQ 身份，请重发。")
        if action in ADMIN_ACTIONS:
            await self.admin_command(event, dm, action, body)
            return
        if action in ("清空全部记录", "清空全部图片", "导出全部图库"):
            self.require_operator(event, dm)
            if action == "清空全部记录":
                await say(self.accounts.history(origin,dm,body,time.time()))
            elif action=="导出全部图库":
                await self.export_gallery(event, owner, dm, action, body)
            elif not body:
                await self.start_cleanup(event,"all",owner,dm)
            else:
                raise ValueError("请单独发送 /清空全部图片。")
            return
        if action=="开通画室":
            if not dm:
                raise ValueError("请在私聊中发送 /开通画室。")
            if body:
                raise ValueError("请单独发送 /开通画室。")
            await say(self.accounts.activate(origin,dm,self.config,self.bindings,str((origin,dm,mid))))
            return
        if action in ("领取备份","领取管理备份","公布领取","取消清理","备份收齐","个人取消清理","管理取消清理"):
            await self.backup_command(event,owner,dm,action,body)
            return
        studio = self.accounts.studio(origin,dm,self.config) if dm else None
        if action in ("绑定群", "解绑群", "当前绑定"):
            if studio:
                await say("当前使用个人画室，无需绑定群。")
                return
            if not origin or not mid or (group and not bot):
                raise ValueError("缺少消息或机器人标识，请重发。")
            command_id = json.dumps([origin,bot if group else "dm",group,dm or user,str(mid)])
            if action == "绑定群":
                if not group:
                    raise ValueError("请在白名单群中发送 /绑定群。")
                if body:
                    raise ValueError("请单独发送 /绑定群。")
                if not matching_groups(self.config, group):
                    raise ValueError("本群未加入绘图白名单。")
                raw = raw_message(event)
                author = message_field(raw,"author")
                member = message_field(author,"member_openid")
                if not member or message_field(raw,"group_openid") != group or user not in (member,message_field(author,"id")):
                    raise ValueError("无法核实 QQ 身份，请重发。")
                if member in blocked:
                    return
                expires = self.bindings.bind(owner,member,command_id,blocked)
                with self.drafts.transaction() as db:
                    verified = db.execute("SELECT dm FROM dm_binding WHERE platform=? AND grp=? AND member=?", (origin,group,user)).fetchone()[0]
                self.clean.identity(origin,digest(owner.group_scope),verified,digest(user))
                await say(self.binding_notice(group, expires))
            elif group or body:
                raise ValueError(f"请在私聊中发送 /{action}。")
            elif action == "解绑群":
                self.bindings.unbind(origin,dm,command_id)
                await say("已解除群绑定。")
            else:
                binding = self.bindings.get(origin,dm)
                if binding:
                    self.check_binding(binding,dm)
                await say(self.binding_notice(binding.owner.group, binding.expires) if binding else NO_BINDING)
            return
        if dm:
            bound = self.bindings.get(origin, dm)
            if studio and bound and action not in ("导出图库", "导出私聊图库"):
                await say("发送 /开通画室 可解除群绑定并切换到个人画室。")
                return
            binding = bound or studio
            if not binding:
                if self.accounts.status(origin,dm,self.config)[0] == "pending":
                    raise ValueError("已获画室授权，请发送 /开通画室。")
                raise ValueError(NO_BINDING)
            self.check_binding(binding,dm)
            owner = binding.owner
            group, user = owner.group, owner.user
            if action in ("图库权限","清空群聊图库","清空群聊记录"):
                raise ValueError(f"请在群聊中发送 /{action}。")
        group_entries = matching_groups(self.config, group)
        if not group_entries and not owner.studio:
            await event.send(event.plain_result("本群未加入绘图白名单。"))
            return
        if action == "额度":
            if body:
                raise ValueError("请单独发送 /额度。")
            await say(personal_quota(self.config, owner, self.budget))
            return
        scope = digest(owner.group_scope)
        author = message_field(raw_message(event),"author")
        name = display_name(message_field(author,"nickname"),message_field(author,"username"),
                            getattr(event,"get_sender_name",lambda:None)(),exclude=(user,dm))
        if dm:
            self.clean.identity(origin,scope,dm,digest(user))
            if not owner.studio and action in NAI_ACTIONS:
                with self.drafts.transaction() as db:
                    notified = db.execute("SELECT 1 FROM gallery_notice WHERE platform=? AND dm=?",(origin,dm)).fetchone()
                if not notified:
                    await say(f"私聊原图归「{self.group_name(group)}」，清理图库时群管理员可领取备份。")
                    with self.drafts.transaction() as db:
                        db.execute("INSERT OR IGNORE INTO gallery_notice VALUES (?,?)",(origin,dm))
        # A bound DM supplies the verified member ID for QQ nickname lookups,
        # while only group messages update the cached group nickname.
        self.inventory.observe(owner.group_scope, "个人画室" if owner.studio else self.group_name(group),
                               user, name if not dm or owner.studio else "")
        if not owner.studio:
            with self.drafts.transaction() as db:
                db.execute("INSERT OR REPLACE INTO gallery_route VALUES (?,?)",(scope,group))
        receipt = (owner.history_owner, group, str(mid or uuid.uuid4()))
        if dm:
            receipt = (origin, "dm", dm, receipt[-1])
        if not self.claim_message(receipt):
            return
        try:
            if (dm and action == "导出图库") or action in ("导出私聊图库","清空个人图库","清空个人记录"):
                if not dm:
                    raise ValueError(f"请在私聊中发送 /{action}。")
                if action in ("导出图库","导出私聊图库"):
                    if action == "导出图库" and not owner.studio:
                        if not body:
                            rows = [[("群聊和私聊", "/导出图库 全部"), ("仅私聊", "/导出私聊图库")]]
                            text = "选择要导出的本人原图"
                            await self.menu(event, text, markdown_text(text), rows, draft_menu=False, all_commands=True)
                            return
                        if body == "全部":
                            body = ""
                    await self.export_gallery(event, owner, dm, action, body, binding)
                elif action == "清空个人记录":
                    if body:
                        raise ValueError("请单独发送 /清空个人记录。")
                    await say(f"已清除 {self.drafts.clear_private_history(owner)} 条私聊记录。")
                else:
                    if body:
                        raise ValueError("请单独发送 /清空个人图库。")
                    await self.start_cleanup(event,"mine",owner,dm)
                return
            if action == "测试引用":
                quote = inspect_quote(event)
                parts = [f"{len(quote.text)} 字"] if quote.text else []
                if quote.urls and not quote.image_problem:
                    if self.reference_probe.locked():
                        raise ValueError("图片处理中，请稍后重试。")
                    async with self.reference_probe:
                        await reference_parameters(quote.urls, "")
                    parts.append(f"{len(quote.urls)} 张图片")
                result = "已读取 " + "、".join(parts) + "。" if parts else ""
                if quote.image_problem and (quote.urls or not quote.text):
                    result += quote.image_problem.rstrip("。") + "。"
                await say(result)
                return
            if action == "预设":
                await self.menu(event, *self.presets.command(owner, body), draft_menu=False, all_commands=True)
                return
            if action in ("图库权限", "导出图库", "清空群聊图库", "清空群聊记录"):
                if body and action != "导出图库":
                    await say(f"请单独发送 /{action}。")
                    return
                _, permission = await require_group_admin(
                    event, group, user, group_entries, operator(self.config))
                if action == "图库权限":
                    await say(permission + "。")
                    return
                if action == "清空群聊记录":
                    count = self.drafts.clear_group_history(owner)
                    await say(f"已清除本群 {count} 条记录。")
                    return
                if action == "清空群聊图库":
                    if self.exporting == owner.group_scope:
                        await say("图库导出中，请稍后重试。")
                        return
                    await self.start_cleanup(event,"group",owner,None)
                else:
                    await self.export_gallery(event, owner, None, action, body)
                return
            if action == "删除角色":
                if not re.fullmatch(r"[1-6]", body):
                    await say("用法：/删除角色 编号（1–6）")
                    return
                draft, _ = self.drafts.edit(owner, updates={f"角色{body}正向": "", f"角色{body}负向": ""})
                page = 2 if sum(i < int(body) for i in draft.roles()) >= 3 else 1
                await self.show_draft(event, owner, draft, page=page)
                return
            if action in ("清空草稿", "清空", "取消画图"):
                draft, _ = self.drafts.edit(owner, replacement=Draft())
                await self.show_draft(event, owner, draft)
                return
            if action in ("查看提示词", "覆盖草稿", "复制提示词"):
                parts = body.split()
                if len(parts) != 1:
                    raise ValueError(f"用法：/{action} 记录号")
                code = parts[0]
                snapshot = self.drafts.recipe(owner, code, shared=True)
                if action == "覆盖草稿":
                    draft, _ = self.drafts.edit(owner, replace_fields=snapshot.fields)
                    await self.show_draft(event, owner, draft, preview=False)
                    return
                if action == "复制提示词":
                    text, _ = snapshot.effective().text("本次出图提示词", preview=False)
                else:
                    text = snapshot.history_text()
                api = getattr(getattr(event, "bot", None), "api", None)
                if len(text) > 4500 and api and mid:
                    data = text.encode("utf-8")
                    try:
                        await send_archive(api, group, mid, io.BytesIO(data), len(data), f"提示词-{code}.txt",
                                           dm=dm, authorize=(lambda: self.check_binding(binding, dm)) if dm else None)
                    except ValueError:
                        raise
                    except Exception as exc:
                        raise ValueError(f"文件送达未确认，可重发 /{action} {code}。") from exc
                else:
                    for start in range(0, len(text), 1500):
                        await say(text[start:start + 1500])
                return
            if action in ("画图","草稿"):
                direction = DIRECTIONS.get(body) if action=="画图" else None
                field = FIELD.fullmatch(body) if action=="画图" and ("\n" not in body or MULTILINE_EDIT.match(body)) else None
                if body and not (field or direction or (action=="草稿" and body in ("1","2"))):
                    raise ValueError("用法：/画图 画面正向 提示词")
                updates = {}
                edited_role = None
                if field:
                    label, number, polarity, value = field.groups()
                    edited_role = int(number) if number else None
                    updates[field_key(label, number, polarity)] = value.strip()
                draft, _ = self.drafts.edit(owner, direction, updates)
                await self.show_draft(event, owner, draft, page=2 if action=="草稿" and body=="2" else 1, edited_role=edited_role)
                return

            key = hashlib.sha256(json.dumps(receipt).encode()).hexdigest()
            if action in NAI_ACTIONS:
                await self.nai_image(event, owner, binding, dm, key, action, body)
            elif action in ("DS整理", "DS提问"):
                await self.deepseek_command(event, owner, binding, dm, action, body, key)
        except Withdrawn:
            return
        except ValueError as error:
            await say(str(error))
        except (OSError, sqlite3.Error):
            await say("绘图数据读写失败，请联系管理员。")
