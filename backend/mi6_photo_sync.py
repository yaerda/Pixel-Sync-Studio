#!/usr/bin/env python3
import concurrent.futures
import fcntl
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import shlex
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.parse

sys.path.insert(0, "/opt/mi6-photo-sync")
import mi6_common as common
import heic_motion


def write_live(state: dict) -> None:
    state["updated_at"] = int(time.time())
    tmp = common.LIVE_PATH + ".tmp"
    try:
        Path(common.LIVE_PATH).parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(tmp, common.LIVE_PATH)
        os.chmod(common.LIVE_PATH, 0o664)
    except OSError:
        pass


def setup_logger(log_file: str) -> logging.Logger:
    Path(log_file).parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("mi6_photo_sync")
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    fh = RotatingFileHandler(log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger


def clean_junk_files(cfg: dict, conn: sqlite3.Connection, logger: logging.Logger) -> tuple[int, int]:
    root = Path(cfg["nas_picture_root"])
    junk_exts = {e.lower() for e in cfg.get("junk_extensions", [])}
    junk_names = {n.lower() for n in cfg.get("junk_names", [])}
    junk_prefixes = tuple(cfg.get("junk_prefixes", []))
    min_age = int(cfg.get("junk_min_age_seconds", 300))
    now = time.time()

    removed_count = 0
    removed_bytes = 0

    for sub in cfg.get("watch_dirs", []):
        target_dir = root / sub
        if not target_dir.is_dir():
            continue
        for dirpath, _, filenames in os.walk(target_dir):
            for fname in filenames:
                low = fname.lower()
                ext = Path(low).suffix
                is_junk = (
                    low in junk_names
                    or ext in junk_exts
                    or any(fname.startswith(p) for p in junk_prefixes)
                )
                if not is_junk:
                    continue
                fpath = Path(dirpath) / fname
                try:
                    st = fpath.stat()
                    if now - st.st_mtime < min_age:
                        continue
                    size = st.st_size
                    fpath.unlink()
                    removed_count += 1
                    removed_bytes += size
                except OSError as e:
                    logger.warning("Failed to remove junk %s: %s", fpath, e)

    if removed_count:
        prev_cnt = int(common.get_meta(conn, "junk_total_count", "0") or "0")
        prev_bytes = int(common.get_meta(conn, "junk_total_bytes", "0") or "0")
        common.set_meta(conn, "junk_total_count", str(prev_cnt + removed_count))
        common.set_meta(conn, "junk_total_bytes", str(prev_bytes + removed_bytes))
        logger.info("Junk cleanup: removed %d file(s), freed %.2f MB", removed_count, removed_bytes / (1024 * 1024))
    else:
        logger.info("Junk cleanup: no junk files found")
    return removed_count, removed_bytes


def index_media_and_thumbs(cfg: dict, conn: sqlite3.Connection, logger: logging.Logger) -> None:
    root = Path(cfg["nas_picture_root"])
    img_exts = {e.lower() for e in cfg.get("image_extensions", [])}
    vid_exts = {e.lower() for e in cfg.get("video_extensions", [])}
    auto_approve = set(cfg.get("auto_approve_dirs", []))
    thumbs_dir = cfg.get("thumbs_dir", "/var/lib/pixel-sync-studio/thumbs")
    prewarm_limit = int(cfg.get("prewarm_thumbs_per_run", 80))

    existing = {
        r[0]: (r[1], r[2])
        for r in conn.execute("SELECT rel_path, size, mtime_ns FROM media_items").fetchall()
    }
    seen = set()
    now_ts = int(time.time())
    added = 0
    updated = 0

    for sub in cfg.get("watch_dirs", []):
        sdir = root / sub
        if not sdir.is_dir():
            continue
        try:
            st_conv = heic_motion.normalize_directory(
                sdir,
                min_age_seconds=30,
                state_db=cfg["state_db"],
                thumbs_dir=thumbs_dir,
                nas_root=root,
                max_dji_per_run=10,
            )
            if st_conv.get("motion_created") or st_conv.get("heic_converted"):
                log(f"HEIC/Motion normalized in {sub}: {st_conv}")
        except Exception as e:
            log(f"HEIC/Motion normalize error in {sub}: {e}", "WARNING")
        default_review = "approved" if sub in auto_approve else "raw"
        for dirpath, _, filenames in os.walk(sdir):
            for fname in filenames:
                if fname.startswith("."):
                    continue
                ext = Path(fname).suffix.lower()
                if ext in img_exts:
                    mtype = "image"
                elif ext in vid_exts:
                    mtype = "video"
                else:
                    continue
                fpath = Path(dirpath) / fname
                try:
                    st = fpath.stat()
                except OSError:
                    continue
                if st.st_size <= 0:
                    continue
                rel = fpath.relative_to(root).as_posix()
                seen.add(rel)
                prev = existing.get(rel)
                if prev is None:
                    conn.execute(
                        """
                        INSERT INTO media_items(
                            rel_path, source_dir, media_type, size, mtime_ns,
                            review_status, sync_status, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'none', ?)
                        """,
                        (rel, sub, mtype, st.st_size, st.st_mtime_ns, default_review, now_ts),
                    )
                    added += 1
                elif prev[0] != st.st_size or prev[1] != st.st_mtime_ns:
                    common.remove_thumbs_for(thumbs_dir, rel, prev[0], prev[1])
                    conn.execute(
                        """
                        UPDATE media_items
                        SET size=?, mtime_ns=?, sync_status='none', pushed_at=NULL, cleaned_at=NULL, updated_at=?
                        WHERE rel_path=?
                        """,
                        (st.st_size, st.st_mtime_ns, now_ts, rel),
                    )
                    updated += 1

    # Remove DB entries whose files no longer exist on NAS
    missing = [rel for rel in existing if rel not in seen]
    for rel in missing:
        sz, mt = existing[rel]
        common.remove_thumbs_for(thumbs_dir, rel, sz, mt)
        conn.execute("DELETE FROM media_items WHERE rel_path = ?", (rel,))

    conn.commit()
    if added or updated or missing:
        logger.info("Index: +%d new, ~%d updated, -%d removed (total %d)", added, updated, len(missing), len(seen))

    # Purge expired (>7d) recycle-bin items before orphan-thumb cleanup
    purged_trash = common.purge_expired_trash(conn, cfg)
    if purged_trash:
        logger.info("Trash: auto-purged %d expired item(s) (>%dd)", purged_trash, common.TRASH_RETENTION_DAYS)

    # Clean orphan thumbnails (keep thumbs for both live items and trashed items)
    valid_keys = {
        common.thumb_key(r[0], r[1], r[2])
        for r in conn.execute("SELECT rel_path, size, mtime_ns FROM media_items").fetchall()
    }
    valid_keys.update(
        common.thumb_key(r[0], r[1], r[2])
        for r in conn.execute("SELECT rel_path, size, mtime_ns FROM trash_items").fetchall()
    )
    tdir = Path(thumbs_dir)
    orphan_removed = 0
    if tdir.is_dir():
        for p in tdir.iterdir():
            if not p.is_file() or not p.name.endswith(".webp"):
                continue
            key = p.name.split("_", 1)[0]
            if key not in valid_keys:
                try:
                    p.unlink()
                    orphan_removed += 1
                except OSError:
                    pass
    if orphan_removed:
        logger.info("Thumbs cleanup: removed %d orphan thumbnail(s)", orphan_removed)

    # Prewarm small thumbnails for newest items
    if prewarm_limit > 0:
        rows = conn.execute(
            "SELECT rel_path, media_type, size, mtime_ns FROM media_items ORDER BY mtime_ns DESC LIMIT 400"
        ).fetchall()
        warmed = 0
        for rel, mtype, sz, mt in rows:
            if warmed >= prewarm_limit:
                break
            dst = common.thumb_path(thumbs_dir, rel, sz, mt, "s")
            if dst.is_file():
                continue
            src = root / rel
            if src.is_file() and common.ensure_thumb(src, mtype, dst, "s"):
                warmed += 1
        if warmed:
            logger.info("Thumbs prewarm: generated %d small WebP thumbnail(s)", warmed)


def tcp_open(ip: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def find_ip_by_mac_in_neigh(mac: str) -> str | None:
    target = mac.lower()
    out = subprocess.run(["ip", "neigh"], capture_output=True, text=True, check=False).stdout
    for line in out.splitlines():
        parts = line.split()
        if "lladdr" in parts:
            idx = parts.index("lladdr")
            if idx + 1 < len(parts) and parts[idx + 1].lower() == target:
                if parts[-1].upper() != "FAILED":
                    return parts[0]
    return None


def discover_mi6_ip(cfg: dict, conn: sqlite3.Connection, logger: logging.Logger) -> str | None:
    port = int(cfg.get("mi6_adb_port", 5555))
    mac = cfg["mi6_mac"].lower()
    candidates = []
    for ip in (common.get_meta(conn, "mi6_last_ip", ""), cfg.get("mi6_fallback_ip", "")):
        if ip and ip not in candidates:
            candidates.append(ip)

    for ip in candidates:
        if tcp_open(ip, port, timeout=2.0):
            return ip

    ip = find_ip_by_mac_in_neigh(mac)
    if ip and tcp_open(ip, port, timeout=2.0):
        logger.info("Discovered Mi 6 via ARP table: %s (MAC %s)", ip, mac)
        return ip

    subnet = cfg.get("lan_subnet", "192.168.1")
    logger.info("Cached IP unreachable; scanning %s.0/24 for MAC %s...", subnet, mac)

    def _ping(host: str) -> None:
        subprocess.run(["ping", "-c", "1", "-W", "1", host], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)

    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as ex:
        list(ex.map(_ping, [f"{subnet}.{i}" for i in range(1, 255)]))

    ip = find_ip_by_mac_in_neigh(mac)
    if ip and tcp_open(ip, port, timeout=2.0):
        logger.info("Discovered Mi 6 after subnet scan: %s (MAC %s)", ip, mac)
        return ip
    return None


def adb_run(serial: str, args: list[str], input_text: str | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["adb", "-s", serial] + args,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def connect_mi6(cfg: dict, conn: sqlite3.Connection, logger: logging.Logger) -> tuple[str | None, str | None]:
    ip = discover_mi6_ip(cfg, conn, logger)
    if not ip:
        logger.warning("Mi 6 (MAC %s) not reachable on LAN; skipping ADB sync.", cfg["mi6_mac"])
        return None, None

    serial = f"{ip}:{cfg.get('mi6_adb_port', 5555)}"
    res = subprocess.run(["adb", "connect", serial], capture_output=True, text=True, timeout=15, check=False)
    if res.returncode != 0 or ("connected" not in res.stdout.lower() and "already" not in res.stdout.lower()):
        logger.warning("adb connect %s failed: %s %s", serial, res.stdout.strip(), res.stderr.strip())
        return None, ip

    chk = adb_run(serial, ["shell", "getprop ro.product.model"], timeout=15)
    model = chk.stdout.strip()
    if chk.returncode != 0 or not model:
        logger.warning("Mi 6 at %s did not respond to shell check: %s", serial, chk.stderr.strip())
        return None, ip

    common.set_meta(conn, "mi6_last_ip", ip)
    logger.info("Connected to %s (%s)", serial, model)
    return serial, ip


def get_mi6_storage(serial: str) -> tuple[float, float]:
    res = adb_run(serial, ["shell", "df -k /storage/emulated"], timeout=20)
    if res.returncode != 0:
        raise RuntimeError(f"df failed: {res.stderr.strip()}")
    lines = [ln for ln in res.stdout.strip().splitlines() if ln.strip()]
    cols = lines[-1].split()
    return round(int(cols[3]) / (1024.0 * 1024.0), 2), round(int(cols[1]) / (1024.0 * 1024.0), 2)


def query_backed_up_paths(serial: str, cfg: dict, logger: logging.Logger) -> set[str]:
    prefix = cfg["remote_storage_prefix"].rstrip("/") + "/%"
    escaped_prefix = prefix.replace("'", "''")
    sql = (
        "PRAGMA busy_timeout=5000;\n"
        "SELECT DISTINCT l.filepath\n"
        "FROM local_media l\n"
        f"WHERE l.filepath LIKE '{escaped_prefix}'\n"
        "  AND l.is_backup_processed = 1\n"
        "  AND l.first_backup_timestamp > 0\n"
        "  AND EXISTS (\n"
        "    SELECT 1 FROM remote_media r\n"
        "    WHERE r.dedup_key = l.dedup_key\n"
        "      AND r.state = 0\n"
        "      AND r.remote_url LIKE 'https://%'\n"
        "  )\n"
        "  AND NOT EXISTS (\n"
        "    SELECT 1 FROM backup_queue q\n"
        "    WHERE q.dedup_key = l.dedup_key\n"
        "  );\n"
    )
    cmd = f"su -c \"{cfg['sqlite3_bin']} -readonly {cfg['gphotos_db']}\""
    res = adb_run(serial, ["shell", cmd], input_text=sql, timeout=60)
    if res.returncode != 0:
        logger.warning("gphotos1.db query failed: %s", res.stderr.strip())
        return set()
    return {ln.strip() for ln in res.stdout.splitlines() if ln.strip().startswith("/storage/emulated/0/")}


def to_emulated_path(remote_path: str) -> str:
    if remote_path.startswith("/sdcard/"):
        return "/storage/emulated/0/" + remote_path[len("/sdcard/"):]
    return remote_path


def trigger_media_scan(serial: str, remote_path: str) -> None:
    uri = "file://" + urllib.parse.quote(remote_path, safe="/")
    adb_run(
        serial,
        ["shell", f"am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d {shlex.quote(uri)}"],
        timeout=20,
    )


def cleanup_backed_up_on_mi6(serial: str, cfg: dict, conn: sqlite3.Connection, logger: logging.Logger) -> int:
    cutoff = int(time.time()) - int(cfg.get("cleanup_min_age_minutes", 10)) * 60
    rows = conn.execute(
        "SELECT rel_path, remote_path, size FROM media_items WHERE sync_status = 'pushed' AND pushed_at <= ?",
        (cutoff,),
    ).fetchall()
    if not rows:
        logger.info("Mi 6 cleanup: no eligible pushed files waiting for cleanup")
        return 0

    backed_up = query_backed_up_paths(serial, cfg, logger)
    logger.info("Mi 6 cleanup: %d pushed candidate(s), %d confirmed backed up in gphotos1.db", len(rows), len(backed_up))

    cleaned = 0
    freed_bytes = 0
    now_ts = int(time.time())

    for rel_path, remote_path, size in rows:
        if not remote_path or to_emulated_path(remote_path) not in backed_up:
            continue
        rm_res = adb_run(serial, ["shell", f"rm -f {shlex.quote(remote_path)}"], timeout=20)
        if rm_res.returncode != 0:
            logger.warning("Failed to remove %s on Mi 6: %s", remote_path, rm_res.stderr.strip())
            continue
        trigger_media_scan(serial, remote_path)
        conn.execute(
            "UPDATE media_items SET sync_status = 'cleaned', cleaned_at = ?, updated_at = ? WHERE rel_path = ?",
            (now_ts, now_ts, rel_path),
        )
        conn.commit()
        cleaned += 1
        freed_bytes += size

    if cleaned:
        base = shlex.quote(cfg["remote_base_dir"])
        adb_run(serial, ["shell", f"find {base} -mindepth 1 -type d -empty -delete 2>/dev/null || true"], timeout=20)
        logger.info("Mi 6 cleanup: deleted %d backed-up file(s), freed %.2f MB", cleaned, freed_bytes / (1024 * 1024))
    return cleaned


def push_approved_files(serial: str, cfg: dict, conn: sqlite3.Connection, live: dict, logger: logging.Logger) -> int:
    min_free_gb = float(cfg.get("min_free_gb", 15.0))
    max_batch_bytes = int(float(cfg.get("max_batch_gb", 10.0)) * 1024 * 1024 * 1024)
    max_batch_files = int(cfg.get("max_batch_files", 200))
    stable_sec = int(cfg.get("file_stable_seconds", 120))
    root = Path(cfg["nas_picture_root"])
    remote_base = cfg["remote_base_dir"].rstrip("/")

    free_gb, total_gb = get_mi6_storage(serial)
    live["mi6_free_gb"] = free_gb
    live["mi6_total_gb"] = total_gb
    write_live(live)
    logger.info("Mi 6 free space: %.2f GB / %.2f GB (min threshold: %.2f GB)", free_gb, total_gb, min_free_gb)
    if free_gb < min_free_gb:
        logger.warning("Mi 6 free space below threshold; pausing push.")
        return 0

    rows = conn.execute(
        """
        SELECT rel_path, size, mtime_ns
        FROM media_items
        WHERE review_status = 'approved' AND sync_status = 'none'
        ORDER BY mtime_ns ASC
        """
    ).fetchall()
    if not rows:
        logger.info("Push: no approved media files waiting to sync")
        return 0

    now = time.time()
    available_bytes = int((free_gb - min_free_gb) * 1024 * 1024 * 1024)
    batch = []
    planned_bytes = 0
    for rel, size, mtime_ns in rows:
        fpath = root / rel
        try:
            st = fpath.stat()
        except OSError:
            continue
        if (now - st.st_mtime) < stable_sec:
            continue
        if len(batch) >= max_batch_files:
            break
        if planned_bytes + st.st_size > max_batch_bytes and len(batch) > 0:
            break
        if planned_bytes + st.st_size > available_bytes:
            break
        batch.append((rel, fpath, st.st_size, st.st_mtime_ns))
        planned_bytes += st.st_size

    if not batch:
        logger.info("Push: no eligible approved files ready in this batch")
        return 0

    logger.info("Push: queued %d approved file(s) (%.2f MB)", len(batch), planned_bytes / (1024 * 1024))
    live["batch_total"] = len(batch)
    live["batch_done"] = 0
    live["batch_bytes_total"] = planned_bytes
    live["batch_bytes_done"] = 0
    write_live(live)

    pushed_count = 0
    pushed_bytes = 0
    created_dirs = set()

    for rel, fpath, size, mtime_ns in batch:
        live["current_file"] = rel
        write_live(live)

        remote_path = f"{remote_base}/{rel}"
        remote_parent = os.path.dirname(remote_path)
        if remote_parent not in created_dirs:
            mk = adb_run(serial, ["shell", f"mkdir -p {shlex.quote(remote_parent)}"], timeout=20)
            if mk.returncode != 0:
                logger.error("Failed to mkdir %s: %s", remote_parent, mk.stderr.strip())
                break
            created_dirs.add(remote_parent)

        push_timeout = max(120, int(size / (1024 * 1024)) * 4 + 60)
        pr = adb_run(serial, ["push", str(fpath), remote_path], timeout=push_timeout)
        if pr.returncode != 0:
            logger.error("adb push failed for %s: %s %s", rel, pr.stdout.strip(), pr.stderr.strip())
            break

        sz = adb_run(serial, ["shell", f"stat -c %s {shlex.quote(remote_path)}"], timeout=20)
        if sz.returncode != 0 or sz.stdout.strip() != str(size):
            logger.error("Size mismatch after push for %s (expected %d, got %s)", rel, size, sz.stdout.strip())
            adb_run(serial, ["shell", f"rm -f {shlex.quote(remote_path)}"], timeout=20)
            break

        trigger_media_scan(serial, remote_path)
        now_ts = int(time.time())
        conn.execute(
            """
            UPDATE media_items
            SET size=?, mtime_ns=?, remote_path=?, sync_status='pushed', pushed_at=?, cleaned_at=NULL, updated_at=?
            WHERE rel_path=?
            """,
            (size, mtime_ns, remote_path, now_ts, now_ts, rel),
        )
        conn.commit()
        pushed_count += 1
        pushed_bytes += size
        live["batch_done"] = pushed_count
        live["batch_bytes_done"] = pushed_bytes
        write_live(live)
        logger.info("Pushed [%d/%d]: %s (%.2f MB)", pushed_count, len(batch), rel, size / (1024 * 1024))

    try:
        free_gb, total_gb = get_mi6_storage(serial)
        live["mi6_free_gb"] = free_gb
        live["mi6_total_gb"] = total_gb
    except Exception:
        pass
    live["current_file"] = ""
    write_live(live)
    logger.info("Push summary: pushed %d file(s), %.2f MB total", pushed_count, pushed_bytes / (1024 * 1024))
    return pushed_count


def main() -> int:
    cfg = common.load_config()
    logger = setup_logger(cfg["log_file"])

    lock_path = Path(cfg["state_db"]).with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_f = open(lock_path, "w")
    try:
        fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logger.info("Another mi6-photo-sync instance is already running; exiting.")
        return 0

    live = {
        "running": True,
        "phase": "junk",
        "started_at": int(time.time()),
        "finished_at": None,
        "mi6_online": False,
        "mi6_ip": cfg.get("mi6_fallback_ip", ""),
        "mi6_free_gb": None,
        "mi6_total_gb": None,
        "batch_total": 0,
        "batch_done": 0,
        "batch_bytes_total": 0,
        "batch_bytes_done": 0,
        "current_file": "",
        "last_junk_removed": 0,
        "last_cleaned": 0,
        "last_pushed": 0,
    }
    write_live(live)

    try:
        logger.info("=== mi6-photo-sync run start ===")
        conn = common.open_db(cfg["state_db"])
        try:
            j_cnt, _ = clean_junk_files(cfg, conn, logger)
            live["last_junk_removed"] = j_cnt

            live["phase"] = "index"
            write_live(live)
            index_media_and_thumbs(cfg, conn, logger)

            live["phase"] = "connect"
            write_live(live)
            serial, ip = connect_mi6(cfg, conn, logger)
            if ip:
                live["mi6_ip"] = ip
            if not serial:
                live["mi6_online"] = False
                return 0

            live["mi6_online"] = True
            live["phase"] = "cleanup"
            write_live(live)
            live["last_cleaned"] = cleanup_backed_up_on_mi6(serial, cfg, conn, logger)

            live["phase"] = "push"
            write_live(live)
            live["last_pushed"] = push_approved_files(serial, cfg, conn, live, logger)
        finally:
            conn.close()
        logger.info("=== mi6-photo-sync run end ===")
        return 0
    finally:
        live["running"] = False
        live["phase"] = "idle"
        live["current_file"] = ""
        live["finished_at"] = int(time.time())
        write_live(live)
        try:
            os.chown(cfg["state_db"], 1000, 1000)
        except OSError:
            pass
        fcntl.flock(lock_f, fcntl.LOCK_UN)
        lock_f.close()


if __name__ == "__main__":
    sys.exit(main())
