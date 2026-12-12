"""QQ group role checks and passive file replies using botpy's authenticated client."""
import asyncio
import base64
import hashlib
from urllib.parse import quote, urlsplit

import aiohttp
from astrbot.api import logger

from .menu import identifiers


def field(obj, key):
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def verified_sender(event, dm):
    """Match the adapter's sender to the author of the QQ event."""
    from .references import raw_message

    if event.get_platform_name() != "qq_official" or not event.get_platform_id():
        return False
    raw = raw_message(event)
    author = field(raw, "author")
    group, sender = event.get_group_id(), event.get_sender_id()
    if group:
        member = field(author, "member_openid") or field(author, "id")
        return bool(not dm and sender and member and field(raw, "group_openid") == group
                    and sender in (member, field(author, "id")) and event.get_self_id())
    return bool(dm and not field(raw, "group_openid") and
                field(author, "user_openid") == dm and sender == dm)


def retain_event_roles():
    """Keep QQ's author role when older botpy models discard it during parsing."""
    try:
        from botpy.message import GroupMessage
        original = GroupMessage._User
        if not isinstance(original, type):
            return None
        if "_groupdraw_users" in vars(original):
            original._groupdraw_users += 1
            return original
        probe = {"id": "probe", "member_openid": "probe", "member_role": "owner"}
        if field(original(probe), "member_role") == "owner":
            return None
    except (ImportError, AttributeError, TypeError, KeyError):
        return None

    class GroupUserWithRole(original):
        _groupdraw_users = 1

        def __init__(self, data, *args, **kwargs):
            super().__init__(data, *args, **kwargs)
            self.member_role = field(data, "member_role")

    GroupMessage._User = GroupUserWithRole
    return GroupUserWithRole


def release_event_roles(model):
    if model is None:
        return
    from botpy.message import GroupMessage
    model._groupdraw_users -= 1
    if not model._groupdraw_users and GroupMessage._User is model:
        GroupMessage._User = model.__bases__[0]


async def qq_request(api, method, path, **kwargs):
    from botpy.http import Route
    return await api._http.request(Route(method, path), **kwargs)


async def require_group_admin(event, group, user, group_entries, global_admins=None):
    raw = getattr(event.message_obj, "raw_message", None)
    payload = field(raw, "d") or raw
    author = field(payload, "author")
    api = getattr(getattr(event, "bot", None), "api", None)
    member_id = field(author, "member_openid") or field(author, "id")
    if (not api or field(payload, "group_openid") != group
            or not member_id or user not in (member_id, field(author, "id"))):
        raise ValueError("无法确认群成员身份，请在本群重新发送指令。")
    if user in identifiers(global_admins):
        return api, "已确认你是总管理员"
    role = field(author, "member_role")
    lookup_note = "无法识别 QQ 群角色"
    if role not in ("owner", "admin", "member"):
        path = f"/v2/groups/{quote(group, safe='')}/members/{quote(member_id, safe='')}"
        try:
            member = await qq_request(api, "GET", path)
        except Exception as error:
            code = str(getattr(error, "code", ""))
            lookup_note = "QQ 群成员查询失败"
            if code.isascii() and code.isdecimal() and len(code) <= 10:
                lookup_note += f"（错误码 {code}）"
            logger.info(f"{lookup_note} ({type(error).__name__})")
        else:
            if field(member, "member_openid") not in (None, member_id):
                raise ValueError("QQ 群成员标识不符，请在本群重新发送指令。")
            role = field(member, "member_role")
    if role in ("owner", "admin"):
        return api, "已确认你是本群" + ("群主" if role == "owner" else "管理员")
    if role == "member":
        raise ValueError("仅限总管理员、本群群主或管理员使用。")
    if len(group_entries) == 1 and user in identifiers(group_entries[0].get("gallery_admins")):
        return api, "已确认你有本群图库管理权限"
    raise ValueError(f"{lookup_note}。请在私聊中发送 /标识，再请管理员将你的标识填入本群「图库管理员」。")


def file_hashes(file):
    md5, sha1, prefix = hashlib.md5(), hashlib.sha1(), hashlib.md5()
    remaining = 10002432
    while block := file.read(1024 * 1024):
        md5.update(block)
        sha1.update(block)
        if remaining:
            part = block[:remaining]
            prefix.update(part)
            remaining -= len(part)
    file.seek(0)
    return {"md5": md5.hexdigest(), "sha1": sha1.hexdigest(), "md5_10m": prefix.hexdigest()}


async def chunk_upload(api, path, file, size, name):
    hashes = await asyncio.to_thread(file_hashes, file)
    plan = await qq_request(api, "POST", path + "/upload_prepare", json={
        "file_type": 4, "file_name": name, "file_size": str(size), **hashes})
    if plan.get("file_info"):
        return plan
    upload = plan["upload_id"]
    parts = sorted(plan.get("parts") or [], key=lambda p: int(p.get("index", p.get("part_index"))))
    if not parts:
        raise ValueError("QQ 未返回上传分片，请稍后重试。")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as session:
        for part in parts:
            url = part.get("presigned_url") or part.get("upload_url")
            if not url or urlsplit(url).scheme != "https":
                raise ValueError("QQ 文件上传地址无效，请稍后重试。")
            index = int(part.get("index", part.get("part_index")))
            length = min(int(part.get("block_size") or plan["block_size"]), size - file.tell())
            if length <= 0:
                raise ValueError("QQ 上传分片大小无效，请重新打包。")
            # Stream this part without allocating the whole ZIP or even a
            # whole platform-sized part in the VPS process.
            checksum = hashlib.md5()
            async def blocks():
                remaining = length
                while remaining:
                    block = await asyncio.to_thread(file.read, min(remaining, 256 * 1024))
                    if not block:
                        raise OSError("ZIP 文件不完整，请重新打包。")
                    checksum.update(block)
                    remaining -= len(block)
                    yield block
            async with session.put(url, data=blocks(), headers={"Content-Length": str(length)},
                                   allow_redirects=False) as response:
                response.raise_for_status()
                if response.status // 100 != 2:
                    raise ValueError("QQ 文件上传失败，请稍后重试。")
            await qq_request(api, "POST", path + "/upload_part_finish", json={
                "upload_id": upload, "part_index": index, "block_size": str(length),
                "md5": checksum.hexdigest()})
    if file.tell() != size:
        raise ValueError("ZIP 文件上传不完整，请稍后重试。")
    return await qq_request(api, "POST", path + "/files", json={
        "upload_id": upload, "file_type": 4, "file_name": name, "srv_send_msg": False})


async def send_archive(api, group, mid, file, size, name, *, dm=None, authorize=None):
    path = f"/v2/users/{quote(dm, safe='')}" if dm else f"/v2/groups/{quote(group, safe='')}"
    if size <= 5 * 1024 * 1024:
        encoded = base64.b64encode(file.read()).decode("ascii")
        result = await qq_request(api, "POST", path + "/files", json={
            "file_type": 4, "file_name": name, "file_data": encoded, "srv_send_msg": False})
    else:
        result = await chunk_upload(api, path, file, size, name)
    info = result.get("file_info")
    if not info:
        raise ValueError("QQ 未返回文件凭据，请稍后重试。")
    if dm and authorize is None:
        raise ValueError("无法确认文件接收权限，请在私聊中重新发送指令。")
    if authorize is not None:
        authorize()
    if dm:
        sent = await qq_request(api, "POST", path + "/messages", json={
            "msg_id": mid, "msg_seq": 1, "msg_type": 7, "content": " ", "media": {"file_info": info}})
    else:
        sent = await api.post_group_message(group_openid=group, msg_id=mid, msg_seq=1,
                                            msg_type=7, media={"file_info": info})
    if not sent or not field(sent, "id"):
        raise ValueError("QQ 未确认文件送达，请查看收件记录。")
