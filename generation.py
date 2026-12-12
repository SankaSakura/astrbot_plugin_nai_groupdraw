"""NovelAI submission, permissions and accounting."""
import asyncio
import io
import os
import re
import shutil
import sqlite3
import zipfile

import aiohttp
from astrbot.api import logger

from .delivery import DeliveryFlow
from .drawing import build_request, history_request
from .quota import group_limit, matching_groups, studio_limit
from .references import MODES, reference_parameters, reference_payload


class Rejected(ValueError):
    """Upstream confirmed it did not accept the request."""

ENDPOINT = "https://image.novelai.net/ai/generate-image"
MAX_BYTES = 16 * 1024 * 1024
NO_SPACE = "服务器空间不足，请联系管理员。"

async def generate(token, payload):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/zip"}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=150)) as session:
        async with session.post(ENDPOINT, headers=headers, json=payload, allow_redirects=False) as response:
            if response.status not in (200, 201):
                messages = {401: "请管理员检查 Token。", 402: "请检查账户额度。",
                            403: "请检查订阅权限。", 429: "请求过多，请稍后重试。"}
                error = Rejected if response.status in (400, 401, 402, 403, 404, 413, 422, 429) else ValueError
                hint = messages.get(response.status, "请检查提示词。" if error is Rejected else "请联系管理员。")
                raise error(f"NAI 出图失败（HTTP {response.status}）。{hint}")
            archive = io.BytesIO()
            async for chunk in response.content.iter_chunked(65536):
                if archive.tell() + len(chunk) > MAX_BYTES:
                    raise ValueError("NAI 返回的图片超过 16 MiB。")
                archive.write(chunk)
    return unpack_images(archive)

def unpack_images(archive):
    images = []
    total = 0
    with zipfile.ZipFile(archive) as bundle:
        for entry in bundle.infolist():
            if entry.is_dir() or not entry.filename.lower().endswith(".png"):
                continue
            total += entry.file_size
            if total > MAX_BYTES:
                raise ValueError("NAI 返回的图片超过 16 MiB。")
            image = bundle.read(entry)
            if image.startswith(b"\x89PNG\r\n\x1a\n"):
                images.append(image)
    if images:
        return images
    raise ValueError("NAI 未返回有效图片。")


class GenerationFlow(DeliveryFlow):
    def check_nai_access(self, event, owner, binding, dm):
        if dm:
            self.check_binding(binding,dm)
        if (not owner.user or self.blocked_sender(event, event.get_group_id(), owner.user, dm)
                or (not owner.studio and not matching_groups(self.config, owner.group))):
            raise ValueError("无绘图权限。")

    def nai_limit(self, owner):
        if owner.studio:
            return studio_limit(self.config, owner.platform, owner.user)
        return group_limit(self.config, owner.group)

    def nai_token(self, user):
        bindings = str(self.config.get("member_tokens") or "").strip()
        if bindings:
            # Mappings contain environment variable names, not members' credentials.
            names = {}
            for item in bindings.splitlines():
                member, eq, name = item.partition("=")
                if eq and re.fullmatch(r"NOVELAI_TOKEN_[A-Za-z0-9_]+", name.strip()):
                    names[member.strip()] = name.strip()
            token = os.getenv(names[user], "").strip() if user in names else ""
            if not token:
                raise ValueError("请联系管理员绑定个人 NAI Token。")
        else:
            token = (os.getenv("NOVELAI_TOKEN") or self.config.get("api_token") or "").strip()
        if not token:
            raise ValueError("请联系管理员配置 NAI Token。")
        return token

    async def request_image(self, event, draft, key, owner, acknowledge, *, epoch, source_id=None, reference_body=None,
                            binding=None, dm=None, ds_reference=None, urls=(), source="附图", reuse=None):
        self.check_nai_access(event, owner, binding, dm)
        self.nai_token(owner.user)
        self.drafts.active_reference = reuse.cache_id if reuse else None
        try:
            if shutil.disk_usage(self.gallery_root).free < MAX_BYTES + 128 * 1024 * 1024:
                raise ValueError(NO_SPACE)
            cached_images = None
            if reuse:
                cached_images = await asyncio.to_thread(self.drafts.reference_images, reuse)
                if not cached_images:
                    raise ValueError("参考图已失效，请重新附图。")
            try:
                limit = self.nai_limit(owner)
                self.budget.reserve(key, limit, group_scope=owner.group_scope, label="个人画室 NAI" if owner.studio else "本群 NAI")
            except sqlite3.Error as error:
                raise ValueError("额度暂不可用，请稍后重试。") from error
            payload = None
            try:
                payload = build_request(draft.effective().drawing(), draft.original_request)
                if urls:
                    payload["parameters"].update(await reference_parameters(urls, reference_body))
                elif reuse:
                    payload["parameters"].update(reference_payload(cached_images, MODES[reference_body]))
                    del cached_images
                draft.original_request = history_request(payload)
                if acknowledge:
                    params = payload["parameters"]
                    notice = f"NAI 出图中 · {draft.direction}"
                    if ds_reference and ds_reference.text:
                        notice += f" · 引用 {len(ds_reference.text)} 字"
                    if reference_body is not None:
                        descriptions = params.get("director_reference_descriptions", [])
                        if descriptions:
                            mode = descriptions[0]["caption"]["base_caption"]
                            label = next(name for name, code in MODES.items() if code == mode)
                            notice += f" · {label}参考 {len(descriptions)} 张（{source}）"
                    await event.send(event.plain_result(notice))
                self.check_nai_access(event, owner, binding, dm)
                if self.nai_limit(owner) != limit:
                    raise ValueError("NAI 上限已调整，请重发。")
                if source_id:
                    with self.drafts.transaction() as db:
                        if not self.drafts.source_exists(db, owner, source_id, reuse):
                            raise ValueError("重画记录已清除，请重新出图。")
                token = self.nai_token(owner.user)
            except BaseException:
                if payload is not None:
                    payload["parameters"].pop("director_reference_images", None)
                self.budget.release(key)
                raise
            try:
                logger.info(f"groupdraw {key[:12]}: submitting to NovelAI")
                image = await self.activity.generate(generate(token, payload))
                inputs = None if reuse else payload["parameters"].get("director_reference_images")
            except Rejected:
                self.budget.release(key)
                raise
            except aiohttp.ClientConnectorError as error:
                self.budget.release(key)
                raise ValueError("无法连接 NAI，未扣额度。") from error
            except (aiohttp.ClientError, asyncio.TimeoutError, zipfile.BadZipFile) as error:
                raise ValueError("NAI 出图结果未知，已占用 1 个名额，请勿重复提交。") from error
            finally:
                payload["parameters"].pop("director_reference_images", None)
            try:
                self.budget.complete(key)
            except sqlite3.Error:
                # The committed reservation still counts from the submission time.
                logger.warning(f"groupdraw {key[:12]}: quota timestamp update failed")
            logger.info(f"groupdraw {key[:12]}: received {len(image)} PNG(s), {sum(map(len, image))} bytes")
            try:
                code = await asyncio.to_thread(self.drafts.remember, owner, draft, epoch,
                                               images=inputs, reuse=reuse, source_id=source_id)
            except (sqlite3.Error, ValueError, OSError) as exc:
                # A failed cache transaction cannot prevent delivery of a paid result.
                logger.warning(f"groupdraw {key[:12]}: history write failed ({type(exc).__name__})")
                code = None
            finally:
                del inputs
            return image, code
        finally:
            self.drafts.active_reference = None
