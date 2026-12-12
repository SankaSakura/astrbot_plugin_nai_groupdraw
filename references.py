"""Resolve QQ replies and prepare attachments for NovelAI and DeepSeek."""
import asyncio
import ipaddress
import re
import socket
import unicodedata
from dataclasses import dataclass
from urllib.parse import urlsplit

import aiohttp
from aiohttp.resolver import ThreadedResolver

from .drawing import MODES
from .image_input import IMAGE_SLOT, MAX_BYTES, MAX_SOURCE_BYTES, encode_image
from .qq_gallery import field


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
            raise ValueError("引用不明确，请只回复一条消息。")
        ref_idx = next(iter(indices), None)
    return tuple(str(value) if value is not None else "" for value in (ref_id, ref_idx))


def reply_envelope(event, raw):
    # QQ sometimes omits the target ID on an actual reply. Unindexed
    # msg_elements alone can also accompany a standalone keyboard command.
    return bool(field(raw, "message_reference") or str(field(raw, "message_type")) == "103"
                or (getattr(event, "message_str", "") or "").lstrip().startswith("[引用消息"))


def image_urls(event):
    raw = raw_message(event)
    urls = attachment_urls(field(raw, "attachments"))
    # A flattened chain can contain a quoted image indistinguishable from a
    # current attachment. Prefer its actual envelope on reply events.
    if not (urls or field(raw, "msg_elements") or reply_envelope(event, raw) or any(quote_ids(raw))):
        urls = component_images(getattr(event.message_obj, "message", []))
    rendered = (getattr(event, "message_str", "") or "").lstrip()
    if not urls and (field(raw, "attachments") or rendered.startswith(("[附件", "[图片"))):
        raise ValueError("未读取到图片，请重新附图。")
    if urls and not all(urls):
        raise ValueError("图片地址不完整，请重新附图。")
    return urls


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
            return "引用消息中没有图片"
        if not all(self.urls):
            return "图片地址不完整"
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


def _quote_target(event, raw, elements, ref_id, ref_idx):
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
    unmatched = "无法定位原消息。"
    if elements and len(targets) != 1:
        return None, unmatched
    target = targets[0] if targets else None
    if ref_idx and field(target, "msg_idx") is not None and str(field(target, "msg_idx")) != ref_idx:
        return None, unmatched
    if field(target, "group_openid") and field(target, "group_openid") != event.get_group_id():
        return None, "原消息来自其他群"
    return target, ""


def inspect_quote(event):
    raw = raw_message(event)
    ref_id, ref_idx = quote_ids(raw)
    elements = field(raw, "msg_elements") or []
    if not (ref_id or ref_idx):
        if reply_envelope(event, raw):
            return QuotedMessage([], "无法定位原消息。", True)
        detail = ("无法定位原消息，请重新回复。" if elements
                  else "请回复原消息发送指令。")
        return QuotedMessage([], detail, False)

    target, problem = _quote_target(event, raw, elements, ref_id, ref_idx)
    if problem:
        return QuotedMessage([], problem, True)
    reply = matching_reply(event, ref_id, ref_idx) if len(elements) <= 1 else None
    if target is None and reply is None:
        return QuotedMessage([], "无法定位原消息。", True)
    text = quoted_text(field(target, "content"))
    urls = attachment_urls(field(target, "attachments"))
    if reply:
        text = text or reply_text(reply)
        urls = urls or component_images(field(reply, "chain"))
    problem = "" if text or urls else "引用消息中没有可读取的文字或图片"
    return QuotedMessage(urls, problem, True, located=True, text=text)


def ds_quote(event, body):
    direct = image_urls(event)
    quote = inspect_quote(event)
    if quote.explicit and quote.problem:
        if direct and body:
            return QuotedMessage([], "", False)
        raise ValueError(quote.problem.rstrip("。") + "，请重新引用或粘贴原文。")
    if not direct and quote.urls and quote.image_problem:
        raise ValueError(quote.image_problem.rstrip("。") + "，请重新附图。")
    if len(quote.text) > MAX_QUOTE_CHARS:
        raise ValueError(f"引用超过 {MAX_QUOTE_CHARS} 字，请截取所需段落。")
    if not quote.text and not quote.urls:
        # An unindexed context can accompany an ordinary standalone command.
        # Never guess its first message, even for a bare "画出来".
        needs_quote = re.search(r"这段话|这段文字|这句话|引用的?(?:原文|文字|文本|说法)|上面这段", body)
        bare_request = re.fullmatch(r"(?:请|帮我)?(?:画出来|事实核查|核查一下|核查|这是真的吗)[。？?！!]*", body)
        missing_context = not body and field(raw_message(event), "msg_elements")
        if (missing_context or bare_request or (needs_quote and not re.search(r"[:：\n「“]", body))) and not direct:
            raise ValueError("未收到引用，请回复原消息或粘贴原文。")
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
        raise ValueError("用法：/出图 参考模式：服装\n可选：" + "、".join(MODES))
    return MODES[value]


async def fetch_image(session, url, remaining):
    """Enforce the aggregate source limit even for chunked downloads."""
    url = _qq_image_url(url)
    try:
        async with session.get(url, allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError("参考图下载失败，请重新附图。")
            if response.content_length is not None and response.content_length > remaining:
                raise ValueError("图片合计超过 32 MiB，请压缩后重发。")
            data = bytearray()
            async for block in response.content.iter_chunked(65536):
                if len(data) + len(block) > remaining:
                    raise ValueError("图片合计超过 32 MiB，请压缩后重发。")
                data.extend(block)
            return data
    except (aiohttp.ClientError, asyncio.TimeoutError) as error:
        raise ValueError("参考图下载失败，请重新附图。") from error


def _qq_image_host(host):
    return bool(host and re.fullmatch(r"[a-z0-9.-]+", host)
                and (host.endswith(".qpic.cn") or host in {
                    "qpic.cn", "q.qq.com", "qqbot.ugcimg.cn", "pic.c2c.qq.com",
                    "multimedia.nt.qq.com", "multimedia.nt.qq.com.cn",
                }))


def _qq_image_url(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("缺少参考图地址，请重新附图。")
    value = value.strip()
    if value.startswith("//"):
        value = "https:" + value
    elif "://" not in value:
        value = "https://" + value
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        if (parsed.scheme not in ("http", "https") or not _qq_image_host(host)
                or parsed.netloc.lower() not in (host, host + ":443")
                or "\\" in value or any(ord(c) < 32 for c in value)):
            raise ValueError
    except ValueError:
        raise ValueError("仅支持 QQ 图片附件，请重新附图。") from None
    return parsed._replace(scheme="https", netloc=host, fragment="").geturl()


class _QQImageResolver(ThreadedResolver):
    """Pin the public addresses actually used for the request, without a second lookup."""
    async def resolve(self, host, port=0, family=socket.AF_INET):
        if not _qq_image_host(host):
            raise OSError("Unknown QQ attachment host")
        addresses = await super().resolve(host, port, family)
        for address in addresses:
            ip = ipaddress.ip_address(address["host"])
            ip = getattr(ip, "ipv4_mapped", None) or ip
            if not ip.is_global or ip.is_multicast or ip.is_reserved:
                raise OSError("Invalid QQ attachment address")
        return addresses


def qq_image_session():
    connector = aiohttp.TCPConnector(resolver=_QQImageResolver(), use_dns_cache=False)
    return aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=25),
                                 trust_env=False)


async def reference_parameters(urls, body):
    if not urls:
        return {}
    mode = reference_mode(body)
    images = []
    remaining = MAX_SOURCE_BYTES
    encoded_size = 0
    async with qq_image_session() as session:
        for url in urls:
            async with IMAGE_SLOT:
                data = await fetch_image(session, url, remaining)
                remaining -= len(data)
                encoded = await asyncio.to_thread(encode_image, data)
                del data
            encoded_size += len(encoded)
            if encoded_size > 2 * MAX_BYTES:
                raise ValueError("参考图编码后合计超过 32 MiB，请减少附图。")
            images.append(encoded)
    return reference_payload(images, mode)


def reference_payload(images, mode):
    return {
        "director_reference_images": images,
        "director_reference_descriptions": [
            {"caption": {"base_caption": mode, "char_captions": []}} for _ in images],
        "director_reference_strength_values": [1.0] * len(images),
        "director_reference_secondary_strength_values": [0.0] * len(images),
        "director_reference_information_extracted": [1.0] * len(images),
    }
