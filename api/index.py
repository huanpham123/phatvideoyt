# api/index.py
import os, io, re, json, time, base64, hashlib, hmac, traceback
from urllib.parse import quote
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from flask import Flask, request, jsonify, render_template, Response
from PIL import Image

try:
    import yt_dlp
except ImportError:
    yt_dlp = None

app = Flask(__name__, template_folder="../templates")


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


SECRET = os.environ.get("STATE_SECRET",
                        "esp32-yt-tft-secret-key-2024").encode()

WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
          "AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/131.0.0.0 Safari/537.36")


# ---------- State ----------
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


# ==================== 1) yt-dlp ====================
def fetch_via_ytdlp(vid):
    if yt_dlp is None:
        return None
    opts = {
        'quiet': True,
        'no_warnings': True,
        'skip_download': True,
        'noplaylist': True,
        'nocheckcertificate': True,
        'cachedir': False,
        'noprogress': True,
        'socket_timeout': 6,
        'format': 'worst[ext=mp4]/worst[height<=360]/worst',
        'extractor_args': {
            'youtube': {
                'player_client': ['android', 'ios',
                                  'tv_embedded', 'web_creator',
                                  'mweb'],
                'player_skip': ['configs'],
            }
        },
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(
                f"https://www.youtube.com/watch?v={vid}",
                download=False)
        stream_url = info.get('url')
        if not stream_url and info.get('requested_formats'):
            stream_url = info['requested_formats'][0].get('url')
        if not stream_url:
            for f in (info.get('formats') or []):
                if f.get('url'):
                    stream_url = f['url']
                    break
        if not stream_url:
            return None
        return {
            "ok": True,
            "source": "ytdlp",
            "title": info.get('title', 'Unknown'),
            "duration": int(info.get('duration') or 0),
            "stream_url": stream_url,
            "storyboards": [],
            "thumb": None,
        }
    except Exception as e:
        app.logger.warning("ytdlp err: %s", str(e)[:200])
        return None


# ==================== 2) Invidious dynamic ====================
_INV_CACHE = {"list": None, "ts": 0}


def get_invidious_instances():
    now = time.time()
    if _INV_CACHE["list"] and now - _INV_CACHE["ts"] < 1800:
        return _INV_CACHE["list"]
    instances = []
    try:
        r = requests.get("https://api.invidious.io/instances.json",
                        timeout=3, headers={"User-Agent": "Mozilla/5.0"})
        data = r.json()
        for name, info in data:
            if (isinstance(info, dict)
                    and info.get("api_allowed")
                    and info.get("type") == "https"):
                uri = info.get("uri")
                if uri and uri not in instances:
                    instances.append(uri)
    except Exception as e:
        app.logger.warning("invidious list err: %s", e)

    if not instances:
        instances = [
            "https://yewtu.be",
            "https://invidious.nerdvpn.de",
            "https://invidious.privacyredirect.com",
            "https://iv.melmac.space",
            "https://invidious.f5.si",
        ]
    _INV_CACHE["list"] = instances[:8]
    _INV_CACHE["ts"] = now
    return _INV_CACHE["list"]


def _try_invidious(inst, vid):
    try:
        r = requests.get(f"{inst}/api/v1/videos/{vid}",
                        timeout=4, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code != 200:
            return None
        j = r.json()
        if not j.get('title') or j.get('error'):
            return None

        # Stream URL
        stream_url = None
        for f in ((j.get('formatStreams') or [])
                  + (j.get('adaptiveFormats') or [])):
            if f.get('url'):
                if str(f.get('itag')) == '18':
                    stream_url = f['url']
                    break
                if stream_url is None:
                    stream_url = f['url']

        # Storyboards (Invidious template URL có sẵn $L / $N)
        storyboards = []
        for sb in (j.get('storyboards') or []):
            tpl = sb.get('templateUrl')
            if not tpl:
                continue
            if '?' in tpl:
                base, sig = tpl.split('?', 1)
            else:
                base, sig = tpl, ''
            storyboards.append({
                "level": len(storyboards),
                "w": sb.get('width', 160),
                "h": sb.get('height', 90),
                "count": sb.get('count', 100),
                "cols": sb.get('columns', 5),
                "rows": sb.get('rows', 5),
                "interval": sb.get('interval', 2000),
                "name": "sb",
                "sig": sig,
                "base": base,
            })

        thumb = None
        thumbs = j.get('videoThumbnails') or []
        if thumbs:
            thumb = thumbs[0].get('url')

        return {
            "ok": True,
            "source": f"invidious:{inst.split('//')[1]}",
            "title": j.get('title', 'Unknown'),
            "duration": int(j.get('lengthSeconds') or 0),
            "stream_url": stream_url,
            "storyboards": storyboards,
            "thumb": thumb,
        }
    except Exception:
        return None


def fetch_via_invidious(vid, budget=6.0):
    instances = get_invidious_instances()
    if not instances:
        return None
    start = time.time()
    with ThreadPoolExecutor(max_workers=len(instances)) as ex:
        futures = {ex.submit(_try_invidious, inst, vid): inst
                   for inst in instances}
        try:
            for fut in as_completed(futures, timeout=budget):
                res = fut.result()
                if res:
                    for f in futures:
                        if not f.done():
                            f.cancel()
                    return res
                if time.time() - start > budget:
                    break
        except Exception:
            pass
    return None


# ==================== 3) Thumbnail fallback ====================
def fetch_thumbnail_only(vid):
    for q in ("maxresdefault", "sddefault", "hqdefault", "mqdefault"):
        url = f"https://i.ytimg.com/vi/{vid}/{q}.jpg"
        try:
            r = requests.head(url, timeout=3,
                            headers={"User-Agent": WEB_UA})
            if r.status_code == 200:
                return {
                    "ok": True,
                    "source": "thumbnail",
                    "title": f"Video {vid}",
                    "duration": 0,
                    "stream_url": None,
                    "storyboards": [],
                    "thumb": url,
                }
        except Exception:
            pass
    return None


# ==================== 4) oEmbed (kiểm tra video tồn tại) ====================
def oembed_title(vid):
    try:
        r = requests.get(
            f"https://www.youtube.com/oembed?format=json"
            f"&url=https://www.youtube.com/watch?v={vid}",
            timeout=4, headers={"User-Agent": WEB_UA})
        if r.status_code == 200:
            return r.json().get('title')
    except Exception:
        pass
    return None


# ==================== Tổng hợp ====================
def fetch_video_data(vid, budget=8.0):
    start = time.time()
    attempts = {}

    # 1) yt-dlp
    if yt_dlp:
        try:
            r = fetch_via_ytdlp(vid)
            if r:
                r["elapsed"] = round(time.time() - start, 2)
                return r
            attempts["ytdlp"] = "fail"
        except Exception as e:
            attempts["ytdlp"] = str(e)[:120]
    else:
        attempts["ytdlp"] = "not_installed"

    # 2) Invidious
    remaining = max(2.0, budget - (time.time() - start))
    try:
        r = fetch_via_invidious(vid, budget=remaining)
        if r:
            r["elapsed"] = round(time.time() - start, 2)
            return r
        attempts["invidious"] = "all_instances_fail"
    except Exception as e:
        attempts["invidious"] = str(e)[:120]

    # 3) oEmbed để xác nhận video tồn tại
    title_o = oembed_title(vid)
    attempts["oembed_title"] = title_o or "fail"

    # 4) Thumbnail (luôn thành công)
    r = fetch_thumbnail_only(vid)
    if r:
        if title_o:
            r["title"] = title_o
        r["elapsed"] = round(time.time() - start, 2)
        return r

    return {
        "ok": False,
        "code": "ALL_FAILED",
        "error": "Không lấy được dữ liệu video.",
        "attempts": attempts,
    }


# ==================== Storyboard frame ====================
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
            url = f"{url}?{level['sig']}"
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


def thumbnail_to_frame(thumb_url):
    try:
        r = requests.get(thumb_url, timeout=6,
                        headers={"User-Agent": WEB_UA})
        r.raise_for_status()
        img = Image.open(io.BytesIO(r.content)).convert("RGB")
        img = img.resize((320, 240), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=72, optimize=True)
        return buf.getvalue()
    except Exception as e:
        app.logger.warning("thumbnail err: %s", e)
        return None


def get_video_id(text):
    text = text.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", text):
        return text
    m = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/)"
                  r"([A-Za-z0-9_-]{11})", text)
    return m.group(1) if m else None


# ==================== Routes ====================
@app.route("/")
@app.route("/index.html")
def index():
    return render_template("index.html")


@app.route("/_ping")
@app.route("/api/_ping")
def ping():
    return jsonify({"ok": True, "msg": "alive",
                    "ytdlp_loaded": yt_dlp is not None,
                    "ts": int(time.time())})


@app.route("/api/_debug")
@app.route("/_debug")
def api_debug():
    vid = request.args.get("v", "eUMl-SOk7Yk")
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
        return jsonify({"ok": False, "error": "invalid video id"}), 400
    t0 = time.time()
    result = fetch_video_data(vid)
    result["total_elapsed"] = round(time.time() - t0, 2)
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
        return jsonify({
            "ok": False,
            "error": data.get("error", "Unknown"),
            "code": data.get("code"),
            "video_id": video_id,
            "attempts": data.get("attempts"),
        }), 502

    sb_levels = data["storyboards"]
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
        "v": video_id, "t": data["title"], "d": data["duration"],
        "s": data.get("stream_url") or "",
        "sb": sb_info,
        "thumb": data.get("thumb") or "",
        "ts": int(time.time()),
    })

    return jsonify({
        "ok": True,
        "video_id": video_id,
        "title": data["title"],
        "duration": data["duration"],
        "has_stream": bool(data.get("stream_url")),
        "has_storyboard": bool(sb_info),
        "has_thumbnail": bool(data.get("thumb")),
        "source": data.get("source"),
        "elapsed": data.get("elapsed"),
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

    sb_info = payload.get("sb")
    thumb = payload.get("thumb") or ""

    # 1) Storyboard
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

    # 2) Thumbnail
    if thumb:
        img = thumbnail_to_frame(thumb)
        if img:
            resp = Response(img, mimetype="image/jpeg")
            resp.headers["X-Frame-Source"] = "thumbnail"
            resp.headers["Cache-Control"] = "no-store"
            return resp

    return jsonify({"ok": False,
                    "error": "Không tạo được frame"}), 502


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=3000, debug=True)
