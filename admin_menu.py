"""Operator-only command pages. The main handler checks access before rendering."""

GROUP_USAGE = {
    "添加": "/群管理 添加 群标识 上限或默认 [群备注]",
    "额度": "/群管理 额度 群标识 上限或默认",
    "备注": "/群管理 备注 群标识 新备注",
}
STUDIO_USAGE = {
    "授权": "/画室管理 授权 私聊标识",
    "撤销": "/画室管理 撤销 私聊标识",
    "额度": "/画室管理 额度 私聊标识 上限或默认",
}

# Button taps prefill an incomplete command. Plain-text clients need its arguments.
PREFILL_USAGE = {
    " ".join(usage.split()[:2]) + " ": usage
    for commands in (GROUP_USAGE, STUDIO_USAGE)
    for usage in commands.values()
}

NAVIGATION = {
    "/管理", "/群管理", "/画室管理", "/服务器状态", "/图库统计", "/画室管理 列表",
}


def page(action):
    if action == "管理":
        text = ("总管理员 · 私聊\n"
                "清空图片需先备份并确认。清空记录会删除提示词和重画记录，保留原图。")
        rows = [
            [("群管理", "/群管理"), ("画室管理", "/画室管理")],
            [("服务器状态", "/服务器状态"), ("图库统计", "/图库统计")],
            [("导出全部图库", "/导出全部图库")],
            [("清空全部图片", "/清空全部图片"), ("清空全部记录", "/清空全部记录")],
        ]
    elif action == "画室管理":
        text = ("个人画室 · NAI\n"
                "请对方私聊发送 /标识。已绑定群的用户获批后，需私聊发送 /开通画室 切换。\n"
                "上限填 0 暂停出图，填「默认」恢复默认上限。撤销授权会冻结画室，保留原数据。")
        rows = [
            [("画室列表", "/画室管理 列表"), ("调整额度", "/画室管理 额度 ")],
            [("授权画室", "/画室管理 授权 "), ("撤销授权", "/画室管理 撤销 ")],
            [("返回管理", "/管理")],
        ]
    else:
        raise ValueError("请发送 /管理 查看管理菜单。")
    return text, rows
