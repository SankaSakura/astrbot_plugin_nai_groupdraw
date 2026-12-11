"""A filesystem gallery for one QQ group, with atomic publication of each batch."""
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
import zipfile
from contextlib import closing, contextmanager


class Gallery:
    def __init__(self, root, scope, private_owner=None):
        self.path = Path(root) / hashlib.sha256(scope.encode()).hexdigest()
        self.live = self.path / "images"
        if private_owner is not None:
            self.live = self.live / ".private" / hashlib.sha256(private_owner.encode()).hexdigest()

    @contextmanager
    def locked(self):
        self.path.mkdir(parents=True, exist_ok=True)
        # A SQLite write lock works across plugin reloads and processes, and
        # is automatically released by the OS if the process exits.
        with closing(sqlite3.connect(self.path / "lock.sqlite3", timeout=120)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield

    def save(self, key, images, *, public_owner=None):
        batch = hashlib.sha256(key.encode()).hexdigest()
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
                    owner_hash = hashlib.sha256(public_owner.encode()).hexdigest()
                    (staging / f".owner-{owner_hash}").touch()
                for index, data in enumerate(images, 1):
                    with (staging / f"{index:03d}.png").open("xb") as output:
                        output.write(data)
                os.rename(staging, live / batch)
            finally:
                if staging.exists():
                    shutil.rmtree(staging)

    def pack(self, output, *, include_owned_group=False):
        with self.locked():
            live = self.live
            public = self.path / "images"
            files = [(p, "私聊/" if include_owned_group else "") for p in sorted(live.glob("*/*.png"))]
            if include_owned_group:
                if live.parent != public / ".private":
                    raise ValueError("请在私聊中导出个人图库。")
                for marker in sorted(public.glob(f"*/.owner-{live.name}")):
                    files.extend((p, "群聊/") for p in sorted(marker.parent.glob("*.png")))
            if not files:
                if include_owned_group:
                    raise ValueError("当前绑定群下没有可导出的本人原图。")
                raise ValueError("本群图库是空的。" if live == public else "你的私聊图库是空的。")
            # PNG is already compressed. Allow room for ZIP headers as well.
            required = sum(p.stat().st_size + 512 for p, _ in files) + 128 * 1024 * 1024
            if shutil.disk_usage(self.path).free < required:
                raise ValueError("VPS 临时空间不足，无法打包本群图库。原图仍在图库中。")
            with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
                for entry, prefix in files:
                    archive.write(entry, f"{prefix}{entry.parent.name}-{entry.name}")
            output.seek(0)
            return len(files)

    def archive(self, *, include_owned_group=False):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        output = tempfile.TemporaryFile(dir=self.path.parent)
        try:
            return output, self.pack(output, include_owned_group=include_owned_group)
        except BaseException:
            output.close()
            raise

    def snapshot(self):
        with self.locked():
            return self._snapshot()

    def _snapshot(self):
        files = sorted(p.relative_to(self.live).as_posix() for p in self.live.glob("*/*.png"))
        return len(files), hashlib.sha256("\n".join(files).encode()).hexdigest()

    def clear(self, expected=None, authorize=None):
        with self.locked():
            if authorize:
                authorize()
            if expected is not None and self._snapshot() != expected:
                raise ValueError("待删除的图片已变化，请重新发送 /清空我的私聊图库。")
            live = self.live
            trash = self.path / ".deleting"
            staging = self.path / ".pending"
            if staging.exists():
                shutil.rmtree(staging)
            if trash.exists():
                shutil.rmtree(trash)
            if not live.exists():
                return 0
            count = sum(1 for _ in live.rglob("*.png"))
            os.rename(live, trash)
            shutil.rmtree(trash)
            return count
