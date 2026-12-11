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
                db.execute("ALTER TABLE dm_pair RENAME TO dm_pair_old")
            db.execute("CREATE TABLE IF NOT EXISTS dm_binding (platform TEXT, bot TEXT, dm TEXT, "
                       "grp TEXT, member TEXT, expires INTEGER, revision TEXT, PRIMARY KEY(platform,dm), "
                       "UNIQUE(platform,grp,member))")
            db.execute("CREATE TABLE IF NOT EXISTS dm_pair (platform TEXT, dm TEXT, code TEXT UNIQUE, "
                       "expires INTEGER, PRIMARY KEY(platform,dm))")
            if legacy:
                now = int(time.time())
                db.execute("INSERT INTO dm_binding SELECT * FROM dm_binding_old AS b WHERE expires>? "
                           "AND NOT EXISTS (SELECT 1 FROM dm_binding_old AS x WHERE x.platform=b.platform "
                           "AND x.rowid<>b.rowid AND x.expires>? AND (x.dm=b.dm OR (x.grp=b.grp AND x.member=b.member)))",
                           (now,now))
                db.execute("INSERT INTO dm_pair SELECT platform,dm,code,expires FROM dm_pair_old WHERE expires>? "
                           "GROUP BY platform,dm HAVING count(*)=1", (now,))
                db.execute("DROP TABLE dm_binding_old")
                db.execute("DROP TABLE dm_pair_old")
            db.execute("CREATE TABLE IF NOT EXISTS dm_command (receipt TEXT PRIMARY KEY, at INTEGER)")

    @staticmethod
    def once(db, receipt):
        now = int(time.time())
        db.execute("DELETE FROM dm_command WHERE at < ?", (now-172800,))
        if not db.execute("INSERT OR IGNORE INTO dm_command VALUES (?,?)", (receipt,now)).rowcount:
            raise ValueError("这条绑定操作已处理。")

    def pairing_code(self, platform, dm, receipt):
        code = secrets.token_hex(8)
        with self.transaction() as db:
            self.once(db, receipt)
            db.execute("DELETE FROM dm_pair WHERE expires<=?", (time.time(),))
            db.execute("INSERT OR REPLACE INTO dm_pair VALUES (?,?,?,?)",
                       (platform,dm,code,int(time.time())+300))
        return code

    def bind(self, owner, member_openid, code, receipt, blocked):
        with self.transaction() as db:
            self.once(db, receipt)
            dm = member_openid
            if code:
                row = db.execute("SELECT dm FROM dm_pair WHERE platform=? AND code=? AND expires>?",
                                 (owner.platform,code,time.time())).fetchone()
                if not row:
                    raise ValueError("绑定码无效或已过期。")
                dm = row[0]
            else:
                previous = db.execute("SELECT dm FROM dm_binding WHERE platform=? AND grp=? AND member=?",
                                      (owner.platform,owner.group,owner.user)).fetchone()
                if previous:
                    dm = previous[0]
            if dm in blocked or (callable(getattr(self, 'independent', None)) and self.independent(db,owner.platform,dm)):
                raise ValueError("当前账号被禁用或已使用独立画室，不能绑定群。")
            db.execute("DELETE FROM dm_pair WHERE platform=? AND dm=?", (owner.platform,dm))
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
            db.execute("DELETE FROM dm_pair WHERE platform=? AND dm=?", (platform,dm))
            db.execute("DELETE FROM dm_binding WHERE platform=? AND dm=?", (platform,dm))
