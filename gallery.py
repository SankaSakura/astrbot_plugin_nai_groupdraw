"""A filesystem gallery for one QQ group, with atomic publication of each batch."""
import hashlib
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time
from contextlib import closing, contextmanager


# Keep numbered originals and legacy three-letter source tags readable in place.
IMAGE_FILENAME = re.compile(r"(?:[A-Z]{3}-)?(?P<number>\d+)\.png")


def _gallery_id(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Gallery:
    def __init__(self, root, scope, private_owner=None):
        self.path = Path(root) / _gallery_id(scope)
        self.live = self.path / "images"
        if private_owner is not None:
            self.live = self.live / ".private" / _gallery_id(private_owner)

    @contextmanager
    def locked(self):
        self.path.mkdir(parents=True, exist_ok=True)
        # A SQLite write lock works across plugin reloads and processes, and
        # is automatically released by the OS if the process exits.
        with closing(sqlite3.connect(self.path / "lock.sqlite3", timeout=120)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield

    def save(self, key, images, *, public_owner=None):
        batch = _gallery_id(key)
        with self.locked():
            live = self.live
            live.mkdir(parents=True, exist_ok=True)
            if (live / batch).exists():
                return
            staging = self.path / ".pending"
            if staging.exists():
                shutil.rmtree(staging)
            staging.mkdir()
            try:
                (staging / ".generated").write_text(str(time.time_ns()), encoding="ascii")
                if public_owner is not None:
                    owner_hash = _gallery_id(public_owner)
                    (staging / f".owner-{owner_hash}").touch()
                for index, data in enumerate(images, 1):
                    with (staging / f"NAI-{index:03d}.png").open("xb") as output:
                        output.write(data)
                os.rename(staging, live / batch)
            finally:
                if staging.exists():
                    shutil.rmtree(staging)
