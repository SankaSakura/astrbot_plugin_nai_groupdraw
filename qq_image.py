import asyncio
import base64
import hashlib
from html import escape
from urllib.parse import quote

import aiohttp
from astrbot.api import logger
from yarl import URL

from .menu import button_payload, prompt_buttons
from .qq_gallery import field, qq_request


class DeliveryUnknown(Exception):
    """A QQ send may have succeeded. Retrying could post a second copy."""


async def send_gallery_image(event, image, dm, engine, *, authorize=None):
    """Request a QQ message receipt for precise gallery lookups on a later reply."""
    from astrbot.api.message_components import Image
    mid = getattr(event.message_obj, "message_id", None)
    api = getattr(getattr(event, "bot", None), "api", None)
    group = event.get_group_id()
    info = None
    if (api and mid and (group or dm) and len(image) <= 10_000_000
            and event.get_platform_name() == "qq_official"):
        target = "/v2/users/" + quote(dm, safe="") if dm else "/v2/groups/" + quote(group, safe="")
        try:
            media = await qq_request(api, "POST", target + "/files", json={
                "file_type": 1, "file_name": engine + "-001.png", "srv_send_msg": False,
                "file_data": base64.b64encode(image).decode("ascii"),
            })
            info = field(media, "file_info")
        except Exception as exc:
            if str(getattr(exc, "code", "")) == "40034006" or "40034006" in str(exc) or "消息内容违规" in str(exc):
                raise
            logger.info(f"QQ image upload unavailable ({type(exc).__name__})")
    if authorize:
        authorize()
    if not info:
        return await event.send(event.chain_result([Image.fromBytes(image)]))
    # Do not resend on a send-stage timeout; the first message may have arrived.
    result = await qq_request(api, "POST", target + "/messages", json={
        "msg_type": 7, "msg_id": mid, "msg_seq": 2, "content": " ", "media": {"file_info": info},
    })
    if result is None:
        raise DeliveryUnknown()
    return result


async def put_png(url, image):
    target = URL(url, encoded=True)
    if target.scheme != "https" or not target.host:
        raise ValueError("QQ 图片上传地址无效，请稍后重试。")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=35)) as session:
        async with session.put(target, data=image, headers={"Content-Type": "image/png"},
                               allow_redirects=False) as response:
            if not 200 <= response.status < 300:
                raise ValueError(f"QQ 图片上传失败（HTTP {response.status}），请稍后重试。")
            return response.headers["ETag"].strip('"')


async def send_image_card(api, group, member, message_id, image, size, code, *, dm=None, authorize=None):
    from botpy.http import Route

    request = api._http.request
    base = "/v2/media-images"
    task = await request(Route("POST", base + "/prepare"), json={
        "file_name": "NAI-001.png", "file_size": len(image), "content_type": "image/png",
        "md5": hashlib.md5(image).hexdigest(), "sha1": hashlib.sha1(image).hexdigest(),
    })
    etag = await put_png(task["presigned_url"], image)
    material = await request(Route("POST", base + "/complete"), json={
        "upload_id": task["upload_id"], "md5": etag,
    })
    image_id = material["image_id"]
    try:
        width, height = size
        text = f'![绘图 #{width}px #{height}px]({material["url"]})'
        if not dm:
            text = f'<qqbot-at-user id="{escape(str(member), quote=True)}" />\n\n' + text
        keyboard = button_payload([
            [("按原设置重画", "/原设置重画 " + code), ("用我的预设重画", "/我的预设重画 " + code)],
            prompt_buttons(code),
        ])
        payload = dict(msg_type=2, msg_id=message_id, msg_seq=2, markdown={"content": text}, keyboard=keyboard)
        if authorize:
            authorize()
        try:
            if dm:
                result = await request(Route("POST", f"/v2/users/{quote(dm, safe='')}/messages"), json=payload)
            else:
                result = await api.post_group_message(group_openid=group, **payload)
        except aiohttp.ClientConnectorError:
            raise
        except aiohttp.ClientResponseError as exc:
            if 400 <= exc.status < 500:
                raise
            raise DeliveryUnknown() from exc
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            raise DeliveryUnknown() from exc
        if result is None:
            raise DeliveryUnknown()
        return result
    finally:
        # QQ copies the image into the sent message. Release only this upload.
        try:
            await request(Route("DELETE", f"{base}/{quote(image_id, safe='')}/delete"))
        except Exception as exc:
            logger.warning(f"QQ material cleanup failed ({type(exc).__name__})")
