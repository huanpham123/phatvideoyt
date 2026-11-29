# api/index.py
import os
import io
import re
import json
import time
import base64
import hashlib
import hmac
import traceback
import subprocess
import tempfile
from urllib.parse import quote
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from flask import Flask, request, jsonify, render_template, Response
from PIL import Image

app = Flask(__name__, template_folder="../templates")


# ============ PATH NORMALIZE ============
@app.before_request
def _normalize_path():
    p = request.path or "/"
    for prefix in ("/api/index", "/api/index.py"):
        if p == prefix or p.startswith(prefix + "/"):
            request.environ["PATH_INFO"] = p[len(prefix):] or "/"
            return


@app.errorhandler(Exception)
def _handle_exc(e):
    traceback.print_exc()
    return jsonify({"ok": False,
                    "error": f"{type(e).__name__}: {str(e)[:300]}"}), 500


# ============ CONFIG ============
SECRET = os.environ.get("STATE_SECRET",
                        "esp32-yt-tft-secret-key-2024").encode()

# ⚠️ Cloudflare Worker URL của bạn
WORKER_URL = os.environ.get(
    "WORKER_URL",
    "https://yt-relay.huankk683.workers.dev/?url={}"
)

WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
          "AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/131.0.0.0 Safari/537.36")

INNERTUBE_KEY = "AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8"
CLIENT_VER = "2.20241120.01.00"


# ============ STATE TOKEN ============
def make_state(payload):
    raw = json.dumps(payload, separators=(",", ":")).encode()
    sig = hmac.new(SECRET, raw, hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(sig + raw).decode().rstrip("=")


def read_state(token):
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


# ============ RELAY QUA CLOUDFLARE WORKER ============
def relay_get(url, timeout=8):
    try:
        r = requests.get(WORKER_URL.format(quote(url, safe="")),
                         timeout=timeout,
                         headers={"User-Agent": WEB_UA})
        return r
    except Exception as e:
        app.logger.warning("relay_get err: %s", e)
        return None


def relay_post(url, body, headers, timeout=10):
    try:
        r = requests.post(WORKER_URL.format(quote(url, safe="")),
                          json=body, headers=headers, timeout=timeout)
        return r
    except Exception as e:
        app.logger.warning("relay_post err: %s", e)
        return None


# ============ INNERTUBE PLAYER QUA RELAY ============
def fetch_player_via_relay(vid):
    """Gọi youtubei/v1/player qua Worker. Worker IP không bị chặn."""
    url = (f"https://www.youtube.com/youtubei/v1/player"
           f"?key={INNERTUBE_KEY}&prettyPrint=false")

    clients = [
        {
            "ctx": {"clientName": "WEB", "clientVersion": CLIENT_VER,
                    "hl": "en", "gl": "US"},
            "headers": {"X-YouTube-Client-Name": "1",
                        "X-YouTube-Client-Version": CLIENT_VER},
        },
        {
            "ctx": {"clientName": "ANDROID",
                    "clientVersion": "19.29.37",
                    "androidSdkVersion": 32,
                    "hl": "en", "gl": "US",
                    "osName": "Android", "osVersion": "12"},
            "headers": {"X-YouTube-Client-Name": "3",
                        "X-YouTube-Client-Version": "19.29.37"},
        },
        {
            "ctx": {"clientName": "IOS", "clientVersion": "19.29.1",
                    "deviceMake": "Apple",
                    "deviceModel": "iPhone16,2",
                    "hl": "en", "gl": "US",
                    "osName": "iPhone",
                    "osVersion": "17.5.1.21F90"},
            "headers": {"X-YouTube-Client-Name": "5",
                        "X-YouTube-Client-Version": "19.29.1"},
        },
        {
            "ctx": {"clientName": "WEB_EMBEDDED_PLAYER",
                    "clientVersion": "1.20241120.01.00",
                    "hl": "en", "gl": "US",
                    "clientScreen": "EMBED"},
            "headers": {"X-YouTube-Client-Name": "56",
                        "X-YouTube-Client-Version":
                            "1.20241120.01.00"},
        },
    ]

    for cli in clients:
        body = {
            "context": {
                "client": cli["ctx"],
                "user": {"lockedSafetyMode": False},
                "request": {"useSsl": True},
            },
            "videoId": vid,
            "contentCheckOk": True,
            "racyCheckOk": True,
        }
        headers = {
            "Content-Type": "application/json",
            "User-Agent": WEB_UA,
            "Origin": "https://www.youtube.com",
            "Referer": "https://www.youtube.com/",
            **cli["headers"],
        }
        r = relay_post(url, body, headers)
        if not r or r.status_code != 200:
            app.logger.warning(
                "relay %s HTTP %s",
                cli["ctx"]["clientName"],
                r.status_code if r else "None")
            continue
        try:
            j = r.json()
        except Exception:
            continue
        if j.get("videoDetails"):
            stream = extract_stream_url(j)
            sb = extract_storyboards(j)
            if stream or sb:
                details = j["videoDetails"]
                return {
                    "ok": True,
                    "source": f"relay:{cli['ctx']['clientName']}",
                    "title": details.get("title", "Unknown"),
                    "duration": int(details.get("lengthSeconds") or 0),
                    "stream_url": stream,
                    "storyboards": sb,
                }
        else:
            ps = (j.get("playabilityStatus") or {}).get(
                "status", "unknown")
            app.logger.warning(
                "relay %s player status: %s",
                cli["ctx"]["clientName"], ps)
    return None


def extract_stream_url(pj):
    st = pj.get("streamingData") or {}
    formats = (st.get("formats") or []) + \
              (st.get("adaptiveFormats") or [])
    if not formats:
        return None
    # Ưu tiên itag 18 (360p có audio) → 22 (720p) → thấp nhất
    for it in (18, 22, 160, 133, 134, 135):
        for f in formats:
            try:
                if int(f.get("itag", 0) or 0) == it and f.get("url"):
                    return f["url"]
            except Exception:
                pass
    for f in formats:
        if f.get("url"):
            return f["url"]
    return None


def extract_storyboards(pj):
    try:
        spec = (pj.get("storyboards") or {}) \
            .get("playerStoryboardSpecRenderer", {}).get("spec")
        if not spec:
            return []
        parts = spec.split("|")
        base = parts[0]
        out = []
        for i, part in enumerate(parts[1:]):
            if not part:
                continue
            f = part.split("#")
            if len(f) < 8:
                continue
            try:
                out.append({
                    "level": i, "w": int(f[0]), "h": int(f[1]),
                    "count": int(f[2]), "cols": int(f[3]),
                    "rows": int(f[4]), "interval": int(f[5]),
                    "name": f[6], "sig": f[7], "base": base,
                })
            except Exception:
                continue
        return out
    except Exception:
        return []


# ============ FFMPEG EXTRACT FRAME ============
_ffmpeg_bin = None


def ffmpeg_path():
    global _ffmpeg_bin
    if _ffmpeg_bin:
        return _ffmpeg_bin
    try:
        import imageio_ffmpeg
        _ffmpeg_bin = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        _ffmpeg_bin = "ffmpeg"
    return _ffmpeg_bin


def ffmpeg_extract_frame(stream_url, t, quality=12):
    """Extract 1 frame JPEG 320x240 từ googlevideo.com tại t giây."""
    ff = ffmpeg_path()
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "f.jpg")
        cmd = [
            ff, "-hide_banner", "-loglevel", "error",
            "-ss", f"{t:.2f}",
            "-i", stream_url,
            "-frames:v", "1",
            "-vf", ("scale=320:240:force_original_aspect_ratio=decrease,"
                    "pad=320:240:(ow-iw)/2:(oh-ih)/2:color=black"),
            "-q:v", str(quality),
            "-f", "image2", "-y", out,
        ]
        try:
            subprocess.run(cmd, timeout=18,
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE, check=True)
            if os.path.exists(out) and os.path.getsize(out) > 0:
                with open(out, "rb") as f:
                    return f.read()
        except subprocess.CalledProcessError as e:
            app.logger.warning("ffmpeg err: %s",
                               (e.stderr or b"")[:200])
        except Exception as e:
            app.logger.warning("ffmpeg exc: %s", e)
    return None


# ============ STORYBOARD FRAME ============
def storyboard_extract_frame(level, t_seconds):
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
            url = f"{url}?sqp={quote(level['sig'])}"
        r = requests.get(url, timeout=6, headers={"User-Agent": WEB_UA})
        r.raise_for_status()
        img = Image.open(io.BytesIO(r.content)).convert("RGB")
        left, top = col * level["w"], row * level["h"]
        crop = img.crop((left, top,
                         left + level["w"], top + level["h"]))
        crop = crop.resize((320, 240), Image.LANCZOS)
        buf = io.BytesIO()
        crop.save(buf, format="JPEG", quality=72, optimize=True)
        return buf.getvalue()
    except Exception as e:
        app.logger.warning("storyboard err: %s", e)
        return None


# ============ THUMBNAIL ============
def fetch_thumbnail_multi(vid):
    urls = {
        "0": f"https://i.ytimg.com/vi/{vid}/0.jpg",
        "1": f"https://i.ytimg.com/vi/{vid}/1.jpg",
        "2": f"https://i.ytimg.com/vi/{vid}/2.jpg",
        "3": f"https://i.ytimg.com/vi/{vid}/3.jpg",
        "hq": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
    }
    avail = {}

    def check(item):
        k, u = item
        try:
            r = requests.head(u, timeout=3,
                              headers={"User-Agent": WEB_UA})
            if r.status_code == 200:
                return k, u
        except Exception:
            pass
        return None

    with ThreadPoolExecutor(max_workers=len(urls)) as ex:
        for res in ex.map(check, urls.items()):
            if res:
                avail[res[0]] = res[1]
    return avail or None


def thumbnail_to_frame(url):
    try:
        r = requests.get(url, timeout=6,
                         headers={"User-Agent": WEB_UA})
        r.raise_for_status()
        img = Image.open(io.BytesIO(r.content)).convert("RGB")
        w, h = img.size
        target_ar = 320 / 240
        cur_ar = w / h
        if cur_ar > target_ar:
            new_w = int(h * target_ar)
            left = (w - new_w) // 2
            img = img.crop((left, 0, left + new_w, h))
        else:
            new_h = int(w / target_ar)
            top = (h - new_h) // 2
            img = img.crop((0, top, w, top + new_h))
        img = img.resize((320, 240), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=72, optimize=True)
        return buf.getvalue()
    except Exception:
        return None


# ============ TỔNG HỢP ============
def fetch_video_data(vid):
    # 1) Ưu tiên relay player → stream URL thật
    r = fetch_player_via_relay(vid)
    if r:
        return r

    # 2) Fallback: chỉ có thumbnail
    thumbs = fetch_thumbnail_multi(vid)
    if thumbs:
        return {
            "ok": True, "source": "thumbnail_x5",
            "title": None, "duration": 0,
            "stream_url": None, "storyboards": [],
            "thumbs": thumbs,
        }

    return {"ok": False, "code": "ALL_FAILED",
            "error": "Worker relay và thumbnail đều fail"}


# ============ ROUTES ============
def get_video_id(text):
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


@app.route("/_ping")
@app.route("/api/_ping")
def ping():
    return jsonify({
        "ok": True,
        "ts": int(time.time()),
        "worker_configured": "YOUR-SUBDOMAIN" not in WORKER_URL,
        "worker_url": WORKER_URL.split("?")[0],
    })


@app.route("/api/_debug")
@app.route("/_debug")
def api_debug():
    vid = request.args.get("v", "eUMl-SOk7Yk")
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
        return jsonify({"ok": False, "error": "invalid id"}), 400
    t0 = time.time()
    result = fetch_video_data(vid)
    result["total_elapsed"] = round(time.time() - t0, 2)
    if result.get("stream_url"):
        result["stream_preview"] = result["stream_url"][:100]
        result["stream_url"] = "(hidden)"
    if result.get("storyboards"):
        result["sb_count"] = len(result["storyboards"])
        result["storyboards"] = "hidden"
    if result.get("thumbs"):
        result["thumbs"] = list(result["thumbs"].keys())
    return jsonify(result)


@app.route("/api/search")
@app.route("/search")
def api_search():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"ok": False, "error": "Thiếu q"}), 400
    video_id = get_video_id(q)
    if not video_id:
        return jsonify({"ok": False,
                        "error": "Dán URL YouTube trực tiếp."}), 400

    data = fetch_video_data(video_id)
    if not data.get("ok"):
        return jsonify({"ok": False,
                        "error": data.get("error", "Unknown"),
                        "code": data.get("code"),
                        "video_id": video_id}), 502

    sb_levels = data.get("storyboards") or []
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
        "v": video_id,
        "t": data.get("title") or "Unknown",
        "d": data.get("duration") or 0,
        "s": data.get("stream_url") or "",
        "sb": sb_info,
        "th": data.get("thumbs") or {},
        "ts": int(time.time()),
    })

    return jsonify({
        "ok": True,
        "video_id": video_id,
        "title": data.get("title") or "Unknown",
        "duration": data.get("duration") or 0,
        "has_stream": bool(data.get("stream_url")),
        "has_storyboard": bool(sb_info),
        "has_thumbnail": bool(data.get("thumbs")),
        "thumbnail_count": len(data.get("thumbs") or {}),
        "source": data.get("source"),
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
        return jsonify({"ok": False,
                        "error": "State không hợp lệ"}), 400

    stream_url = payload.get("s") or ""
    sb_info = payload.get("sb")
    thumbs = payload.get("th") or {}

    # 1) STREAM — video thật (ưu tiên)
    if stream_url:
        img = ffmpeg_extract_frame(stream_url, t_sec, quality=12)
        if img:
            resp = Response(img, mimetype="image/jpeg")
            resp.headers["X-Frame-Source"] = "stream"
            resp.headers["Cache-Control"] = "no-store"
            return resp
        app.logger.warning("stream ffmpeg fail, fallback")

    # 2) STORYBOARD
    if sb_info and sb_info.get("levels"):
        lvls = sb_info["levels"]
        target = next((L for L in lvls
                       if L["level"] == sb_info.get("level")), lvls[0])
        img = storyboard_extract_frame(target, t_sec)
        if img:
            resp = Response(img, mimetype="image/jpeg")
            resp.headers["X-Frame-Source"] = "storyboard"
            resp.headers["Cache-Control"] = "no-store"
            return resp

    # 3) THUMBNAIL (fallback cuối)
    if thumbs:
        order = ["0", "1", "2", "3", "hq"]
        avail = [k for k in order if k in thumbs]
        if avail:
            idx = int(t_sec / 2.0) % len(avail)
            img = thumbnail_to_frame(thumbs[avail[idx]])
            if img:
                resp = Response(img, mimetype="image/jpeg")
                resp.headers["X-Frame-Source"] = "thumbnail"
                resp.headers["Cache-Control"] = "no-store"
                return resp

    return jsonify({"ok": False,
                    "error": "Không tạo được frame"}), 502


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=3000, debug=True)
