"""Deliver generated images to QQ and report delivery failures."""
import asyncio
import sqlite3

from astrbot.api import logger

from .gallery import Gallery
from .menu import markdown_text, prompt_buttons
from .qq_gallery import field as message_field
from .qq_image import DeliveryUnknown, send_image_card, send_gallery_image
from .references import raw_message

SAVE_FAILED = "原图保存失败，请及时保存图片。"

def content_rejected(error):
    # botpy versions differ: some expose the QQ code, others only its message.
    return (str(getattr(error, "code", "")) == "40034006"
            or "40034006" in str(error) or "消息内容违规" in str(error))


class DeliveryFlow:
    async def deliver_nai(self, event, owner, binding, dm, key, draft, images, code):
        say = lambda message: event.send(event.plain_result(message))
        mid = event.message_obj.message_id
        group, user = owner.group, owner.user
        image = images[0]
        saved = False
        try:
            gallery = Gallery(self.gallery_root, owner.group_scope, owner.user if dm else None)
            await asyncio.to_thread(gallery.save, key, images, public_owner=None if dm else owner.user)
            saved = True
        except (OSError, sqlite3.Error) as error:
            logger.error(f"groupdraw {key[:12]}: gallery save failed ({type(error).__name__})")
            try:
                await say(SAVE_FAILED)
            except Exception:
                logger.warning(f"groupdraw {key[:12]}: could not notify of gallery error")
        api = getattr(getattr(event, "bot", None), "api", None)
        member = message_field(message_field(raw_message(event), "author"), "member_openid")

        def authorize_image():
            self.check_nai_access(event, owner, binding, dm)

        authorize_image()
        if code and mid and api and self.config.get("buttons", True) and len(image) <= 10_000_000:
            try:
                await send_image_card(api, group, member or user,
                                      mid, image, (draft.original_request["parameters"]["width"],
                                                   draft.original_request["parameters"]["height"]), code, dm=dm,
                                      authorize=authorize_image)
                return
            except Exception as error:
                authorize_image()
                if content_rejected(error) or isinstance(error, DeliveryUnknown):
                    await self.delivery_notice(event, api, group, mid, key, error, code, saved=saved)
                    return
                logger.warning(f"groupdraw {key[:12]}: QQ card fallback ({type(error).__name__})")
        try:
            await send_gallery_image(event, image, dm, "NAI", authorize=authorize_image)
        except Exception as error:
            authorize_image()
            await self.delivery_notice(event, api, group, mid, key, error, code, saved=saved)
        else:
            if code:
                rows = [prompt_buttons(code)]
                await self.menu(event,"图片操作","图片操作",rows,draft_menu=False,all_commands=True,seq=4)
            else:
                await say("本次记录未保存，/再来一张 无法重画此图。")

    @staticmethod
    def delivery_message(rejected, saved, dm):
        reason = "未通过 QQ 审核" if rejected else "QQ 未确认送达"
        text = f"图片已生成，{reason}。"
        if not saved:
            return text + "原图保存失败。"
        if rejected:
            return text + "原图已保存。"
        return text + ("可发送 /导出私聊图库 领取原图。" if dm else "可联系群管理员导出原图。")

    async def delivery_notice(self, event, api, group, mid, key, error, code=None, *, saved):
        rejected = content_rejected(error)
        text = self.delivery_message(rejected, saved, not event.get_group_id())
        if code:
            buttons = [prompt_buttons(code)]
            await self.menu(event,text,markdown_text(text),buttons,draft_menu=False,all_commands=True,seq=4)
            return
        text += "提示词未保存。"
        detail = "QQ content rejected" if rejected else type(error).__name__
        logger.warning(f"groupdraw {key[:12]}: delivery failed ({detail})")
        try:
            if event.get_group_id() and api and mid and hasattr(api, "post_group_message"):
                result = await api.post_group_message(group_openid=group, msg_id=mid, msg_seq=4,
                                                      msg_type=0, content=text)
                if result is None:
                    logger.warning(f"groupdraw {key[:12]}: failure notice unconfirmed")
            else:
                await event.send(event.plain_result(text))
        except Exception as notice_error:
            logger.warning(f"groupdraw {key[:12]}: failure notice failed ({type(notice_error).__name__})")
