"""Index immutable PNG batches in place and export selected, verified files."""
import hashlib
import json
import time
import os
import re
import shutil
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .gallery import Gallery


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def safe_name(value):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", str(value or "")).strip(" .")[:72]
    if name.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(10)), *(f"LPT{i}" for i in range(10))}:
        name = "_" + name
    return name


def display_name(*candidates, exclude=()):
    for value in candidates:
        if isinstance(value, str) and value.strip() not in exclude:
            name = safe_name(value)
            if name and name.lower() not in ("unknown", "unknown_user") and not re.fullmatch(r"[a-fA-F0-9]{32,64}",name):
                return name
    return ""


class Inventory:
    def __init__(self, root, transaction):
        self.root, self.transaction = Path(root), transaction
        with transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS picture (path TEXT PRIMARY KEY, scope TEXT, who TEXT, private INTEGER, size INTEGER, stamp INTEGER, exact INTEGER)")
            db.execute("CREATE INDEX IF NOT EXISTS picture_scope ON picture(scope,who,private)")
            db.execute("CREATE TABLE IF NOT EXISTS gallery_member (scope TEXT, who TEXT, member TEXT, name TEXT, PRIMARY KEY(scope,who))")
            db.execute("CREATE TABLE IF NOT EXISTS gallery_scope (scope TEXT PRIMARY KEY, label TEXT)")

            db.execute("CREATE TABLE IF NOT EXISTS archive_parts (token TEXT, audience TEXT, job TEXT, expires REAL, "
                       "parts TEXT NOT NULL, PRIMARY KEY(token,audience))")

    def archive_parts(self, token, audience, parts=None, *, job=None):
        with self.transaction() as db:
            now = time.time()
            if parts is not None:
                insert = "INSERT OR IGNORE" if job else "INSERT"
                db.execute(f"{insert} INTO archive_parts VALUES (?,?,?,?,?)",
                           (token,audience,job,None if job else now+86400,json.dumps(parts,ensure_ascii=False)))
            row = db.execute("SELECT parts FROM archive_parts WHERE token=? AND audience=? AND (expires IS NULL OR expires>?)",
                             (token,audience,now)).fetchone()
            return json.loads(row[0]) if row else None

    def observe(self, group_scope, label, member, name=""):
        scope = digest(group_scope)
        with self.transaction() as db:
            db.execute("INSERT OR REPLACE INTO gallery_scope VALUES (?,?)",(scope,label))
            db.execute("INSERT INTO gallery_member VALUES (?,?,?,?) ON CONFLICT(scope,who) DO UPDATE SET "
                       "name=CASE WHEN excluded.name!='' THEN excluded.name ELSE gallery_member.name END",
                       (scope,digest(member),member,name))

    def scan(self, only=None):
        dirs = [self.root/only] if only else sorted(self.root.iterdir())
        for folder in dirs:
            if not re.fullmatch("[0-9a-f]{64}",folder.name) or not folder.is_dir():
                continue
            if folder.is_symlink():
                raise ValueError("图库含有链接目录，索引未通过核对。")
            gallery = Gallery(self.root, "")
            gallery.path = folder
            with gallery.locked(), self.transaction() as db:
                base = folder/"images"
                db.execute("DELETE FROM picture WHERE scope=?", (folder.name,))
                count = 0
                if base.is_dir():
                    for image in base.rglob("*.png"):
                        rel = image.relative_to(base).parts
                        private = len(rel)==4 and rel[0]==".private"
                        if not ((private and re.fullmatch("[0-9a-f]{64}",rel[1])) or len(rel)==2):
                            raise ValueError("发现未知图库目录结构，已保留原图。")
                        if not re.fullmatch("[0-9a-f]{64}",rel[-2]) or not re.fullmatch(r"\d+\.png",rel[-1]):
                            raise ValueError("无法识别原图批次，已停止索引。")
                        if any(p.is_symlink() for p in (image,*image.parents) if p.is_relative_to(folder)):
                            raise ValueError("图库中存在链接，无法安全操作。")
                        markers = list(image.parent.glob(".owner-*"))
                        who = rel[1] if private else ""
                        if not private and len(markers)==1 and re.fullmatch(r"\.owner-[0-9a-f]{64}",markers[0].name):
                            who = markers[0].name[7:]
                        stat = image.stat()
                        created = image.parent/".generated"
                        stamp = int(created.read_text("ascii")) if created.exists() else stat.st_mtime_ns
                        db.execute("INSERT INTO picture VALUES (?,?,?,?,?,?,?)",
                                   (image.relative_to(self.root).as_posix(),folder.name,who,private,stat.st_size,stamp,int(created.exists())))
                        count += 1
                indexed = db.execute("SELECT count(*) FROM picture WHERE scope=?", (folder.name,)).fetchone()[0]
                if count != indexed or count != sum(1 for _ in base.rglob("*.png")):
                    raise ValueError("原图数量和索引不符，未执行操作。")

    def select(self, scope=None, who=None, private=None):
        filters, args = [], []
        for key, value in (("scope",scope),("who",who),("private",private)):
            if value is not None:
                filters.append(key+"=?")
                args.append(value)
        where = " WHERE "+" AND ".join(filters) if filters else ""
        with self.transaction() as db:
            return db.execute("SELECT path,scope,who,private,size,stamp,exact FROM picture"+where+" ORDER BY stamp,path",args).fetchall()

    def members(self, scope):
        with self.transaction() as db:
            return db.execute("SELECT member,name FROM gallery_member WHERE scope=?", (scope,)).fetchall()

    def filenames(self, rows, global_export=False):
        with self.transaction() as db:
            names = {(s,w):n for s,w,n in db.execute("SELECT scope,who,name FROM gallery_member")}
            labels = dict(db.execute("SELECT scope,label FROM gallery_scope"))
        name_map, occupied = {}, {}
        for scope,who in sorted({(r[1],r[2]) for r in rows}):
            base = names.get((scope,who)) or ("成员-"+who[:12] if who else "作者未知")
            name = base
            used = occupied.setdefault(scope,set())
            length = 8
            while name.casefold() in used:
                name = f"{base}-{who[:length] or '未知'}-{length}"
                length += 4
            used.add(name.casefold())
            name_map[scope,who] = name
        result = []
        for path,scope,who,private,size,stamp,exact in rows:
            name = name_map[scope,who]
            date = datetime.fromtimestamp(stamp//10**9,timezone(timedelta(hours=8))).strftime("%Y-%m-%d_%H-%M-%S")
            batch,number = path.split("/")[-2:]
            filename = f"{date}_{stamp%10**9:09d}_{batch[:12]}_{number}"
            if not exact:
                filename = filename[:-4]+"_文件时间.png"
            prefix = (safe_name(labels.get(scope) or "历史图库")+"-"+scope[:12]+"/") if global_export else ""
            result.append((path,prefix+("私聊/" if private else "群聊/")+name+"/"+filename,size))
        return result

    def pack(self, entries):
        if not entries:
            raise ValueError("图库是空的。")
        if shutil.disk_usage(self.root).free < sum(row[2]+512 for row in entries)+128*1024**2:
            raise ValueError("VPS 临时空间不足，原图仍在图库中。")
        output = tempfile.TemporaryFile(dir=self.root)
        try:
            with zipfile.ZipFile(output,"w",zipfile.ZIP_STORED) as z:
                for path,name,size in entries:
                    source = self.root/path
                    if not source.resolve().is_relative_to(self.root.resolve()) or source.stat().st_size != size:
                        raise ValueError("备份快照无法核对，原图已保留。")
                    z.write(source,name)
            output.seek(0)
            return output
        except BaseException:
            output.close()
            raise

