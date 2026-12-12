"""Small, on-disk drafts and per-image repeat instructions."""
import json
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace

from . import reference_cache
from .drawing import history_request
from .menu import Draft


@dataclass(frozen=True)
class GroupMember:
    platform: str
    bot: str
    group: str
    user: str
    private: bool = False
    studio: bool = False

    @classmethod
    def personal_studio(cls, platform, dm):
        return cls(platform, "studio", dm, dm, private=True, studio=True)

    @property
    def bound_private(self):
        return self.private and not self.studio

    @property
    def draft_key(self):
        return json.dumps(([self.platform, 'personal-studio', self.user, None, 'draft'] if self.studio else [self.platform, self.bot, self.group, self.user]), ensure_ascii=False)

    # Match the two identifiers already stored on group-scoped image records.
    @property
    def history_owner(self):
        return json.dumps([self.platform, self.bot, self.user], ensure_ascii=False)

    @property
    def group_scope(self):
        return json.dumps(([self.platform, 'personal-studio', self.user, None] if self.studio else [self.platform, self.bot, self.group]), ensure_ascii=False)


class Drafts:
    def __init__(self, path):
        self.path = path
        self.active_reference = None
        with self.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS draft (owner TEXT PRIMARY KEY, data TEXT NOT NULL, epoch INTEGER NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS recipe (id TEXT PRIMARY KEY, owner TEXT NOT NULL, data TEXT NOT NULL)")
            if "group_scope" not in {col[1] for col in db.execute("PRAGMA table_info(recipe)")}:
                db.execute("ALTER TABLE recipe ADD COLUMN group_scope TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS by_owner ON recipe(owner)")
            db.execute("CREATE INDEX IF NOT EXISTS by_recipe_group ON recipe(group_scope)")
            if "private" not in {row[1] for row in db.execute("PRAGMA table_info(recipe)")}:
                db.execute("ALTER TABLE recipe ADD COLUMN private INTEGER NOT NULL DEFAULT 0")
            db.execute("CREATE TABLE IF NOT EXISTS history_epoch (group_scope TEXT PRIMARY KEY, epoch INTEGER NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS private_history_epoch (owner TEXT PRIMARY KEY, epoch INTEGER NOT NULL)")
            reference_cache.install(db)

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db

    def initialize_references(self):
        self.sweep_references(repair=True)
        return reference_cache.migrate(self.transaction)

    def sweep_references(self, *, repair=False):
        now = time.time()
        total = 0
        while True:
            with self.transaction() as db:
                count = reference_cache.sweep(db, now, self.active_reference, repair=repair)
            total += count
            if count < reference_cache.SWEEP_BATCH:
                return total
            repair = False

    def reference_images(self, ticket):
        with self.transaction() as db:
            return reference_cache.load(db, ticket, time.time())

    @staticmethod
    def source_exists(db, member, source_id, reuse):
        # Global history clears target specific IDs without changing group epochs.
        # Check the immutable source even on text-only and replacement-image redraws.
        row = db.execute("SELECT ref_key FROM recipe WHERE id=? AND group_scope=? "
                         "AND (private=0 OR (private=? AND owner=?))",
                         (source_id, member.group_scope, member.private, member.history_owner)).fetchone()
        return row is not None and (reuse is None or
                                    (source_id == reuse.recipe_id and row[0] == reuse.cache_id))

    def edit(self, member, direction=None, updates=None, replacement=None, replace_fields=None):
        with self.transaction() as db:
            draft, epoch = self.read(db, member)
            draft = replacement or draft
            if direction:
                draft.direction = direction
            if replace_fields is not None:
                draft.fields = replace_fields.copy()
            for key, value in (updates or {}).items():
                if not value:
                    draft.fields.pop(key, None)
                else:
                    draft.fields[key] = value
            self.store(db, member, draft, epoch)
            return draft, (epoch, self.group_epoch(db, member))

    @staticmethod
    def read(db, member):
        row = db.execute("SELECT data, epoch FROM draft WHERE owner=?", (member.draft_key,)).fetchone()
        if not row:
            return Draft(), 0
        data = json.loads(row[0])
        data.pop("original_request", None)
        return Draft(**data), row[1]

    @staticmethod
    def store(db, member, draft, epoch):
        db.execute("INSERT OR REPLACE INTO draft VALUES (?,?,?)",
                   (member.draft_key, json.dumps(asdict(replace(draft, original_request=None)), ensure_ascii=False), epoch))

    @staticmethod
    def group_epoch(db, member):
        row = db.execute("SELECT epoch FROM history_epoch WHERE group_scope=?", (member.group_scope,)).fetchone()
        epoch = row[0] if row else 0
        if member.private:
            personal = db.execute("SELECT epoch FROM private_history_epoch WHERE owner=?", (member.draft_key,)).fetchone()
            return epoch, personal[0] if personal else 0
        return epoch

    def clear_group_history(self, member):
        with self.transaction() as db:
            removed = db.execute("DELETE FROM recipe WHERE group_scope=?", (member.group_scope,)).rowcount
            # In-flight generations may still save their PNG, but cannot restore a deleted recipe.
            db.execute("INSERT INTO history_epoch(group_scope,epoch) VALUES (?,1) "
                       "ON CONFLICT(group_scope) DO UPDATE SET epoch=epoch+1", (member.group_scope,))
            return removed

    def clear_private_history(self, member):
        if not member.private:
            raise ValueError("请在私聊中发送 /清空个人记录。")
        with self.transaction() as db:
            removed = db.execute("DELETE FROM recipe WHERE owner=? AND group_scope=? AND private=1",
                                 (member.history_owner, member.group_scope)).rowcount
            # A request already in flight must not recreate the cleared history.
            db.execute("INSERT INTO private_history_epoch VALUES (?,1) ON CONFLICT(owner) "
                       "DO UPDATE SET epoch=epoch+1", (member.draft_key,))
            return removed

    def remember(self, member, draft, epoch, *, images=None, reuse=None, source_id=None):
        with self.transaction() as db:
            row = db.execute("SELECT epoch FROM draft WHERE owner=?", (member.draft_key,)).fetchone()
            if not row or (row[0], self.group_epoch(db, member)) != epoch:
                return None
            if source_id and not self.source_exists(db, member, source_id, reuse):
                return None
            code = secrets.token_hex(6)
            # Sanitize again at the persistence boundary, before asdict().
            snapshot = replace(draft, original_request=history_request(draft.original_request))
            cache_id = None
            if reuse is not None:
                cache_id = reference_cache.renew(db, reuse, time.time())
                if cache_id is None:
                    # The original card was explicitly cleared during generation.
                    return None
            elif images:
                cache_id = reference_cache.store(db, images, time.time())
            db.execute("INSERT INTO recipe (id,owner,data,group_scope,private,ref_key) VALUES (?,?,?,?,?,?)",
                       (code, member.history_owner, json.dumps(asdict(snapshot), ensure_ascii=False),
                        member.group_scope, member.private, cache_id))
            return code

    def recipe(self, member, code, *, shared=False, for_repeat=False):
        with self.transaction() as db:
            if shared:
                row = db.execute("SELECT data,id,ref_key FROM recipe WHERE id=? AND group_scope=? "
                                 "AND (private=0 OR (private=? AND owner=?))",
                                 (code, member.group_scope, member.private, member.history_owner)).fetchone()
            elif code:
                row = db.execute("SELECT data,id,ref_key FROM recipe WHERE owner=? AND group_scope=? AND id=? AND private<=?",
                                 (member.history_owner, member.group_scope, code, member.private)).fetchone()
            else:
                row = db.execute("SELECT data,id,ref_key FROM recipe WHERE owner=? AND group_scope=? AND private=? ORDER BY rowid DESC LIMIT 1",
                                 (member.history_owner, member.group_scope,member.private)).fetchone()
            if not row and code and db.execute("SELECT 1 FROM sqlite_master WHERE name='cleared_recipe'").fetchone():
                if db.execute("SELECT 1 FROM cleared_recipe WHERE id=? AND scope=? AND (private=0 OR (owner=? AND ?))",
                              (code,member.group_scope,member.history_owner,member.private)).fetchone():
                    raise ValueError("重画记录已清除，请用 /草稿 重新编辑。")
        if not row:
            if shared or code:
                raise ValueError("未找到出图记录，请核对记录号。")
            raise ValueError("暂无重画记录。用当前草稿出图，请发送 /出图。")
        data = json.loads(row[0])
        if "fields" in data:
            data["original_request"] = history_request(data.get("original_request"))
            draft = Draft(**data)
        else:
            # Earlier versions stored only the ordered characters sent to NovelAI.
            fields = {"画面正向": data["scene"], "画面负向": data["negative"]}
            for i, (positive, negative) in enumerate(data["characters"], 1):
                fields[f"角色{i}正向"] = positive
                fields[f"角色{i}负向"] = negative
            draft = Draft(data["direction"], fields)
        if for_repeat:
            # Only mint a lookup key after applying this card's original ACL.
            ticket = reference_cache.ReferenceKey(row[1], row[2]) if row[2] else None
            return draft, ticket, row[1]
        return draft
