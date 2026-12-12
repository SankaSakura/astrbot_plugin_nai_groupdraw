"""Rolling NAI budgets for groups and independent studios."""
import math
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone

from .menu import identifiers

WINDOW = 24 * 3600
BEIJING = timezone(timedelta(hours=8))

def migrate_groups(config):
    legacy_groups = config.get("group_id")
    overrides = config.get("group_quotas", [])
    if not legacy_groups and not overrides:
        return
    if not isinstance(overrides, list):
        raise ValueError("旧版群上限格式有误，请检查插件配置。")
    groups = list(config.get("groups", []))
    for group in sorted(identifiers(legacy_groups)):
        if matching_groups(config, group):
            continue
        limits = [rule.get("limit") for rule in overrides if isinstance(rule, dict)
                  and str(rule.get("group_id", "")).strip() == group]
        # Retain duplicate overrides for correction. An invalid old cap must
        # never become an empty (inherited) cap and silently enable generation.
        caps = [str(limit).strip() or "0" for limit in limits]
        for cap in caps or [""]:
            groups.append({"__template_key": "group", "group_id": group, "nickname": "",
                           "limit": cap})
    config.update(groups=groups, group_id="", group_quotas=[])
    config.save_config()


def matching_groups(config, group):
    groups = config.get("groups", [])
    if not group or not isinstance(groups, list):
        return []
    return [rule for rule in groups if isinstance(rule, dict)
            and rule.get("__template_key", "group") == "group"
            and isinstance(rule.get("group_id"), str) and rule["group_id"].strip() == group]


def group_limit(config, group):
    matches = matching_groups(config, group)
    if not matches:
        raise ValueError("本群未加入绘图白名单。")
    if len(matches) > 1:
        raise ValueError("本群配置重复，请管理员在绘图白名单中只保留一条。")
    return resolve_limit(matches[0].get("limit", ""), config.get("max_images_24h", 100), "本群")


def studio_entries(entries, platform, dm=None):
    return [entry for entry in entries if isinstance(entry, dict)
            and entry.get("__template_key") == "studio"
            and isinstance(entry.get("user_id"), str) and entry["user_id"].strip()
            and (dm is None or entry["user_id"].strip() == dm)
            and isinstance(entry.get("platform", ""), str)
            and entry.get("platform", "").strip() in ("", platform)]


def studio_limit(config, platform, dm):
    matches = studio_entries(config.get("groups", []), platform, dm)
    if len(matches) > 1:
        raise ValueError("个人画室配置重复，请管理员在 WebUI 中只保留一条。")
    value = matches[0].get("limit", "") if matches else ""
    return resolve_limit(value, config.get("studio_limit", 100), "个人画室")


def resolve_limit(value, default, label):
    if isinstance(value, str) and not value.strip():
        value = default
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        value = int(value.strip())
    if type(value) is not int or value < 0:
        raise ValueError(f"{label}上限有误，请设为 0 或正整数。")
    return value


class Budget:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, stamp REAL NOT NULL, group_scope TEXT)")
            if "group_scope" not in {row[1] for row in db.execute("PRAGMA table_info(requests)")}:
                db.execute("ALTER TABLE requests ADD COLUMN group_scope TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS by_time ON requests(stamp)")
            db.execute("CREATE INDEX IF NOT EXISTS by_group_time ON requests(group_scope, stamp)")

    @staticmethod
    def _usage(db, scope, since, limit, *, show_next=False):
        count = db.execute("SELECT COUNT(*) FROM requests WHERE group_scope=? AND stamp>?",
                           (scope, since)).fetchone()[0]
        if not count or not limit or (count < limit and not show_next):
            return count, None
        # After a cap decrease, the first expiry may still leave the scope full.
        offset = max(0, count - limit)
        stamp = db.execute("SELECT stamp FROM requests WHERE group_scope=? AND stamp>? "
                           "ORDER BY stamp LIMIT 1 OFFSET ?", (scope, since, offset)).fetchone()[0]
        return count, stamp + WINDOW

    def usage(self, scope, limit, now):
        """Read both values from the same snapshot, without reserving a slot."""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN")
            return self._usage(db, scope, now - WINDOW, limit, show_next=True)

    @classmethod
    def _check(cls, db, key, limit, scope, now, label):
        since = now - WINDOW
        if db.execute("SELECT 1 FROM requests WHERE id=? AND stamp>?", (key, since)).fetchone():
            raise ValueError("已提交这条出图请求。")
        if limit <= 0:
            raise ValueError(f"{label} 出图已暂停。")
        count, available = cls._usage(db, scope, since, limit)
        if count >= limit:
            minutes = max(1, math.ceil((available - now) / 60))
            raise ValueError(f"{label} 近 24 小时已用 {count}/{limit} 张，约 {minutes} 分钟后可重试。")

    def check_available(self, key, limit, *, group_scope, label):
        """Skip unnecessary DS calls. The later reservation remains authoritative."""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN")
            self._check(db, key, limit, group_scope, time.time(), label)

    def reserve(self, key, limit, *, group_scope, now=None, label="本群"):
        now = time.time() if now is None else now
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM requests WHERE stamp <= ?", (now - WINDOW,))
            self._check(db, key, limit, group_scope, now, label)
            db.execute("INSERT INTO requests(id,stamp,group_scope) VALUES (?,?,?)", (key, now, group_scope))

    def release(self, key):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM requests WHERE id=?", (key,))

    def complete(self, key):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE requests SET stamp=? WHERE id=?", (time.time(), key))


def _quota_line(label, budget, scope, limit, now):
    try:
        count, release = budget.usage(scope, limit, now)
    except sqlite3.Error:
        return f"{label} 暂时无法查询，请稍后重试。"
    left = max(0, limit - count)
    line = f"{label}　已用 {count}/{limit} 张，剩余 {left} 张"
    if not limit:
        return line + "（已暂停）"
    if release is not None:
        # Never announce availability before the rolling window actually ends.
        when = datetime.fromtimestamp(math.ceil(release), BEIJING).strftime("%m-%d %H:%M:%S")
        line += "\n" + ("下次释放" if left else "预计可用") + f" {when}"
    return line


def personal_quota(config, owner, budget) -> str:
    """Show local rolling quotas only. Identity comes from the caller's QQ checks."""
    now = time.time()
    lines = ["出图额度 · 近 24 小时（北京时间）"]
    label = "画室 NAI" if owner.studio else "绑定群 NAI" if owner.bound_private else "本群 NAI"
    try:
        limit = (studio_limit(config, owner.platform, owner.user) if owner.studio
                 else group_limit(config, owner.group))
    except ValueError:
        lines.append(f"{label} 额度配置有误，请联系管理员。")
    else:
        lines.append(_quota_line(label, budget, owner.group_scope, limit, now))
    return "\n\n".join(lines)
