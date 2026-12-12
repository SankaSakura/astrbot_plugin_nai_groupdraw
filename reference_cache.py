"""Disposable, ordered reference sets for NAI redraws.

A recipe contains text settings only. Its optional cache key is never supplied
by a chat command. Multiple redraws of the same set share one expiration time.
"""
import base64
import binascii
import json
import logging
import secrets
import time
from dataclasses import dataclass

from .drawing import history_request

IDLE_SECONDS = 24 * 60 * 60
MAX_ENCODED = 32 * 1024 * 1024
SWEEP_BATCH = 2  # Keep the rollback journal bounded even after a bulk migration.
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReferenceKey:
    recipe_id: str
    cache_id: str


def install(db):
    if "ref_key" not in {row[1] for row in db.execute("PRAGMA table_info(recipe)")}:
        db.execute("ALTER TABLE recipe ADD COLUMN ref_key TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS recipe_by_ref ON recipe(ref_key) WHERE ref_key IS NOT NULL")
    db.execute("CREATE TABLE IF NOT EXISTS nai_ref (id TEXT PRIMARY KEY, last_used REAL NOT NULL, "
               "image_count INTEGER NOT NULL)")
    db.execute("CREATE INDEX IF NOT EXISTS nai_ref_idle ON nai_ref(last_used)")
    db.execute("CREATE TABLE IF NOT EXISTS nai_ref_image (ref_key TEXT NOT NULL, pos INTEGER NOT NULL, "
               "png BLOB NOT NULL, PRIMARY KEY(ref_key,pos))")
    # SQLite foreign_keys is connection-specific. Triggers also cover older
    # clients and all three history-clear commands, including bulk deletion.
    db.execute("""CREATE TRIGGER IF NOT EXISTS nai_ref_expired AFTER DELETE ON nai_ref
                  BEGIN
                      UPDATE recipe SET ref_key=NULL WHERE ref_key=OLD.id;
                      DELETE FROM nai_ref_image WHERE ref_key=OLD.id;
                  END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS nai_ref_unlinked AFTER DELETE ON recipe
                  WHEN OLD.ref_key IS NOT NULL
                  BEGIN
                      DELETE FROM nai_ref WHERE id=OLD.ref_key
                      AND NOT EXISTS (SELECT 1 FROM recipe WHERE ref_key=OLD.ref_key);
                  END""")


def store(db, images, now):
    """Use the caller's recipe transaction. Store the actual PNGs only once."""
    if not isinstance(images, (tuple, list)) or not images:
        raise ValueError("缺少参考图。")
    if not all(isinstance(s, str) for s in images) or sum(map(len, images)) > MAX_ENCODED:
        raise ValueError("参考图数据异常。")
    key = secrets.token_hex(16)
    db.execute("INSERT INTO nai_ref VALUES (?,?,?)", (key, now, len(images)))
    for pos, encoded in enumerate(images):
        png = base64.b64decode(encoded, validate=True)
        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("参考图数据异常。")
        db.execute("INSERT INTO nai_ref_image VALUES (?,?,?)", (key, pos, png))
    return key


def load(db, ticket, now):
    """Admit an authorized redraw without extending its TTL on an attempt."""
    row = db.execute("SELECT c.last_used,c.image_count FROM recipe AS r "
                     "JOIN nai_ref AS c ON c.id=r.ref_key WHERE r.id=? AND r.ref_key=?",
                     (ticket.recipe_id, ticket.cache_id)).fetchone()
    if not row:
        return None
    if row[0] <= now - IDLE_SECONDS:
        db.execute("DELETE FROM nai_ref WHERE id=?", (ticket.cache_id,))
        return None
    images = []
    for pos, png in db.execute("SELECT pos,png FROM nai_ref_image WHERE ref_key=? ORDER BY pos",
                               (ticket.cache_id,)):
        if pos != len(images) or not png.startswith(b"\x89PNG\r\n\x1a\n"):
            break
        images.append(base64.b64encode(png).decode("ascii"))
    if not images or len(images) != row[1]:
        db.execute("DELETE FROM nai_ref WHERE id=?", (ticket.cache_id,))
        return None
    return images


def renew(db, ticket, now):
    # A history clear can race a remote request. Never recreate a deleted
    # source, even if another card still points to the same set.
    changed = db.execute("UPDATE nai_ref SET last_used=? WHERE id=? AND EXISTS "
                         "(SELECT 1 FROM recipe WHERE id=? AND ref_key=?)",
                         (now, ticket.cache_id, ticket.recipe_id, ticket.cache_id)).rowcount
    return ticket.cache_id if changed else None


def sweep(db, now, active=None, *, repair=False):
    if repair:
        db.execute("UPDATE recipe SET ref_key=NULL WHERE ref_key IS NOT NULL "
                   "AND NOT EXISTS (SELECT 1 FROM nai_ref WHERE id=recipe.ref_key)")
        db.execute("DELETE FROM nai_ref_image WHERE NOT EXISTS "
                   "(SELECT 1 FROM nai_ref WHERE id=nai_ref_image.ref_key)")
        db.execute("DELETE FROM nai_ref WHERE NOT EXISTS "
                   "(SELECT 1 FROM recipe WHERE ref_key=nai_ref.id)")
    return db.execute("DELETE FROM nai_ref WHERE id IN "
                      "(SELECT id FROM nai_ref WHERE last_used<=? AND id IS NOT ? "
                      "ORDER BY last_used LIMIT ?)",
                      (now - IDLE_SECONDS, active, SWEEP_BATCH)).rowcount


def migrate(transaction):
    """Move pre-beta.6 inline data, one atomic row at a time.

    Old recipes have no timestamp. Each imported set gets one initial window.
    Removing the inline field in the same commit makes restarts idempotent.
    A legacy editable draft cannot be replayed, so only its request is removed.
    """
    moved = discarded = unreadable = 0
    for table in ("recipe", "draft"):
        cursor = None
        while True:
            with transaction() as db:
                after = "" if cursor is None else "rowid>? AND "
                row = db.execute(f"SELECT rowid,data FROM {table} WHERE {after}"
                                 "instr(data, 'director_reference_images')>0 ORDER BY rowid LIMIT 1",
                                 () if cursor is None else (cursor,)).fetchone()
                if not row:
                    break
                cursor, raw = row
                del row
                try:
                    snapshot = json.loads(raw)
                    request = snapshot.get("original_request") or {}
                    params = request.get("parameters") or {}
                    if "director_reference_images" not in params:
                        continue
                    images = params.pop("director_reference_images")
                except (AttributeError, ValueError, TypeError, RecursionError):
                    # Do not destroy an unreadable prompt or put its contents in logs.
                    logger.warning("groupdraw: unreadable legacy %s rowid=%s", table, cursor)
                    unreadable += 1
                    continue
                finally:
                    del raw
                if table == "draft":
                    snapshot.pop("original_request", None)
                    db.execute("UPDATE draft SET data=? WHERE rowid=?",
                               (json.dumps(snapshot, ensure_ascii=False), cursor))
                    discarded += 1
                    del images
                    continue
                # Keep a mode marker even on a partially damaged old record.
                params["director_reference_images"] = bool(images)
                snapshot["original_request"] = history_request(request)
                db.execute("SAVEPOINT import_images")
                try:
                    key = store(db, images, time.time())
                except (ValueError, binascii.Error):
                    db.execute("ROLLBACK TO import_images")
                    key = None
                    discarded += 1
                else:
                    moved += 1
                finally:
                    db.execute("RELEASE import_images")
                    del images
                db.execute("UPDATE recipe SET data=?,ref_key=? WHERE rowid=?",
                           (json.dumps(snapshot, ensure_ascii=False), key, cursor))
    return moved, discarded, unreadable
