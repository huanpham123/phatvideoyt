# api/index.py
import os
import io
import re
import json
import time
import base64
import hashlib
import hmac
import subprocess
import tempfile
from urllib.parse import quote, urlparse, parse_qs

import requests
from flask import Flask, request, jsonify, render_template, Response, send_file
from PIL import Image

app = Flask(__name__, template_folder="../templates")

# ---------- CẤU HÌNH ----------
SECRET = os.environ.get("STATE_SECRET", "esp32-yt-tft-secret-key-2024").encode()
CACHE_TTL = 300  # giây - storyboard cache trong /tmp

# User agent giả lập client di động để tránh bị chặn
UA_ANDROID = ("com.google.android.apps.youtube.vr.oculus/1.62.27 "
              "(Linux; U; Android 12; en_US) gzip")
UA_IOS = ("com.google.ios.youtube/19.29.1 (iPhone16,2; U; CPU iOS 17_5_1 "
          "like Mac OS X;)")

INNERTUBE_ANDROID_VR = {
    "clientName": "ANDROID_VR",
    "clientVersion": "1.62.27",
    "deviceMake": "Oculus",
    "deviceModel": "Quest 3",
    "androidSdkVersion": 32,
    "osName": "Android",
    "osVersion": "12",
    "hl": "en",
    "gl": "US",
    "userAgent": UA_ANDROID,
    "utcOffsetMinutes": 0,
}

INNERTUBE_IOS = {
    "clientName": "IOS",
    "clientVersion": "19.29.1",
    "deviceMake": "Apple",
    "deviceModel": "iPhone16,2",
    "osName": "iPhone",
    "osVersion": "17.5.1.21F90",
    "hl": "en",
    "gl": "US",
    "userAgent": UA_IOS,
    "utcOffsetMinutes": 0,
}


# ---------- STATE TOKEN (stateless) ----------
def make_state(payload: dict) -> str:
    """Mã hóa payload thành token base64 có chữ ký HMAC."""
    raw = json.dumps(payload, separators=(",", ":")).encode()
    sig = hmac.new(SECRET, raw, hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(sig + raw).decode().rstrip("=")


def read_state(token: str) -> dict:
    """Giải mã token state, trả {} nếu sai."""
    try:
        pad = "=" * (-len(token) % 4)
        data = base64.urlsafe_b64decode(token + pad)
        sig, raw = data[:16], data[16:]
        expect = hmac.new(SECRET, raw, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(sig, expect):
            return {}
        return json.loads(raw.decode())
    except Exception:
        return {}


# ---------- LẤY visitorData ----------
_visitor_cache = {"value": None, "ts": 0}


def get_visitor_data(session: requests.Session) -> str:
    now = time.time()
    if _visitor_cache["value"] and now - _visitor_cache["ts"] < 3600:
        return _visitor_cache["value"]
    try:
        r = session.get("https://www.youtube.com/", timeout=10,
                        headers={"User-Agent": UA_IOS,
                                 "Accept-Language": "en-US,en;q=0.9"})
        m = re.search(r'"visitorData":"([^"]+)"', r.text)
        if m:
            _visitor_cache["value"] = m.group(1)
            _visitor_cache["ts"] = now
            return m.group(1)
    except Exception:
        pass
    return ""


# ---------- INNERTUBE PLAYER ----------
def call_innertube_player(video_id: str, client_cfg: dict,
                          session: requests.Session) -> dict:
    visitor = get_visitor_data(session)
    body = {
        "context": {
            "client": {**client_cfg, "visitorData": visitor},
            "user": {"lockedSafetyMode": False},
            "request": {"useSsl": True},
        },
        "videoId": video_id,
        "contentCheckOk": True,
        "racyCheckOk": True,
    }
    url = ("https://www.youtube.com/youtubei/v1/player"
           "?prettyPrint=false")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": client_cfg["userAgent"],
        "X-YouTube-Client-Name": "28" if client_cfg["clientName"] == "IOS" else "65",
        "X-YouTube-Client-Version": client_cfg["clientVersion"],
        "Origin": "https://www.youtube.com",
        "Referer": "https://www.youtube.com/",
    }
    r = session.post(url, json=body, headers=headers, timeout=20)
    r.raise_for_status()
    return r.json()


def extract_stream_url(player_json: dict, prefer_mp4=True) -> str | None:
    """Chọn URL stream MP4 itag 18 (360p) hoặc 160/133 (144p/240p)."""
    try:
        streaming = player_json.get("streamingData") or {}
        formats = (streaming.get("formats") or []) + \
                  (streaming.get("adaptiveFormats") or [])
        if not formats:
            return None

        # Ưu tiên itag 18 (MP4 360p có audio) → 160/133 (video only)
        priority = [18, 160, 133, 134, 135]
        by_itag = {int(f.get("itag", 0)): f for f in formats}
        for it in priority:
            f = by_itag.get(it)
            if f and f.get("url"):
                return f["url"]

        # Nếu chỉ có adaptive: chọn cái có mimeType video/mp4 thấp nhất
        if prefer_mp4:
            mp4_video = [
                f for f in formats
                if "video/mp4" in (f.get("mimeType") or "")
                and f.get("url")
            ]
            if mp4_video:
                mp4_video.sort(
                    key=lambda f: int(f.get("height") or 999))
                return mp4_video[0]["url"]

        # Cuối cùng: bất kỳ cái nào có URL
        for f in formats:
            if f.get("url"):
                return f["url"]
    except Exception:
        pass
    return None


def extract_storyboards(player_json: dict) -> dict | None:
    """Trả về dict storyboard spec nếu có."""
    try:
        sb = (player_json.get("storyboards") or {})
        spec = sb.get("playerStoryboardSpecRenderer", {}).get("spec")
        if not spec:
            return None
        return {"spec": spec}
    except Exception:
        return None


def parse_storyboard_spec(spec: str) -> list[dict]:
    """
    Format spec:
    https://i.ytimg.com/sb/VIDEOID/storyboard3_L$L/$N.jpg?sqp=...
    |width#height#count#cols#rows#interval_ms#...|name#...
    """
    try:
        parts = spec.split("|")
        base = parts[0]
        levels = []
        for lvl_idx, part in enumerate(parts[1:]):
            if not part:
                continue
            fields = part.split("#")
            if len(fields) < 8:
                continue
            w = int(fields[0])
            h = int(fields[1])
            count = int(fields[2])
            cols = int(fields[3])
            rows = int(fields[4])
            interval = int(fields[5])  # ms
            name = fields[6]
            sig = fields[7] if len(fields) > 7 else ""

            # Một số spec chia signature theo từng level:
            # base đã có $L$N, chỉ cần sig append
            if sig:
                tpl = f"{base}?sqp={quote(sig)}"
            else:
                tpl = base
            levels.append({
                "w": w, "h": h, "count": count,
                "cols": cols, "rows": rows,
                "interval": interval,
                "name": name, "url_tpl": tpl,
            })
        return levels
    except Exception:
        return []


def storyboard_url(level: dict, index: int) -> str:
    """
    url_tpl có dạng:
    https://i.ytimg.com/sb/ID/storyboard3_L$L/$N.jpg?sqp=...
    $L = level index, $N = sheet index (0-based)
    """
    sheet = index // (level["cols"] * level["rows"])
    return (level["url_tpl"]
            .replace("$L", str(level.get("level", 0)))
            .replace("$N", str(sheet)))


# ---------- FFmpeg helpers ----------
_ffmpeg_bin = None


def ffmpeg_path() -> str:
    global _ffmpeg_bin
    if _ffmpeg_bin:
        return _ffmpeg_bin
    try:
        import imageio_ffmpeg
        _ffmpeg_bin = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        _ffmpeg_bin = "ffmpeg"
    return _ffmpeg_bin


def ffmpeg_extract_frame(stream_url: str, t: float,
                         quality: int = 12) -> bytes | None:
    """
    Trích 1 frame JPEG 320x240 từ stream_url tại thời điểm t.
    Dùng fast-seek (-ss trước -i) + scale + q:v để nhẹ (<15KB).
    """
    ff = ffmpeg_path()
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "f.jpg")
        cmd = [
            ff, "-hide_banner", "-loglevel", "error",
            "-ss", f"{t:.3f}",
            "-i", stream_url,
            "-frames:v", "1",
            "-vf", "scale=320:240:force_original_aspect_ratio=decrease,"
                   "pad=320:240:(ow-iw)/2:(oh-ih)/2:color=black",
            "-q:v", str(quality),
            "-f", "image2", "-y", out,
        ]
        try:
            subprocess.run(cmd, timeout=20, stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE, check=True)
            if os.path.exists(out) and os.path.getsize(out) > 0:
                with open(out, "rb") as f:
                    return f.read()
        except Exception:
            pass
    return None


def storyboard_extract_frame(level: dict, t_seconds: float) -> bytes | None:
    """
    Lấy ô ảnh từ lưới storyboard theo thời gian t.
    """
    try:
        interval = level["interval"] / 1000.0
        idx = int(t_seconds // interval) if interval > 0 else 0
        idx = max(0, min(idx, level["count"] - 1))
        cols, rows = level["cols"], level["rows"]
        per_sheet = cols * rows
        sheet_idx = idx // per_sheet
        cell = idx % per_sheet
        row = cell // cols
        col = cell % cols

        url = storyboard_url({**level, "level": level.get("level", 0)},
                             idx)
        r = requests.get(url, timeout=10,
                         headers={"User-Agent": UA_IOS})
        r.raise_for_status()
        img = Image.open(io.BytesIO(r.content)).convert("RGB")

        cw = level["w"]
        ch = level["h"]
        left = col * cw
        top = row * ch
        crop = img.crop((left, top, left + cw, top + ch))
        crop = crop.resize((320, 240), Image.LANCZOS)

        buf = io.BytesIO()
        crop.save(buf, format="JPEG", quality=70, optimize=True)
        return buf.getvalue()
    except Exception:
        return None


# ---------- API ----------
def get_video_id(text: str) -> str | None:
    text = text.strip()
    if not text:
        return None
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", text):
        return text
    m = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/)"
                  r"([A-Za-z0-9_-]{11})", text)
    if m:
        return m.group(1)
    return None


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/search")
def api_search():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"ok": False, "error": "Thiếu tham số q"}), 400

    video_id = get_video_id(q)
    if not video_id:
        # Nếu là tên video → tìm qua trang watch search
        try:
            s = requests.Session()
            s.headers.update({"User-Agent": UA_IOS,
                              "Accept-Language": "en-US,en;q=0.9"})
            r = s.get("https://www.youtube.com/results",
                      params={"search_query": q}, timeout=15)
            m = re.search(r'"videoId":"([A-Za-z0-9_-]{11})"', r.text)
            if not m:
                return jsonify({"ok": False,
                                "error": "Không tìm thấy video"}), 404
            video_id = m.group(1)
        except Exception as e:
            return jsonify({"ok": False,
                            "error": f"Tìm video lỗi: {e}"}), 500

    s = requests.Session()
    s.headers.update({"User-Agent": UA_IOS,
                      "Accept-Language": "en-US,en;q=0.9"})

    player_json = None
    last_err = ""
    for cfg_name, cfg in (("ANDROID_VR", INNERTUBE_ANDROID_VR),
                          ("IOS", INNERTUBE_IOS)):
        try:
            pj = call_innertube_player(video_id, cfg, s)
            status = (pj.get("playabilityStatus") or {}).get("status")
            if status in ("OK", None):
                player_json = pj
                break
            else:
                last_err = (pj.get("playabilityStatus") or {}).get(
                    "reason", status or "unknown")
        except Exception as e:
            last_err = str(e)

    if player_json is None:
        return jsonify({"ok": False,
                        "error": f"YouTube từ chối: {last_err}",
                        "video_id": video_id}), 502

    details = player_json.get("videoDetails") or {}
    title = details.get("title", "Unknown")
    length = int(details.get("lengthSeconds") or 0)

    stream_url = extract_stream_url(player_json)
    sb = extract_storyboards(player_json)
    sb_levels = parse_storyboard_spec(sb["spec"]) if sb else []

    if not stream_url and not sb_levels:
        return jsonify({"ok": False,
                        "error": "Không có stream hoặc storyboard",
                        "video_id": video_id}), 502

    # Chọn level storyboard có độ phân giải gần 320x240 nhất
    sb_info = None
    if sb_levels:
        best = min(sb_levels,
                   key=lambda L: abs(L["w"] - 320) + abs(L["h"] - 240))
        # gán index level cho mỗi level (theo vị trí trong spec)
        for i, L in enumerate(sb_levels):
            L["level"] = i
        sb_info = {"level": best["level"],
                   "levels": [{k: L[k] for k in
                               ("w", "h", "count", "cols", "rows",
                                "interval", "name", "url_tpl",
                                "level")} for L in sb_levels]}

    state_payload = {
        "v": video_id,
        "t": title,
        "d": length,
        "s": stream_url or "",
        "sb": sb_info,
        "ts": int(time.time()),
    }
    token = make_state(state_payload)

    return jsonify({
        "ok": True,
        "video_id": video_id,
        "title": title,
        "duration": length,
        "has_stream": bool(stream_url),
        "has_storyboard": bool(sb_info),
        "state": token,
    })


@app.route("/api/frame")
def api_frame():
    token = request.args.get("state", "")
    t = request.args.get("t", "0")
    try:
        t_sec = max(0.0, float(t))
    except ValueError:
        t_sec = 0.0

    payload = read_state(token)
    if not payload:
        return jsonify({"ok": False,
                        "error": "State không hợp lệ hoặc hết hạn"}), 400

    stream_url = payload.get("s") or ""
    sb_info = payload.get("sb")

    img_bytes = None
    source = ""

    # 1) Ưu tiên stream nếu có
    if stream_url:
        img_bytes = ffmpeg_extract_frame(stream_url, t_sec, quality=12)
        if img_bytes:
            source = "stream"

    # 2) Fallback storyboard
    if img_bytes is None and sb_info and sb_info.get("levels"):
        levels = sb_info["levels"]
        target_lvl = None
        for L in levels:
            if L["level"] == sb_info.get("level"):
                target_lvl = L
                break
        if target_lvl is None:
            target_lvl = levels[0]
        img_bytes = storyboard_extract_frame(target_lvl, t_sec)
        if img_bytes:
            source = "storyboard"

    if img_bytes is None:
        return jsonify({"ok": False,
                        "error": "Không tạo được frame"}), 502

    resp = Response(img_bytes, mimetype="image/jpeg")
    resp.headers["X-Frame-Source"] = source
    resp.headers["Cache-Control"] = "no-store"
    return resp


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=3000, debug=True)
