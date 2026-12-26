#!/usr/bin/env python3
"""Convert Apple HEIC / Live Photo (.heic + .mov) into Android-9 / Google Photos compatible
JPEG and Google Motion Photo V2 (*_MP.jpg) files, and inspect embedded Motion Photo MP4 streams.
"""

import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time

LOG = logging.getLogger("heic_motion")

HEIC_EXTS = {".heic", ".heif"}
PHOTO_EXTS = {".heic", ".heif", ".jpg", ".jpeg"}
XMP_HEADER = b"http://ns.adobe.com/xap/1.0/\x00"


def _run(cmd: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=True)


def probe_mov_live_photo(mov_path: Path) -> tuple[bool, int]:
    """Return (is_live_photo, presentation_timestamp_us)."""
    try:
        res = _run(
            [
                "ffprobe", "-v", "quiet", "-print_format", "json",
                "-show_format", "-show_streams", str(mov_path),
            ],
            timeout=20,
        )
        info = json.loads(res.stdout.decode("utf-8", "ignore"))
    except Exception:
        return False, -1

    fmt = info.get("format") or {}
    try:
        dur = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        dur = 0.0
    if dur <= 0.1 or dur > 10.5:
        return False, -1

    tags = {k.lower(): str(v) for k, v in (fmt.get("tags") or {}).items()}
    has_apple_lp = (
        "com.apple.quicktime.content.identifier" in tags
        or "com.apple.quicktime.live-photo.auto" in tags
    )

    ts_us = -1
    for st in info.get("streams") or []:
        if st.get("codec_type") == "data" and st.get("codec_tag_string") == "mebx":
            try:
                t = float(st.get("start_time") or -1)
                if t >= 0:
                    ts_us = int(round(t * 1_000_000))
                    break
            except (TypeError, ValueError):
                pass

    return (has_apple_lp or dur <= 6.0), ts_us


def convert_heic_to_jpeg_file(src_heic: Path, dst_jpg: Path, quality: int = 95) -> bool:
    """Convert HEIC/HEIF to JPEG using heif-convert (preserves EXIF, GPS, orientation, ICC)."""
    dst_jpg.parent.mkdir(parents=True, exist_ok=True)
    tmp_jpg = dst_jpg.with_name(f".{dst_jpg.stem}.tmp_{os.getpid()}.jpg")
    try:
        _run(["heif-convert", "-q", str(quality), str(src_heic), str(tmp_jpg)], timeout=60)
        if not tmp_jpg.is_file() or tmp_jpg.stat().st_size == 0:
            return False
        st = src_heic.stat()
        os.utime(tmp_jpg, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.replace(tmp_jpg, dst_jpg)
        return True
    except Exception as e:
        LOG.warning("heif-convert failed for %s: %s", src_heic, e)
        try:
            tmp_jpg.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def _inject_xmp_into_jpeg(jpeg_bytes: bytes, xmp_xml: bytes) -> bytes:
    """Insert an XMP APP1 segment into a JPEG right after SOI (and any leading APP0/EXIF APP1)."""
    if not jpeg_bytes.startswith(b"\xff\xd8"):
        raise ValueError("Not a valid JPEG")
    payload = XMP_HEADER + xmp_xml
    if len(payload) + 2 > 65535:
        raise ValueError("XMP payload too large for single APP1 segment")
    app1 = b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload

    pos = 2
    n = len(jpeg_bytes)
    while pos + 4 <= n and jpeg_bytes[pos] == 0xFF:
        marker = jpeg_bytes[pos + 1]
        if marker in (0xDA, 0xD9):  # SOS or EOI
            break
        if marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        seg_len = int.from_bytes(jpeg_bytes[pos + 2 : pos + 4], "big")
        if marker in (0xE0, 0xE1):  # Keep APP0 / EXIF APP1 ahead of XMP
            seg_end = pos + 2 + seg_len
            if marker == 0xE1 and jpeg_bytes[pos + 4 : pos + 4 + len(XMP_HEADER)] == XMP_HEADER:
                # Strip pre-existing XMP APP1 so we don't duplicate it
                jpeg_bytes = jpeg_bytes[:pos] + jpeg_bytes[seg_end:]
                n = len(jpeg_bytes)
                continue
            pos = seg_end
        else:
            break
    return jpeg_bytes[:pos] + app1 + jpeg_bytes[pos:]


def _build_motion_xmp(mp4_size: int, ts_us: int) -> bytes:
    ts_str = str(ts_us if ts_us >= 0 else -1)
    xml = f'''<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="Pixel-Sync-Studio">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
    xmlns:GCamera="http://ns.google.com/photos/1.0/camera/"
    xmlns:Container="http://ns.google.com/photos/1.0/container/"
    xmlns:Item="http://ns.google.com/photos/1.0/container/item/"
    GCamera:MotionPhoto="1"
    GCamera:MotionPhotoVersion="1"
    GCamera:MotionPhotoPresentationTimestampUs="{ts_str}"
    GCamera:MicroVideo="1"
    GCamera:MicroVideoVersion="1"
    GCamera:MicroVideoOffset="{mp4_size}"
    GCamera:MicroVideoPresentationTimestampUs="{ts_str}">
   <Container:Directory>
    <rdf:Seq>
     <rdf:li rdf:parseType="Resource">
      <Container:Item
        Item:Mime="image/jpeg"
        Item:Semantic="Primary"
        Item:Length="0"
        Item:Padding="0"/>
     </rdf:li>
     <rdf:li rdf:parseType="Resource">
      <Container:Item
        Item:Mime="video/mp4"
        Item:Semantic="MotionPhoto"
        Item:Length="{mp4_size}"
        Item:Padding="0"/>
     </rdf:li>
    </rdf:Seq>
   </Container:Directory>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>'''
    return xml.encode("utf-8")


def build_motion_photo(photo_path: Path, mov_path: Path, out_mp_jpg: Path, ts_us: int = -1, quality: int = 95) -> bool:
    """Combine photo (.heic/.jpg) + Live Photo .mov into a single Google Motion Photo V2 (*_MP.jpg)."""
    with tempfile.TemporaryDirectory(prefix="motion_") as td:
        tdp = Path(td)
        if photo_path.suffix.lower() in HEIC_EXTS:
            base_jpg = tdp / "still.jpg"
            if not convert_heic_to_jpeg_file(photo_path, base_jpg, quality=quality):
                return False
            jpeg_bytes = base_jpg.read_bytes()
        else:
            jpeg_bytes = photo_path.read_bytes()

        mp4_path = tdp / "motion.mp4"
        try:
            _run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(mov_path),
                    "-map", "0:v:0", "-map", "0:a:0?",
                    "-c:v", "libx264", "-preset", "superfast", "-crf", "22",
                    "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "128k",
                    "-movflags", "+faststart",
                    str(mp4_path),
                ],
                timeout=120,
            )
        except Exception as e:
            LOG.warning("ffmpeg motion transcode failed for %s: %s", mov_path, e)
            return False

        if not mp4_path.is_file() or mp4_path.stat().st_size == 0:
            return False

        mp4_bytes = mp4_path.read_bytes()
        xmp = _build_motion_xmp(len(mp4_bytes), ts_us)
        final_jpeg = _inject_xmp_into_jpeg(jpeg_bytes, xmp)

        out_mp_jpg.parent.mkdir(parents=True, exist_ok=True)
        tmp_out = out_mp_jpg.with_name(f".{out_mp_jpg.stem}.tmp_{os.getpid()}.jpg")
        try:
            with open(tmp_out, "wb") as f:
                f.write(final_jpeg)
                f.write(mp4_bytes)
            st = photo_path.stat()
            os.utime(tmp_out, ns=(st.st_atime_ns, st.st_mtime_ns))
            os.replace(tmp_out, out_mp_jpg)
            return True
        except Exception as e:
            LOG.warning("Failed writing motion photo %s: %s", out_mp_jpg, e)
            try:
                tmp_out.unlink(missing_ok=True)
            except OSError:
                pass
            return False


def strip_motion_to_still_jpeg(src_path: Path, dst_path: Path) -> bool:
    """Losslessly strip embedded MP4 and MotionPhoto/MicroVideo XMP from a Motion Photo JPEG.
    Preserves all EXIF/GPS/ICC metadata and original mtime.
    """
    try:
        raw = src_path.read_bytes()
    except OSError as e:
        LOG.warning("Failed to read %s: %s", src_path, e)
        return False

    if not raw.startswith(b"\xff\xd8"):
        return False

    mp4_off = extract_motion_mp4_offset(src_path)
    if mp4_off is not None and mp4_off > 2:
        jpeg_bytes = raw[:mp4_off]
    else:
        eoi = raw.rfind(b"\xff\xd9")
        if eoi < 2:
            return False
        jpeg_bytes = raw[: eoi + 2]

    # Walk JPEG APP segments before SOS and strip MotionPhoto/MicroVideo XMP APP1
    out = bytearray(jpeg_bytes[:2])
    pos = 2
    n = len(jpeg_bytes)
    while pos + 4 <= n and jpeg_bytes[pos] == 0xFF:
        marker = jpeg_bytes[pos + 1]
        if marker in (0xDA, 0xD9):  # SOS or EOI -> copy rest verbatim
            out.extend(jpeg_bytes[pos:])
            pos = n
            break
        if marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
            out.extend(jpeg_bytes[pos : pos + 2])
            pos += 2
            continue
        seg_len = int.from_bytes(jpeg_bytes[pos + 2 : pos + 4], "big")
        seg_end = pos + 2 + seg_len
        if seg_len < 2 or seg_end > n:
            out.extend(jpeg_bytes[pos:])
            pos = n
            break
        if marker == 0xE1 and jpeg_bytes[pos + 4 : pos + 4 + len(XMP_HEADER)] == XMP_HEADER:
            seg_body = jpeg_bytes[pos + 4 + len(XMP_HEADER) : seg_end]
            if b"MotionPhoto" in seg_body or b"MicroVideo" in seg_body:
                pos = seg_end
                continue
        out.extend(jpeg_bytes[pos:seg_end])
        pos = seg_end
    if pos < n:
        out.extend(jpeg_bytes[pos:])

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst_path.with_name(f".{dst_path.stem}.still_tmp_{os.getpid()}.jpg")
    try:
        st = src_path.stat()
        tmp_path.write_bytes(bytes(out))
        os.utime(tmp_path, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.replace(tmp_path, dst_path)
        if dst_path.resolve() != src_path.resolve():
            try:
                src_path.unlink()
            except OSError:
                pass
        return True
    except Exception as e:
        LOG.warning("strip_motion_to_still_jpeg failed for %s: %s", src_path, e)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def extract_motion_mp4_offset(jpg_path: Path) -> int | None:
    """Return byte offset where embedded MP4 begins in a Motion Photo JPEG, or None."""
    try:
        size = jpg_path.stat().st_size
        if size < 1024:
            return None
        with open(jpg_path, "rb") as f:
            head = f.read(65536)
        if not head.startswith(b"\xff\xd8"):
            return None
        mp4_len = None
        m = re.search(rb'MicroVideoOffset="(\d+)"', head)
        if m:
            mp4_len = int(m.group(1))
        elif b'MotionPhoto="1"' in head:
            m2 = re.search(rb'Item:Mime="video/mp4"[^>]{0,200}?Item:Length="(\d+)"', head, re.S)
            if m2:
                mp4_len = int(m2.group(1))
        if not mp4_len or mp4_len <= 0 or mp4_len >= size:
            return None
        offset = size - mp4_len
        with open(jpg_path, "rb") as f:
            f.seek(offset + 4)
            sig = f.read(4)
        if sig == b"ftyp":
            return offset
        return None
    except OSError:
        return None


def _sync_db_converted(state_db: str | None, nas_root: Path | None, removed_paths: list[Path], added_path: Path | None) -> None:
    if not state_db or not nas_root:
        return
    try:
        now_ts = int(time.time())
        conn = sqlite3.connect(state_db, timeout=15)
        try:
            for p in removed_paths:
                try:
                    rel = p.relative_to(nas_root).as_posix()
                    conn.execute("DELETE FROM media_items WHERE rel_path = ?", (rel,))
                except ValueError:
                    pass
            if added_path and added_path.is_file():
                try:
                    rel = added_path.relative_to(nas_root).as_posix()
                    sdir = rel.split("/", 1)[0]
                    st = added_path.stat()
                    conn.execute(
                        """INSERT OR IGNORE INTO media_items(rel_path, source_dir, media_type, size, mtime_ns, review_status, sync_status, updated_at)
                           VALUES (?, ?, 'image', ?, ?, 'raw', 'none', ?)""",
                        (rel, sdir, st.st_size, st.st_mtime_ns, now_ts),
                    )
                except ValueError:
                    pass
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        LOG.warning("DB sync after HEIC/Motion conversion failed: %s", e)


def _cleanup_db_entries(state_db: str | None, thumbs_dir: str | None, nas_root: Path | None, removed_paths: list[Path]) -> None:
    if not state_db or not nas_root or not removed_paths:
        return
    try:
        conn = sqlite3.connect(state_db, timeout=15)
        try:
            for p in removed_paths:
                try:
                    rel = p.relative_to(nas_root).as_posix()
                except ValueError:
                    continue
                conn.execute("DELETE FROM media_items WHERE rel_path = ?", (rel,))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        LOG.warning("DB cleanup after HEIC/Motion conversion failed: %s", e)


def normalize_directory(
    root_dir: Path,
    min_age_seconds: int = 15,
    state_db: str | None = None,
    thumbs_dir: str | None = None,
    nas_root: Path | None = None,
) -> dict:
    """Convert Live Photo pairs (.heic/.jpg + .mov -> *_MP.jpg) and standalone .heic -> .jpg."""
    stats = {"motion_created": 0, "heic_converted": 0, "errors": 0}
    if not root_dir.is_dir():
        return stats
    now = time.time()
    removed: list[Path] = []

    for dirpath, _, filenames in os.walk(root_dir):
        dp = Path(dirpath)
        by_stem: dict[str, dict[str, Path]] = {}
        for fn in filenames:
            if fn.startswith("."):
                continue
            fp = dp / fn
            ext = fp.suffix.lower()
            if ext in PHOTO_EXTS or ext == ".mov":
                by_stem.setdefault(fp.stem.lower(), {})[ext] = fp

        for stem_key, files in by_stem.items():
            mov_p = files.get(".mov")
            photo_p = files.get(".heic") or files.get(".heif") or files.get(".jpg") or files.get(".jpeg")

            # Case 1: Live Photo pair (photo + .mov)
            if mov_p and photo_p and not photo_p.stem.endswith("_MP"):
                try:
                    st_m = mov_p.stat()
                    st_p = photo_p.stat()
                except OSError:
                    continue
                if (now - max(st_m.st_mtime, st_p.st_mtime)) < min_age_seconds:
                    continue
                is_lp, ts_us = probe_mov_live_photo(mov_p)
                if is_lp:
                    out_mp = dp / f"{photo_p.stem}_MP.jpg"
                    if build_motion_photo(photo_p, mov_p, out_mp, ts_us=ts_us):
                        LOG.info("MotionPhoto created: %s (+ %s -> %s)", photo_p.name, mov_p.name, out_mp.name)
                        pair_removed = []
                        for old_p in (photo_p, mov_p):
                            try:
                                old_p.unlink()
                                pair_removed.append(old_p)
                            except OSError:
                                pass
                        _sync_db_converted(state_db, nas_root, pair_removed, out_mp)
                        stats["motion_created"] += 1
                    else:
                        stats["errors"] += 1
                    continue

            # Case 2: Standalone static .heic / .heif (no paired .mov)
            heic_p = files.get(".heic") or files.get(".heif")
            if heic_p and not mov_p:
                try:
                    st_h = heic_p.stat()
                except OSError:
                    continue
                if (now - st_h.st_mtime) < min_age_seconds:
                    continue
                out_jpg = dp / f"{heic_p.stem}.jpg"
                if out_jpg.exists():
                    continue
                if convert_heic_to_jpeg_file(heic_p, out_jpg):
                    LOG.info("HEIC converted: %s -> %s", heic_p.name, out_jpg.name)
                    h_removed = []
                    try:
                        heic_p.unlink()
                        h_removed.append(heic_p)
                    except OSError:
                        pass
                    _sync_db_converted(state_db, nas_root, h_removed, out_jpg)
                    stats["heic_converted"] += 1
                else:
                    stats["errors"] += 1

    _cleanup_db_entries(state_db, thumbs_dir, nas_root, removed)
    return stats


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/media/disk10T/nas/picture/iOS")
    res = normalize_directory(
        target,
        min_age_seconds=0,
        state_db="/media/linux-data/services/mi6-photo-sync/state.db",
        thumbs_dir="/media/linux-data/services/mi6-photo-sync/thumbs",
        nas_root=Path("/media/disk10T/nas/picture"),
    )
    print(json.dumps(res, ensure_ascii=False))
