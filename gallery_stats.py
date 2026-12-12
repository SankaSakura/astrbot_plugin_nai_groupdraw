"""Count live gallery files by metadata only. No index refresh, writes or network."""
import io
import os
import re
import sqlite3
import unicodedata
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

from .drafts import GroupMember
from .gallery import IMAGE_FILENAME
from .inventory import digest
from .quota import matching_groups, studio_entries


_ID = re.compile(r"[a-f0-9]{64}")
_ENGINES = ("nai", "unknown")
_SECTIONS = (
    ("groups", "G", "群图库", "Groups"),
    ("studios", "S", "独立画室", "Studios"),
    ("legacy", "H", "历史图库", "Unclassified"),
    ("people", "U", "个人归属", "Creators"),
)
_TOP = 5
_BUNDLED_FONT = str(Path(__file__).with_name("fonts") / "NotoSansSC-VF.ttf")


def _counts():
    return dict(count=0, bytes=0, nai=0, unknown=0, nai_bytes=0, unknown_bytes=0)


def _add(total, part):
    for key in total:
        total[key] += part[key]


def _name(*options, exclude=()):
    # QQ display names and gallery labels sometimes default to raw openids.
    for raw in options:
        if not isinstance(raw, str):
            continue
        value = unicodedata.normalize("NFKC", raw).strip()
        if (not value or any(x and str(x) in value for x in exclude)
                or re.search(r"[/\\:]|[A-Za-z0-9_-]{16,}|\d{5,}", value)
                or value.lower() in ("unknown", "unknown_user")):
            continue
        value = " ".join(re.sub(r"[^\w .·()\-]", "", value).split()).strip(" .")
        if value and not value.isdecimal() and value not in exclude:
            return value[:14]
    return ""


def _metadata(inventory):
    # Keep the database context short. Directory traversal runs outside it.
    with inventory.transaction() as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

        def rows(table, columns):
            return db.execute(f"SELECT {columns} FROM {table}").fetchall() if table in tables else []

        routes = dict(rows("gallery_route", "scope,grp"))
        labels = dict(rows("gallery_scope", "scope,label"))
        members = rows("gallery_member", "scope,who,member,name")
        links = rows("gallery_identity", "platform,scope,dm,who")
        studios = rows("studio", "platform,dm")
    identities = defaultdict(set)
    for platform, scope, dm, who in links:
        if platform and dm and who:
            identities[scope, who].add((platform, dm))
            if scope not in routes:
                studios.append((platform, dm))
    by_scope = {}
    for platform, dm in set(studios):
        if platform and dm:
            scope = digest(GroupMember.personal_studio(platform, dm).group_scope)
            by_scope[scope] = (platform, dm, digest(dm))
    known = {key: next(iter(values)) for key, values in identities.items() if len(values) == 1}
    names = {(scope, who): _name(name, exclude=(member, *known.get((scope, who), ())))
             for scope, who, member, name in members}
    return routes, labels, by_scope, known, names


def _dirs(folder):
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if _ID.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False):
                    yield Path(entry.path)
    except FileNotFoundError:
        return


def _batch(folder, owner):
    # Only directory entries and file sizes. Never open an image or a marker.
    stats = _counts()
    markers = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if not owner and entry.name.startswith(".owner-"):
                    marker = entry.name[7:]
                    markers.append(marker if _ID.fullmatch(marker) and entry.is_file(follow_symlinks=False) else "")
                    continue
                if not IMAGE_FILENAME.fullmatch(entry.name) or not entry.is_file(follow_symlinks=False):
                    continue
                try:
                    size = entry.stat(follow_symlinks=False).st_size
                except FileNotFoundError:
                    continue
                engine = "nai" if entry.name.startswith("NAI-") else "unknown"
                stats["count"] += 1
                stats["bytes"] += size
                stats[engine] += 1
                stats[engine + "_bytes"] += size
    except FileNotFoundError:
        return "", _counts()
    return owner or (markers[0] if len(markers) == 1 else ""), stats


def _live(inventory):
    root = Path(inventory.root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("图库目录不可用，请检查存储设置。")
    for scope in _dirs(root):
        base = scope / "images"
        if base.is_symlink() or not base.is_dir():
            continue
        for batch in _dirs(base):
            who, stats = _batch(batch, "")
            if stats["count"]:
                yield scope.name, who, False, stats
        private = base / ".private"
        if private.is_symlink() or not private.is_dir():
            continue
        for user in _dirs(private):
            for batch in _dirs(user):
                who, stats = _batch(batch, user.name)
                if stats["count"]:
                    yield scope.name, who, True, stats


def _rank(rows, names, prefix):
    summary = _counts()
    other = _counts()
    top = []
    ordered = sorted(rows, key=lambda key: (-rows[key]["bytes"], -rows[key]["count"], key))
    for index, key in enumerate(ordered, 1):
        item = rows[key]
        _add(summary, item)
        if index <= _TOP:
            top.append(dict(item, code=f"{prefix}{index:02d}", name=names.get(key) or ""))
        else:
            _add(other, item)
    return dict(summary, size=len(rows), top=top, other=other)


def collect_gallery(inventory, config):
    """Return bounded, JSON-safe rankings without exposing IDs or paths."""
    try:
        routes, labels, studios, known, names = _metadata(inventory)
        buckets = defaultdict(_counts)
        for scope, who, private, part in _live(inventory):
            _add(buckets[scope, who, private], part)
    except (OSError, sqlite3.Error):
        raise ValueError("暂时无法读取图库统计，请稍后重试。") from None

    result = {key: _counts() for key in ("total", "public", "private", "unattributed")}
    ranked = {key: defaultdict(_counts) for key, *_ in _SECTIONS}
    titles = {}
    owners = defaultdict(set)
    for scope, who, private in buckets:
        owners[scope].add((who, private))

    types = {}
    entries = config.get("groups", []) or []
    for scope, users in owners.items():
        studio = studios.get(scope)
        if studio and scope not in routes and users == {(studio[2], True)}:
            platform, dm, who = studio
            types[scope] = "studios"
            remarks = [e.get("nickname") for e in studio_entries(entries, platform, dm)]
            titles[scope] = _name(*remarks, names.get((scope, who)), exclude=(dm,))
            known[scope, who] = (platform, dm)
        elif scope in routes or any(not private for _, private in users):
            types[scope] = "groups"
            group = routes.get(scope)
            remarks = [e.get("nickname") for e in matching_groups(config, group)]
            # Legacy labels with no route may contain a raw group identifier.
            titles[scope] = _name(*remarks, labels.get(scope) if group else None, exclude=(group,))
        else:
            types[scope] = "legacy"

    person_names = defaultdict(set)
    for (scope, who, private), part in buckets.items():
        _add(result["total"], part)
        _add(result["private" if private else "public"], part)
        _add(ranked[types[scope]][scope], part)
        if not who:
            _add(result["unattributed"], part)
            continue
        # Never infer a cross-group identity from the QQ nickname.
        link = known.get((scope, who))
        person = ("verified", *link) if link else ("local", scope, who)
        _add(ranked["people"][person], part)
        if types[scope] == "studios" and titles.get(scope):
            titles[person] = titles[scope]
        elif names.get((scope, who)):
            person_names[person].add(names[scope, who])
    for person, options in person_names.items():
        titles.setdefault(person, sorted(options)[0])
    for key, prefix, _, _ in _SECTIONS:
        result[key] = _rank(ranked[key], titles, prefix)
    result["as_of"] = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    return result


def _storage(size):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if size < 1024 or unit == "PiB":
            return f"{size:.0f} {unit}" if unit == "B" or size >= 100 else f"{size:.2f} {unit}"
        size /= 1024


def gallery_caption(data):
    """Readable with or without the PNG, including the chart's short-code key."""
    total = data["total"]
    lines = [f"图库统计 · {data['as_of']}（北京时间）",
             f"原图 {total['count']:,} 张 · {_storage(total['bytes'])}",
             f"群聊 {data['public']['count']:,} 张 · 私聊 {data['private']['count']:,} 张",
             f"NAI {total['nai']:,} 张 · 其他 {total['unknown']:,} 张"]
    for key, _, label, _ in _SECTIONS:
        section = data[key]
        if not section["size"]:
            continue
        lines.append(f"\n{label}（{section['size']}）· {section['count']:,} 张 · {_storage(section['bytes'])}")
        for row in section["top"]:
            name = row["name"] or "未命名"
            lines.append(f"{row['code']} {name}  {row['count']:,} 张 · {_storage(row['bytes'])}")
        rest = section["other"]
        if rest["count"]:
            lines.append(f"其余 {section['size']-len(section['top'])} 项  {rest['count']:,} 张 · {_storage(rest['bytes'])}")
    if data["unattributed"]["count"]:
        lines.append(f"\n另有 {data['unattributed']['count']:,} 张原图无法确认作者，已计入总量。")
    if total["count"]:
        lines.append("按占用排序。个人是归属统计，与图库有重叠。")
    return "\n".join(lines)


def _typefaces(font):
    # Prefer a local Chinese typeface, then the bundled OFL font. No downloads.
    choices = [
        (True, "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
        (True, "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", ""),
        (True, "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", ""),
        (True, "/usr/share/fonts/truetype/arphic/uming.ttc", ""),
        (True, "C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/msyhbd.ttc"),
        (True, _BUNDLED_FONT, ""),
        (False, "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        (False, "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf", "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf"),
        (False, "/usr/share/fonts/TTF/DejaVuSans.ttf", "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf"),
    ]
    for zh, regular, bold in choices:
        try:
            if not Path(regular).is_file():
                continue
            font.truetype(regular, 24)
            if bold and Path(bold).is_file():
                font.truetype(bold, 24)
            else:
                bold = regular
            return zh, regular, bold
        except (OSError, ImportError):
            continue
    return False, None, None


def render_gallery(data):
    """Return the PNG alone for callers that do not need the language flag."""
    return render_gallery_report(data)[0]


def render_gallery_report(data):
    """Return the chart PNG and whether Chinese labels were rendered."""
    from PIL import Image, ImageDraw, ImageFont

    zh, regular, bold = _typefaces(ImageFont)
    sections = [(data[key], cn if zh else en) for key, _, cn, en in _SECTIONS if data[key]["size"]]
    heights = [104 + 56 * (len(item["top"]) + bool(item["other"]["count"])) for item, _ in sections]
    height = 512 + sum(h + 20 for h in heights) + 76
    canvas = Image.new("RGB", (1080, height), "#EFF3F7")
    draw = ImageDraw.Draw(canvas)
    ink, muted = "#152B40", "#50667D"
    colors = ("#21C2A2", "#A3B3C6")
    total = data["total"]

    @lru_cache(maxsize=24)
    def face(size, heavy):
        font = bold if heavy else regular
        if font:
            selected = ImageFont.truetype(font, size)
            if font == _BUNDLED_FONT:
                # This variable face has a single weight axis. Older FreeType
                # builds can still render the default face without this API.
                try:
                    selected.set_variation_by_axes([670 if heavy else 430])
                except (AttributeError, NotImplementedError, OSError, ValueError):
                    pass
            return selected
        try:
            return ImageFont.load_default(size=size)
        except TypeError:
            return ImageFont.load_default()

    def text(x, y, value, size, color=ink, *, heavy=False, right=False, limit=1000):
        value = str(value)
        font = face(size, heavy)
        scale = 1 if regular or isinstance(font, ImageFont.FreeTypeFont) else max(1, size / 10)
        def box(s):
            if not hasattr(font, "getbbox"):
                # Pillow 9.1's built-in bitmap font predates ImageFont.getbbox.
                return (0, 0, *font.getmask(s).size)
            return draw.textbbox((0, 0), s, font=font)
        shown = value
        while value and (box(shown)[2] - box(shown)[0]) * scale > limit:
            value = value[:-1]
            shown = value + "..."
        left, top, r, b = box(shown)
        w, h = max(r-left, 1), max(b-top, 1)
        width, tall = round(w * scale), round(h * scale)
        dest = (round(x-width if right else x), round(y-tall/2))
        if scale == 1:
            draw.text((dest[0]-left, dest[1]-top), shown, font=font, fill=color)
        else:
            mask = Image.new("L", (w, h))
            ImageDraw.Draw(mask).text((-left, -top), shown, font=font, fill=255)
            canvas.paste(color, dest, mask.resize((width, tall), Image.Resampling.LANCZOS))

    def panel(y, h, fill):
        draw.rounded_rectangle((32, y+4, 1048, y+h+4), 30, fill="#E1E8EF")
        draw.rounded_rectangle((32, y, 1048, y+h), 30, fill=fill)

    def bars(row, x, y, width, maximum):
        draw.rounded_rectangle((x, y-8, x+width, y+8), 8, fill="#E8EEF4")
        end = x
        for engine, color in zip(_ENGINES, colors):
            amount = row[engine+"_bytes"]
            if amount and maximum:
                stop = min(x+width, end+max(1, round(width*amount/maximum)))
                if stop > end:
                    draw.rectangle((end, y-8, stop-1, y+8), fill=color)
                end = stop

    panel(24, 348, "#122C42")
    # Stacked-image icon and the time of the local filesystem snapshot.
    draw.rounded_rectangle((68, 54, 103, 81), 6, outline=colors[0], width=3)
    draw.rounded_rectangle((76, 62, 111, 89), 6, fill="#122C42", outline="white", width=3)
    draw.line([(81, 82), (89, 73), (95, 78), (100, 73), (106, 80)], fill=colors[0], width=3)
    text(130, 73, "图库统计" if zh else "Gallery overview", 33, "white", heavy=True)
    text(1008, 73, data["as_of"] + "  UTC+8", 23, "#B4CADA", right=True)
    text(70, 145, "原图占用" if zh else "IMAGE STORAGE", 23, "#AFC6D8")
    text(467, 145, "现存原图" if zh else "ORIGINALS", 23, "#AFC6D8")
    text(68, 204, _storage(total["bytes"]), 52, "white", heavy=True, limit=370)
    text(465, 204, f"{total['count']:,}", 52, "white", heavy=True, limit=320)
    ring = (823, 106, 970, 253)
    draw.ellipse(ring, outline="#2B465D", width=19)
    angle = -90
    for engine, color in zip(_ENGINES, colors):
        arc = 360 * total[engine+"_bytes"] / max(1, total["bytes"])
        if arc:
            draw.arc(ring, angle, angle+arc, fill=color, width=19)
        angle += arc
    text(870, 179, "PNG", 24, "white", heavy=True)
    draw.line((68, 270, 1012, 270), fill="#335067", width=2)
    for i, (engine, color) in enumerate(zip(_ENGINES, colors)):
        x = 68 + i*492
        draw.ellipse((x, 296, x+14, 310), fill=color)
        name = "NAI" if engine == "nai" else ("其他" if zh else "Other")
        text(x+26, 303, f"{name}   {total[engine]:,}", 23, "white", heavy=True, limit=410)
        text(x+26, 340, _storage(total[engine+"_bytes"]), 23, "#BCD1E3")

    panel(392, 100, "white")
    for x, key, label in ((68, "public", "群聊" if zh else "Group"), (560, "private", "私聊" if zh else "Private")):
        item = data[key]
        text(x, 427, label, 25, heavy=True)
        text(x+442, 427, f"{item['count']:,}  /  {_storage(item['bytes'])}", 24, right=True, limit=320)
        bars(item, x, 465, 442, total["bytes"])

    y = 512
    for (section, label), h in zip(sections, heights):
        panel(y, h, "white")
        text(68, y+43, f"{label}  /  {section['size']:,}", 29, heavy=True, limit=370)
        text(445, y+43, "占用分布" if zh else "STORAGE MIX", 21, muted)
        text(795, y+43, "张数" if zh else "FILES", 21, muted, right=True)
        text(1009, y+43, "占用" if zh else "SIZE", 21, muted, right=True)
        draw.line((68, y+78, 1012, y+78), fill="#E3EAF0", width=2)
        rows = list(section["top"])
        if section["other"]["count"]:
            rows.append(dict(section["other"], code="+", name="其余" if zh else "Others"))
        maximum = max(row["bytes"] for row in rows)
        for i, row in enumerate(rows):
            mid = y+111+56*i
            draw.rounded_rectangle((68, mid-19, 144, mid+19), 10, fill="#E6F5F3")
            text(81, mid, row["code"], 21, "#126F63", heavy=True)
            name = row["name"]
            if zh and name:
                text(161, mid, name, 25, limit=260)
            elif zh:
                text(161, mid, "未命名", 23, muted)
            start = 445 if zh else 163
            bars(row, start, mid, 661-start, maximum)
            text(795, mid, f"{row['count']:,}", 24, right=True, limit=115)
            text(1009, mid, _storage(row["bytes"]), 24, heavy=True, right=True, limit=197)
        y += h+20

    count = data["unattributed"]["count"]
    note = (f"按占用排序   /   未知作者 {count:,} 张   /   个人与图库重叠，不重复计入总量" if zh else
            f"Ranked by size   /   Unattributed files: {count:,}   /   See message for names")
    text(56, y+26, note, 22, muted, limit=955)
    output = io.BytesIO()
    canvas.save(output, "PNG", compress_level=5)
    face.cache_clear()
    return output.getvalue(), zh
