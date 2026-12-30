#!/usr/bin/env python3
"""Standalone HTTP server for Pixel-Sync-Studio (Web Gallery + REST API)."""

import json
import os
import re
import sys
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR.parent / "web"
sys.path.insert(0, str(BASE_DIR))

import mi6_sync_api  # noqa: E402

HOST = os.environ.get("PIXEL_SYNC_HOST", "127.0.0.1")
PORT = int(os.environ.get("PIXEL_SYNC_PORT", "8089"))
CHUNK_SIZE = 256 * 1024
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


class PixelSyncHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write(f"[pixel-sync-studio] {self.address_string()} - {fmt % args}\n")

    def _send_json(self, obj, status=HTTPStatus.OK, head_only=False):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def _send_text(self, text, status=HTTPStatus.OK, content_type="text/plain; charset=utf-8", head_only=False):
        data = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def _read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    def _serve_file_range(self, path: str, content_type: str, cache_control: str = "private, max-age=3600", head_only=False, download_name=None, base_offset: int = 0):
        try:
            st = os.stat(path)
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        total = max(0, st.st_size - base_offset)
        start, end = 0, total - 1
        status = HTTPStatus.OK
        rng = self.headers.get("Range")
        if rng and total > 0:
            m = RANGE_RE.match(rng.strip())
            if m:
                s_str, e_str = m.groups()
                if s_str:
                    start = int(s_str)
                    end = int(e_str) if e_str else total - 1
                elif e_str:
                    suffix = int(e_str)
                    start = max(0, total - suffix)
                    end = total - 1
                if start >= total or start > end:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{total}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                end = min(end, total - 1)
                status = HTTPStatus.PARTIAL_CONTENT

        length = max(0, end - start + 1) if total > 0 else 0
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", cache_control)
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.send_header("Content-Length", str(length))
        if download_name:
            safe_ascii = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in download_name)
            encoded = urllib.parse.quote(download_name)
            self.send_header("Content-Disposition", f'attachment; filename="{safe_ascii}"; filename*=UTF-8\'\'{encoded}')
        self.end_headers()
        if head_only or length == 0:
            return
        with open(path, "rb") as f:
            f.seek(base_offset + start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(CHUNK_SIZE, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def _handle_get(self, head_only=False):
        parsed = urllib.parse.urlsplit(self.path)
        path_only = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path_only in ("/", "/index.html"):
            index_file = WEB_DIR / "index.html"
            self._serve_file_range(str(index_file), "text/html; charset=utf-8", cache_control="no-cache", head_only=head_only)
            return
        if path_only == "/api/status":
            self._send_json(mi6_sync_api.get_status(), head_only=head_only)
            return
        if path_only == "/api/random-bg":
            self._send_json(mi6_sync_api.get_random_bg(), head_only=head_only)
            return
        if path_only == "/api/meta":
            rel = qs.get("path", [""])[0]
            self._send_json(mi6_sync_api.get_media_meta(rel), head_only=head_only)
            return
        if path_only == "/api/tags":
            self._send_json(mi6_sync_api.list_tags(), head_only=head_only)
            return
        if path_only == "/api/items":
            sdir = qs.get("dir", ["ALL"])[0]
            filt = qs.get("filter", ["raw"])[0]
            page = int(qs.get("page", ["1"])[0] or "1")
            limit = int(qs.get("limit", ["48"])[0] or "48")
            bm_raw = qs.get("before_mtime_ns", [""])[0]
            bp = qs.get("before_path", [""])[0] or None
            am_raw = qs.get("after_mtime_ns", [""])[0]
            ap = qs.get("after_path", [""])[0] or None
            bm = int(bm_raw) if bm_raw.isdigit() else None
            am = int(am_raw) if am_raw.isdigit() else None
            tag_raw = qs.get("tag", [""])[0]
            tid = int(tag_raw) if tag_raw.isdigit() else None
            self._send_json(mi6_sync_api.list_items(sdir, filt, page, limit, bm, bp, am, ap, tag_id=tid), head_only=head_only)
            return
        if path_only == "/api/thumb":
            rel = qs.get("path", [""])[0]
            size = qs.get("size", ["s"])[0]
            tpath = mi6_sync_api.get_thumb_file(rel, size)
            if not tpath:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            self._serve_file_range(tpath, "image/webp", cache_control="public, max-age=604800", head_only=head_only)
            return
        if path_only == "/api/motion":
            rel = qs.get("path", [""])[0]
            full, off = mi6_sync_api.get_motion_mp4_offset(rel)
            if not full or off is None:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            self._serve_file_range(str(full), "video/mp4", cache_control="private, max-age=3600", head_only=head_only, base_offset=off)
            return
        if path_only == "/api/media":
            rel = qs.get("path", [""])[0]
            _, full = mi6_sync_api.resolve_safe_media(rel)
            if not full:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            dl_name = Path(full).name if qs.get("download", ["0"])[0] == "1" else None
            self._serve_file_range(full, mi6_sync_api.guess_mime(full), cache_control="private, max-age=3600", head_only=head_only, download_name=dl_name)
            return
        if path_only == "/api/ios-cleanup":
            items = mi6_sync_api.get_ios_cleanup_list()
            if qs.get("format", ["json"])[0] == "lines":
                self._send_text("\n".join(x["stem"] for x in items), head_only=head_only)
            else:
                self._send_json({"count": len(items), "items": items}, head_only=head_only)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_GET(self):
        self._handle_get(head_only=False)

    def do_HEAD(self):
        self._handle_get(head_only=True)

    def do_POST(self):
        path_only = urllib.parse.urlsplit(self.path).path
        if path_only == "/api/trigger":
            self._send_json(mi6_sync_api.trigger_sync())
            return
        if path_only == "/api/review":
            body = self._read_json_body()
            res = mi6_sync_api.review_items(body.get("action", ""), body.get("paths", []))
            self._send_json(res, status=HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST)
            return
        if path_only == "/api/ai/analyze":
            body = self._read_json_body()
            res = mi6_sync_api.trigger_ai_analyze(body.get("dir", "ALL"), body.get("limit", 0), body.get("paths"))
            self._send_json(res, status=HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST)
            return
        if path_only == "/api/ios-cleanup/ack":
            body = self._read_json_body()
            self._send_json(mi6_sync_api.ack_ios_cleanup(body.get("ids")))
            return
        if path_only == "/api/crop":
            body = self._read_json_body()
            res = mi6_sync_api.crop_image(
                body.get("path", ""),
                body.get("x", 0), body.get("y", 0),
                body.get("w", 0), body.get("h", 0),
                body.get("mode", "replace"),
            )
            self._send_json(res, status=HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST)
            return
        if path_only == "/api/trim":
            body = self._read_json_body()
            res = mi6_sync_api.trim_video(
                body.get("path", ""),
                body.get("start", 0), body.get("end", 0),
                body.get("mode", "replace"),
            )
            self._send_json(res, status=HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST)
            return
        if path_only == "/api/tags":
            body = self._read_json_body()
            res = mi6_sync_api.manage_tags(body)
            self._send_json(res, status=HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST)
            return
        self.send_error(HTTPStatus.METHOD_NOT_ALLOWED)


def main():
    httpd = ThreadingHTTPServer((HOST, PORT), PixelSyncHandler)
    print(f"Pixel-Sync-Studio listening on http://{HOST}:{PORT}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
