"""Durable cleanup manifests, passive file delivery and objection deadlines."""
import json
import os
import re
import shutil
import secrets
import time


class Cleanup:
    def __init__(self, inventory):
        self.inventory = inventory
        self.tx = inventory.transaction
        with self.tx() as db:
            db.execute("CREATE TABLE IF NOT EXISTS cleanup (id TEXT PRIMARY KEY, kind TEXT, scope TEXT, owner TEXT, label TEXT, platform TEXT, state TEXT, deadline REAL, manifest TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS delivery (job TEXT, recipient TEXT, part TEXT, cursor INTEGER, status TEXT, until REAL, PRIMARY KEY(job,recipient,part))")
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

    def create(self, kind, scope, owner, label, platform, rows):
        if not rows:
            raise ValueError("图库是空的。")
        with self.tx() as db:
            for ident,k,s,u in db.execute("SELECT id,kind,scope,owner FROM cleanup WHERE state NOT IN ('done','cancel')"):
                if kind=="mine" and k=="group" and s==scope and db.execute(
                        "SELECT 1 FROM delivery WHERE job=? AND part=? AND status='skipped'",(ident,rows[0][2])).fetchone():
                    continue
                if kind=="all" or k=="all" or (s==scope and (kind!="mine" or k!="mine" or u==owner)):
                    raise ValueError(f"已有清理任务 {ident}，可继续领取或取消清理。")
            ident = secrets.token_hex(6)
            if kind=="group":
                # Independent cleanup of an opted-out member must not invalidate the administrator's backup.
                for entry in rows:
                    target = self.inventory.root/".backup-data"/ident/entry[0]
                    target.parent.mkdir(parents=True,exist_ok=True)
                    source = self.inventory.root/entry[0]
                    try:
                        os.link(source,target)
                    except OSError:
                        shutil.copyfile(source,target)
            db.execute("INSERT INTO cleanup VALUES (?,?,?,?,?,?,'pending',0,?)",
                       (ident,kind,scope,owner,label,platform,json.dumps(rows)))
        return ident

    def collect_backups(self):
        base = self.inventory.root/".backup-data"
        if not base.is_dir() or base.is_symlink():
            return
        with self.tx() as db:
            active = {r[0] for r in db.execute("SELECT id FROM cleanup WHERE state NOT IN ('done','cancel')")}
            for entry in base.iterdir():
                if (entry.name not in active and re.fullmatch("[a-f0-9]{12}",entry.name)
                        and not entry.is_symlink() and entry.resolve().parent==base.resolve()):
                    shutil.rmtree(entry)

    def job(self, ident, platform):
        with self.tx() as db:
            cur = db.execute("SELECT * FROM cleanup WHERE id=? AND platform=?", (ident,platform))
            row = cur.fetchone()
            if not row:
                raise ValueError("找不到该清理任务。")
            job = dict(zip([c[0] for c in cur.description],row))
        if job["state"] in ("done","cancel"):
            raise ValueError("该清理任务已经结束。")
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
                raise ValueError("验证口令已失效。")

    def authorized_admin(self, job, dm):
        with self.tx() as db:
            return db.execute("SELECT 1 FROM backup_proof WHERE job=? AND platform=? AND dm=? AND ok=1 AND expires>?",
                              (job["id"],job["platform"],dm,time.time())).fetchone() is not None

    def check_delivery(self, ident, platform, part):
        with self.tx() as db:
            if not db.execute("SELECT 1 FROM cleanup WHERE id=? AND platform=? AND state NOT IN ('done','cancel')",
                              (ident,platform)).fetchone():
                raise ValueError("该清理任务已经结束。")
            if part and db.execute("SELECT 1 FROM delivery WHERE job=? AND part=? AND status='skipped'",
                                   (ident,part)).fetchone():
                raise ValueError("本次对你的私聊原图的清理已取消。")

    def begin(self, job, dm, part, parts, requested):
        # Cursor is the number of images already delivered, including for v1.24 jobs.
        args = job["id"], dm, part
        with self.tx() as db:
            if not db.execute("SELECT 1 FROM cleanup WHERE id=? AND state NOT IN ('done','cancel')",(job["id"],)).fetchone():
                raise ValueError("该清理任务已经结束。")
            row = db.execute("SELECT cursor,status FROM delivery WHERE job=? AND recipient=? AND part=?",args).fetchone()
            if (row and row[1]=="sending") or db.execute(
                    "SELECT 1 FROM delivery WHERE job=? AND part=? AND status='skipped'",(job["id"],part)).fetchone():
                raise ValueError("本次删除已取消或文件正在发送。")
            cursor = row[0] if row else 0
            ends = []
            total = 0
            for batch in parts:
                total += len(batch)
                ends.append(total)
            if cursor and cursor not in ends:
                raise ValueError("旧领取进度与分包清单不符，请取消本次清理并重新发起。")
            completed = ends.index(cursor)+1 if cursor else 0
            number = requested or min(completed+1, len(parts))
            if not 1 <= number <= min(completed+1,len(parts)):
                raise ValueError("请按顺序领取下一包；已收到的分包可单独重下。")
            replay = number <= completed
            if not replay:
                db.execute("INSERT OR REPLACE INTO delivery VALUES (?,?,?,?,'sending',0)",(*args,cursor))
            return number, ends[number-1], replay

    def sent(self, job, dm, part, cursor, last):
        now = time.time()
        with self.tx() as db:
            updated = db.execute("UPDATE delivery SET cursor=?,status=?,until=? WHERE job=? AND recipient=? AND part=? AND status='sending'",
                                 (cursor,"sent" if last else "more",now+300,job["id"],dm,part)).rowcount
            if updated and last and job["kind"]=="mine":
                db.execute("UPDATE cleanup SET state='active',deadline=? WHERE id=? AND state='pending'",(now+300,job["id"]))

    def object(self, job, dm, part):
        with self.tx() as db:
            if not db.execute("SELECT 1 FROM cleanup WHERE id=? AND state NOT IN ('done','cancel')",(job["id"],)).fetchone():
                raise ValueError("该任务已结束。")
            if job["kind"]=="mine":
                db.execute("UPDATE cleanup SET state='cancel' WHERE id=?",(job["id"],))
            elif part=="full":
                db.execute("UPDATE cleanup SET state='pending',deadline=0 WHERE id=?",(job["id"],))
                db.execute("DELETE FROM delivery WHERE job=? AND part='full'",(job["id"],))
            else:
                db.execute("INSERT OR REPLACE INTO delivery VALUES (?,?,?,0,'skipped',0)",(job["id"],dm,part))

    def acknowledge(self, job, dm):
        with self.tx() as db:
            if not db.execute("SELECT 1 FROM cleanup WHERE id=? AND state NOT IN ('done','cancel')",(job["id"],)).fetchone():
                raise ValueError("该清理任务已经结束。")
            sent = db.execute("SELECT status FROM delivery WHERE job=? AND recipient=? AND part='full'",(job["id"],dm)).fetchone()
            if not sent or sent[0]!="sent":
                raise ValueError("请先领取全部管理备份分包。")
            if job["kind"]=="all":
                self.remove(db,job["id"],job["manifest"])
            else:
                db.execute("UPDATE cleanup SET state='ready' WHERE id=? AND state='pending'",(job["id"],))

    def announce(self, ident, start):
        with self.tx() as db:
            if not db.execute("UPDATE cleanup SET state='active',deadline=? WHERE id=? AND state='ready'",
                              (start+86400,ident)).rowcount:
                raise ValueError("需先确认完整管理备份。")

    def cancel(self, ident):
        with self.tx() as db:
            if not db.execute("UPDATE cleanup SET state='cancel' WHERE id=? AND state NOT IN ('done','cancel')", (ident,)).rowcount:
                raise ValueError("该清理任务已经结束。")

    def remove(self, db, ident, rows):
        for path,_,_,_,size,_,_ in rows:
            source = self.inventory.root/path
            if not source.resolve().is_relative_to(self.inventory.root.resolve()):
                raise ValueError("图库路径异常，清理已停止。")
            if source.exists() and source.stat().st_size!=size:
                raise ValueError("原图已变化，清理已停止。")
        for path,*_ in rows:
            (self.inventory.root/path).unlink(missing_ok=True)
            db.execute("DELETE FROM picture WHERE path=?",(path,))
        db.execute("UPDATE cleanup SET state='done',manifest='[]' WHERE id=?",(ident,))

    def tick(self, restart=False, now=None, offline=False):
        now = time.time() if now is None else now
        with self.tx() as db:
            db.execute("DELETE FROM archive_parts WHERE expires<=? OR job IN "
                       "(SELECT id FROM cleanup WHERE state IN ('done','cancel'))", (now,))
            old = db.execute("SELECT stamp FROM cleanup_clock WHERE id=1").fetchone()
            gap = max(0,now-old[0]) if old else 0
            if restart or offline or gap>45:
                db.execute("UPDATE cleanup SET state='cancel' WHERE kind='mine' AND state IN ('active','pending')")
                db.execute("UPDATE cleanup SET deadline=deadline+? WHERE kind='group' AND state='active'",(gap,))
                db.execute("UPDATE delivery SET until=until+? WHERE until>0 AND job IN (SELECT id FROM cleanup WHERE state='active')",(gap,))
                if restart:
                    db.execute("UPDATE delivery SET status='more' WHERE status='sending'")
            db.execute("INSERT OR REPLACE INTO cleanup_clock VALUES (1,?)",(now,))
            if offline or restart or gap>45:
                return
            for ident,manifest in db.execute("SELECT id,manifest FROM cleanup WHERE state='active' AND deadline<=?",(now,)).fetchall():
                receipts = db.execute("SELECT part,status,until FROM delivery WHERE job=?",(ident,)).fetchall()
                if any(part=="full" and status=="sending" for part,status,_ in receipts):
                    continue
                waiting = {p for p,s,t in receipts if p!="full" and (s=="sending" or (s in ("more","sent") and t>now))}
                skip = {p for p,s,_ in receipts if s=="skipped"}
                rows = json.loads(manifest)
                due = [r for r in rows if not r[3] or r[2] not in waiting|skip]
                self.remove(db,ident,due)
                remaining = [r for r in rows if r[3] and r[2] in waiting-skip]
                if remaining:
                    db.execute("UPDATE cleanup SET state='active',manifest=? WHERE id=?",(json.dumps(remaining),ident))

