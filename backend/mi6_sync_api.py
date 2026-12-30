import json
import mimetypes
import os
import shutil
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, '/opt/mi6-photo-sync')
import mi6_common as common
import mi6_ai_analyzer as ai_mod
import heic_motion

_FAV_COL_READY = False


def _ensure_favorite_column(cfg: dict) -> None:
    global _FAV_COL_READY
    if _FAV_COL_READY:
        return
    conn = common.open_db(cfg['state_db'])
    try:
        cols = {r[1] for r in conn.execute('PRAGMA table_info(media_items)').fetchall()}
        if 'favorite' not in cols:
            conn.execute('ALTER TABLE media_items ADD COLUMN favorite INTEGER NOT NULL DEFAULT 0')
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tags (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                created_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS media_tags (
                rel_path TEXT NOT NULL,
                tag_id INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (rel_path, tag_id)
            )
            """
        )
        conn.execute('CREATE INDEX IF NOT EXISTS idx_media_tags_tag ON media_tags(tag_id)')
        conn.commit()
        _FAV_COL_READY = True
    except Exception:
        pass
    finally:
        conn.close()


def _build_media_where(source_dir: str = 'ALL', filt: str = 'raw', tag_id: int | None = None) -> tuple[list[str], list]:
    where: list[str] = []
    params: list = []
    if source_dir and source_dir != 'ALL':
        where.append('source_dir = ?')
        params.append(source_dir)
    if filt == 'raw':
        where.append("review_status = 'raw'")
    elif filt == 'ai_keep':
        where.append("review_status = 'raw' AND ai_verdict = 'keep'")
    elif filt == 'ai_reject':
        where.append("review_status = 'raw' AND ai_verdict = 'reject'")
    elif filt == 'approved':
        where.append("review_status = 'approved' AND sync_status = 'none'")
    elif filt == 'synced':
        where.append("sync_status IN ('pushed', 'cleaned')")
    elif filt == 'favorite':
        where.append("COALESCE(favorite, 0) = 1")
    if tag_id is not None and tag_id > 0:
        where.append('EXISTS (SELECT 1 FROM media_tags mt WHERE mt.rel_path = media_items.rel_path AND mt.tag_id = ?)')
        params.append(int(tag_id))
    return where, params


def _read_live():
    try:
        with open(common.LIVE_PATH, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def _read_timer_info():
    active = False
    try:
        out = subprocess.check_output(
            ['systemctl', 'is-active', 'mi6-photo-sync.service'],
            stderr=subprocess.DEVNULL,
            timeout=3,
        ).decode('utf-8', 'ignore').strip()
        active = (out in ('active', 'activating'))
    except Exception:
        active = False

    next_str = ''
    last_str = ''
    try:
        out = subprocess.check_output(
            ['systemctl', 'show', 'mi6-photo-sync.timer', '-p', 'NextElapseUSecRealtime', '-p', 'LastTriggerUSec', '--value'],
            stderr=subprocess.DEVNULL,
            timeout=3,
        ).decode('utf-8', 'ignore').splitlines()
        if len(out) >= 1:
            next_str = out[0].strip()
        if len(out) >= 2:
            last_str = out[1].strip()
    except Exception:
        pass

    def _to_ts(s):
        if not s or s == 'n/a':
            return None
        try:
            r = subprocess.check_output(['date', '-d', s, '+%s'], stderr=subprocess.DEVNULL, timeout=2).decode().strip()
            return int(r)
        except Exception:
            return None

    return {
        'service_active': active,
        'next_run_ts': _to_ts(next_str),
        'last_trigger_ts': _to_ts(last_str),
    }


def _read_logs(log_path, limit=80):
    if not log_path or not os.path.exists(log_path):
        return []
    try:
        with open(log_path, 'rb') as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            chunk = min(size, 65536)
            f.seek(size - chunk)
            text = f.read().decode('utf-8', 'ignore')
        lines = [ln for ln in text.splitlines() if ln.strip()]
        return lines[-limit:]
    except Exception:
        return []


def get_status():
    cfg = common.load_config()
    live = _read_live()
    timer = _read_timer_info()
    watch_dirs = cfg.get('watch_dirs', ['Pocket4P', 'iOS', 'Action', 'Drone'])

    summary = {
        'cleaned': {'count': 0, 'bytes': 0},
        'pushed': {'count': 0, 'bytes': 0},
        'approved_pending': {'count': 0, 'bytes': 0},
        'raw': {'count': 0, 'bytes': 0},
        'junk': {'count': 0, 'bytes': 0},
        'trash': {'count': 0, 'bytes': 0},
        'ios_cleanup_pending': 0,
    }
    by_dir = {
        d: {'name': d, 'raw': 0, 'raw_bytes': 0, 'approved': 0, 'pushed': 0, 'cleaned': 0}
        for d in watch_dirs
    }

    db_path = cfg.get('state_db', '')
    if db_path and os.path.exists(db_path):
        conn = common.open_db(db_path, readonly=True)
        try:
            rows = conn.execute(
                """
                SELECT source_dir, review_status, sync_status, COUNT(*), COALESCE(SUM(size), 0)
                FROM media_items
                GROUP BY source_dir, review_status, sync_status
                """
            ).fetchall()
            for sdir, rstat, sstat, cnt, total_b in rows:
                d = by_dir.setdefault(sdir, {'name': sdir, 'raw': 0, 'raw_bytes': 0, 'approved': 0, 'pushed': 0, 'cleaned': 0})
                if sstat == 'cleaned':
                    summary['cleaned']['count'] += cnt
                    summary['cleaned']['bytes'] += total_b
                    d['cleaned'] += cnt
                elif sstat == 'pushed':
                    summary['pushed']['count'] += cnt
                    summary['pushed']['bytes'] += total_b
                    d['pushed'] += cnt
                elif rstat == 'approved':
                    summary['approved_pending']['count'] += cnt
                    summary['approved_pending']['bytes'] += total_b
                    d['approved'] += cnt
                elif rstat == 'raw':
                    summary['raw']['count'] += cnt
                    summary['raw']['bytes'] += total_b
                    d['raw'] += cnt
                    d['raw_bytes'] += total_b

            for k, v in conn.execute('SELECT key, value FROM meta').fetchall():
                if k == 'junk_total_count':
                    summary['junk']['count'] = int(v or 0)
                elif k == 'junk_total_bytes':
                    summary['junk']['bytes'] = int(v or 0)

            row = conn.execute('SELECT COUNT(*) FROM ios_delete_queue WHERE cleared_at IS NULL').fetchone()
            summary['ios_cleanup_pending'] = row[0] if row else 0
            try:
                trow = conn.execute('SELECT COUNT(*), COALESCE(SUM(size), 0) FROM trash_items').fetchone()
                if trow:
                    summary['trash']['count'] = int(trow[0] or 0)
                    summary['trash']['bytes'] = int(trow[1] or 0)
            except sqlite3.OperationalError:
                pass
            try:
                frow = conn.execute('SELECT COUNT(*) FROM media_items WHERE COALESCE(favorite, 0) = 1').fetchone()
                summary['favorite'] = {'count': int(frow[0] or 0) if frow else 0}
            except sqlite3.OperationalError:
                summary['favorite'] = {'count': 0}
        finally:
            conn.close()

    running = bool(timer['service_active'] or live.get('running'))
    return {
        'now_ts': int(time.time()),
        'running': running,
        'phase': live.get('phase', 'idle') if running else 'idle',
        'live': live,
        'timer': timer,
        'summary': summary,
        'dirs': [by_dir[d] for d in watch_dirs if d in by_dir],
        'ai': get_ai_status(),
        'logs': _read_logs(cfg.get('log_file', ''), limit=80),
    }



def _read_ai_live():
    try:
        with open(ai_mod.AI_LIVE_PATH, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def get_ai_status(conn=None):
    acfg = ai_mod.load_ai_config()
    configured = ai_mod.is_ai_configured(acfg)
    live = _read_ai_live()
    running = bool(live.get('running'))
    # Guard against stale running flag if process crashed (> 15 min without update)
    if running and (int(time.time()) - int(live.get('updated_at') or 0)) > 900:
        running = False
    counts = {'keep': 0, 'reject': 0, 'unanalyzed': 0}
    unanalyzed_by_dir = {}
    own_conn = False
    if conn is None:
        cfg = common.load_config()
        db_path = cfg.get('state_db', '')
        if db_path and os.path.exists(db_path):
            conn = common.open_db(db_path, readonly=True)
            own_conn = True
    if conn is not None:
        try:
            for verdict, cnt in conn.execute(
                "SELECT COALESCE(ai_verdict, ''), COUNT(*) FROM media_items WHERE review_status = 'raw' GROUP BY COALESCE(ai_verdict, '')"
            ).fetchall():
                if verdict == 'keep':
                    counts['keep'] = cnt
                elif verdict == 'reject':
                    counts['reject'] = cnt
                else:
                    counts['unanalyzed'] = cnt
            for sdir, cnt in conn.execute(
                "SELECT source_dir, COUNT(*) FROM media_items WHERE review_status = 'raw' AND ai_verdict IS NULL GROUP BY source_dir"
            ).fetchall():
                unanalyzed_by_dir[sdir] = cnt
            unanalyzed_by_dir['ALL'] = counts['unanalyzed']
        finally:
            if own_conn:
                conn.close()
    return {
        'configured': configured,
        'deployment': acfg.get('deployment', '') if acfg else '',
        'running': running,
        'done': int(live.get('done') or 0),
        'total': int(live.get('total') or 0),
        'keep': int(live.get('keep') or 0),
        'reject': int(live.get('reject') or 0),
        'errors': int(live.get('errors') or 0),
        'last_error': live.get('last_error', ''),
        'counts': counts,
        'unanalyzed_by_dir': unanalyzed_by_dir,
    }


def trigger_ai_analyze(source_dir: str = 'ALL', limit: int = 0, paths: list[str] | None = None) -> dict:
    acfg = ai_mod.load_ai_config()
    if not ai_mod.is_ai_configured(acfg):
        return {
            'ok': False,
            'error': '请先在 armbian 的 /etc/mi6-photo-sync/ai.json 中填写 Azure OpenAI 的 endpoint 和 api_key',
        }
    st = get_ai_status()
    if st['running']:
        return {'ok': False, 'error': 'AI 分析正在运行中'}
    cmd = ['/usr/bin/python3', '/opt/mi6-photo-sync/mi6_ai_analyzer.py']
    if paths and isinstance(paths, list):
        clean_paths = [str(x) for x in paths if isinstance(x, str) and x.strip()]
        if not clean_paths:
            return {'ok': False, 'error': '未勾选任何有效文件'}
        pfile = f"/media/linux-data/services/mi6-photo-sync/ai_paths_{int(time.time() * 1000)}.json"
        with open(pfile, 'w', encoding='utf-8') as f:
            json.dump(clean_paths, f, ensure_ascii=False)
        cmd += ['--paths-file', pfile]
        meta = {'ok': True, 'mode': 'selected', 'count': len(clean_paths)}
    else:
        lim = max(0, int(limit or 0))
        sdir = source_dir if source_dir in ('ALL', 'Pocket4P', 'iOS', 'Action', 'Drone') else 'ALL'
        cmd += ['--dir', sdir, '--limit', str(lim)]
        meta = {'ok': True, 'mode': 'dir', 'dir': sdir, 'limit': lim}
    try:
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return meta
    except Exception as e:
        return {'ok': False, 'error': str(e)}


def trigger_sync():
    try:
        r = subprocess.run(
            ['sudo', '-n', '/usr/bin/systemctl', 'start', '--no-block', 'mi6-photo-sync.service'],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if r.returncode == 0:
            return {'ok': True}
        return {'ok': False, 'error': (r.stderr or r.stdout).strip() or 'trigger failed'}
    except Exception as e:
        return {'ok': False, 'error': str(e)}


def list_items(
    source_dir: str = 'ALL',
    filt: str = 'raw',
    page: int = 1,
    limit: int = 48,
    before_mtime_ns: int | None = None,
    before_path: str | None = None,
    after_mtime_ns: int | None = None,
    after_path: str | None = None,
    tag_id: int | None = None,
):
    cfg = common.load_config()
    _ensure_favorite_column(cfg)
    page = max(1, page)
    limit = max(1, min(120, limit))
    offset = (page - 1) * limit

    if filt == 'trash':
        now_ts = int(time.time())
        # Opportunistically purge expired trash items
        try:
            ro_chk = common.open_db(cfg['state_db'], readonly=True)
            try:
                has_exp = ro_chk.execute('SELECT 1 FROM trash_items WHERE expire_at <= ? LIMIT 1', (now_ts,)).fetchone()
            finally:
                ro_chk.close()
            if has_exp:
                rw_conn = common.open_db(cfg['state_db'])
                try:
                    common.purge_expired_trash(rw_conn, cfg)
                finally:
                    rw_conn.close()
        except sqlite3.OperationalError:
            pass

        where = []
        params = []
        if source_dir and source_dir != 'ALL':
            where.append('source_dir = ?')
            params.append(source_dir)
        where_sql = ('WHERE ' + ' AND '.join(where)) if where else ''
        conn = common.open_db(cfg['state_db'], readonly=True)
        try:
            total = conn.execute(f'SELECT COUNT(*) FROM trash_items {where_sql}', params).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT rel_path, source_dir, media_type, size, mtime_ns,
                       prev_review_status, ai_verdict, ai_score, ai_reason, sync_status,
                       deleted_at, expire_at
                FROM trash_items
                {where_sql}
                ORDER BY deleted_at DESC
                LIMIT ? OFFSET ?
                """,
                params + [limit, offset],
            ).fetchall()
        except sqlite3.OperationalError:
            total, rows = 0, []
        finally:
            conn.close()

        items = []
        for rel, sdir, mtype, sz, mt, _prev, aiv, ais, air, sstat, del_at, exp_at in rows:
            items.append({
                'rel_path': rel,
                'name': os.path.basename(rel),
                'source_dir': sdir,
                'media_type': mtype,
                'size': sz,
                'mtime': int(mt // 1_000_000_000),
                'review_status': 'trashed',
                'ai_verdict': aiv,
                'ai_score': ais,
                'ai_reason': air,
                'sync_status': sstat,
                'deleted_at': del_at,
                'expire_at': exp_at,
            })
        return {'total': total, 'page': page, 'limit': limit, 'items': items}

    where, params = _build_media_where(source_dir, filt, tag_id)

    where_sql = ('WHERE ' + ' AND '.join(where)) if where else ''
    conn = common.open_db(cfg['state_db'], readonly=True)
    tags_by_path: dict[str, list[dict]] = {}
    try:
        total = conn.execute(f'SELECT COUNT(*) FROM media_items {where_sql}', params).fetchone()[0]
        if before_mtime_ns is not None:
            c_where = list(where)
            c_params = list(params)
            if before_path:
                c_where.append('(mtime_ns < ? OR (mtime_ns = ? AND rel_path < ?))')
                c_params.extend([before_mtime_ns, before_mtime_ns, before_path])
            else:
                c_where.append('mtime_ns < ?')
                c_params.append(before_mtime_ns)
            c_sql = 'WHERE ' + ' AND '.join(c_where)
            rows = conn.execute(
                f"""
                SELECT rel_path, source_dir, media_type, size, mtime_ns,
                       review_status, ai_verdict, ai_score, ai_reason, sync_status,
                       COALESCE(favorite, 0)
                FROM media_items
                {c_sql}
                ORDER BY mtime_ns DESC, rel_path DESC
                LIMIT ?
                """,
                c_params + [limit],
            ).fetchall()
        elif after_mtime_ns is not None:
            c_where = list(where)
            c_params = list(params)
            if after_path:
                c_where.append('(mtime_ns > ? OR (mtime_ns = ? AND rel_path > ?))')
                c_params.extend([after_mtime_ns, after_mtime_ns, after_path])
            else:
                c_where.append('mtime_ns > ?')
                c_params.append(after_mtime_ns)
            c_sql = 'WHERE ' + ' AND '.join(c_where)
            rows = conn.execute(
                f"""
                SELECT rel_path, source_dir, media_type, size, mtime_ns,
                       review_status, ai_verdict, ai_score, ai_reason, sync_status,
                       COALESCE(favorite, 0)
                FROM media_items
                {c_sql}
                ORDER BY mtime_ns ASC, rel_path ASC
                LIMIT ?
                """,
                c_params + [limit],
            ).fetchall()
            rows.reverse()
        else:
            rows = conn.execute(
                f"""
                SELECT rel_path, source_dir, media_type, size, mtime_ns,
                       review_status, ai_verdict, ai_score, ai_reason, sync_status,
                       COALESCE(favorite, 0)
                FROM media_items
                {where_sql}
                ORDER BY mtime_ns DESC, rel_path DESC
                LIMIT ? OFFSET ?
                """,
                params + [limit, offset],
            ).fetchall()

        if rows:
            rpaths = [r[0] for r in rows]
            ph = ','.join('?' for _ in rpaths)
            try:
                for rp, tid, tname in conn.execute(
                    f"""
                    SELECT mt.rel_path, t.id, t.name
                    FROM media_tags mt
                    JOIN tags t ON t.id = mt.tag_id
                    WHERE mt.rel_path IN ({ph})
                    ORDER BY t.id DESC
                    """,
                    rpaths,
                ).fetchall():
                    tags_by_path.setdefault(rp, []).append({'id': tid, 'name': tname})
            except sqlite3.OperationalError:
                pass
    finally:
        conn.close()

    items = []
    for rel, sdir, mtype, sz, mt, rstat, aiv, ais, air, sstat, fav in rows:
        items.append({
            'rel_path': rel,
            'name': os.path.basename(rel),
            'source_dir': sdir,
            'media_type': mtype,
            'is_motion': os.path.basename(rel).lower().endswith('_mp.jpg') or os.path.basename(rel).lower().startswith('mvimg_'),
            'size': sz,
            'mtime': int(mt // 1_000_000_000),
            'mtime_ns': str(mt),
            'review_status': rstat,
            'ai_verdict': aiv,
            'ai_score': ais,
            'ai_reason': air,
            'sync_status': sstat,
            'favorite': bool(fav),
            'tags': tags_by_path.get(rel, []),
        })
    return {'total': total, 'page': page, 'limit': limit, 'items': items}


def resolve_safe_media(rel_path: str):
    cfg = common.load_config()
    root = Path(cfg['nas_picture_root']).resolve()
    full = (root / rel_path).resolve()
    try:
        full.relative_to(root)
        if full.is_file():
            return cfg, full
    except ValueError:
        return None, None
    trash_root = common.get_trash_root(cfg)
    tfull = (trash_root / rel_path).resolve()
    try:
        tfull.relative_to(trash_root)
        if tfull.is_file():
            return cfg, tfull
    except ValueError:
        return None, None
    return None, None


def get_thumb_file(rel_path: str, variant: str = 's') -> Path | None:
    variant = 'l' if variant == 'l' else 's'
    cfg, full = resolve_safe_media(rel_path)
    if not full:
        return None
    st = full.stat()
    ext = full.suffix.lower()
    mtype = 'video' if ext in {e.lower() for e in cfg.get('video_extensions', [])} else 'image'
    dst = common.thumb_path(cfg['thumbs_dir'], rel_path, st.st_size, st.st_mtime_ns, variant)
    if common.ensure_thumb(full, mtype, dst, variant):
        return dst
    return None


def _move_with_srt(src_file: Path, dst_file: Path) -> None:
    if src_file.is_file():
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src_file), str(dst_file))
    for srt_ext in ('.SRT', '.srt'):
        src_srt = src_file.with_suffix(srt_ext)
        if src_srt.is_file():
            dst_srt = dst_file.with_suffix(srt_ext)
            dst_srt.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src_srt), str(dst_srt))


def review_items(action: str, paths: list[str]) -> dict:
    if action not in ('approve', 'approve_still', 'unapprove', 'delete', 'restore', 'purge', 'empty_trash', 'favorite', 'unfavorite'):
        return {'ok': False, 'error': 'invalid action'}
    if action != 'empty_trash' and not paths:
        return {'ok': False, 'error': 'empty paths'}

    cfg = common.load_config()
    _ensure_favorite_column(cfg)
    root = Path(cfg['nas_picture_root']).resolve()
    trash_root = common.get_trash_root(cfg)
    thumbs_dir = cfg['thumbs_dir']
    now_ts = int(time.time())
    expire_ts = now_ts + common.TRASH_RETENTION_DAYS * 86400
    conn = common.open_db(cfg['state_db'])
    affected = 0
    ios_queued = 0
    updated_items = []
    try:
        if action == 'empty_trash':
            rows = conn.execute('SELECT rel_path, size, mtime_ns FROM trash_items').fetchall()
            for rel, sz, mt in rows:
                tfull = (trash_root / rel).resolve()
                try:
                    tfull.relative_to(trash_root)
                    common.unlink_with_srt(tfull)
                    common.cleanup_empty_parents(tfull.parent, trash_root)
                except ValueError:
                    pass
                common.remove_thumbs_for(thumbs_dir, rel, sz, mt)
                conn.execute('DELETE FROM trash_items WHERE rel_path = ?', (rel,))
                affected += 1
            conn.commit()
            return {'ok': True, 'affected': affected, 'ios_queued': 0}

        for rel in paths:
            if action in ('favorite', 'unfavorite'):
                fav_val = 1 if action == 'favorite' else 0
                cur = conn.execute(
                    "UPDATE media_items SET favorite = ?, updated_at = ? WHERE rel_path = ?",
                    (fav_val, now_ts, rel),
                )
                affected += cur.rowcount
                continue
            if action in ('approve', 'approve_still', 'unapprove', 'delete'):
                row = conn.execute(
                    """
                    SELECT source_dir, media_type, size, mtime_ns, review_status,
                           ai_verdict, ai_score, ai_reason, sync_status
                    FROM media_items WHERE rel_path = ?
                    """,
                    (rel,),
                ).fetchone()
                if not row:
                    continue
                sdir, mtype, sz, mt, rstat, aiv, ais, air, sstat = row
                if action == 'approve':
                    conn.execute(
                        "UPDATE media_items SET review_status = 'approved', updated_at = ? WHERE rel_path = ?",
                        (now_ts, rel),
                    )
                    affected += 1
                elif action == 'approve_still':
                    full = (root / rel).resolve()
                    tfull = (trash_root / rel).resolve()
                    try:
                        full.relative_to(root)
                        tfull.relative_to(trash_root)
                    except ValueError:
                        continue
                    if not full.is_file():
                        continue
                    import re as _re
                    import shutil as _shutil
                    try:
                        tfull.parent.mkdir(parents=True, exist_ok=True)
                        _shutil.copy2(full, tfull)
                    except OSError:
                        continue
                    new_name = _re.sub(r'_MP(?=\.jpe?g$)', '', full.name, flags=_re.I)
                    dst_full = full.with_name(new_name) if new_name != full.name else full
                    if dst_full != full and dst_full.exists():
                        dst_full = full
                    if not heic_motion.strip_motion_to_still_jpeg(full, dst_full):
                        try:
                            tfull.unlink(missing_ok=True)
                            common.cleanup_empty_parents(tfull.parent, trash_root)
                        except OSError:
                            pass
                        continue
                    new_st = dst_full.stat()
                    new_rel = dst_full.relative_to(root).as_posix()
                    common.remove_thumbs_for(thumbs_dir, rel, sz, mt)
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO trash_items(
                            rel_path, source_dir, media_type, size, mtime_ns,
                            prev_review_status, ai_verdict, ai_score, ai_reason,
                            sync_status, deleted_at, expire_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (rel, sdir, mtype, sz, mt, rstat, aiv, ais, air, sstat, now_ts, expire_ts),
                    )
                    conn.execute(
                        """UPDATE media_items
                           SET rel_path = ?, size = ?, mtime_ns = ?, review_status = 'approved', updated_at = ?
                           WHERE rel_path = ?""",
                        (new_rel, new_st.st_size, new_st.st_mtime_ns, now_ts, rel),
                    )
                    updated_items.append({
                        'old_path': rel,
                        'new_path': new_rel,
                        'name': dst_full.name,
                        'size': new_st.st_size,
                        'trash_path': rel,
                    })
                    affected += 1
                elif action == 'unapprove':
                    if sstat == 'none':
                        conn.execute(
                            "UPDATE media_items SET review_status = 'raw', updated_at = ? WHERE rel_path = ?",
                            (now_ts, rel),
                        )
                        affected += 1
                elif action == 'delete':
                    full = (root / rel).resolve()
                    tfull = (trash_root / rel).resolve()
                    try:
                        full.relative_to(root)
                        tfull.relative_to(trash_root)
                    except ValueError:
                        continue
                    try:
                        _move_with_srt(full, tfull)
                    except OSError:
                        continue
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO trash_items(
                            rel_path, source_dir, media_type, size, mtime_ns,
                            prev_review_status, ai_verdict, ai_score, ai_reason,
                            sync_status, deleted_at, expire_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (rel, sdir, mtype, sz, mt, rstat, aiv, ais, air, sstat, now_ts, expire_ts),
                    )
                    conn.execute('DELETE FROM media_items WHERE rel_path = ?', (rel,))
                    if sdir == 'iOS':
                        fname = os.path.basename(rel)
                        import re as _re
                        stem = _re.sub(r'_MP$', '', Path(fname).stem, flags=_re.I)
                        conn.execute(
                            'INSERT INTO ios_delete_queue(filename, stem, rel_path, created_at) VALUES (?, ?, ?, ?)',
                            (fname, stem, rel, now_ts),
                        )
                        ios_queued += 1
                    affected += 1

            elif action == 'restore':
                row = conn.execute(
                    """
                    SELECT source_dir, media_type, size, mtime_ns, prev_review_status,
                           ai_verdict, ai_score, ai_reason, sync_status
                    FROM trash_items WHERE rel_path = ?
                    """,
                    (rel,),
                ).fetchone()
                if not row:
                    continue
                sdir, mtype, sz, mt, prev_rstat, aiv, ais, air, sstat = row
                full = (root / rel).resolve()
                tfull = (trash_root / rel).resolve()
                try:
                    full.relative_to(root)
                    tfull.relative_to(trash_root)
                except ValueError:
                    continue
                import re as _re
                still_rel = _re.sub(r'_MP(?=\.jpe?g$)', '', rel, flags=_re.I)
                replaced_still = False
                if still_rel != rel:
                    srow = conn.execute(
                        'SELECT size, mtime_ns, sync_status FROM media_items WHERE rel_path = ?',
                        (still_rel,),
                    ).fetchone()
                    if srow and srow[2] == 'none':
                        still_full = (root / still_rel).resolve()
                        try:
                            still_full.relative_to(root)
                            if still_full.is_file():
                                still_full.unlink()
                        except (ValueError, OSError):
                            pass
                        common.remove_thumbs_for(thumbs_dir, still_rel, srow[0], srow[1])
                        conn.execute('DELETE FROM media_items WHERE rel_path = ?', (still_rel,))
                        replaced_still = True
                existing_row = conn.execute(
                    'SELECT size, mtime_ns FROM media_items WHERE rel_path = ?',
                    (rel,),
                ).fetchone()
                if existing_row:
                    common.remove_thumbs_for(thumbs_dir, rel, existing_row[0], existing_row[1])
                try:
                    if tfull.exists():
                        _move_with_srt(tfull, full)
                        common.cleanup_empty_parents(tfull.parent, trash_root)
                    elif not full.is_file():
                        continue
                except OSError:
                    continue
                conn.execute(
                    """
                    INSERT OR REPLACE INTO media_items(
                        rel_path, source_dir, media_type, size, mtime_ns,
                        review_status, ai_verdict, ai_score, ai_reason,
                        sync_status, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (rel, sdir, mtype, sz, mt, prev_rstat, aiv, ais, air, sstat, now_ts),
                )
                conn.execute('DELETE FROM trash_items WHERE rel_path = ?', (rel,))
                conn.execute('DELETE FROM ios_delete_queue WHERE rel_path = ? AND cleared_at IS NULL', (rel,))
                updated_items.append({
                    'old_path': still_rel if replaced_still else rel,
                    'new_path': rel,
                    'name': full.name,
                    'size': sz,
                    'review_status': prev_rstat,
                    'is_motion': (mtype != 'video') and (heic_motion.extract_motion_mp4_offset(full) is not None),
                })
                affected += 1

            elif action == 'purge':
                row = conn.execute(
                    'SELECT size, mtime_ns FROM trash_items WHERE rel_path = ?',
                    (rel,),
                ).fetchone()
                if not row:
                    continue
                sz, mt = row
                tfull = (trash_root / rel).resolve()
                try:
                    tfull.relative_to(trash_root)
                    common.unlink_with_srt(tfull)
                    common.cleanup_empty_parents(tfull.parent, trash_root)
                except ValueError:
                    pass
                common.remove_thumbs_for(thumbs_dir, rel, sz, mt)
                conn.execute('DELETE FROM trash_items WHERE rel_path = ?', (rel,))
                affected += 1

        conn.commit()
    finally:
        conn.close()
    return {'ok': True, 'affected': affected, 'ios_queued': ios_queued, 'updated': updated_items}

def get_ios_cleanup_list() -> list[dict]:
    cfg = common.load_config()
    conn = common.open_db(cfg['state_db'], readonly=True)
    try:
        rows = conn.execute(
            'SELECT id, filename, stem, created_at FROM ios_delete_queue WHERE cleared_at IS NULL ORDER BY id ASC'
        ).fetchall()
    finally:
        conn.close()
    import re as _re
    return [{'id': r[0], 'filename': r[1], 'stem': _re.sub(r'_MP$', '', r[2] or '', flags=_re.I), 'created_at': r[3]} for r in rows]


def ack_ios_cleanup(ids: list[int] | None = None) -> dict:
    cfg = common.load_config()
    now_ts = int(time.time())
    conn = common.open_db(cfg['state_db'])
    try:
        if ids:
            placeholders = ','.join('?' for _ in ids)
            cur = conn.execute(
                f'UPDATE ios_delete_queue SET cleared_at = ? WHERE cleared_at IS NULL AND id IN ({placeholders})',
                [now_ts] + ids,
            )
        else:
            cur = conn.execute('UPDATE ios_delete_queue SET cleared_at = ? WHERE cleared_at IS NULL', (now_ts,))
        conn.commit()
        cleared = cur.rowcount
    finally:
        conn.close()
    return {'ok': True, 'cleared': cleared}


def guess_mime(path: Path) -> str:
    mt, _ = mimetypes.guess_type(str(path))
    if mt:
        return mt
    ext = path.suffix.lower()
    if ext in ('.heic', '.heif'):
        return 'image/heic'
    if ext == '.mov':
        return 'video/quicktime'
    if ext == '.mp4':
        return 'video/mp4'
    return 'application/octet-stream'


def get_motion_mp4_offset(rel_path: str):
    _, full = resolve_safe_media(rel_path)
    if not full or not full.is_file():
        return None, None
    import heic_motion
    off = heic_motion.extract_motion_mp4_offset(full)
    if off is None:
        return None, None
    return full, off


def _unique_sibling(src: Path, tag: str, ext: str | None = None, start_index: int = 1) -> Path:
    import re as _re
    stem = _re.sub(r'_MP$', '', src.stem, flags=_re.I)
    suffix = ext if ext is not None else src.suffix
    if start_index == 0:
        cand = src.with_name(f'{stem}_{tag}{suffix}')
        if not cand.exists():
            return cand
        start_index = 2
    idx = start_index
    while True:
        cand = src.with_name(f'{stem}_{tag}{idx}{suffix}')
        if not cand.exists():
            return cand
        idx += 1


def _move_orig_to_trash(src_file: Path, dst_file: Path) -> bool:
    """Move original file to trash via instant same-FS os.replace (fallback to copy2 on EXDEV).
    Returns True if src_file was moved (removed from original path), False if copied.
    """
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    for srt_ext in ('.SRT', '.srt'):
        src_srt = src_file.with_suffix(srt_ext)
        if src_srt.is_file():
            dst_srt = dst_file.with_suffix(srt_ext)
            shutil.copy2(src_srt, dst_srt)
    try:
        os.replace(src_file, dst_file)
        return True
    except OSError:
        shutil.copy2(src_file, dst_file)
        return False


def crop_image(rel_path: str, x: float, y: float, w: float, h: float, mode: str = 'replace') -> dict:
    if mode not in ('replace', 'copy'):
        return {'ok': False, 'error': 'invalid mode'}
    try:
        fx, fy, fw, fh = float(x), float(y), float(w), float(h)
    except (TypeError, ValueError):
        return {'ok': False, 'error': 'invalid crop rect'}
    if fw <= 0 or fh <= 0:
        return {'ok': False, 'error': 'empty crop rect'}
    fx = max(0.0, min(1.0, fx))
    fy = max(0.0, min(1.0, fy))
    fw = max(0.0, min(1.0 - fx, fw))
    fh = max(0.0, min(1.0 - fy, fh))

    cfg = common.load_config()
    root = Path(cfg['nas_picture_root']).resolve()
    trash_root = common.get_trash_root(cfg)
    thumbs_dir = cfg['thumbs_dir']
    full = (root / rel_path).resolve()
    try:
        full.relative_to(root)
    except ValueError:
        return {'ok': False, 'error': 'invalid path'}
    if not full.is_file():
        return {'ok': False, 'error': 'file not found'}

    now_ts = int(time.time())
    expire_ts = now_ts + common.TRASH_RETENTION_DAYS * 86400
    conn = common.open_db(cfg['state_db'])
    tmp_path = None
    try:
        row = conn.execute(
            """
            SELECT source_dir, media_type, size, mtime_ns, review_status,
                   ai_verdict, ai_score, ai_reason, sync_status
            FROM media_items WHERE rel_path = ?
            """,
            (rel_path,),
        ).fetchone()
        if not row:
            return {'ok': False, 'error': 'item not found in database'}
        sdir, mtype, sz, mt, rstat, aiv, ais, air, sstat = row
        if mtype != 'image':
            return {'ok': False, 'error': 'only images can be cropped'}
        if mode == 'replace' and sstat != 'none':
            return {'ok': False, 'error': '已同步文件不支持覆盖，请使用「另存为新图」'}

        from PIL import Image, ImageOps
        orig_stat = full.stat()
        ext_lower = full.suffix.lower()
        out_ext = '.png' if ext_lower == '.png' else '.jpg'
        save_fmt = 'PNG' if out_ext == '.png' else 'JPEG'

        with Image.open(full) as im:
            exif_obj = im.getexif()
            icc_profile = im.info.get('icc_profile')
            im = ImageOps.exif_transpose(im)
            img_w, img_h = im.size
            px1 = int(round(fx * img_w))
            py1 = int(round(fy * img_h))
            px2 = int(round((fx + fw) * img_w))
            py2 = int(round((fy + fh) * img_h))
            px1 = max(0, min(img_w - 1, px1))
            py1 = max(0, min(img_h - 1, py1))
            px2 = max(px1 + 1, min(img_w, px2))
            py2 = max(py1 + 1, min(img_h, py2))
            if (px2 - px1) < 16 or (py2 - py1) < 16:
                return {'ok': False, 'error': '裁剪区域过小（至少 16×16 像素）'}
            cropped = im.crop((px1, py1, px2, py2))
            if save_fmt == 'JPEG' and cropped.mode not in ('RGB', 'L'):
                cropped = cropped.convert('RGB')
            out_w, out_h = cropped.size

            tmp_path = full.with_name(f'.crop_tmp_{os.getpid()}_{int(time.time() * 1000)}{out_ext}')
            save_kw = {}
            if save_fmt == 'JPEG':
                save_kw['quality'] = 94
                save_kw['subsampling'] = 0
                save_kw['optimize'] = True
            if exif_obj:
                exif_obj[274] = 1
                try:
                    save_kw['exif'] = exif_obj.tobytes()
                except Exception:
                    pass
            if icc_profile:
                save_kw['icc_profile'] = icc_profile
            cropped.save(tmp_path, format=save_fmt, **save_kw)

        os.utime(tmp_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns + 1000))

        if mode == 'replace':
            tfull = (trash_root / rel_path).resolve()
            tfull.relative_to(trash_root)
            import re as _re
            new_name = _re.sub(r'_MP(?=\.jpe?g$)', '', full.name, flags=_re.I)
            if out_ext != full.suffix.lower():
                new_name = Path(new_name).with_suffix(out_ext).name
            dst_full = full.with_name(new_name) if new_name != full.name else full
            if dst_full != full and dst_full.exists():
                dst_full = full
            moved = _move_orig_to_trash(full, tfull)
            try:
                os.replace(tmp_path, dst_full)
                tmp_path = None
            except Exception:
                if moved and tfull.is_file() and not full.exists():
                    try:
                        os.replace(tfull, full)
                    except OSError:
                        pass
                raise
            if dst_full != full and full.exists():
                full.unlink()
            new_st = dst_full.stat()
            new_rel = dst_full.relative_to(root).as_posix()
            common.remove_thumbs_for(thumbs_dir, rel_path, sz, mt)
            conn.execute(
                """
                INSERT OR REPLACE INTO trash_items(
                    rel_path, source_dir, media_type, size, mtime_ns,
                    prev_review_status, ai_verdict, ai_score, ai_reason,
                    sync_status, deleted_at, expire_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (rel_path, sdir, mtype, sz, mt, rstat, aiv, ais, air, sstat, now_ts, expire_ts),
            )
            conn.execute(
                """
                UPDATE media_items
                SET rel_path = ?, size = ?, mtime_ns = ?, updated_at = ?
                WHERE rel_path = ?
                """,
                (new_rel, new_st.st_size, new_st.st_mtime_ns, now_ts, rel_path),
            )
            if new_rel != rel_path:
                try:
                    conn.execute('UPDATE OR IGNORE media_tags SET rel_path = ? WHERE rel_path = ?', (new_rel, rel_path))
                except sqlite3.OperationalError:
                    pass
            conn.commit()
            return {
                'ok': True,
                'mode': 'replace',
                'old_path': rel_path,
                'width': out_w,
                'height': out_h,
                'item': {
                    'rel_path': new_rel,
                    'name': dst_full.name,
                    'source_dir': sdir,
                    'media_type': 'image',
                    'is_motion': False,
                    'size': new_st.st_size,
                    'mtime': int(new_st.st_mtime_ns // 1_000_000_000),
                    'mtime_ns': str(new_st.st_mtime_ns),
                    'review_status': rstat,
                    'ai_verdict': aiv,
                    'ai_score': ais,
                    'ai_reason': air,
                    'sync_status': sstat,
                },
            }

        dst_full = _unique_sibling(full, 'crop', ext=out_ext, start_index=0)
        os.replace(tmp_path, dst_full)
        tmp_path = None
        new_st = dst_full.stat()
        new_rel = dst_full.relative_to(root).as_posix()
        conn.execute(
            """
            INSERT OR REPLACE INTO media_items(
                rel_path, source_dir, media_type, size, mtime_ns,
                review_status, ai_verdict, ai_score, ai_reason,
                sync_status, updated_at
            ) VALUES (?, ?, 'image', ?, ?, 'raw', NULL, NULL, NULL, 'none', ?)
            """,
            (new_rel, sdir, new_st.st_size, new_st.st_mtime_ns, now_ts),
        )
        conn.commit()
        return {
            'ok': True,
            'mode': 'copy',
            'old_path': rel_path,
            'width': out_w,
            'height': out_h,
            'item': {
                'rel_path': new_rel,
                'name': dst_full.name,
                'source_dir': sdir,
                'media_type': 'image',
                'is_motion': False,
                'size': new_st.st_size,
                'mtime': int(new_st.st_mtime_ns // 1_000_000_000),
                'mtime_ns': str(new_st.st_mtime_ns),
                'review_status': 'raw',
                'ai_verdict': None,
                'ai_score': None,
                'ai_reason': None,
                'sync_status': 'none',
            },
        }
    except Exception as e:
        return {'ok': False, 'error': str(e)}
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        conn.close()


def trim_video(rel_path: str, start: float, end: float, mode: str = 'replace') -> dict:
    if mode not in ('replace', 'copy'):
        return {'ok': False, 'error': 'invalid mode'}
    try:
        t_start = float(start)
        t_end = float(end)
    except (TypeError, ValueError):
        return {'ok': False, 'error': 'invalid trim range'}
    if t_start < 0 or t_end <= t_start or (t_end - t_start) < 0.2:
        return {'ok': False, 'error': '切割片段时长至少需要 0.2 秒'}

    cfg = common.load_config()
    root = Path(cfg['nas_picture_root']).resolve()
    trash_root = common.get_trash_root(cfg)
    thumbs_dir = cfg['thumbs_dir']
    full = (root / rel_path).resolve()
    try:
        full.relative_to(root)
    except ValueError:
        return {'ok': False, 'error': 'invalid path'}
    if not full.is_file():
        return {'ok': False, 'error': 'file not found'}

    now_ts = int(time.time())
    expire_ts = now_ts + common.TRASH_RETENTION_DAYS * 86400
    conn = common.open_db(cfg['state_db'])
    tmp_path = None
    try:
        row = conn.execute(
            """
            SELECT source_dir, media_type, size, mtime_ns, review_status,
                   ai_verdict, ai_score, ai_reason, sync_status
            FROM media_items WHERE rel_path = ?
            """,
            (rel_path,),
        ).fetchone()
        if not row:
            return {'ok': False, 'error': 'item not found in database'}
        sdir, mtype, sz, mt, rstat, aiv, ais, air, sstat = row
        if mtype != 'video':
            return {'ok': False, 'error': 'only videos can be trimmed'}
        if mode == 'replace' and sstat != 'none':
            return {'ok': False, 'error': '已同步视频不支持覆盖，请使用「另存为新片段」'}

        orig_stat = full.stat()
        out_ext = full.suffix if full.suffix.lower() in ('.mp4', '.mov', '.m4v') else '.mp4'
        tmp_path = full.with_name(f'.trim_tmp_{os.getpid()}_{int(time.time() * 1000)}{out_ext}')
        dur = t_end - t_start
        cmd = [
            'ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
            '-ss', f'{t_start:.3f}',
            '-i', str(full),
            '-t', f'{dur:.3f}',
            '-map', '0:v:0', '-map', '0:a?',
            '-c', 'copy',
            '-movflags', '+faststart',
            '-map_metadata', '0',
            '-avoid_negative_ts', 'make_zero',
            str(tmp_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)
        if res.returncode != 0 or not tmp_path.is_file() or tmp_path.stat().st_size < 1024:
            err = (res.stderr or res.stdout or 'ffmpeg trim failed').strip()
            return {'ok': False, 'error': err[:240]}

        os.utime(tmp_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns + 1000))

        if mode == 'replace':
            tfull = (trash_root / rel_path).resolve()
            tfull.relative_to(trash_root)
            moved = _move_orig_to_trash(full, tfull)
            try:
                os.replace(tmp_path, full)
                tmp_path = None
            except Exception:
                if moved and tfull.is_file() and not full.exists():
                    try:
                        os.replace(tfull, full)
                    except OSError:
                        pass
                raise
            new_st = full.stat()
            common.remove_thumbs_for(thumbs_dir, rel_path, sz, mt)
            conn.execute(
                """
                INSERT OR REPLACE INTO trash_items(
                    rel_path, source_dir, media_type, size, mtime_ns,
                    prev_review_status, ai_verdict, ai_score, ai_reason,
                    sync_status, deleted_at, expire_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (rel_path, sdir, mtype, sz, mt, rstat, aiv, ais, air, sstat, now_ts, expire_ts),
            )
            conn.execute(
                """
                UPDATE media_items
                SET size = ?, mtime_ns = ?, updated_at = ?
                WHERE rel_path = ?
                """,
                (new_st.st_size, new_st.st_mtime_ns, now_ts, rel_path),
            )
            conn.commit()
            return {
                'ok': True,
                'mode': 'replace',
                'old_path': rel_path,
                'duration': round(dur, 2),
                'item': {
                    'rel_path': rel_path,
                    'name': full.name,
                    'source_dir': sdir,
                    'media_type': 'video',
                    'is_motion': False,
                    'size': new_st.st_size,
                    'mtime': int(new_st.st_mtime_ns // 1_000_000_000),
                    'mtime_ns': str(new_st.st_mtime_ns),
                    'review_status': rstat,
                    'ai_verdict': aiv,
                    'ai_score': ais,
                    'ai_reason': air,
                    'sync_status': sstat,
                },
            }

        dst_full = _unique_sibling(full, 'clip', ext=out_ext, start_index=1)
        os.replace(tmp_path, dst_full)
        tmp_path = None
        new_st = dst_full.stat()
        new_rel = dst_full.relative_to(root).as_posix()
        conn.execute(
            """
            INSERT OR REPLACE INTO media_items(
                rel_path, source_dir, media_type, size, mtime_ns,
                review_status, ai_verdict, ai_score, ai_reason,
                sync_status, updated_at
            ) VALUES (?, ?, 'video', ?, ?, 'raw', NULL, NULL, NULL, 'none', ?)
            """,
            (new_rel, sdir, new_st.st_size, new_st.st_mtime_ns, now_ts),
        )
        conn.commit()
        return {
            'ok': True,
            'mode': 'copy',
            'old_path': rel_path,
            'duration': round(dur, 2),
            'item': {
                'rel_path': new_rel,
                'name': dst_full.name,
                'source_dir': sdir,
                'media_type': 'video',
                'is_motion': False,
                'size': new_st.st_size,
                'mtime': int(new_st.st_mtime_ns // 1_000_000_000),
                'mtime_ns': str(new_st.st_mtime_ns),
                'review_status': 'raw',
                'ai_verdict': None,
                'ai_score': None,
                'ai_reason': None,
                'sync_status': 'none',
            },
        }
    except subprocess.TimeoutExpired:
        return {'ok': False, 'error': 'ffmpeg 切割超时'}
    except Exception as e:
        return {'ok': False, 'error': str(e)}
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        conn.close()


_META_CACHE: dict[tuple[str, int, int], dict] = {}
_META_CACHE_MAX = 256


def _exif_float(val) -> float | None:
    if val is None:
        return None
    try:
        if isinstance(val, tuple) and len(val) == 2:
            num, den = val
            return float(num) / float(den) if den else None
        return float(val)
    except Exception:
        return None


def _fmt_shutter(sec: float | None) -> str | None:
    if sec is None or sec <= 0:
        return None
    if sec >= 1.0:
        return f'{int(round(sec))}s' if abs(sec - round(sec)) < 0.05 else f'{sec:.1f}s'
    inv = round(1.0 / sec)
    if inv >= 2:
        return f'1/{inv}s'
    return f'{sec:.2f}s'


def _fmt_exif_dt(s) -> str | None:
    if not s:
        return None
    txt = str(s).strip().replace('\x00', '')
    if len(txt) >= 19 and txt[4] == ':' and txt[7] == ':':
        return txt[:4] + '-' + txt[5:7] + '-' + txt[8:19]
    return txt[:32]


def _parse_gps_ifd(gps: dict) -> dict | None:
    if not gps:
        return None

    def _dms_to_deg(vals):
        if not vals or len(vals) < 3:
            return None
        d = _exif_float(vals[0])
        m = _exif_float(vals[1])
        s = _exif_float(vals[2])
        if d is None or m is None or s is None:
            return None
        return d + m / 60.0 + s / 3600.0

    lat = _dms_to_deg(gps.get(2))
    lon = _dms_to_deg(gps.get(4))
    if lat is None or lon is None:
        return None
    lat_ref = str(gps.get(1) or 'N').strip().upper()
    lon_ref = str(gps.get(3) or 'E').strip().upper()
    if lat_ref == 'S':
        lat = -abs(lat)
    if lon_ref == 'W':
        lon = -abs(lon)
    out = {
        'lat': round(lat, 6),
        'lon': round(lon, 6),
        'text': f'{abs(lat):.4f}°{"N" if lat >= 0 else "S"}, {abs(lon):.4f}°{"E" if lon >= 0 else "W"}',
    }
    alt = _exif_float(gps.get(6))
    if alt is not None:
        alt_ref = gps.get(5)
        if alt_ref in (1, b'\x01'):
            alt = -abs(alt)
        out['alt'] = f'{round(alt)} m'
    return out


def _extract_exif_fields(ex) -> dict:
    info: dict = {}
    if not ex:
        return info

    def _clean(v):
        if v is None:
            return None
        s = str(v).replace('\x00', '').strip()
        return s or None

    make = _clean(ex.get(271))
    model = _clean(ex.get(272))
    software = _clean(ex.get(305))
    dt = _fmt_exif_dt(ex.get(306))
    orientation = ex.get(274)
    if make:
        info['make'] = make
    if model:
        info['model'] = model
    if software:
        info['software'] = software
    if dt:
        info['taken_at'] = dt
    if isinstance(orientation, int):
        info['orientation'] = orientation

    try:
        ifd = ex.get_ifd(0x8769) or {}
    except Exception:
        ifd = {}

    dt_orig = _fmt_exif_dt(ifd.get(36867) or ifd.get(36868))
    if dt_orig:
        info['taken_at'] = dt_orig

    lens = _clean(ifd.get(42036))
    if lens:
        info['lens'] = lens

    fnum = _exif_float(ifd.get(33437))
    if fnum and fnum > 0:
        info['aperture'] = f'f/{fnum:.1f}'.replace('.0', '') if abs(fnum - round(fnum, 1)) < 0.04 else f'f/{fnum:.2f}'.rstrip('0').rstrip('.')

    exp = _exif_float(ifd.get(33434))
    shutter = _fmt_shutter(exp)
    if shutter:
        info['shutter'] = shutter

    iso = ifd.get(34855) or ifd.get(34867)
    if isinstance(iso, (list, tuple)) and iso:
        iso = iso[0]
    if isinstance(iso, (int, float)) and iso > 0:
        info['iso'] = f'ISO {int(iso)}'

    fl = _exif_float(ifd.get(37386))
    if fl and fl > 0:
        info['focal_length'] = f'{fl:.1f}mm'.replace('.0mm', 'mm')
    fl35 = _exif_float(ifd.get(41989))
    if fl35 and fl35 > 0:
        info['focal_35mm'] = f'{int(round(fl35))}mm'

    ev = _exif_float(ifd.get(37380))
    if ev is not None:
        if abs(ev) < 0.01:
            info['ev'] = '0 EV'
        else:
            info['ev'] = f'{ev:+.1f} EV'.replace('.0 EV', ' EV')

    wb = ifd.get(41987)
    if wb == 0:
        info['white_balance'] = '自动'
    elif wb == 1:
        info['white_balance'] = '手动'

    meter_map = {1: '平均', 2: '中央重点', 3: '点测光', 4: '多点', 5: '评价/矩阵', 6: '局部'}
    mm = ifd.get(37383)
    if mm in meter_map:
        info['metering'] = meter_map[mm]

    prog_map = {1: '手动 (M)', 2: '程序自动 (P)', 3: '光圈优先 (A)', 4: '快门优先 (S)', 5: '创意', 6: '运动', 7: '人像', 8: '风景'}
    ep = ifd.get(34850)
    if ep in prog_map:
        info['exposure_program'] = prog_map[ep]

    fl_tag = ifd.get(37385)
    if isinstance(fl_tag, int):
        info['flash'] = '开启' if (fl_tag & 1) else '未闪光'

    cs = ifd.get(40961)
    if cs == 1:
        info['color_space'] = 'sRGB'
    elif cs == 65535:
        info['color_space'] = '广色域 / Display P3'

    try:
        gps_ifd = ex.get_ifd(0x8825) or {}
    except Exception:
        gps_ifd = {}
    gps = _parse_gps_ifd(gps_ifd)
    if gps:
        info['gps'] = gps

    return info


def get_media_meta(rel_path: str) -> dict:
    _, full = resolve_safe_media(rel_path)
    if not full or not full.is_file():
        return {'ok': False, 'error': 'file not found'}

    st = full.stat()
    cache_key = (rel_path, st.st_mtime_ns, st.st_size)
    cached = _META_CACHE.get(cache_key)
    if cached is not None:
        return cached

    ext = full.suffix.lower()
    is_vid = ext in {'.mp4', '.mov', '.m4v', '.mkv', '.avi', '.webm', '.3gp', '.mts', '.ts'}
    meta: dict = {
        'ok': True,
        'rel_path': rel_path,
        'name': full.name,
        'ext': ext.lstrip('.').upper() or 'FILE',
        'size': st.st_size,
        'mtime': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(st.st_mtime)),
        'media_type': 'video' if is_vid else 'image',
    }

    if is_vid:
        try:
            out = subprocess.check_output(
                ['ffprobe', '-v', 'quiet', '-print_format', 'json', '-show_format', '-show_streams', str(full)],
                timeout=6,
            ).decode('utf-8', 'ignore')
            d = json.loads(out)
            fmt = d.get('format') or {}
            tags = fmt.get('tags') or {}
            dur = _exif_float(fmt.get('duration'))
            if dur and dur > 0:
                meta['duration'] = round(dur, 2)
                mins, secs = divmod(dur, 60)
                meta['duration_text'] = f'{int(mins)}:{secs:04.1f}' if mins >= 1 else f'{secs:.1f}s'
            br = _exif_float(fmt.get('bit_rate'))
            if br and br > 0:
                meta['bitrate'] = f'{br / 1_000_000:.1f} Mbps' if br >= 1_000_000 else f'{int(br / 1000)} kbps'
            ct = tags.get('creation_time') or tags.get('com.apple.quicktime.creationdate')
            if ct:
                meta['taken_at'] = str(ct).replace('T', ' ')[:19]
            for k in ('com.apple.quicktime.make', 'make'):
                if tags.get(k):
                    meta['make'] = str(tags[k]).strip()
                    break
            for k in ('com.apple.quicktime.model', 'model'):
                if tags.get(k):
                    meta['model'] = str(tags[k]).strip()
                    break
            enc = tags.get('encoder') or tags.get('com.apple.quicktime.software')
            if enc:
                meta['software'] = str(enc).strip()

            for s in d.get('streams') or []:
                ctype = s.get('codec_type')
                if ctype == 'video' and 'video_codec' not in meta:
                    w, h = s.get('width'), s.get('height')
                    rot = None
                    for sd in s.get('side_data_list') or []:
                        if 'rotation' in sd:
                            rot = abs(int(sd['rotation']))
                    if w and h:
                        if rot in (90, 270):
                            w, h = h, w
                        meta['width'] = int(w)
                        meta['height'] = int(h)
                    cname = (s.get('codec_name') or '').upper()
                    codec_map = {'HEVC': 'H.265 / HEVC', 'H264': 'H.264 / AVC', 'AV1': 'AV1', 'VP9': 'VP9'}
                    meta['video_codec'] = codec_map.get(cname, cname or None)
                    fps_raw = s.get('avg_frame_rate') or s.get('r_frame_rate') or ''
                    if '/' in fps_raw:
                        a, b = fps_raw.split('/', 1)
                        try:
                            fv = float(a) / float(b) if float(b) else 0
                            if 1 <= fv <= 480:
                                meta['fps'] = f'{round(fv)} fps' if abs(fv - round(fv)) < 0.08 else f'{fv:.2f} fps'
                        except Exception:
                            pass
                    if s.get('pix_fmt'):
                        meta['color_space'] = s.get('pix_fmt')
                    s_tags = s.get('tags') or {}
                    if 'taken_at' not in meta and s_tags.get('creation_time'):
                        meta['taken_at'] = str(s_tags['creation_time']).replace('T', ' ')[:19]
                elif ctype == 'audio' and 'audio_codec' not in meta:
                    ac = (s.get('codec_name') or '').upper()
                    ch = s.get('channels')
                    sr = s.get('sample_rate')
                    parts = [ac] if ac else []
                    if ch:
                        parts.append(f'{ch}ch')
                    if sr:
                        try:
                            parts.append(f'{int(sr)/1000:.1f}kHz'.replace('.0kHz', 'kHz'))
                        except Exception:
                            pass
                    if parts:
                        meta['audio_codec'] = ' · '.join(parts)
        except Exception:
            pass
    else:
        if ext in ('.heic', '.heif', '.avif'):
            try:
                head = full.read_bytes()[:512 * 1024]
                from PIL import Image
                for marker in (b'Exif\x00\x00MM\x00\x2a', b'Exif\x00\x00II\x2a\x00'):
                    idx = head.find(marker)
                    if idx >= 0:
                        ex = Image.Exif()
                        ex.load(head[idx:])
                        meta.update(_extract_exif_fields(ex))
                        break
            except Exception:
                pass
            try:
                out = subprocess.check_output(['heif-info', str(full)], timeout=4, stderr=subprocess.DEVNULL).decode('utf-8', 'ignore')
                import re
                m = re.search(r'image:\s*(\d+)x(\d+).*primary', out)
                if not m:
                    m = re.search(r'image:\s*(\d+)x(\d+)', out)
                if m:
                    meta['width'] = int(m.group(1))
                    meta['height'] = int(m.group(2))
                bm = re.search(r'bit depth:\s*(\d+)', out)
                if bm:
                    meta['bit_depth'] = f'{bm.group(1)}-bit'
            except Exception:
                pass
        else:
            try:
                from PIL import Image
                with Image.open(full) as im:
                    w, h = im.size
                    ex = im.getexif()
                    ex_fields = _extract_exif_fields(ex)
                    if ex_fields.get('orientation') in (5, 6, 7, 8):
                        w, h = h, w
                    meta['width'] = int(w)
                    meta['height'] = int(h)
                    if im.format:
                        meta['format'] = im.format
                    meta.update(ex_fields)
            except Exception:
                pass

        if meta.get('width') and meta.get('height'):
            mp = (meta['width'] * meta['height']) / 1_000_000.0
            meta['megapixels'] = f'{mp:.1f} MP' if mp >= 1 else f'{mp:.2f} MP'

    if len(_META_CACHE) >= _META_CACHE_MAX:
        _META_CACHE.clear()
    _META_CACHE[cache_key] = meta
    return meta


def get_random_bg() -> dict:
    cfg = common.load_config()
    _ensure_favorite_column(cfg)
    conn = common.open_db(cfg['state_db'])
    try:
        row = conn.execute(
            """
            SELECT rel_path, source_dir, size, mtime_ns
            FROM media_items
            WHERE media_type = 'image'
              AND COALESCE(favorite, 0) = 1
            ORDER BY RANDOM()
            LIMIT 1
            """
        ).fetchone()
        if not row:
            row = conn.execute(
                """
                SELECT rel_path, source_dir, size, mtime_ns
                FROM media_items
                WHERE media_type = 'image'
                  AND (review_status = 'approved' OR sync_status IN ('pushed', 'cleaned'))
                ORDER BY RANDOM()
                LIMIT 1
                """
            ).fetchone()
        if not row:
            row = conn.execute(
                """
                SELECT rel_path, source_dir, size, mtime_ns
                FROM media_items
                WHERE media_type = 'image'
                ORDER BY RANDOM()
                LIMIT 1
                """
            ).fetchone()
        if not row:
            return {'ok': False}
        return {
            'ok': True,
            'rel_path': row[0],
            'source_dir': row[1],
            'size': row[2],
            'mtime_ns': str(row[3]),
        }
    finally:
        conn.close()


def list_tags() -> dict:
    cfg = common.load_config()
    _ensure_favorite_column(cfg)
    conn = common.open_db(cfg['state_db'], readonly=True)
    try:
        rows = conn.execute(
            """
            SELECT t.id, t.name, COUNT(m.rel_path) AS cnt
            FROM tags t
            LEFT JOIN media_tags mt ON mt.tag_id = t.id
            LEFT JOIN media_items m ON m.rel_path = mt.rel_path
            GROUP BY t.id, t.name
            ORDER BY t.created_at DESC, t.id DESC
            """
        ).fetchall()
        return {
            'ok': True,
            'tags': [{'id': r[0], 'name': r[1], 'count': int(r[2] or 0)} for r in rows],
        }
    finally:
        conn.close()


def _resolve_range_paths(conn: sqlite3.Connection, rng: dict) -> list[str]:
    sdir = str(rng.get('dir') or 'ALL')
    filt = str(rng.get('filter') or 'all')
    if filt == 'trash':
        return []
    raw_tid = rng.get('tag_id')
    tid = int(raw_tid) if raw_tid and str(raw_tid).isdigit() else None
    try:
        m1 = int(rng.get('start_mtime_ns'))
        m2 = int(rng.get('end_mtime_ns'))
    except (TypeError, ValueError):
        return []
    p1 = str(rng.get('start_path') or '')
    p2 = str(rng.get('end_path') or '')
    a = (m1, p1)
    b = (m2, p2)
    lo, hi = (a, b) if a <= b else (b, a)

    where, params = _build_media_where(sdir, filt, tid)
    where.append('(mtime_ns > ? OR (mtime_ns = ? AND rel_path >= ?))')
    params.extend([lo[0], lo[0], lo[1]])
    where.append('(mtime_ns < ? OR (mtime_ns = ? AND rel_path <= ?))')
    params.extend([hi[0], hi[0], hi[1]])
    where_sql = 'WHERE ' + ' AND '.join(where)
    rows = conn.execute(
        f'SELECT rel_path FROM media_items {where_sql} ORDER BY mtime_ns DESC, rel_path DESC',
        params,
    ).fetchall()
    return [r[0] for r in rows]


def manage_tags(body: dict) -> dict:
    cfg = common.load_config()
    _ensure_favorite_column(cfg)
    action = str(body.get('action') or '').strip()
    now_ts = int(time.time())
    conn = common.open_db(cfg['state_db'])
    try:
        if action == 'create':
            name = str(body.get('name') or '').strip()
            if not name or len(name) > 64:
                return {'ok': False, 'error': '标签名称需为 1~64 个字符'}
            row = conn.execute('SELECT id, name FROM tags WHERE name = ?', (name,)).fetchone()
            if row:
                return {'ok': True, 'tag': {'id': row[0], 'name': row[1]}, 'existed': True}
            cur = conn.execute('INSERT INTO tags(name, created_at) VALUES (?, ?)', (name, now_ts))
            conn.commit()
            return {'ok': True, 'tag': {'id': cur.lastrowid, 'name': name}, 'existed': False}

        if action == 'rename':
            try:
                tid = int(body.get('id'))
            except (TypeError, ValueError):
                return {'ok': False, 'error': '无效的标签 ID'}
            name = str(body.get('name') or '').strip()
            if not name or len(name) > 64:
                return {'ok': False, 'error': '标签名称需为 1~64 个字符'}
            dup = conn.execute('SELECT id FROM tags WHERE name = ? AND id != ?', (name, tid)).fetchone()
            if dup:
                return {'ok': False, 'error': '已存在同名标签'}
            cur = conn.execute('UPDATE tags SET name = ? WHERE id = ?', (name, tid))
            conn.commit()
            if cur.rowcount == 0:
                return {'ok': False, 'error': '标签不存在'}
            return {'ok': True, 'tag': {'id': tid, 'name': name}}

        if action == 'delete':
            try:
                tid = int(body.get('id'))
            except (TypeError, ValueError):
                return {'ok': False, 'error': '无效的标签 ID'}
            conn.execute('DELETE FROM media_tags WHERE tag_id = ?', (tid,))
            cur = conn.execute('DELETE FROM tags WHERE id = ?', (tid,))
            conn.commit()
            return {'ok': True, 'deleted': cur.rowcount > 0}

        if action == 'count_range':
            rng = body.get('range') or {}
            paths = _resolve_range_paths(conn, rng)
            return {'ok': True, 'count': len(paths)}

        if action == 'apply':
            mode = str(body.get('mode') or 'add').strip()
            if mode not in ('add', 'remove'):
                return {'ok': False, 'error': 'invalid mode'}

            tid = None
            tname = ''
            if body.get('tag_id'):
                try:
                    tid = int(body.get('tag_id'))
                except (TypeError, ValueError):
                    return {'ok': False, 'error': '无效的标签 ID'}
                row = conn.execute('SELECT id, name FROM tags WHERE id = ?', (tid,)).fetchone()
                if not row:
                    return {'ok': False, 'error': '标签不存在'}
                tid, tname = row[0], row[1]
            else:
                tname = str(body.get('tag_name') or '').strip()
                if not tname or len(tname) > 64:
                    return {'ok': False, 'error': '请输入 1~64 字的标签名'}
                row = conn.execute('SELECT id, name FROM tags WHERE name = ?', (tname,)).fetchone()
                if row:
                    tid, tname = row[0], row[1]
                elif mode == 'add':
                    cur = conn.execute('INSERT INTO tags(name, created_at) VALUES (?, ?)', (tname, now_ts))
                    tid = cur.lastrowid
                else:
                    return {'ok': False, 'error': '标签不存在'}

            if body.get('range'):
                target_paths = _resolve_range_paths(conn, body['range'])
            else:
                raw_paths = body.get('paths') or []
                target_paths = [str(p) for p in raw_paths if p]

            if not target_paths:
                return {'ok': False, 'error': '未匹配到任何文件'}

            affected = 0
            if mode == 'add':
                for rp in target_paths:
                    cur = conn.execute(
                        'INSERT OR IGNORE INTO media_tags(rel_path, tag_id, created_at) VALUES (?, ?, ?)',
                        (rp, tid, now_ts),
                    )
                    affected += cur.rowcount
            else:
                for i in range(0, len(target_paths), 400):
                    chunk = target_paths[i:i + 400]
                    ph = ','.join('?' for _ in chunk)
                    cur = conn.execute(
                        f'DELETE FROM media_tags WHERE tag_id = ? AND rel_path IN ({ph})',
                        [tid] + chunk,
                    )
                    affected += cur.rowcount
            conn.commit()
            return {
                'ok': True,
                'mode': mode,
                'tag': {'id': tid, 'name': tname},
                'total': len(target_paths),
                'affected': affected,
            }

        return {'ok': False, 'error': 'invalid action'}
    finally:
        conn.close()
