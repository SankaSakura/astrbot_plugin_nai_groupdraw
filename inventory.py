"""Index immutable PNG batches in place and export selected, verified files."""
import hashlib
import json
import time
import os
import re
import shutil
import tempfile
import zipfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unicodedata import normalize

from .drafts import GroupMember
from .gallery import Gallery
from .quota import studio_entries


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def safe_name(value):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", str(value or "")).strip(" .")[:72].rstrip(" .")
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

    def archive_parts(self, token, audience, parts=None, *, job=None, title=None):
        with self.transaction() as db:
            now = time.time()
            if parts is not None:
                insert = "INSERT OR IGNORE" if job else "INSERT"
                plan = {"title": title, "parts": parts} if title else parts
                db.execute(f"{insert} INTO archive_parts VALUES (?,?,?,?,?)",
                           (token,audience,job,None if job else now+86400,json.dumps(plan,ensure_ascii=False)))
            row = db.execute("SELECT parts FROM archive_parts WHERE token=? AND audience=? AND (expires IS NULL OR expires>?)",
                             (token,audience,now)).fetchone()
            if not row:
                return None
            plan = json.loads(row[0])
            # Existing buttons keep the v1.25 title and paths from their snapshot.
            return (None, plan) if isinstance(plan, list) else (plan["title"], plan["parts"])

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

    @staticmethod
    def studio_folders(rows, identities, names, group_names, group_folders, config):
        # Group and personal galleries can have the same label. Verify both the
        # typed scope and every image's owner before attributing a flat folder.
        owners = {}
        for _, scope, who, private, *_ in rows:
            owners.setdefault(scope, set()).add((who, private))
        bases = {}
        for platform, dm in identities:
            studio = GroupMember.personal_studio(platform, dm)
            scope = digest(studio.group_scope)
            who = digest(dm)
            if owners.get(scope) != {(who, True)}:
                continue
            entries = studio_entries(config.get("groups", []), platform, dm)
            remarks = {display_name(e.get("nickname"), exclude=(dm,)) for e in entries}
            remarks.discard("")
            remark = remarks.pop() if len(remarks) == 1 else ""
            aliases = group_names.get((platform, dm), set())
            group_name = next(iter(aliases)) if len(aliases) == 1 else ""
            name = display_name(remark, names.get((scope, who)), group_name, exclude=(dm,))
            # Leave room for the ZIP token and page number on byte-limited filesystems.
            name = name.encode("utf-8")[:144].decode("utf-8", "ignore").rstrip(" .")
            bases[scope] = "个人画室-" + (name or "用户-" + who[:12])

        def name_key(name):
            return normalize("NFC", name).casefold()

        counts = Counter(name_key(name) for name in bases.values())
        reserved = {name_key(folder) for scope,folder in group_folders.items() if scope not in bases}
        occupied = set(counts) | reserved
        folders = {}
        for scope, base in sorted(bases.items()):
            key = name_key(base)
            if counts[key] == 1 and key not in reserved:
                folders[scope] = base
                continue
            stem = f"{base}-{scope[:8]}"
            name = stem
            suffix = 1
            while name_key(name) in occupied:
                suffix += 1
                name = f"{stem}-{suffix}"
            folders[scope] = name
            occupied.add(name_key(name))
        return folders

    def filenames(self, rows, config, global_export=False):
        scopes = {r[1] for r in rows}
        identities = []
        group_names = {}
        with self.transaction() as db:
            names = {(s,w):n for s,w,n in db.execute("SELECT scope,who,name FROM gallery_member")}
            labels = dict(db.execute("SELECT scope,label FROM gallery_scope"))
            if any(row[3] for row in rows):
                # Previous releases recorded stable identities even for frozen
                # studios and for operators without an explicit studio grant.
                identities = db.execute("SELECT platform,dm FROM studio UNION SELECT i.platform,i.dm FROM gallery_identity i "
                                        "WHERE NOT EXISTS (SELECT 1 FROM gallery_route r WHERE r.scope=i.scope)").fetchall()
                for platform,dm,member,name in db.execute(
                        "SELECT i.platform,i.dm,m.member,m.name FROM gallery_identity i "
                        "JOIN gallery_route r ON r.scope=i.scope JOIN gallery_member m ON m.scope=i.scope AND m.who=i.who "
                        "WHERE m.name<>''"):
                    alias = display_name(name, exclude=(dm, member))
                    if alias:
                        group_names.setdefault((platform,dm), set()).add(alias)
        group_folders = {s: safe_name(labels.get(s) or "历史图库")+"-"+s[:12] for s in scopes}
        studios = self.studio_folders(rows, identities, names, group_names, group_folders, config) if identities else {}
        single_title = studios.get(next(iter(scopes))) if not global_export and len(scopes)==1 else None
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
            if scope in studios:
                folder = studios[scope]+"/" if global_export else ""
            else:
                prefix = group_folders[scope]+"/" if global_export else ""
                folder = prefix+("私聊/" if private else "群聊/")+name+"/"
            result.append((path,folder+filename,size))
        return single_title, result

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

