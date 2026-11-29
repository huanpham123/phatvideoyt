# api/index.py
import os
import io
import re
import json
import time
import base64
import hashlib
import hmac
import shutil
import traceback
import subprocess
import tempfile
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


@app.errorhandler(Exception)
def _handle_exc(e):
    traceback.print_exc()
    return jsonify({"ok": False,
                    "error": f"{type(e).__name__}: {str(e)[:300]}"}), 500


# ============ CONFIG ============
SECRET = os.environ.get("STATE_SECRET",
                        "esp32-yt-tft-secret-key-2024").encode()

WORKER_URL = os.environ.get(
    "WORKER_URL",
    "https://yt-relay.huankk683.workers.dev/?url={}"
)

# Tự động lấy proxy từ biến môi trường Render, nếu không có thì dùng mặc định
YT_PROXY = os.environ.get("YT_PROXY", "http://isrfwekg:2cvgxku9xz8g@45.38.107.97:6014")

WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
          "AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/131.0.0.0 Safari/537.36")


# ============ STATE ============
def make_state(p):
    raw = json.dumps(p, separators=(",", ":")).encode()
    sig = hmac.new(SECRET, raw, hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(sig + raw).decode().rstrip("=")


def read_state(t):
    try:
        pad = "=" * (-len(t) % 4)
        data = base64.urlsafe_b64decode(t + pad)
        sig, raw = data[:16], data[16:]
        expect = hmac.new(SECRET, raw, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(sig, expect):
            return {}
        return json.loads(raw.decode())
    except Exception:
        return {}


# ============ RELAY QUA CLOUDFLARE WORKER ============
def relay_get(url, timeout=15):
    proxies = {"http": YT_PROXY, "https": YT_PROXY} if YT_PROXY else None
    try:
        r = requests.get(WORKER_URL.format(quote(url, safe="")),
                         timeout=timeout,
                         proxies=proxies,
                         headers={"User-Agent": WEB_UA})
        return r
    except Exception as e:
        app.logger.warning("relay_get err: %s", e)
        return None


# ============ JSON PARSER ============
def _balanced_json(text, start, max_len=5_000_000):
    depth = 0
    end = -1
    in_str = False
    esc = False
    for i in range(start, min(len(text), start + max_len)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    if end < 0:
        return None
    try:
        return json.loads(text[start:end])
    except json.JSONDecodeError:
        return None


def extract_player_from_html(html):
    if not html:
        return None
    for pat in (r'ytInitialPlayerResponse\s*=\s*',
                r'"ytInitialPlayerResponse"\s*:\s*'):
        m = re.search(pat, html)
        if not m:
            continue
        start = html.find("{", m.end())
        if start == -1:
            continue
        pj = _balanced_json(html, start)
        if isinstance(pj, dict) and pj.get("videoDetails"):
            return pj
    return None


# ============ EXTRACT ============
def extract_stream_url(pj):
    st = pj.get("streamingData") or {}
    formats = (st.get("formats") or []) + \
              (st.get("adaptiveFormats") or [])
    if not formats:
        return None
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


def _build_result(pj, source):
    if not pj:
        return None
    details = pj.get("videoDetails") or {}
    stream = extract_stream_url(pj)
    sb = extract_storyboards(pj)
    ps = pj.get("playabilityStatus") or {}
    if not stream and not sb:
        app.logger.warning(
            "source=%s status=%s reason=%s",
            source, ps.get("status"), ps.get("reason"))
        return None
    return {
        "ok": True, "source": source,
        "title": details.get("title", "Unknown"),
        "duration": int(details.get("lengthSeconds") or 0),
        "stream_url": stream,
        "storyboards": sb,
    }


# ============ STRATEGY 1: yt-dlp (DÙNG PROXY) ============
def try_ytdlp(vid):
    if yt_dlp is None:
        return None, "ytdlp_not_installed"
    opts = {
        'quiet': True, 'no_warnings': True, 'skip_download': True,
        'noplaylist': True, 'nocheckcertificate': True,
        'cachedir': False, 'noprogress': True, 'socket_timeout': 15,
        'format': 'worst[ext=mp4][height<=360]/worst[ext=mp4]/worst',
        'extractor_args': {
            'youtube': {
                'player_client': ['web_safari', 'mweb',
                                  'tv_embedded', 'ios',
                                  'android'],
                'skip': ['hls', 'dash'],
            }
        },
        'http_headers': {
            'User-Agent': WEB_UA,
            'Accept-Language': 'en-US,en;q=0.9',
        },
    }
    
    # Bơm Proxy vào yt-dlp
    if YT_PROXY:
        opts['proxy'] = YT_PROXY
        
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(
                f"https://www.youtube.com/watch?v={vid}",
                download=False)
    except Exception as e:
        return None, f"fail:{str(e)[:150]}"

    stream_url = info.get('url')
    if not stream_url and info.get('requested_formats'):
        stream_url = info['requested_formats'][0].get('url')
    if not stream_url:
        for f in (info.get('formats') or []):
            if f.get('url'):
                stream_url = f['url']
                break
    if not stream_url:
        return None, "no_stream_url"

    return {
        "ok": True, "source": "ytdlp_proxy",
        "title": info.get('title', 'Unknown'),
        "duration": int(info.get('duration') or 0),
        "stream_url": stream_url,
        "storyboards": _extract_sb_from_ytdlp_info(info),
    }, "ok"


def _extract_sb_from_ytdlp_info(info):
    sbs = []
    for i, sb in enumerate(info.get('storyboards') or []):
        tpl = sb.get('url')
        if not tpl:
            continue
        if '?' in tpl:
            base, q = tpl.split('?', 1)
            sig = q.split('=', 1)[1] if '=' in q else q
        else:
            base, sig = tpl, ''
        sbs.append({
            "level": i,
            "w": sb.get('thumbnailWidth', 160),
            "h": sb.get('thumbnailHeight', 90),
            "count": sb.get('thumbnailCount', 100),
            "cols": sb.get('columns', 5),
            "rows": sb.get('rows', 5),
            "interval": sb.get('interval', 2000),
            "name": "sb", "sig": sig, "base": base,
        })
    return sbs


# ============ STRATEGY 2-4: watch page qua Worker ============
def try_watch_page(vid):
    url = (f"https://www.youtube.com/watch?v={vid}"
           f"&hl=en&gl=US&bpctr=9999999999&has_verified=1")
    r = relay_get(url, timeout=15)
    if not r:
        return None, "no_response"
    if r.status_code != 200:
        return None, f"HTTP_{r.status_code}"
    pj = extract_player_from_html(r.text)
    if not pj:
        return None, f"no_player_in_{len(r.text)}B"
    res = _build_result(pj, "watch_page")
    return (res, "ok") if res else (None, "no_stream_no_sb")


def try_pbj(vid):
    url = f"https://www.youtube.com/watch?v={vid}&pbj=1&hl=en&gl=US"
    r = relay_get(url, timeout=15)
    if not r:
        return None, "no_response"
    if r.status_code != 200:
        return None, f"HTTP_{r.status_code}"
    try:
        data = r.json()
    except Exception:
        return None, f"not_json_{len(r.text)}B"
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                pj = item.get("playerResponse")
                if isinstance(pj, dict) and pj.get("videoDetails"):
                    res = _build_result(pj, "pbj")
                    if res:
                        return res, "ok"
    return None, f"no_player_in_{len(r.text)}B"


def try_embed(vid):
    url = f"https://www.youtube.com/embed/{vid}?hl=en&gl=US"
    r = relay_get(url, timeout=15)
    if not r:
        return None, "no_response"
    if r.status_code != 200:
        return None, f"HTTP_{r.status_code}"
    pj = extract_player_from_html(r.text)
    if not pj:
        return None, f"no_player_in_{len(r.text)}B"
    res = _build_result(pj, "embed_page")
    return (res, "ok") if res else (None, "no_stream_no_sb")


# ============ FFMPEG ============
def ffmpeg_path():
    ff = shutil.which("ffmpeg")
    if ff:
        return ff
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def ffmpeg_extract_frame(stream_url, t, quality=12):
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
            subprocess.run(cmd, timeout=25,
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
        r = requests.get(url, timeout=10, headers={"User-Agent": WEB_UA})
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
            r = requests.head(u, timeout=5,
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
        r = requests.get(url, timeout=8, headers={"User-Agent": WEB_UA})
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
    start = time.time()
    attempts = {}

    strategies = [
        ("ytdlp_proxy", try_ytdlp),
        ("watch_page", try_watch_page),
        ("pbj", try_pbj),
        ("embed", try_embed),
    ]

    winner = None
    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = {ex.submit(fn, vid): name for name, fn in strategies}
        try:
            for fut in as_completed(futures, timeout=45):
                name = futures[fut]
                try:
                    res, status = fut.result(timeout=0.1)
                except Exception as e:
                    attempts[name] = f"exc:{str(e)[:60]}"
                    continue
                attempts[name] = status
                if res:
                    winner = res
                    for f in futures:
                        if not f.done():
                            f.cancel()
                    break
        except Exception as e:
            attempts["_race"] = f"timeout:{str(e)[:60]}"

    if winner:
        winner["elapsed"] = round(time.time() - start, 2)
        winner["attempts"] = attempts
        return winner

    thumbs = fetch_thumbnail_multi(vid)
    if thumbs:
        return {
            "ok": True, "source": "thumbnail_x5",
            "title": None, "duration": 0,
            "stream_url": None, "storyboards": [],
            "thumbs": thumbs,
            "attempts": attempts,
            "elapsed": round(time.time() - start, 2),
        }

    return {"ok": False, "code": "ALL_FAILED",
            "error": "Tất cả chiến lược fail và không có thumbnail",
            "attempts": attempts,
            "elapsed": round(time.time() - start, 2)}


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
        "host": "render",
        "ytdlp_loaded": yt_dlp is not None,
        "ffmpeg": ffmpeg_path(),
        "worker_configured": "YOUR-SUBDOMAIN" not in WORKER_URL,
        "proxy_configured": bool(YT_PROXY),
    })


@app.route("/api/_debug")
@app.route("/_debug")
def api_debug():
    vid = request.args.get("v", "eUMl-SOk7Yk")
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
        return jsonify({"ok": False, "error": "invalid id"}), 400
    result = fetch_video_data(vid)
    if result.get("stream_url"):
        result["stream_preview"] = result["stream_url"][:100]
        result["stream_url"] = "(hidden)"
    if result.get("storyboards"):
        result["sb_count"] = len(result["storyboards"])
        result["storyboards"] = "(hidden)"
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
                        "attempts": data.get("attempts"),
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
        "elapsed": data.get("elapsed"),
        "attempts": data.get("attempts"),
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

    if stream_url:
        img = ffmpeg_extract_frame(stream_url, t_sec, quality=12)
        if img:
            resp = Response(img, mimetype="image/jpeg")
            resp.headers["X-Frame-Source"] = "stream"
            resp.headers["Cache-Control"] = "no-store"
            return resp
        app.logger.warning("stream ffmpeg fail, fallback")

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
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 3000)),
            debug=False)
