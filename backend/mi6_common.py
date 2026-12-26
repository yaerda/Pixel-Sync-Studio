import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time

CONFIG_PATH = "/etc/mi6-photo-sync/config.json"
LIVE_PATH = "/var/lib/pixel-sync-studio/live.json"
TRASH_RETENTION_DAYS = 7


def load_config(path: str = CONFIG_PATH) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def open_db(db_path: str, readonly: bool = False) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    if readonly:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    conn = sqlite3.connect(db_path, timeout=10.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS media_items (
            rel_path TEXT PRIMARY KEY,
            source_dir TEXT NOT NULL,
            media_type TEXT NOT NULL,
            size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            review_status TEXT NOT NULL DEFAULT 'raw',
            ai_verdict TEXT,
            ai_score REAL,
            ai_reason TEXT,
            sync_status TEXT NOT NULL DEFAULT 'none',
            remote_path TEXT,
            pushed_at INTEGER,
            cleaned_at INTEGER,
            updated_at INTEGER NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_dir_review ON media_items(source_dir, review_status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_sync ON media_items(sync_status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_mtime ON media_items(mtime_ns DESC)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ios_delete_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT NOT NULL,
            stem TEXT NOT NULL,
            rel_path TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            cleared_at INTEGER
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS trash_items (
            rel_path TEXT PRIMARY KEY,
            source_dir TEXT NOT NULL,
            media_type TEXT NOT NULL,
            size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            prev_review_status TEXT NOT NULL DEFAULT 'raw',
            ai_verdict TEXT,
            ai_score REAL,
            ai_reason TEXT,
            sync_status TEXT NOT NULL DEFAULT 'none',
            deleted_at INTEGER NOT NULL,
            expire_at INTEGER NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_trash_expire ON trash_items(expire_at)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    conn.commit()
    try:
        os.chmod(db_path, 0o664)
        for suffix in ("-wal", "-shm"):
            p = db_path + suffix
            if os.path.exists(p):
                os.chmod(p, 0o664)
    except OSError:
        pass
    return conn


def get_meta(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    conn.commit()


def thumb_key(rel_path: str, size: int, mtime_ns: int) -> str:
    raw = f"{rel_path}|{size}|{mtime_ns}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()


def thumb_path(thumbs_dir: str, rel_path: str, size: int, mtime_ns: int, variant: str = "s") -> Path:
    key = thumb_key(rel_path, size, mtime_ns)
    return Path(thumbs_dir) / f"{key}_{variant}.webp"


def remove_thumbs_for(thumbs_dir: str, rel_path: str, size: int, mtime_ns: int) -> None:
    for v in ("s", "l"):
        p = thumb_path(thumbs_dir, rel_path, size, mtime_ns, v)
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


def ensure_thumb(src_path: Path, media_type: str, dst_path: Path, variant: str = "s") -> bool:
    if dst_path.is_file() and dst_path.stat().st_size > 0:
        return True
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    max_dim = 480 if variant == "s" else 1600
    quality = 74 if variant == "s" else 82
    tmp_path = dst_path.with_suffix(".tmp.webp")

    if media_type == "image":
        heic_tmp = None
        try:
            from PIL import Image, ImageOps
            open_src = src_path
            if src_path.suffix.lower() in (".heic", ".heif"):
                heic_tmp = dst_path.with_suffix(".heic_tmp.jpg")
                subprocess.run(
                    ["heif-convert", "-q", "90", str(src_path), str(heic_tmp)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45, check=True,
                )
                open_src = heic_tmp
            with Image.open(open_src) as im:
                im = ImageOps.exif_transpose(im)
                if im.mode not in ("RGB", "RGBA"):
                    im = im.convert("RGB")
                im.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
                im.save(tmp_path, format="WEBP", quality=quality, method=4)
            os.replace(tmp_path, dst_path)
            os.chmod(dst_path, 0o664)
            return True
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            # Fallback to ffmpeg (e.g. HEIC/DNG)
        finally:
            if heic_tmp:
                try:
                    heic_tmp.unlink(missing_ok=True)
                except OSError:
                    pass

    vf = f"scale='min({max_dim},iw)':'min({max_dim},ih)':force_original_aspect_ratio=decrease"
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    if media_type == "video":
        cmd += ["-threads", "2", "-skip_frame", "nokey", "-ss", "00:00:01", "-i", str(src_path), "-frames:v", "1"]
    else:
        cmd += ["-i", str(src_path), "-frames:v", "1"]
    cmd += ["-vf", vf, "-c:v", "libwebp", "-quality", str(quality), str(tmp_path)]

    r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False)
    if media_type == "video" and (r.returncode != 0 or not tmp_path.is_file() or tmp_path.stat().st_size == 0):
        # Retry at 0s for very short videos (< 1s)
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-threads", "2", "-i", str(src_path), "-frames:v", "1",
            "-vf", vf, "-c:v", "libwebp", "-quality", str(quality), str(tmp_path),
        ]
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False)

    if r.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
        os.replace(tmp_path, dst_path)
        try:
            os.chmod(dst_path, 0o664)
        except OSError:
            pass
        return True
    try:
        tmp_path.unlink(missing_ok=True)
    except OSError:
        pass
    return False


def get_trash_root(cfg: dict) -> Path:
    custom = cfg.get("trash_dir")
    if custom:
        return Path(custom).resolve()
    return (Path(cfg["nas_picture_root"]).resolve().parent / ".mi6-trash").resolve()


def cleanup_empty_parents(path: Path, stop_root: Path) -> None:
    cur = path
    stop = stop_root.resolve()
    while True:
        try:
            cur_r = cur.resolve()
        except OSError:
            break
        if cur_r == stop or stop not in cur_r.parents:
            break
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def unlink_with_srt(target: Path) -> None:
    try:
        if target.is_file():
            target.unlink()
        for srt_ext in (".SRT", ".srt"):
            srt = target.with_suffix(srt_ext)
            if srt.is_file():
                srt.unlink()
    except OSError:
        pass


def purge_expired_trash(conn: sqlite3.Connection, cfg: dict) -> int:
    now_ts = int(time.time())
    trash_root = get_trash_root(cfg)
    thumbs_dir = cfg.get("thumbs_dir", "")
    rows = conn.execute(
        "SELECT rel_path, size, mtime_ns FROM trash_items WHERE expire_at <= ?",
        (now_ts,),
    ).fetchall()
    if not rows:
        return 0
    for rel, sz, mt in rows:
        tfull = (trash_root / rel).resolve()
        try:
            tfull.relative_to(trash_root)
            unlink_with_srt(tfull)
            cleanup_empty_parents(tfull.parent, trash_root)
        except ValueError:
            pass
        if thumbs_dir:
            remove_thumbs_for(thumbs_dir, rel, sz, mt)
        conn.execute("DELETE FROM trash_items WHERE rel_path = ?", (rel,))
    conn.commit()
    return len(rows)
