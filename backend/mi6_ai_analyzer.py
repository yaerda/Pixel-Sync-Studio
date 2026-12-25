#!/usr/bin/env python3
import argparse
import base64
import fcntl
import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from PIL import Image, ImageDraw, ImageFont, ImageOps

sys.path.insert(0, "/opt/mi6-photo-sync")
import mi6_common as common

AI_CONFIG_PATH = "/etc/mi6-photo-sync/ai.json"
AI_LIVE_PATH = "/var/lib/pixel-sync-studio/ai_live.json"
AI_LOCK_PATH = "/var/lib/pixel-sync-studio/ai.lock"


def load_ai_config(path: str = AI_CONFIG_PATH) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def is_ai_configured(acfg: dict) -> bool:
    if not acfg or not acfg.get("enabled", True):
        return False
    ep = (acfg.get("endpoint") or "").strip()
    key = (acfg.get("api_key") or "").strip()
    return bool(ep and key and "YOUR-RESOURCE" not in ep)


def write_live(data: dict) -> None:
    data["updated_at"] = int(time.time())
    tmp = AI_LIVE_PATH + ".tmp"
    Path(AI_LIVE_PATH).parent.mkdir(parents=True, exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, AI_LIVE_PATH)
    try:
        os.chmod(AI_LIVE_PATH, 0o664)
    except OSError:
        pass


def compute_dhash(im: Image.Image) -> int:
    gray = im.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    px = list(gray.getdata())
    bits = 0
    for row in range(8):
        off = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if px[off + col] > px[off + col + 1] else 0)
    return bits


def hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def make_video_strip(src_path: Path, fallback_thumb: Path | None, cell_size: int = 384) -> Image.Image | None:
    dur = 0.0
    try:
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", str(src_path),
            ],
            stderr=subprocess.DEVNULL,
            timeout=8,
        ).decode("utf-8", "ignore").strip()
        dur = float(out)
    except Exception:
        dur = 0.0

    frames = []
    if dur >= 2.0:
        # Reuse existing WebP thumbnail as first frame if available, decode only 2 extra keyframes
        if fallback_thumb and fallback_thumb.is_file():
            try:
                with Image.open(fallback_thumb) as tf:
                    frames.append(tf.convert("RGB"))
            except Exception:
                pass
        stamps = [dur * 0.5, max(0.2, dur * 0.85)] if frames else [max(0.2, dur * 0.15), dur * 0.5, max(0.2, dur * 0.85)]
        for ts in stamps:
            try:
                raw = subprocess.check_output(
                    [
                        "ffmpeg", "-hide_banner", "-loglevel", "error",
                        "-threads", "2", "-skip_frame", "nokey",
                        "-ss", f"{ts:.2f}", "-i", str(src_path),
                        "-frames:v", "1", "-vf", "scale=320:-2",
                        "-f", "image2pipe", "-vcodec", "mjpeg", "-",
                    ],
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                )
                if raw:
                    frames.append(Image.open(io.BytesIO(raw)).convert("RGB"))
            except Exception:
                pass

    if len(frames) >= 2:
        canvas = Image.new("RGB", (cell_size, cell_size), (18, 22, 30))
        h = cell_size // len(frames)
        for i, fr in enumerate(frames):
            tile = ImageOps.fit(fr, (cell_size, h), method=Image.Resampling.LANCZOS)
            canvas.paste(tile, (0, i * h))
        return canvas

    if fallback_thumb and fallback_thumb.is_file():
        with Image.open(fallback_thumb) as im:
            return ImageOps.fit(im.convert("RGB"), (cell_size, cell_size), method=Image.Resampling.LANCZOS)
    return None


def load_cell_image(cfg: dict, item: dict, cell_size: int = 384) -> tuple[Image.Image | None, int | None]:
    root = Path(cfg["nas_picture_root"])
    src = root / item["rel_path"]
    if not src.is_file():
        return None, None
    dst = common.thumb_path(cfg["thumbs_dir"], item["rel_path"], item["size"], item["mtime_ns"], "s")
    common.ensure_thumb(src, item["media_type"], dst, "s")

    if item["media_type"] == "video":
        im = make_video_strip(src, dst if dst.is_file() else None, cell_size=cell_size)
        return im, (compute_dhash(im) if im else None)

    if not dst.is_file():
        return None, None
    with Image.open(dst) as raw:
        im = raw.convert("RGB")
        dh = compute_dhash(im)
        fitted = ImageOps.contain(im, (cell_size, cell_size), method=Image.Resampling.LANCZOS)
        canvas = Image.new("RGB", (cell_size, cell_size), (16, 20, 28))
        x = (cell_size - fitted.width) // 2
        y = (cell_size - fitted.height) // 2
        canvas.paste(fitted, (x, y))
        return canvas, dh


def assign_burst_labels(items: list[dict], dhashes: list[int | None]) -> list[str]:
    n = len(items)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(n):
        if dhashes[i] is None:
            continue
        ti = items[i]["mtime_ns"] / 1e9
        for j in range(i + 1, n):
            if dhashes[j] is None:
                continue
            if items[i]["source_dir"] != items[j]["source_dir"]:
                continue
            tj = items[j]["mtime_ns"] / 1e9
            if abs(ti - tj) <= 45 and hamming(dhashes[i], dhashes[j]) <= 10:
                union(i, j)

    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)

    labels = [""] * n
    gidx = 0
    for members in groups.values():
        if len(members) >= 2:
            gname = chr(ord("A") + (gidx % 26))
            gidx += 1
            for m in members:
                labels[m] = f"G{gname}"
    return labels


def build_contact_sheet(cells: list[Image.Image], items: list[dict], burst_labels: list[str], cell_size: int = 384) -> bytes:
    n = len(cells)
    cols = min(3, n)
    rows = math.ceil(n / cols)
    pad = 4
    w = cols * cell_size + (cols + 1) * pad
    h = rows * cell_size + (rows + 1) * pad
    sheet = Image.new("RGB", (w, h), (10, 12, 18))
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 22)
    except Exception:
        font = ImageFont.load_default()

    for idx, cell in enumerate(cells):
        r, c = divmod(idx, cols)
        x0 = pad + c * (cell_size + pad)
        y0 = pad + r * (cell_size + pad)
        sheet.paste(cell, (x0, y0))

        badge = f"#{idx + 1}"
        if items[idx]["media_type"] == "video":
            badge += " VID"
        if burst_labels[idx]:
            badge += f" {burst_labels[idx]}"
        bbox = draw.textbbox((0, 0), badge, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.rectangle([x0 + 6, y0 + 6, x0 + tw + 20, y0 + th + 16], fill=(15, 23, 42))
        draw.text((x0 + 13, y0 + 10), badge, fill=(250, 204, 21), font=font)

    buf = io.BytesIO()
    sheet.save(buf, format="JPEG", quality=82, optimize=True)
    return buf.getvalue()


def build_endpoint_url(acfg: dict) -> tuple[str, dict]:
    ep = acfg["endpoint"].strip().rstrip("/")
    api_key = acfg["api_key"].strip()
    deployment = (acfg.get("deployment") or "gpt-4.1-nano").strip()
    api_version = (acfg.get("api_version") or "2024-10-21").strip()
    provider = (acfg.get("provider") or "azure_openai").strip().lower()

    is_azure = (
        provider == "azure_openai"
        or "openai.azure.com" in ep
        or "services.ai.azure.com" in ep
    )
    if is_azure:
        if "/chat/completions" in ep:
            url = ep
            if "api-version=" not in url:
                sep = "&" if "?" in url else "?"
                url = f"{url}{sep}api-version={urllib.parse.quote(api_version)}"
        elif "/openai/deployments/" in ep:
            url = f"{ep}/chat/completions?api-version={urllib.parse.quote(api_version)}"
        else:
            url = f"{ep}/openai/deployments/{urllib.parse.quote(deployment)}/chat/completions?api-version={urllib.parse.quote(api_version)}"
        headers = {
            "Content-Type": "application/json",
            "api-key": api_key,
        }
    else:
        url = ep if ep.endswith("/chat/completions") else f"{ep}/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
    return url, headers


def call_vlm(acfg: dict, jpeg_bytes: bytes, items: list[dict], burst_labels: list[str]) -> tuple[list[dict], dict]:
    url, headers = build_endpoint_url(acfg)
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    meta_lines = []
    for i, it in enumerate(items, 1):
        g = f" 连拍组={burst_labels[i-1]}" if burst_labels[i - 1] else ""
        t = "视频三帧拼接" if it["media_type"] == "video" else "照片"
        meta_lines.append(f"#{i}: {t} ({it['source_dir']}){g}")

    system_prompt = (
        "你是严格的个人摄影挑片助手。用户发来一张带编号(#1~#N)的宫格拼图，"
        "请逐一评估每格的画质与保留价值，返回严格 JSON 对象："
        '{"items":[{"idx":1,"score":7.5,"verdict":"keep","reason":"构图清晰主体突出"}]}。'
        "规则：\n"
        "1. score 范围 1.0~10.0（保留1位小数）。\n"
        "2. verdict 只能是 keep 或 reject。\n"
        "3. 以下情况判 reject：明显虚焦/手抖模糊、误拍(地面/口袋/纯黑/全糊)、严重过曝或死黑看不清主体、人物闭眼/表情崩坏；"
        "若标有相同连拍组(如 GA)，只保留该组最清晰构图最好的一张为 keep，其余较差重复项判 reject 并写明“连拍重复非最佳”。\n"
        "4. 普通日常记录、清晰风景/美食/人像/Vlog 即使构图一般也应判 keep，宁可保守不要误杀珍贵回忆。\n"
        "5. reason 用简短中文，不超过16字。必须覆盖从 1 到 N 的每一个 idx。"
    )
    user_text = f"请评估拼图中的 {len(items)} 项：\n" + "\n".join(meta_lines)

    payload = {
        "model": acfg.get("deployment") or "gpt-4.1-nano",
        "temperature": 0.1,
        "max_tokens": 1200,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_text},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:image/jpeg;base64,{b64}",
                            "detail": "high",
                        },
                    },
                ],
            },
        ],
    }

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    timeout = int(acfg.get("timeout_seconds", 60))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_txt = e.read().decode("utf-8", "ignore")[:400]
        raise RuntimeError(f"HTTP {e.code}: {err_txt}") from e

    content = body["choices"][0]["message"]["content"]
    parsed = json.loads(content)
    usage = body.get("usage") or {}
    return parsed.get("items") or [], usage


def is_content_policy_error(exc: Exception) -> bool:
    s = str(exc).lower()
    return (
        "content_policy_violation" in s
        or "content_filter" in s
        or "content management policy" in s
        or "content safety system" in s
    )


def run_analysis(source_dir: str = "ALL", limit: int | None = None, reanalyze: bool = False, paths: list[str] | None = None) -> dict:
    cfg = common.load_config()
    acfg = load_ai_config()
    if not is_ai_configured(acfg):
        msg = "AI 未配置：请在 /etc/mi6-photo-sync/ai.json 填写 Azure OpenAI 的 endpoint 和 api_key"
        write_live({"running": False, "done": 0, "total": 0, "last_error": msg})
        return {"ok": False, "error": msg}

    Path(AI_LOCK_PATH).parent.mkdir(parents=True, exist_ok=True)
    lock_f = open(AI_LOCK_PATH, "w")
    try:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_f.close()
        return {"ok": False, "error": "AI 分析已在运行中"}

    batch_size = max(1, min(9, int(acfg.get("batch_size", 9))))
    max_items = int(limit if limit is not None else acfg.get("max_items_per_run", 0))
    keep_threshold = float(acfg.get("keep_threshold", 6.0))

    live = {
        "running": True,
        "started_at": int(time.time()),
        "finished_at": None,
        "done": 0,
        "total": 0,
        "keep": 0,
        "reject": 0,
        "skipped": 0,
        "errors": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "last_error": "",
    }
    write_live(live)

    try:
        conn = common.open_db(cfg["state_db"])
        try:
            if paths:
                uniq_paths = list(dict.fromkeys(paths))
                placeholders = ",".join("?" for _ in uniq_paths)
                rows = conn.execute(
                    f"""
                    SELECT rel_path, source_dir, media_type, size, mtime_ns
                    FROM media_items
                    WHERE rel_path IN ({placeholders})
                    ORDER BY mtime_ns DESC
                    """,
                    uniq_paths,
                ).fetchall()
            else:
                where = ["review_status = 'raw'"]
                params: list = []
                if not reanalyze:
                    where.append("ai_verdict IS NULL")
                if source_dir and source_dir != "ALL":
                    where.append("source_dir = ?")
                    params.append(source_dir)
                lim_sql = "LIMIT ?" if max_items > 0 else ""
                if max_items > 0:
                    params.append(max_items)
                rows = conn.execute(
                    f"""
                    SELECT rel_path, source_dir, media_type, size, mtime_ns
                    FROM media_items
                    WHERE {' AND '.join(where)}
                    ORDER BY mtime_ns DESC
                    {lim_sql}
                    """,
                    params,
                ).fetchall()

            candidates = [
                {
                    "rel_path": r[0],
                    "source_dir": r[1],
                    "media_type": r[2],
                    "size": r[3],
                    "mtime_ns": r[4],
                }
                for r in rows
            ]
            live["total"] = len(candidates)
            write_live(live)

            for start in range(0, len(candidates), batch_size):
                chunk = candidates[start : start + batch_size]
                cells, valid_items, dhashes = [], [], []
                for it in chunk:
                    im, dh = load_cell_image(cfg, it)
                    if im is not None:
                        cells.append(im)
                        valid_items.append(it)
                        dhashes.append(dh)
                if not valid_items:
                    live["done"] += len(chunk)
                    write_live(live)
                    continue

                def process_subbatch(sub_cells, sub_items, sub_dhashes):
                    sub_burst = assign_burst_labels(sub_items, sub_dhashes)
                    sub_jpeg = build_contact_sheet(sub_cells, sub_items, sub_burst)
                    try:
                        results, usage = call_vlm(acfg, sub_jpeg, sub_items, sub_burst)
                        live["tokens_in"] += int(usage.get("prompt_tokens") or 0)
                        live["tokens_out"] += int(usage.get("completion_tokens") or 0)
                        by_idx = {}
                        for r in results:
                            try:
                                by_idx[int(r["idx"])] = r
                            except Exception:
                                pass

                        now_ts = int(time.time())
                        for i, it in enumerate(sub_items, 1):
                            r = by_idx.get(i)
                            if not r:
                                continue
                            try:
                                score = round(max(1.0, min(10.0, float(r.get("score", 6.0)))), 1)
                            except Exception:
                                score = 6.0
                            verdict = str(r.get("verdict", "")).strip().lower()
                            if verdict not in ("keep", "reject"):
                                verdict = "keep" if score >= keep_threshold else "reject"
                            reason = str(r.get("reason", "")).strip()[:40]
                            conn.execute(
                                "UPDATE media_items SET ai_verdict=?, ai_score=?, ai_reason=?, updated_at=? WHERE rel_path=?",
                                (verdict, score, reason, now_ts, it["rel_path"]),
                            )
                            if verdict == "keep":
                                live["keep"] += 1
                            else:
                                live["reject"] += 1
                        conn.commit()
                    except Exception as e:
                        if is_content_policy_error(e):
                            if len(sub_items) > 1:
                                mid = len(sub_items) // 2
                                process_subbatch(sub_cells[:mid], sub_items[:mid], sub_dhashes[:mid])
                                process_subbatch(sub_cells[mid:], sub_items[mid:], sub_dhashes[mid:])
                                return
                            now_ts = int(time.time())
                            conn.execute(
                                "UPDATE media_items SET ai_verdict=?, ai_score=NULL, ai_reason=?, updated_at=? WHERE rel_path=?",
                                ("skipped", "内容安全策略拦截，已跳过", now_ts, sub_items[0]["rel_path"]),
                            )
                            conn.commit()
                            live["skipped"] += 1
                            return
                        live["errors"] += 1
                        live["last_error"] = str(e)[:300]

                process_subbatch(cells, valid_items, dhashes)

                live["done"] += len(chunk)
                write_live(live)
        finally:
            conn.close()
    finally:
        live["running"] = False
        live["finished_at"] = int(time.time())
        write_live(live)
        try:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
            lock_f.close()
        except Exception:
            pass

    return {"ok": live["errors"] == 0, **live}


def main():
    p = argparse.ArgumentParser(description="Analyze unreviewed media items with Azure OpenAI / VLM")
    p.add_argument("--dir", default="ALL", help="Source dir filter (ALL, Pocket4P, iOS, Action, Drone)")
    p.add_argument("--limit", type=int, default=0, help="Max items to analyze in this run (0 = all)")
    p.add_argument("--reanalyze", action="store_true", help="Re-analyze already scored raw items")
    p.add_argument("--paths-file", default=None, help="JSON file containing explicit rel_path list")
    args = p.parse_args()
    explicit_paths = None
    if args.paths_file and os.path.exists(args.paths_file):
        try:
            with open(args.paths_file, "r", encoding="utf-8") as pf:
                explicit_paths = json.load(pf)
        finally:
            try:
                os.unlink(args.paths_file)
            except OSError:
                pass
    res = run_analysis(source_dir=args.dir, limit=args.limit, reanalyze=args.reanalyze, paths=explicit_paths)
    print(json.dumps(res, ensure_ascii=False))


if __name__ == "__main__":
    main()
