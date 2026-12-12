"""Durable cleanup manifests, passive file delivery and objection deadlines."""
import json
import logging
import os
import re
import shutil
import secrets
import sqlite3
import time


logger = logging.getLogger(__name__)
SEND_LEASE = 8 * 60


class Cleanup:
    def __init__(self, inventory):
        self.inventory = inventory
        self.tx = inventory.transaction
        with self.tx() as db:
            db.execute("CREATE TABLE IF NOT EXISTS cleanup (id TEXT PRIMARY KEY, kind TEXT, scope TEXT, owner TEXT, label TEXT, platform TEXT, state TEXT, deadline REAL, manifest TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS delivery (job TEXT, recipient TEXT, part TEXT, cursor INTEGER, status TEXT, until REAL, PRIMARY KEY(job,recipient,part))")
            db.execute("CREATE TABLE IF NOT EXISTS cleanup_source (job TEXT, path TEXT, original TEXT, "
                       "PRIMARY KEY(job,path))")
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='legacy_objections'").fetchone():
                db.execute("CREATE TABLE legacy_objections (id TEXT PRIMARY KEY)")
                db.execute("INSERT INTO legacy_objections SELECT id FROM cleanup WHERE state NOT IN ('done','cancel')")
            db.execute("CREATE TABLE IF NOT EXISTS cleanup_clock (id INTEGER PRIMARY KEY, stamp REAL)")
            db.execute("CREATE TABLE IF NOT EXISTS backup_proof (token TEXT PRIMARY KEY, job TEXT, platform TEXT, dm TEXT, expires REAL, ok INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS gallery_identity (platform TEXT, scope TEXT, dm TEXT, who TEXT, PRIMARY KEY(platform,scope,dm))")

    def identity(self, platform, scope, dm, who):
        with self.tx() as db:
            db.execute("INSERT OR REPLACE INTO gallery_identity VALUES (?,?,?,?)",(platform,scope,dm,who))

    def who(self, job, dm):
        with self.tx() as db:
            row = db.execute("SELECT who FROM gallery_identity WHERE platform=? AND scope=? AND dm=?",
                             (job["platform"],job["scope"],dm)).fetchone()
        return row[0] if row else None

    @staticmethod
    def original(info):
        # A hard-link snapshot changes ctime, but not the recorded modification time.
        return f"{info.st_dev}:{info.st_ino}:{info.st_mtime_ns}"

    def create(self, kind, scope, owner, label, platform, rows, *, opening=False):
        if not rows:
            raise ValueError("图库为空。")
        with self.tx() as db:
            for ident,k,s,u in db.execute("SELECT id,kind,scope,owner FROM cleanup WHERE state NOT IN ('done','cancel')"):
                if kind=="mine" and k=="group" and s==scope and db.execute(
                        "SELECT 1 FROM delivery WHERE job=? AND part=? AND status='skipped'",(ident,rows[0][2])).fetchone():
                    continue
                if kind=="all" or k=="all" or (s==scope and (kind!="mine" or k!="mine" or u==owner)):
                    raise ValueError(f"任务 {ident} 尚未结束，请继续领取备份或取消清理。")
            ident = secrets.token_hex(6)
            for entry in rows:
                source, info = self.inventory.checked_png(entry[0], entry[4])
                db.execute("INSERT INTO cleanup_source VALUES (?,?,?)",
                           (ident,entry[0],self.original(info)))
                if kind!="group":
                    continue
                # Independent cleanup of an opted-out member must not invalidate the administrator's backup.
                target = self.inventory.root/".backup-data"/ident/entry[0]
                if any(p.is_symlink() for p in target.parents if p.is_relative_to(self.inventory.root)):
                    raise ValueError("备份目录异常，请联系管理员检查。")
                target.parent.mkdir(parents=True,exist_ok=True)
                try:
                    os.link(source,target)
                except OSError:
                    with source.open("rb") as src, target.open("xb") as dst:
                        shutil.copyfileobj(src,dst)
            db.execute("INSERT INTO cleanup VALUES (?,?,?,?,?,?,?,?,?)",
                       (ident,kind,scope,owner,label,platform,"opening" if opening else "pending",
                        time.time()+SEND_LEASE if opening else 0,json.dumps(rows)))
        return ident

    def finish_opening(self, ident, success):
        # A personal one-part backup may already be active. Never undo an
        # objection or revive a task that was cancelled while awaiting QQ.
        with self.tx() as db:
            db.execute("UPDATE cleanup SET state=?,deadline=0 WHERE id=? AND state='opening'",
                       ("pending" if success else "cancel",ident))

    def collect_backups(self):
        base = self.inventory.root/".backup-data"
        if not base.is_dir() or base.is_symlink():
            return
        with self.tx() as db:
            active = {r[0] for r in db.execute("SELECT id FROM cleanup WHERE state NOT IN ('done','cancel')")}
            for entry in base.iterdir():
                if (entry.name not in active and re.fullmatch("[a-f0-9]{12}",entry.name)
                        and not entry.is_symlink() and entry.resolve().parent==base.resolve()):
                    try:
                        shutil.rmtree(entry)
                    except OSError as exc:
                        logger.warning("groupdraw: backup removal deferred (%s)", type(exc).__name__)

    def job(self, ident, platform):
        with self.tx() as db:
            cur = db.execute("SELECT * FROM cleanup WHERE id=? AND platform=?", (ident,platform))
            row = cur.fetchone()
            if not row:
                raise ValueError("未找到清理任务，请核对任务号。")
            job = dict(zip([c[0] for c in cur.description],row))
        if job["state"] in ("done","cancel"):
            raise ValueError("清理任务已结束。")
        job["manifest"] = json.loads(job["manifest"])
        return job

    def challenge(self, job, platform, dm):
        token = secrets.token_hex(8)
        with self.tx() as db:
            db.execute("DELETE FROM backup_proof WHERE expires<=?",(time.time(),))
            db.execute("INSERT INTO backup_proof VALUES (?,?,?,?,?,0)",(token,job,platform,dm,time.time()+300))
        return token

    def prove(self, ident, platform, token):
        with self.tx() as db:
            if not db.execute("UPDATE backup_proof SET ok=1 WHERE job=? AND platform=? AND token=? AND ok=0 AND expires>?",
                              (ident,platform,token,time.time())).rowcount:
                raise ValueError(f"口令已失效，请在私聊中发送 /领取管理备份 {ident}。")

    def authorized_admin(self, job, dm):
        with self.tx() as db:
            return db.execute("SELECT 1 FROM backup_proof WHERE job=? AND platform=? AND dm=? AND ok=1 AND expires>?",
                              (job["id"],job["platform"],dm,time.time())).fetchone() is not None

    def check_delivery(self, ident, platform, part):
        with self.tx() as db:
            if not db.execute("SELECT 1 FROM cleanup WHERE id=? AND platform=? AND state NOT IN ('done','cancel')",
                              (ident,platform)).fetchone():
                raise ValueError("清理任务已结束。")
            if part and db.execute("SELECT 1 FROM delivery WHERE job=? AND part=? AND status='skipped'",
                                   (ident,part)).fetchone():
                raise ValueError("已取消本次私聊原图清理。")

    @staticmethod
    def require_part(db, ident, part):
        current = db.execute("SELECT kind,manifest FROM cleanup WHERE id=? AND state NOT IN ('done','cancel')",
                             (ident,)).fetchone()
        if not current:
            raise ValueError("清理任务已结束。")
        # Some members can still be in the grace period after other originals
        # were removed. Don't promise to protect an already-processed batch.
        if (part!="full" and current[0]=="group"
                and not any(row[3] and row[2]==part for row in json.loads(current[1]))):
            raise ValueError("本次清理已无你的待处理私聊原图。")

    def begin(self, job, dm, part, parts, requested):
        # Cursor is the number of images already delivered, including for v1.24 jobs.
        args = job["id"], dm, part
        with self.tx() as db:
            self.require_part(db,job["id"],part)
            row = db.execute("SELECT cursor,status FROM delivery WHERE job=? AND recipient=? AND part=?",args).fetchone()
            if (row and row[1]=="sending") or db.execute(
                    "SELECT 1 FROM delivery WHERE job=? AND part=? AND status='skipped'",(job["id"],part)).fetchone():
                raise ValueError("清理已取消或文件正在发送，请勿重复领取。")
            cursor = row[0] if row else 0
            ends = []
            total = 0
            for batch in parts:
                total += len(batch)
                ends.append(total)
            if cursor and cursor not in ends:
                raise ValueError("领取进度与分包清单不符，请取消清理后重新发起。")
            completed = ends.index(cursor)+1 if cursor else 0
            number = requested or min(completed+1, len(parts))
            if not 1 <= number <= min(completed+1,len(parts)):
                raise ValueError("包号无效。请按顺序领取，已领分包可重下。")
            replay = number <= completed
            if not replay:
                db.execute("INSERT OR REPLACE INTO delivery VALUES (?,?,?,?,'sending',?)",
                           (*args,cursor,time.time()+SEND_LEASE))
            return number, ends[number-1], replay

    def sent(self, job, dm, part, cursor, last):
        now = time.time()
        with self.tx() as db:
            updated = db.execute("UPDATE delivery SET cursor=?,status=?,until=? WHERE job=? AND recipient=? AND part=? AND status='sending'",
                                 (cursor,"sent" if last else "more",now+300,job["id"],dm,part)).rowcount
            if updated and last and job["kind"]=="mine":
                db.execute("UPDATE cleanup SET state='active',deadline=? WHERE id=? AND state IN ('opening','pending')",
                           (now+300,job["id"]))

    def object(self, job, dm, part):
        with self.tx() as db:
            self.require_part(db,job["id"],part)
            if job["kind"]=="mine":
                db.execute("UPDATE cleanup SET state='cancel' WHERE id=?",(job["id"],))
            elif part=="full":
                db.execute("UPDATE cleanup SET state='pending',deadline=0 WHERE id=? AND state<>'opening'",(job["id"],))
                db.execute("UPDATE delivery SET status='more',until=0 WHERE job=? AND recipient=? "
                           "AND part='full' AND status='sending'",(job["id"],dm))
            else:
                db.execute("INSERT OR REPLACE INTO delivery VALUES (?,?,?,0,'skipped',0)",(job["id"],dm,part))

    def acknowledge(self, job, dm):
        with self.tx() as db:
            if not db.execute("SELECT 1 FROM cleanup WHERE id=? AND state NOT IN ('done','cancel')",(job["id"],)).fetchone():
                raise ValueError("清理任务已结束。")
            sent = db.execute("SELECT status FROM delivery WHERE job=? AND recipient=? AND part='full'",(job["id"],dm)).fetchone()
            if not sent or sent[0]!="sent":
                raise ValueError(f"管理备份尚未领齐，请在私聊中发送 /领取管理备份 {job['id']}。")
            if job["kind"]=="all":
                self.remove(db,job["id"],job["manifest"])
            else:
                db.execute("UPDATE cleanup SET state='ready' WHERE id=? AND state='pending'",(job["id"],))

    def announce(self, ident, start):
        with self.tx() as db:
            if not db.execute("UPDATE cleanup SET state='active',deadline=? WHERE id=? AND state='ready'",
                              (start+86400,ident)).rowcount:
                raise ValueError("无法开始计时，请核对管理备份确认状态。")

    def cancel(self, ident):
        with self.tx() as db:
            if not db.execute("UPDATE cleanup SET state='cancel' WHERE id=? AND state NOT IN ('done','cancel')", (ident,)).rowcount:
                raise ValueError("清理任务已结束。")

    def remove(self, db, ident, rows):
        originals = dict(db.execute("SELECT path,original FROM cleanup_source WHERE job=?",(ident,)))
        confirmed = {}
        for path,_,_,_,size,stamp,exact in rows:
            try:
                source, info = self.inventory.checked_png(path,size)
            except FileNotFoundError:
                # Allow recovery after interruption between unlink and commit.
                continue
            marker = source.parent/".generated"
            if ((originals and originals.get(path)!=self.original(info))
                    or (exact and (marker.is_symlink() or not marker.is_file()
                                   or marker.read_text("ascii").strip()!=str(stamp)))
                    or (not exact and info.st_mtime_ns!=stamp)):
                raise ValueError("原图已变更，已停止清理。请核对备份后重新发起。")
            confirmed[path] = self.original(info)
        for path,*_ in rows:
            source = self.inventory.root/path
            if path in confirmed:
                if self.original(source.lstat())!=confirmed[path]:
                    raise ValueError("原图已变更，已停止清理。请核对备份后重新发起。")
                source.unlink()
            elif source.exists():
                raise ValueError("原图已变更，已停止清理。请核对备份后重新发起。")
            db.execute("DELETE FROM picture WHERE path=?",(path,))
        db.execute("UPDATE cleanup SET state='done',manifest='[]' WHERE id=?",(ident,))

    def tick(self, restart=False, now=None, offline=False):
        now = time.time() if now is None else now
        with self.tx() as db:
            # A restart or an abandoned upload must not count as a receipt.
            # Keep a member's private originals after an interrupted delivery.
            db.execute("UPDATE cleanup SET state='cancel' WHERE state='opening' AND (? OR deadline<=?)",
                       (restart,now))
            interrupted = db.execute(
                "SELECT d.job,d.recipient,d.part,c.kind FROM delivery d JOIN cleanup c ON c.id=d.job "
                "WHERE d.status='sending' AND c.state NOT IN ('done','cancel') AND (? OR d.until<=?)",
                (restart,now)).fetchall()
            for ident,recipient,part,kind in interrupted:
                if kind=="mine":
                    db.execute("UPDATE cleanup SET state='cancel' WHERE id=?",(ident,))
                elif part=="full":
                    db.execute("UPDATE cleanup SET state='pending',deadline=0 WHERE id=?",(ident,))
                db.execute("UPDATE delivery SET status=?,until=0 WHERE job=? AND recipient=? AND part=?",
                           ("more" if part=="full" else "skipped",ident,recipient,part))
            db.execute("DELETE FROM cleanup_source WHERE job IN (SELECT id FROM cleanup WHERE state IN ('done','cancel'))")
            db.execute("DELETE FROM archive_parts WHERE expires<=? OR job IN "
                       "(SELECT id FROM cleanup WHERE state IN ('done','cancel'))", (now,))
            old = db.execute("SELECT stamp FROM cleanup_clock WHERE id=1").fetchone()
            gap = max(0,now-old[0]) if old else 0
            if restart or offline or gap>45:
                db.execute("UPDATE cleanup SET state='cancel' WHERE kind='mine' AND state IN ('active','pending')")
                db.execute("UPDATE cleanup SET deadline=deadline+? WHERE kind='group' AND state='active'",(gap,))
                db.execute("UPDATE delivery SET until=until+? WHERE until>0 AND status IN ('sent','more') "
                           "AND job IN (SELECT id FROM cleanup WHERE state='active')",(gap,))
            db.execute("INSERT OR REPLACE INTO cleanup_clock VALUES (1,?)",(now,))
            if offline or restart or gap>45:
                return
            jobs = db.execute("SELECT id FROM cleanup WHERE state='active' AND deadline<=?",(now,)).fetchall()
        # File deletion is not rolled back by SQLite. Commit each job on its
        # own and recheck its state under the write lock after any objection.
        for (ident,) in jobs:
            try:
                self.expire(ident,now)
            except (OSError,sqlite3.Error,ValueError,TypeError,IndexError,KeyError,RuntimeError) as exc:
                logger.warning("groupdraw: gallery cleanup deferred (%s)", type(exc).__name__)

    def expire(self, ident, now):
        with self.tx() as db:
            job = db.execute("SELECT kind,owner,manifest FROM cleanup WHERE id=? AND state='active' AND deadline<=?",
                             (ident,now)).fetchone()
            if not job:
                return
            kind,owner,manifest = job
            receipts = db.execute("SELECT part,status,until FROM delivery WHERE job=?",(ident,)).fetchall()
            if kind=="group":
                if any(p=="full" and s=="sending" for p,s,_ in receipts):
                    return
                if not any(p=="full" and s=="sent" for p,s,_ in receipts):
                    db.execute("UPDATE cleanup SET state='pending',deadline=0 WHERE id=?",(ident,))
                    return
            elif kind!="mine" or not db.execute(
                    "SELECT 1 FROM delivery WHERE job=? AND recipient=? AND status='sent'",(ident,owner)).fetchone():
                db.execute("UPDATE cleanup SET state='cancel' WHERE id=?",(ident,))
                return
            waiting = {p for p,s,t in receipts if p!="full" and (s=="sending" or (s in ("more","sent") and t>now))}
            skip = {p for p,s,_ in receipts if s=="skipped"}
            rows = json.loads(manifest)
            due = [r for r in rows if not r[3] or r[2] not in waiting|skip]
            remaining = [r for r in rows if r[3] and r[2] in waiting-skip]
            if due or not remaining:
                self.remove(db,ident,due)
            if remaining:
                db.execute("UPDATE cleanup SET state='active',manifest=? WHERE id=?",(json.dumps(remaining),ident))

