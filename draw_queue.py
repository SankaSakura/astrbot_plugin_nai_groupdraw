"""Single-event-loop drawing queues. No prompts or images in queue records."""
import asyncio
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from .menu import markdown_text

NAI_ACTIONS = {"出图", "原设置重画", "我的预设重画", "再来一张", "再出一张", "DS出图"}


class Withdrawn(Exception):
    """The cancelling command already acknowledges the withdrawal."""


@dataclass(eq=False)
class Ticket:
    owner: tuple
    key: str = field(default_factory=lambda: secrets.token_hex(6))
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    withdrawn: bool = False
    started: bool = False


class DrawQueue:
    def __init__(self, name, config):
        self.name = name
        self.current = None
        self.waiters = []
        self.closed = False
        limit = config.get("queue_capacity", 5)
        timeout = config.get("queue_wait_seconds", 180)
        self.capacity = max(0, min(20, limit)) if type(limit) is int else 5
        self.timeout = max(30, min(600, timeout)) if type(timeout) is int else 180

    def snapshot(self):
        return {"active": self.current is not None, "waiting": len(self.waiters), "capacity": self.capacity}

    def pending(self, owner):
        for item in (self.current, *self.waiters):
            if item and not item.started and item.owner == owner and not item.withdrawn:
                return item
        return None

    def _release(self, item):
        if item is self.current:
            self.current = self.waiters.pop(0) if self.waiters and not self.closed else None
            if self.current:
                self.current.ready.set()
        elif item in self.waiters:
            self.waiters.remove(item)

    def withdraw(self, item):
        if item.started or item.withdrawn:
            return False
        item.withdrawn = True
        self._release(item)
        item.ready.set()
        return True

    def close(self):
        self.closed = True
        for item in (self.current, *self.waiters):
            if item and not item.started:
                self.withdraw(item)

    @asynccontextmanager
    async def turn(self, owner, notify):
        if self.closed:
            raise ValueError("插件正在重载，请稍后重试。")
        if self.pending(owner):
            raise ValueError(f"你已有 {self.name} 任务在排队。")
        waiting = self.current is not None
        item = Ticket(owner)
        if waiting:
            if len(self.waiters) >= self.capacity:
                raise ValueError(f"{self.name} 队列已满，请稍后重试。" if self.capacity
                                 else f"{self.name} 正忙，请稍后重试。")
            self.waiters.append(item)
        else:
            self.current = item
        try:
            if waiting:
                deadline = asyncio.get_running_loop().time() + self.timeout
                ahead = len(self.waiters)
                try:
                    await asyncio.wait_for(notify(self.name, ahead, item.key), timeout=15)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    raise ValueError("排队通知发送失败，任务已取消。") from exc
                remaining = deadline - asyncio.get_running_loop().time()
                try:
                    await asyncio.wait_for(item.ready.wait(), timeout=max(0, remaining))
                except asyncio.TimeoutError as exc:
                    raise ValueError(f"{self.name} 排队超时，未扣额度。") from exc
                if self.closed:
                    raise ValueError("插件已重载，排队任务已取消。")
                if item.withdrawn:
                    raise Withdrawn()
                if asyncio.get_running_loop().time() >= deadline:
                    raise ValueError(f"{self.name} 排队超时，未扣额度。")
            item.started = True
            yield waiting
        finally:
            self._release(item)


class Activity:
    """Count NovelAI calls without retaining user IDs or prompts."""
    def __init__(self):
        self.counts = {"success": 0, "failed": 0}

    async def generate(self, call):
        try:
            result = await call
        except (Exception, asyncio.CancelledError):
            self.counts["failed"] += 1
            raise
        self.counts["success"] += 1
        return result

    def snapshot(self):
        return {"NAI": self.counts.copy()}


def participant(event, dm):
    # A group cancellation neither inspects nor cancels this user's DM tasks.
    return (event.get_platform_id(), "dm", dm) if dm else (
        event.get_platform_id(), event.get_self_id(), event.get_group_id(), event.get_sender_id())


class QueueFlow:
    def queue_turn(self, event, dm, queue):
        async def announce(engine, ahead, token):
            text = f"{engine} 排队中，前面有 {ahead} 个任务。"
            rows = [[("取消排队", f"/取消排队 {token}")]]
            await self.menu(event, text, markdown_text(text), rows, draft_menu=False, all_commands=True,
                            require_receipt=True)
        return queue.turn(participant(event, dm), announce)

    async def cancel_waiting(self, event, dm, token):
        queue = self.nai_queue
        item = queue.pending(participant(event, dm))
        if not item or (token and token != item.key) or not queue.withdraw(item):
            raise ValueError("没有可取消的排队任务。")
        await event.send(event.plain_result("已取消 NAI 排队。"))
