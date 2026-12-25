# Pixel-Sync-Studio

Lightweight self-hosted **photo curation studio & Google Photos unlimited-upload bridge** for home NAS / ARM SBCs (Armbian, Raspberry Pi, etc.) paired with a rooted Android device (Pixel 1 / Pixel-spoofed Xiaomi Mi 6, etc.).

Designed to pair cleanly with [`immich-upload-shim`](https://github.com/yaerda/immich-upload-shim) for automatic iOS background uploads plus camera/action-cam/drone folders.

## Workflow

```text
iOS (Immich app -> immich-upload-shim) / Pocket / Action Cam / Drone
                         │
                         ▼
               NAS Watch Folders (raw)
                         │
        ┌────────────────┴────────────────┐
        ▼                                 ▼
  AI Vision Curation               Web Review Gallery
  (3x3 contact sheet,              (Fast WebP thumbs, lightbox,
   dHash burst dedup,               status/AI badges, fullscreen
   video 3-frame strip,             original preview, 7-day
   binary-split safety skip)        soft-delete trash)
        └────────────────┬────────────────┘
                         ▼
                   approved (SQLite)
                         │
                         ▼  (every 30m via systemd timer + ADB over LAN)
             Rooted Android Bridge (pushed)
                         │
                         ▼  (Google Photos uploads at 0 quota)
        Read-only gphotos1.db backup verification
                         │
                         ▼
       Auto-clean Android local copy (cleaned)
       + optional iOS Shortcuts reverse-cleanup list
```

## Key Features

- **Unified SQLite State Machine (`raw` → `approved` → `pushed` → `cleaned`)**:
  - Tracks every photo/video across multiple NAS watch folders (`Pocket4P`, `iOS`, `Action`, `Drone`, etc.).
  - Stores metadata and WebP thumbnails (`480px` / `1600px`) on a fast local ext4 volume to keep NTFS/HDD mounts snappy.
- **Fast Single-File Dark-Mode Web Gallery (`web/index.html`)**:
  - Keyboard-driven lightbox (`←/→` navigate, `A/Enter` approve, `D/Backspace` move to 7-day trash, `F` fullscreen original image preview, `Esc` exit fullscreen → close).
  - Top status & AI verdict pills (`待审核` / `已通过·待推` / `已推设备·待云备份` / `已云端同步` / `回收站` + `AI建议留` / `AI建议删` / `AI已跳过`) and filmstrip corner badges.
  - Continuous multi-page prefetching in lightbox + HTTP Range streaming for videos.
  - 7-day soft-delete trash with restore, purge, and automatic expiry cleanup.
- **Low-Cost AI Vision Curation (`backend/mi6_ai_analyzer.py`)**:
  - Works with Azure OpenAI (`gpt-4.1-nano`) or any OpenAI-compatible vision endpoint.
  - Local `dHash` burst grouping + 3×3 contact-sheet batching (~9 photos per VLM call) + 3-frame keyframe strips for videos.
  - Automatic **binary-split fallback** on `content_policy_violation` / `content_filter`: rescues innocent photos in the same 3×3 sheet and marks only the exact blocked single photo as `ai_verdict = 'skipped'` so it is never re-uploaded.
- **Safe Android Bridge Sync (`backend/mi6_photo_sync.py`)**:
  - Auto-discovers the Android device IP on LAN by MAC address (`adb connect`).
  - Reserves configurable free space (`min_free_gb`, default 15 GB) and caps per-run batch size (`max_batch_gb`, `max_batch_files`).
  - Verifies Google Photos backup completion read-only against `gphotos1.db` (`is_backup_processed = 1`, active `remote_url`, not in `backup_queue`) before deleting the Android-side copy.
  - Cleans camera sidecar junk (`.LRF`, `.DS_Store`, `._*`, `Thumbs.db`) while preserving useful files (e.g. `.SRT`).

## Requirements

- Linux host (x86_64 or arm64) with Python 3.10+, `adb`, `ffmpeg`/`ffprobe`, and `Pillow` (`python3-pil`).
- Rooted Android device on the same LAN with ADB over TCP (`5555`) enabled and `sqlite3` binary at `/data/local/tmp/sqlite3`.
- *(Optional)* Azure OpenAI or OpenAI-compatible vision API key for AI curation.

## Quick Start

1. Copy example configs and edit paths, MAC address, and optional AI credentials:

   ```bash
   sudo mkdir -p /etc/mi6-photo-sync /var/lib/pixel-sync-studio
   sudo cp config/config.example.json /etc/mi6-photo-sync/config.json
   sudo cp config/ai.example.json /etc/mi6-photo-sync/ai.json
   sudo chmod 600 /etc/mi6-photo-sync/ai.json
   ```

2. Run the standalone Web Gallery & API server:

   ```bash
   python3 backend/server.py
   # Listening on http://127.0.0.1:8089
   ```

3. Install systemd units (`systemd/mi6-photo-sync.{service,timer}` and `systemd/pixel-sync-studio-web.service`) and put the web UI behind an authenticated reverse proxy (such as Nginx + OAuth2 Proxy) if exposed outside your LAN.

## License

MIT
