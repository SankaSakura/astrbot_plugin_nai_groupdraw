"""Local, read-only status shared by the administrator's QQ and WebUI views."""
import os
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .reference_cache import IDLE_SECONDS


def _memory():
    """MemAvailable includes reclaimable pages. This is not a cgroup limit."""
    values = {}
    try:
        with open("/proc/meminfo", encoding="ascii") as source:
            for line in source:
                name, _, value = line.partition(":")
                if name in ("MemTotal", "MemAvailable"):
                    values[name] = int(value.split()[0]) * 1024
    except (OSError, UnicodeError, ValueError, IndexError):
        pass
    total, available = values.get("MemTotal"), values.get("MemAvailable")
    used = total - available if total is not None and available is not None else None
    return {"total_bytes": total, "available_bytes": available, "used_bytes": used}


def _read_value(path):
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""


def _container():
    """Read this process's own cgroup on standard Linux v1 and v2 mounts."""
    result = {"version": None, "used_bytes": None, "limit_bytes": None, "unlimited": None}
    for entry in _read_value(Path("/proc/self/cgroup")).splitlines():
        fields = entry.split(":", 2)
        if len(fields) != 3 or not fields[2].startswith("/") or ".." in Path(fields[2]).parts:
            continue
        if fields[:2] == ["0", ""]:
            version, root, current, maximum = 2, "/sys/fs/cgroup", "memory.current", "memory.max"
        elif "memory" in fields[1].split(","):
            version, root = 1, "/sys/fs/cgroup/memory"
            current, maximum = "memory.usage_in_bytes", "memory.limit_in_bytes"
        else:
            continue
        folder = Path(root) / fields[2].lstrip("/")
        usage, limit = _read_value(folder / current), _read_value(folder / maximum)
        if not usage.isdecimal() and not limit.isdecimal() and limit != "max":
            continue
        result["version"] = version
        if usage.isdecimal():
            result["used_bytes"] = int(usage)
        # cgroup v1 reports a page-aligned LONG_MAX for an unrestricted group.
        if limit == "max" or (version == 1 and limit.isdecimal() and int(limit) >= 2**60):
            result["unlimited"] = True
        elif limit.isdecimal():
            result.update(limit_bytes=int(limit), unlimited=False)
        break
    return result


def _disk(path):
    try:
        total, used, free = shutil.disk_usage(path)
    except OSError:
        total = used = free = None
    return {"total_bytes": total, "used_bytes": used, "free_bytes": free}


def _storage(path):
    """Count each cached set once, even if many redraws point to it."""
    refs = dict.fromkeys(("active_groups", "expired_groups", "active_bytes", "expired_bytes", "total_bytes"))
    cleanup = dict.fromkeys(("pending", "active", "due"))
    now = time.time()
    try:
        # Avoid the plugin's normal BEGIN IMMEDIATE writer transaction. Never
        # create an empty database if the volume is absent or being replaced.
        uri = Path(path).absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
            try:
                # SQLite length(BLOB) obtains its size without decoding the PNG.
                rows = db.execute(
                    "SELECT r.last_used > ? AS live, count(*), "
                    "coalesce(sum((SELECT sum(length(i.png)) FROM nai_ref_image AS i "
                    "WHERE i.ref_key=r.id)),0) FROM nai_ref AS r GROUP BY live",
                    (now - IDLE_SECONDS,)).fetchall()
                refs = dict.fromkeys(refs, 0)
                for live, count, size in rows:
                    prefix = "active" if live else "expired"
                    refs[prefix + "_groups"] = count
                    refs[prefix + "_bytes"] = size
                    refs["total_bytes"] += size
            except sqlite3.Error:
                pass
            pending, active, due = db.execute(
                "SELECT count(*),count(CASE WHEN state='active' THEN 1 END),"
                "count(CASE WHEN state='active' AND deadline<=? THEN 1 END) "
                "FROM cleanup WHERE state NOT IN ('done','cancel')", (now,)).fetchone()
            cleanup.update(pending=pending, active=active, due=due)
    except (sqlite3.Error, OSError, ValueError):
        pass
    return refs, cleanup


def _services(config):
    def key_status(value):
        return "已配置密钥" if isinstance(value, str) and value.strip() else "未配置密钥"

    if str(config.get("member_tokens") or "").strip():
        nai = "按成员配置，未核对个人密钥"
    else:
        nai = key_status(os.getenv("NOVELAI_TOKEN") or config.get("api_token"))
    ds = "已关闭"
    if config.get("deepseek_enabled", False):
        ds = key_status(os.getenv("DEEPSEEK_API_KEY") or config.get("deepseek_api_key"))
    return {"nai": nai, "deepseek": ds}


def collect_status(plugin, queues, activity):
    """Run off the event loop. Queue and activity snapshots come from the caller."""
    root = Path(plugin.gallery_root)
    refs, cleanup = _storage(plugin.drafts.path)
    # Publish counters only, even if a later snapshot includes per-user metadata.
    queue = {k: queues["NAI"][k] for k in ("active", "waiting", "capacity")}
    counts = {k: activity["NAI"][k] for k in ("success", "failed")}
    return {
        "uptime_seconds": max(0, int(time.monotonic() - plugin.started_at)),
        "queues": {"NAI": queue}, "activity": {"NAI": counts},
        "memory": _memory(), "container": _container(), "disk": _disk(root),
        "references": refs, "cleanup": cleanup, "services": _services(plugin.config),
    }


def _size(value):
    if value is None:
        return "未知"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:g} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024


def status_text(data):
    days, rest = divmod(data["uptime_seconds"], 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    uptime = (f"{days} 天 " if days else "") + f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    lines = [f"插件已运行 {uptime}"]
    queue, counts = data["queues"]["NAI"], data["activity"]["NAI"]
    state = "处理中" if queue["active"] else "空闲"
    lines.append(f"NAI {state}　排队 {queue['waiting']}/{queue['capacity']}　"
                 f"成功 {counts['success']}，失败 {counts['failed']}")
    mem, cg, disk = data["memory"], data["container"], data["disk"]
    lines.append(f"系统可见内存　已用 {_size(mem['used_bytes'])} / {_size(mem['total_bytes'])}，"
                 f"可用 {_size(mem['available_bytes'])}")
    limit = "本级未设上限" if cg["unlimited"] else "本级上限 " + _size(cg["limit_bytes"])
    lines.append(f"容器内存（cgroup v{cg['version']}）　用量 {_size(cg['used_bytes'])}，{limit}"
                 if cg["version"] else "容器内存　未读取到 cgroup 指标")
    lines.append(f"数据盘　已用 {_size(disk['used_bytes'])} / {_size(disk['total_bytes'])}，"
                 f"可用 {_size(disk['free_bytes'])}")
    refs, jobs = data["references"], data["cleanup"]
    if refs["total_bytes"] is None:
        lines.append("参考图缓存　暂不可读")
    else:
        lines.append(f"参考图缓存　有效 {refs['active_groups']} 组（{_size(refs['active_bytes'])}），"
                     f"过期 {refs['expired_groups']} 组（{_size(refs['expired_bytes'])}）")
    if jobs["pending"] is None:
        lines.append("图库清理　暂不可读")
    else:
        lines.append(f"图库清理　待办 {jobs['pending']} 项，其中倒计时 {jobs['active']-jobs['due']} 项，"
                     f"已到期 {jobs['due']} 项")
    services = data["services"]
    lines.extend(["本地配置（未检查登录和连通性）",
                  f"NAI {services['nai']}　DeepSeek {services['deepseek']}"])
    return "\n".join(lines)
