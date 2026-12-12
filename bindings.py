"""Group grants for QQ direct messages, scoped to one platform and bot."""
import secrets
import time
from dataclasses import dataclass

from .drafts import GroupMember


@dataclass(frozen=True)
class Binding:
    owner: GroupMember
    expires: int
    revision: str


class Bindings:
    def __init__(self, transaction):
        self.transaction = transaction
        with transaction() as db:
            # Older releases used the message's self_id in the lookup key.
            # Keep the group-side value for accessing the original group data.
            legacy = any(row[1] == "bot" and row[5] for row in db.execute("PRAGMA table_info(dm_binding)"))
            if legacy:
                db.execute("ALTER TABLE dm_binding RENAME TO dm_binding_old")
            db.execute("CREATE TABLE IF NOT EXISTS dm_binding (platform TEXT, bot TEXT, dm TEXT, "
                       "grp TEXT, member TEXT, expires INTEGER, revision TEXT, PRIMARY KEY(platform,dm), "
                       "UNIQUE(platform,grp,member))")
            db.execute("DROP TABLE IF EXISTS dm_pair")
            if legacy:
                now = int(time.time())
                db.execute("INSERT INTO dm_binding SELECT * FROM dm_binding_old AS b WHERE expires>? "
                           "AND NOT EXISTS (SELECT 1 FROM dm_binding_old AS x WHERE x.platform=b.platform "
                           "AND x.rowid<>b.rowid AND x.expires>? AND (x.dm=b.dm OR (x.grp=b.grp AND x.member=b.member)))",
                           (now,now))
                db.execute("DROP TABLE dm_binding_old")
            db.execute("CREATE TABLE IF NOT EXISTS verified_alias (platform TEXT, bot TEXT, grp TEXT, member TEXT, dm TEXT, PRIMARY KEY(platform,bot,grp,member))")
            db.execute("INSERT OR REPLACE INTO verified_alias SELECT platform,bot,grp,member,dm FROM dm_binding WHERE dm<>member")
            db.execute("CREATE TABLE IF NOT EXISTS dm_command (receipt TEXT PRIMARY KEY, at INTEGER)")

    @staticmethod
    def once(db, receipt):
        now = int(time.time())
        db.execute("DELETE FROM dm_command WHERE at < ?", (now-172800,))
        if not db.execute("INSERT OR IGNORE INTO dm_command VALUES (?,?)", (receipt,now)).rowcount:
            raise ValueError("已处理这条绑定请求。")

    @staticmethod
    def member_identity(db, owner, member_openid):
        previous = db.execute("SELECT dm FROM verified_alias WHERE platform=? AND bot=? AND grp=? AND member=?",
                              (owner.platform,owner.bot,owner.group,owner.user)).fetchone()
        return previous[0] if previous else member_openid

    def bind(self, owner, member_openid, receipt, blocked):
        with self.transaction() as db:
            self.once(db, receipt)
            dm = self.member_identity(db, owner, member_openid)
            if dm in blocked or (callable(getattr(self, 'independent', None)) and self.independent(db,owner.platform,dm)):
                raise ValueError("账号已停用，无法绑定群。" if dm in blocked else "已开通个人画室，无法绑定群。")
            expires = int(time.time()) + 48*3600
            db.execute("INSERT OR REPLACE INTO dm_binding VALUES (?,?,?,?,?,?,?)",
                       (owner.platform,owner.bot,dm,owner.group,owner.user,expires,secrets.token_hex(12)))
        return expires

    def get(self, platform, dm):
        with self.transaction() as db:
            row = db.execute("SELECT bot,grp,member,expires,revision FROM dm_binding "
                             "WHERE platform=? AND dm=? AND expires>?",
                             (platform,dm,time.time())).fetchone()
        if row:
            bot, group, member, expires, revision = row
            return Binding(GroupMember(platform,bot,group,member,private=True),expires,revision)

    def unbind(self, platform, dm, receipt):
        with self.transaction() as db:
            self.once(db, receipt)
            db.execute("DELETE FROM dm_binding WHERE platform=? AND dm=?", (platform,dm))
