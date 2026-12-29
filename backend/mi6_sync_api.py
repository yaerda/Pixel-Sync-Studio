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
):
    cfg = common.load_config()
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

    where = []
    params = []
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

    where_sql = ('WHERE ' + ' AND '.join(where)) if where else ''
    conn = common.open_db(cfg['state_db'], readonly=True)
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
                       review_status, ai_verdict, ai_score, ai_reason, sync_status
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
                       review_status, ai_verdict, ai_score, ai_reason, sync_status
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
                       review_status, ai_verdict, ai_score, ai_reason, sync_status
                FROM media_items
                {where_sql}
                ORDER BY mtime_ns DESC, rel_path DESC
                LIMIT ? OFFSET ?
                """,
                params + [limit, offset],
            ).fetchall()
    finally:
        conn.close()

    items = []
    for rel, sdir, mtype, sz, mt, rstat, aiv, ais, air, sstat in rows:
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
    if action not in ('approve', 'approve_still', 'unapprove', 'delete', 'restore', 'purge', 'empty_trash'):
        return {'ok': False, 'error': 'invalid action'}
    if action != 'empty_trash' and not paths:
        return {'ok': False, 'error': 'empty paths'}

    cfg = common.load_config()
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


def _copy_with_srt(src_file: Path, dst_file: Path) -> None:
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_file, dst_file)
    for srt_ext in ('.SRT', '.srt'):
        src_srt = src_file.with_suffix(srt_ext)
        if src_srt.is_file():
            dst_srt = dst_file.with_suffix(srt_ext)
            shutil.copy2(src_srt, dst_srt)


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
            _copy_with_srt(full, tfull)
            import re as _re
            new_name = _re.sub(r'_MP(?=\.jpe?g$)', '', full.name, flags=_re.I)
            if out_ext != full.suffix.lower():
                new_name = Path(new_name).with_suffix(out_ext).name
            dst_full = full.with_name(new_name) if new_name != full.name else full
            if dst_full != full and dst_full.exists():
                dst_full = full
            os.replace(tmp_path, dst_full)
            tmp_path = None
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
            _copy_with_srt(full, tfull)
            os.replace(tmp_path, full)
            tmp_path = None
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


def get_random_bg() -> dict:
    cfg = common.load_config()
    conn = common.open_db(cfg['state_db'])
    try:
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
