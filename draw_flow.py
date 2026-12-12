"""Prepare drawing requests before handing them to a provider."""
from .deepseek import request_options
from .drawing import saved_reference_mode
from .generation import GenerationFlow
from .questions import question
from .references import ds_quote, image_urls, inspect_quote


class DrawFlow(GenerationFlow):
    def preflight_nai(self, event, owner, binding, dm, key):
        self.check_nai_access(event, owner, binding, dm)
        self.nai_token(owner.user)
        self.budget.check_available(key, self.nai_limit(owner), group_scope=owner.group_scope,
                                    label="个人画室 NAI" if owner.studio else "本群 NAI")

    async def deepseek_command(self, event, owner, binding, dm, action, body, key):
        def check():
            if not self.config.get("deepseek_enabled", False):
                raise ValueError("DeepSeek 未启用。")
            self.check_nai_access(event, owner, binding, dm)

        check()
        if not event.message_obj.message_id:
            raise ValueError("缺少消息标识，请重发。")
        body, options = request_options(body)
        if action == "DS提问":
            answer = await question(event, owner, body, self.config, self.drafts.transaction, key, options)
            check()
            await event.send(event.plain_result(answer))
            return
        editing = action == "DS整理"
        quote = ds_quote(event, body)
        if quote.text and not body:
            if editing:
                raise ValueError("用法：/ds整理 修改要求")
            body = "请把引用原文描绘的场景画出来。"
        if editing and owner.studio:
            body = body.replace("个人预设", "本群预设").replace("画室预设", "本群预设")
        config = {"deepseek_model": self.config.get("deepseek_model"),
                  "deepseek_api_key": self.config.get("deepseek_api_key"),
                  "_ds_think": "--思考" in options, "_ds_web": "--联网" in options}
        prepared = await self.deepseek.prepare(config, owner, body, editing, key, quoted_text=quote.text)
        check()
        result = self.deepseek.execute(owner, body, editing, prepared)
        if editing:
            await event.send(event.plain_result(result))
            return
        return (*result, quote)

    @staticmethod
    def attached_images(event, reference_body, original_settings, candidate, ds_reference):
        reuse = None
        urls, source = [], "附图"
        if reference_body is not None or original_settings:
            urls = image_urls(event)
            if not urls:
                quote = ds_reference or inspect_quote(event)
                if quote.explicit and (not ds_reference or quote.urls):
                    if quote.image_problem:
                        raise ValueError(quote.image_problem.rstrip("。") + "，请直接附图。")
                    urls, source = quote.urls, "引用"
            if original_settings and urls:
                reference_body = reference_body or "角色"
            elif original_settings and reference_body is not None:
                if candidate is None:
                    raise ValueError("参考图已失效，请重新附图。")
                reuse, source = candidate, "复用"
        return dict(reference_body=reference_body, ds_reference=ds_reference,
                    urls=urls, source=source, reuse=reuse)

    async def nai_image(self, event, owner, binding, dm, key, action, body):
        self.preflight_nai(event, owner, binding, dm, key)
        # Freeze direct requests and redraws at entry. A DS plan is prepared
        # only after admission, and a changed context must never replace it.
        is_ds = action == "DS出图"
        source_id = None
        if is_ds:
            if not self.config.get("deepseek_enabled", False):
                raise ValueError("DeepSeek 未启用。")
            if not getattr(event.message_obj, "message_id", None):
                raise ValueError("缺少消息标识，请重发。")
            with self.drafts.transaction() as db:
                initial = self.deepseek.state(db, owner)
        else:
            draft, epoch = self.drafts.edit(owner)
            original_settings = action in ("原设置重画", "再出一张", "再来一张")
            reference_body = body if action == "出图" else None
            candidate = None
            if original_settings or action == "我的预设重画":
                shared = bool(body) and action in ("原设置重画", "我的预设重画")
                draft, candidate, source_id = self.drafts.recipe(owner, body, shared=shared, for_repeat=True)
                if original_settings:
                    reference_body = saved_reference_mode(draft.original_request)
            if not original_settings:
                draft.presets = self.presets.snapshot(owner)
                draft.original_request = None
            inputs = self.attached_images(event, reference_body, original_settings, candidate, None)

        async with self.queue_turn(event, dm, self.nai_queue) as waited:
            if waited:
                self.preflight_nai(event, owner, binding, dm, key)
                with self.drafts.transaction() as db:
                    if is_ds:
                        if self.deepseek.state(db, owner) != initial:
                            raise ValueError("排队期间草稿或预设已修改，请重发。")
                    elif (self.drafts.group_epoch(db, owner) != epoch[1]
                          or (source_id and not self.drafts.source_exists(db, owner, source_id, inputs["reuse"]))):
                        raise ValueError("排队期间记录已清除，请重发。")
            if is_ds:
                draft, epoch, mode, quote = await self.deepseek_command(event, owner, binding, dm, action, body, key)
                inputs = self.attached_images(event, mode, False, None, quote)
            images, code = await self.request_image(event, draft, key, owner, epoch=epoch, source_id=source_id,
                                                     acknowledge=not waited, binding=binding, dm=dm, **inputs)
        await self.deliver_nai(event, owner, binding, dm, key, draft, images, code)
