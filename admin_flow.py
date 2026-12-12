"""QQ operator commands and the read-only AstrBot status view."""
import asyncio
import sqlite3

from astrbot.api import logger

from . import admin_menu
from .gallery_stats import collect_gallery, gallery_caption, render_gallery_report
from .management import operator, studio_list
from .menu import identifiers, markdown_text
from .qq_gallery import verified_sender
from .qq_image import send_gallery_image
from .runtime_status import collect_status, status_text


ADMIN_ACTIONS = {"管理", "群管理", "画室管理", "服务器状态", "图库统计"}


class AdminFlow:
    def register_status_view(self, context):
        # Older AstrBot builds do not provide a verified dashboard username.
        # On those builds QQ is the only entry point. Never run a public server.
        self.status_enabled = True
        self.report_lock = asyncio.Lock()
        register = getattr(context, "register_web_api", None)
        if not callable(register):
            return
        try:
            from astrbot.api.web import json_response, request
        except ImportError:
            return
        try:
            register("/astrbot_plugin_nai_groupdraw/status", self.web_status, ["GET"], "群聊画图 · 运行状态")
        except Exception as exc:
            logger.warning(f"groupdraw: WebUI status unavailable ({type(exc).__name__})")

    async def status_data(self):
        queues = {"NAI": self.nai_queue.snapshot()}
        return await asyncio.to_thread(collect_status, self, queues, self.activity.snapshot())

    async def web_status(self):
        from astrbot.api.web import json_response, request
        def allowed():
            name = self.config.get("status_web_username")
            return (self.status_enabled and isinstance(name, str) and bool(name.strip())
                    and getattr(request, "username", None) == name.strip())
        denial = {"state": "denied", "message": "请在插件配置的「状态面板管理员」中填写本人的 WebUI 登录名。"}
        if not allowed():
            return json_response(denial)
        try:
            metrics = await self.status_data()
        except (OSError, sqlite3.Error, ValueError, TypeError):
            return json_response({"state": "error", "message": "状态暂不可读，请稍后刷新。"})
        return json_response({"state": "ok", "metrics": metrics} if allowed() else denial)

    def require_operator(self, event, dm):
        if (not dm or dm != operator(self.config) or dm in identifiers(self.config.get("blocked_users"))
                or not verified_sender(event, dm)):
            raise ValueError("仅限总管理员私聊使用。")

    async def gallery_report(self, event, dm):
        if self.report_lock.locked():
            raise ValueError("正在统计图库，请稍后重试。")
        async with self.report_lock:
            def authorize():
                self.require_operator(event, dm)
            try:
                data = await asyncio.to_thread(collect_gallery, self.inventory, self.config)
            except (OSError, sqlite3.Error, ValueError) as exc:
                raise ValueError("图库统计失败，请检查图库目录。") from exc
            authorize()
            try:
                image, chinese = await asyncio.to_thread(render_gallery_report, data)
                authorize()
                await send_gallery_image(event, image, dm, "Gallery", authorize=authorize)
                if chinese:
                    return
            except Exception as exc:
                logger.warning(f"groupdraw: gallery chart unavailable ({type(exc).__name__})")
            authorize()
            await event.send(event.plain_result(gallery_caption(data)))

    async def admin_command(self, event, dm, action, body):
        self.require_operator(event, dm)
        origin = event.get_platform_id()
        say = lambda message: event.send(event.plain_result(message))
        if action in ("管理", "画室管理") and not body:
            text, rows = admin_menu.page(action)
            await self.menu(event, text, markdown_text(text), rows, draft_menu=False, all_commands=True)
            return
        if action in ("管理", "服务器状态", "图库统计") and body:
            raise ValueError(f"请单独发送 /{action}。")
        if action == "服务器状态":
            details = await self.status_data()
            self.require_operator(event, dm)
            await say(status_text(details))
            return
        if action == "图库统计":
            await self.gallery_report(event, dm)
            return
        if action == "画室管理":
            if body == "列表":
                await say(studio_list(self.config, origin))
                return
            verb, *args = body.split()
            if verb not in admin_menu.STUDIO_USAGE:
                raise ValueError("请发送 /画室管理 查看用法。")
            body = " ".join(["个人额度" if verb == "额度" else verb, *args])
        result = self.accounts.manage(origin, body, self.config)
        if action == "群管理" and not body:
            rows = [[("添加群", "/群管理 添加 "), ("调整额度", "/群管理 额度 "), ("改备注", "/群管理 备注 ")],
                    [("返回管理", "/管理")]]
            await self.menu(event, result, markdown_text(result), rows, draft_menu=False, all_commands=True)
        else:
            await say(result)
