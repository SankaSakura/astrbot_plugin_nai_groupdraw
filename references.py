"""Resolve a QQ reply and prepare image attachments for NovelAI."""
import asyncio
import base64
import io
import math
import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import urlsplit

import aiohttp
from PIL import Image, ImageOps

from .qq_gallery import field


MODES = {"角色": "character", "画风": "style", "服装": "costume", "角色+画风": "character&style"}
MAX_BYTES = 16 * 1024 * 1024
MAX_QUOTE_CHARS = 4000


def attachment_urls(attachments):
    urls = []
    for attachment in attachments or []:
        mime = str(field(attachment, "content_type") or "").lower()
        name = str(field(attachment, "filename") or "").lower()
        if mime == "image" or mime.startswith("image/") or name.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
            urls.append(field(attachment, "url"))
    return urls


def raw_message(event):
    raw = getattr(event.message_obj, "raw_message", None)
    # AstrBot's QQ adapter exposes msg_elements on the model, but keeps the
    # message_scene containing the matching ref_msg_idx in the original data.
    payload = field(raw, "raw_data")
    if isinstance(payload, dict) and payload:
        raw = payload
    return field(raw, "d") or raw


def quote_ids(raw):
    ref_id = field(field(raw, "message_reference"), "message_id")
    ext = field(field(raw, "message_scene"), "ext") or []
    if isinstance(ext, dict):
        ref_idx = ext.get("ref_msg_idx")
    else:
        if isinstance(ext, str):
            ext = [ext]
        indices = {s.partition("=")[2] for s in ext
                   if isinstance(s, str) and s.startswith("ref_msg_idx=")}
        if len(indices) > 1:
            raise ValueError("QQ 返回了多个引用索引，请重新回复一条消息。")
        ref_idx = next(iter(indices), None)
    return tuple(str(value) if value is not None else "" for value in (ref_id, ref_idx))


def image_urls(event):
    raw = raw_message(event)
    urls = attachment_urls(field(raw, "attachments"))
    # A flattened chain can contain a quoted image indistinguishable from a
    # current attachment. Prefer its actual envelope on reply events.
    if urls or field(raw, "msg_elements") or str(field(raw, "message_type")) == "103" or any(quote_ids(raw)):
        return urls
    return component_images(getattr(event.message_obj, "message", []))


def component_images(parts):
    from astrbot.api.message_components import Image as QQImage
    return [getattr(part, "url", None) or getattr(part, "file", None)
            for part in parts or [] if isinstance(part, QQImage)]


@dataclass
class QuotedMessage:
    urls: list
    problem: str
    explicit: bool
    located: bool = False
    text: str = ""

    @property
    def image_problem(self):
        if self.problem:
            return self.problem
        if not self.urls:
            return "引用内容没有结构化图片附件"
        if not all(self.urls):
            return "QQ 未提供完整的图片下载地址"
        return ""


def quoted_text(content):
    if not isinstance(content, str):
        return ""
    # QQ sometimes renders media placeholders and attachment details as text.
    content = re.sub(r"(?m)^[ \t]*\[附件\d*\]\s*类型[：:][^\n]*", "", content)
    content = re.sub(r"<(?:qqbot-at-user|qqbot-at-everyone)\b[^>]*?/>|<@!?[^>]+>", "@成员", content)
    return re.sub(r"\[图片\d*\]", "", content).strip()


def matching_reply(event, ref_id, ref_idx):
    from astrbot.api import message_components as components
    replies = [part for part in getattr(event.message_obj, "message", []) or []
               if isinstance(part, getattr(components, "Reply", ()))
               and field(part, "id") and str(part.id) in (ref_id, ref_idx)]
    return replies[0] if len(replies) == 1 else None


def reply_text(reply):
    content = field(reply, "message_str") or field(reply, "text")
    if not content:
        from astrbot.api.message_components import Plain
        content = "".join(part.text for part in field(reply, "chain") or [] if isinstance(part, Plain))
    return quoted_text(content)


def inspect_quote(event):
    raw = raw_message(event)
    ref_id, ref_idx = quote_ids(raw)
    elements = field(raw, "msg_elements") or []
    if not (ref_id or ref_idx):
        detail = ("收到消息上下文，但没有原消息 ID 或引用索引，无法定位原图或原文。" if elements
                  else "未收到可定位的引用，请长按原消息选「回复」后再发送指令。")
        return QuotedMessage([], detail, False)

    targets = []
    for element in elements:
        idx = field(element, "msg_idx")
        ids = (field(element, "message_id"), field(element, "id"), idx)
        if ((ref_idx and idx is not None and str(idx) == ref_idx) or
                (ref_id and any(str(value) == ref_id for value in ids if value is not None))):
            targets.append(element)
    if (not targets and ref_id and not ref_idx and str(field(raw, "message_type")) == "103"
            and len(elements) == 1 and all(field(elements[0], key) in (None, "") for key in ("msg_idx", "message_id", "id"))):
        targets = elements
    # AstrBot can build Reply from the first context item, even if QQ points
    # to a different item. Never use that component to guess between messages.
    unmatched = "QQ 提供了引用索引，但未返回可唯一匹配的原消息。"
    if elements and len(targets) != 1:
        return QuotedMessage([], unmatched, True)
    target = targets[0] if targets else None
    if ref_idx and field(target, "msg_idx") is not None and str(field(target, "msg_idx")) != ref_idx:
        return QuotedMessage([], unmatched, True)
    if field(target, "group_openid") and field(target, "group_openid") != event.get_group_id():
        return QuotedMessage([], "原消息来自其他群", True)

    reply = matching_reply(event, ref_id, ref_idx) if len(elements) <= 1 else None
    if target is None and reply is None:
        return QuotedMessage([], unmatched, True)
    text = quoted_text(field(target, "content"))
    urls = attachment_urls(field(target, "attachments"))
    if reply:
        text = text or reply_text(reply)
        urls = urls or component_images(field(reply, "chain"))
    problem = "" if text or urls else "QQ 未返回可读取的原文或图片附件"
    return QuotedMessage(urls, problem, True, located=True, text=text)


def ds_quote(event, body):
    quote = inspect_quote(event)
    if quote.explicit and quote.problem:
        raise ValueError(quote.problem.rstrip("。") + "。请重新回复，或把原文粘贴在指令后。")
    if len(quote.text) > MAX_QUOTE_CHARS:
        raise ValueError(f"引用原文超过 {MAX_QUOTE_CHARS} 字，请选取需要的部分粘贴在指令后。")
    if not quote.text and not quote.urls:
        # An unindexed context can accompany an ordinary standalone command.
        # Never guess its first message, even for a bare "画出来".
        needs_quote = re.search(r"这段话|这段文字|这句话|引用的?(?:原文|文字|文本|说法)|上面这段", body)
        bare_request = re.fullmatch(r"(?:请|帮我)?(?:画出来|事实核查|核查一下|核查|这是真的吗)[。？?！!]*", body)
        missing_context = not body and field(raw_message(event), "msg_elements")
        if (missing_context or bare_request or (needs_quote and not re.search(r"[:：\n「“]", body))) and not image_urls(event):
            raise ValueError("未收到可定位的引用文字，请回复原消息，或把原文粘贴在指令后。")
    return quote


def reference_mode(body):
    normalized = unicodedata.normalize("NFKC", body).strip()
    value = re.sub(r"^参考模式\s*:?\s*", "", normalized) or "角色"
    if value.startswith("`") and value.endswith("`"):
        value = value[1:-1].strip()
    value = re.sub(r"\s*\+\s*", "+", value)
    if value == "风格":
        value = "画风"
    if value not in MODES:
        raise ValueError("参考模式可填：" + "、".join(MODES) + "。例如 /出图 参考模式：服装")
    return MODES[value]


def encode_image(data):
    try:
        with Image.open(io.BytesIO(data)) as source:
            if source.width * source.height > 24_000_000:
                raise ValueError("参考图超过 2400 万像素，请缩小后重发。")
            image = ImageOps.exif_transpose(source).convert("RGBA")
        sizes = ((1024, 1536), (1472, 1472), (1536, 1024))
        ratio = image.width / image.height
        size = min(sizes, key=lambda wh: abs(math.log(ratio * wh[1] / wh[0])))
        fitted = ImageOps.contain(image, size, Image.Resampling.LANCZOS)
        canvas = Image.new("RGB", size)
        canvas.paste(fitted, ((size[0] - fitted.width) // 2, (size[1] - fitted.height) // 2), fitted)
        output = io.BytesIO()
        canvas.save(output, format="PNG")
        return base64.b64encode(output.getvalue()).decode("ascii")
    except (OSError, Image.DecompressionBombError, SyntaxError) as error:
        raise ValueError("参考图读取失败，请重新附上可打开的图片。") from error


async def fetch_image(session, url, remaining):
    if not isinstance(url, str) or not url.strip():
        raise ValueError("QQ 未提供参考图地址，请重新附图。")
    url = url.strip()
    if url.startswith("//"):
        url = "https:" + url
    elif "://" not in url:
        url = "https://" + url
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise ValueError("QQ 参考图地址不可用，请重新附图。")
    url = parts._replace(scheme="https").geturl()
    try:
        async with session.get(url, allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError("QQ 参考图下载失败，请重新附图。")
            data = bytearray()
            async for block in response.content.iter_chunked(65536):
                if len(data) + len(block) > remaining:
                    raise ValueError("参考图合计超过 16 MiB，请缩小图片后重发。")
                data.extend(block)
            return data
    except (aiohttp.ClientError, asyncio.TimeoutError) as error:
        raise ValueError("QQ 参考图下载失败，请重新附图。") from error


async def reference_parameters(urls, body):
    if not urls:
        return {}
    mode = reference_mode(body)
    images = []
    remaining = MAX_BYTES
    encoded_size = 0
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25)) as session:
        for url in urls:
            data = await fetch_image(session, url, remaining)
            remaining -= len(data)
            encoded = await asyncio.to_thread(encode_image, data)
            encoded_size += len(encoded)
            if encoded_size > 2 * MAX_BYTES:
                raise ValueError("参考图编码后过大，请减少本次附图。")
            images.append(encoded)
    return {
        "director_reference_images": images,
        "director_reference_descriptions": [
            {"caption": {"base_caption": mode, "char_captions": []}} for _ in images],
        "director_reference_strength_values": [1.0] * len(images),
        "director_reference_secondary_strength_values": [0.0] * len(images),
        "director_reference_information_extracted": [1.0] * len(images),
    }
