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

import requests
from flask import Flask, request, jsonify, render_template, Response
from PIL import Image

app = Flask(__name__, template_folder="../templates")

# ============================================================
#  QUAN TRỌNG: Vercel gọi file này qua path /api/index
#  → PATH_INFO có thể là "/api/index/api/search"
#  → hoặc "/api/index" (khi user gọi /api/search thì Vercel
#    rewrite nội bộ, nhưng với cấu hình auto-route thì KHÔNG).
#  → Ta chuẩn hóa path: bỏ prefix /api/index để Flask match.
# ============================================================
@app.before_request
def _normalize_path():
    p = request.path or "/"
    # Nếu path bắt đầu bằng /api/index → strip
    for prefix in ("/api/index", "/api/index.py"):
        if p == prefix or p.startswith(prefix + "/"):
            rest = p[len(prefix):]
            if not rest:
                rest = "/"
            request.environ["PATH_INFO"] = rest
            return


SECRET = os.environ.get("STATE_SECRET",
                        "esp32-yt-tft-secret-key-2024").encode()

WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
          "AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/131.0.0.0 Safari/537.36")

CLIENTS = [
    {
        "name": "WEB",
        "id": 1,
        "ver": "2.20241120.01.00",
        "ua": WEB_UA,
        "extra": {},
        "need_visitor": False,
    },
    {
        "name": "WEB_EMBEDDED_PLAYER",
        "id": 56,
        "ver": "1.20241120.01.00",
        "ua": WEB_UA,
        "extra": {"clientScreen": "EMBED"},
        "need_visitor": True,
    },
    {
        "name": "TVHTML5_SIMPLY_EMBEDDED_PLAYER",
        "id": 85,
        "ver": "2.0",
        "ua": ("Mozilla/5.0 (SMART-TV; Linux; Tizen 6.0) "
               "AppleWebKit/537.36 (KHTML, like Gecko) "
               "SamsungBrowser/76.0 TV Safari/537.36"),
        "extra": {"clientScreen": "EMBED"},
        "need_visitor": False,
    },
    {
        "name": "ANDROID",
        "id": 3,
        "ver": "19.29.37",
        "ua": ("com.google.android.youtube/19.29.37 (Linux; U; "
               "Android 12) gzip"),
        "extra": {
            "androidSdkVersion": 32,
            "osName": "Android",
            "osVersion": "12",
        },
        "need_visitor": False,
    },
    {
        "name": "IOS",
        "id": 5,
        "ver": "19.29.1",
        "ua": ("com.google.ios.youtube/19.29.1 (iPhone16,2; "
               "U; CPU iOS 17_5_1 like Mac OS X;)"),
        "extra": {
            "deviceMake": "Apple",
            "deviceModel": "iPhone16,2",
            "osName": "iPhone",
            "osVersion": "17.5.1.21F90",
        },
        "need_visitor": False,
    },
]


# ---------- State token ----------
def make_state(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode()
    sig = hmac.new(SECRET, raw, hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(sig + raw).decode().rstrip("=")


def read_state(token: str) -> dict:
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


# ---------- Web context ----------
_ctx_cache = {"value": None, "ts": 0}


def get_web_context(session: requests.Session) -> dict:
    now = time.time()
    if _ctx_cache["value"] and now - _ctx_cache["ts"] < 1800:
        return _ctx_cache["value"]
    ctx = {
        "visitorData": "",
        "apiKey": "AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8",
        "clientVersion": "2.20241120.01.00",
    }
    try:
        r = session.get("https://www.youtube.com/",
                        timeout=10,
                        headers={"User-Agent": WEB_UA,
                                 "Accept-Language": "en-US,en;q=0.9"})
        m = re.search(r'"visitorData":"([^"]+)"', r.text)
        if m:
            ctx["visitorData"] = m.group(1)
        m = re.search(r'"INNERTUBE_API_KEY":"([^"]+)"', r.text)
        if m:
            ctx["apiKey"] = m.group(1)
        m = re.search(r'"INNERTUBE_CLIENT_VERSION":"([^"]+)"', r.text)
        if m:
            ctx["clientVersion"] = m.group(1)
        _ctx_cache["value"] = ctx
        _ctx_cache["ts"] = now
    except Exception:
        pass
    return ctx


# ---------- InnerTube player ----------
def call_player(video_id: str, client: dict, ctx: dict,
                session: requests.Session) -> dict | None:
    client_ctx = {
        "clientName": client["name"],
        "clientVersion": client["ver"],
        "hl": "en",
        "gl": "US",
        "utcOffsetMinutes": 0,
    }
    client_ctx.update(client["extra"])
    if client["need_visitor"] and ctx.get("visitorData"):
        client_ctx["visitorData"] = ctx["visitorData"]

    body = {
        "context": {
            "client": client_ctx,
            "user": {"lockedSafetyMode": False},
            "request": {"useSsl": True},
        },
        "videoId": video_id,
        "contentCheckOk": True,
        "racyCheckOk": True,
    }

    headers = {
        "Content-Type": "application/json",
        "User-Agent": client["ua"],
        "X-YouTube-Client-Name": str(client["id"]),
        "X-YouTube-Client-Version": client["ver"],
        "Origin": "https://www.youtube.com",
        "Referer": "https://www.youtube.com/",
        "Accept-Language": "en-US,en;q=0.9",
        "X-Goog-Api-Format-Version": "2",
    }
    if client["need_visitor"] and ctx.get("visitorData"):
        headers["X-Goog-Visitor-Id"] = ctx["visitorData"]

    url = ("https://www.youtube.com/youtubei/v1/player"
           f"?key={ctx['apiKey']}&prettyPrint=false")
    try:
        r = session.post(url, json=body, headers=headers, timeout=20)
        if r.status_code != 200:
            app.logger.warning("client %s -> HTTP %s: %s",
                               client["name"], r.status_code,
                               r.text[:200])
            return None
        return r.json()
    except Exception as e:
        app.logger.warning("client %s exception: %s", client["name"], e)
        return None


def get_player_any(video_id: str, session: requests.Session) -> dict | None:
    ctx = get_web_context(session)
    for client in CLIENTS:
        pj = call_player(video_id, client, ctx, session)
        if not pj:
            continue
        status = (pj.get("playabilityStatus") or {}).get("status")
        if status == "OK":
            app.logger.info("client %s OK for %s",
                            client["name"], video_id)
            return pj
        reason = (pj.get("playabilityStatus") or {}).get("reason", status)
        app.logger.warning("client %s -> status=%s reason=%s",
                           client["name"], status, reason)
    return None


# ---------- Extract ----------
def extract_stream_url(player_json: dict) -> str | None:
    streaming = player_json.get("streamingData") or {}
    formats = (streaming.get("formats") or []) + \
              (streaming.get("adaptiveFormats") or [])
    if not formats:
        return None
    priority = [18, 22, 160, 133, 134, 135]
    by_itag = {}
    for f in formats:
        try:
            by_itag[int(f.get("itag", 0))] = f
        except Exception:
            pass
    for it in priority:
        f = by_itag.get(it)
        if f and f.get("url"):
            return f["url"]
    mp4 = [f for f in formats
           if "video/mp4" in (f.get("mimeType") or "") and f.get("url")]
    if mp4:
        mp4.sort(key=lambda f: int(f.get("height") or 999))
        return mp4[0]["url"]
    for f in formats:
        if f.get("url"):
            return f["url"]
    return None


def extract_storyboards(player_json: dict) -> list[dict]:
    try:
        spec = (player_json.get("storyboards") or {}) \
            .get("playerStoryboardSpecRenderer", {}).get("spec")
        if not spec:
            return []
        parts = spec.split("|")
        base = parts[0]
        levels = []
        for i, part in enumerate(parts[1:]):
            if not part:
                continue
            fields = part.split("#")
            if len(fields) < 8:
                continue
            try:
                levels.append({
                    "level": i,
                    "w": int(fields[0]),
                    "h": int(fields[1]),
                    "count": int(fields[2]),
                    "cols": int(fields[3]),
                    "rows": int(fields[4]),
                    "interval": int(fields[5]),
                    "name": fields[6],
                    "sig": fields[7],
                    "base": base,
                })
            except Exception:
                continue
        return levels
    except Exception:
        return []


def storyboard_extract_frame(level: dict, t_seconds: float) -> bytes | None:
    try:
        interval = level["interval"] / 1000.0
        idx = int(t_seconds // interval) if interval > 0 else 0
        idx = max(0, min(idx, level["count"] - 1))
        cols, rows = level["cols"], level["rows"]
        per_sheet = cols * rows
        cell = idx % per_sheet
        row = cell // cols
        col = cell % cols

        url = (level["base"]
               .replace("$L", str(level["level"]))
               .replace("$N", str(idx // per_sheet)))
        if level["sig"]:
            url = f"{url}?sqp={requests.utils.quote(level['sig'])}"

        r = requests.get(url, timeout=10, headers={"User-Agent": WEB_UA})
        r.raise_for_status()
        img = Image.open(io.BytesIO(r.content)).convert("RGB")
        left = col * level["w"]
        top = row * level["h"]
        crop = img.crop((left, top,
                         left + level["w"], top + level["h"]))
        crop = crop.resize((320, 240), Image.LANCZOS)
        buf = io.BytesIO()
        crop.save(buf, format="JPEG", quality=72, optimize=True)
        return buf.getvalue()
    except Exception as e:
        app.logger.warning("storyboard error: %s", e)
        return None


# ---------- FFmpeg ----------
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
        except Exception as e:
            app.logger.warning("ffmpeg error: %s", e)
    return None


# ---------- Routes ----------
def get_video_id(text: str) -> str | None:
    text = text.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", text):
        return text
    m = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/)"
                  r"([A-Za-z0-9_-]{11})", text)
    return m.group(1) if m else None


@app.route("/")
@app.route("/index.html")
def index():
    return render_template("index.html")


@app.route("/_health")
@app.route("/api/_health")
def health():
    return jsonify({"ok": True, "msg": "Flask reachable",
                    "path": request.path,
                    "original": request.environ.get(
                        "PATH_INFO", "")})


@app.route("/api/search")
@app.route("/search")  # alias khi bị strip /api
def api_search():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"ok": False, "error": "Thiếu q"}), 400

    video_id = get_video_id(q)
    if not video_id:
        try:
            s = requests.Session()
            s.headers.update({"User-Agent": WEB_UA,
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
                            "error": f"Search lỗi: {e}"}), 500

    s = requests.Session()
    s.headers.update({"User-Agent": WEB_UA,
                      "Accept-Language": "en-US,en;q=0.9"})

    pj = get_player_any(video_id, s)
    if pj is None:
        return jsonify({
            "ok": False,
            "error": ("YouTube từ chối mọi client (WEB, WEB_EMBEDDED, "
                      "TVHTML5, ANDROID, IOS). IP Vercel có thể đang bị "
                      "chặn, thử lại sau 1–2 phút."),
            "video_id": video_id,
        }), 502

    details = pj.get("videoDetails") or {}
    title = details.get("title", "Unknown")
    length = int(details.get("lengthSeconds") or 0)

    stream_url = extract_stream_url(pj)
    sb_levels = extract_storyboards(pj)

    if not stream_url and not sb_levels:
        return jsonify({
            "ok": False,
            "error": "Không có stream URL lẫn storyboard.",
            "video_id": video_id,
        }), 502

    sb_info = None
    if sb_levels:
        best = min(sb_levels,
                   key=lambda L: abs(L["w"] - 320) + abs(L["h"] - 240))
        sb_info = {
            "level": best["level"],
            "levels": [{k: L[k] for k in
                        ("level", "w", "h", "count", "cols", "rows",
                         "interval", "name", "sig", "base")}
                       for L in sb_levels],
        }

    token = make_state({
        "v": video_id, "t": title, "d": length,
        "s": stream_url or "", "sb": sb_info,
        "ts": int(time.time()),
    })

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
@app.route("/frame")
def api_frame():
    token = request.args.get("state", "")
    try:
        t_sec = max(0.0, float(request.args.get("t", "0")))
    except ValueError:
        t_sec = 0.0

    payload = read_state(token)
    if not payload:
        return jsonify({"ok": False, "error": "State không hợp lệ"}), 400

    stream_url = payload.get("s") or ""
    sb_info = payload.get("sb")
    img_bytes = None
    source = ""

    if sb_info and sb_info.get("levels"):
        lvls = sb_info["levels"]
        target = next((L for L in lvls
                       if L["level"] == sb_info.get("level")), lvls[0])
        img_bytes = storyboard_extract_frame(target, t_sec)
        if img_bytes:
            source = "storyboard"

    if img_bytes is None and stream_url:
        img_bytes = ffmpeg_extract_frame(stream_url, t_sec, quality=12)
        if img_bytes:
            source = "stream"

    if img_bytes is None:
        return jsonify({"ok": False,
                        "error": "Không tạo được frame"}), 502

    resp = Response(img_bytes, mimetype="image/jpeg")
    resp.headers["X-Frame-Source"] = source
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ---------- Debug ----------
@app.route("/_routes")
def _routes():
    return jsonify({
        "rules": [
            {"rule": r.rule, "endpoint": r.endpoint,
             "methods": sorted(r.methods)}
            for r in app.url_map.iter_rules()
        ],
        "request_path": request.path,
        "request_environ_path": request.environ.get("PATH_INFO"),
    })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=3000, debug=True)
