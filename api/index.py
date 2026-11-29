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


# ---------- STATE ----------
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


# ==================== yt-dlp ====================
def fetch_via_ytdlp(vid):
    if yt_dlp is None:
        return None
    opts = {
        'quiet': True, 'no_warnings': True, 'skip_download': True,
        'noplaylist': True, 'nocheckcertificate': True,
        'cachedir': False, 'noprogress': True, 'socket_timeout': 6,
        'format': 'worst[ext=mp4]/worst[height<=360]/worst',
        'extractor_args': {
            'youtube': {
                'player_client': ['android', 'ios', 'tv_embedded',
                                  'web_creator', 'mweb'],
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
            "ok": True, "source": "ytdlp",
            "title": info.get('title', 'Unknown'),
            "duration": int(info.get('duration') or 0),
            "stream_url": stream_url, "storyboards": [],
            "thumb": None, "thumbs": {},
        }
    except Exception as e:
        app.logger.warning("ytdlp err: %s", str(e)[:200])
        return None


# ==================== Invidious ====================
_INV_CACHE = {"list": None, "ts": 0}


def get_invidious_instances():
    now = time.time()
    if _INV_CACHE["list"] and now - _INV_CACHE["ts"] < 1800:
        return _INV_CACHE["list"]
    instances = []
    try:
        r = requests.get("https://api.invidious.io/instances.json",
                        timeout=4, headers={"User-Agent": WEB_UA})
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
            "https://yewtu.be", "https://invidious.nerdvpn.de",
            "https://invidious.privacyredirect.com",
            "https://iv.melmac.space", "https://invidious.f5.si",
            "https://inv.nadeko.net", "https://invidious.nerdvpn.de",
            "https://invidious.jing.rocks", "https://iv.datura.network",
        ]
    _INV_CACHE["list"] = instances[:10]
    _INV_CACHE["ts"] = now
    return _INV_CACHE["list"]


def _try_invidious(inst, vid, timeout=5):
    try:
        r = requests.get(f"{inst}/api/v1/videos/{vid}",
                        timeout=timeout,
                        headers={"User-Agent": WEB_UA})
        if r.status_code != 200:
            return None
        j = r.json()
        if not j.get('title') or j.get('error'):
            return None

        stream_url = None
        for f in ((j.get('formatStreams') or [])
                  + (j.get('adaptiveFormats') or [])):
            if f.get('url'):
                if str(f.get('itag')) == '18':
                    stream_url = f['url']
                    break
                if stream_url is None:
                    stream_url = f['url']

        storyboards = []
        for sb in (j.get('storyboards') or []):
            tpl = sb.get('templateUrl')
            if not tpl:
                continue
            # Tách sqp sig ra khỏi base
            if '?' in tpl:
                base, query = tpl.split('?', 1)
                # query có thể là "sqp=xxx" hoặc "xxx"
                if '=' in query:
                    sig = query.split('=', 1)[1]
                else:
                    sig = query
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
                "name": "sb", "sig": sig, "base": base,
            })

        thumbs = {}
        for t in (j.get('videoThumbnails') or []):
            q = t.get('quality', '')
            if q == 'maxresdefault' or q == 'maxres':
                thumbs['maxres'] = t.get('url')
            elif q == 'sddefault':
                thumbs['sd'] = t.get('url')
            elif q == 'hqdefault' or q == 'high':
                thumbs['hq'] = t.get('url')
            elif q == 'mqdefault' or q == 'medium':
                thumbs['mq'] = t.get('url')

        return {
            "ok": True, "source": f"invidious:{inst.split('//')[1]}",
            "title": j.get('title', 'Unknown'),
            "duration": int(j.get('lengthSeconds') or 0),
            "stream_url": stream_url,
            "storyboards": storyboards,
            "thumb": thumbs.get('hq') or thumbs.get('sd')
                     or thumbs.get('mq'),
            "thumbs": {k: v for k, v in thumbs.items() if v},
        }
    except Exception:
        return None


def fetch_via_invidious(vid, budget=6.0):
    instances = get_invidious_instances()
    if not instances:
        return None
    start = time.time()
    with ThreadPoolExecutor(max_workers=len(instances)) as ex:
        futures = {ex.submit(_try_invidious, inst, vid, 5): inst
                   for inst in instances}
        try:
            for fut in as_completed(futures, timeout=budget):
                try:
                    res = fut.result()
                except Exception:
                    res = None
                if res and (res['storyboards'] or res['stream_url']):
                    for f in futures:
                        if not f.done():
                            f.cancel()
                    return res
                if time.time() - start > budget:
                    break
        except Exception:
            pass
    return None


# ==================== Piped ====================
PIPED_INSTANCES = [
    "https://pipedapi.adminforge.de",
    "https://api.piped.private.coffee",
    "https://pipedapi.reallyaweso.me",
    "https://pipedapi.ducks.party",
    "https://pipedapi.darkness.services",
    "https://pipedapi.nosebs.ru",
    "https://pipedapi.leptons.xyz",
]


def _try_piped(inst, vid, timeout=5):
    try:
        r = requests.get(f"{inst}/streams/{vid}", timeout=timeout,
                        headers={"User-Agent": WEB_UA})
        if r.status_code != 200:
            return None
        j = r.json()
        if not j or j.get('error') or not j.get('title'):
            return None

        stream_url = None
        for s in (j.get('videoStreams') or []):
            if s.get('url'):
                stream_url = s['url']
                if s.get('itag') == 18:
                    break

        storyboards = []
        for i, sb in enumerate(j.get('storyboards') or []):
            tpl = sb.get('url')
            if not tpl:
                continue
            if '?' in tpl:
                base, query = tpl.split('?', 1)
                sig = (query.split('=', 1)[1]
                       if '=' in query else query)
            else:
                base, sig = tpl, ''
            storyboards.append({
                "level": i,
                "w": sb.get('thumbnailWidth', 160),
                "h": sb.get('thumbnailHeight', 90),
                "count": sb.get('thumbnailCount', 100),
                "cols": sb.get('columns', 5),
                "rows": sb.get('rows', 5),
                "interval": sb.get('interval', 2000),
                "name": "sb", "sig": sig, "base": base,
            })

        thumbs = {}
        if j.get('thumbnailUrl'):
            thumbs['hq'] = j['thumbnailUrl']

        return {
            "ok": True, "source": f"piped:{inst.split('//')[1]}",
            "title": j.get('title', 'Unknown'),
            "duration": int(j.get('duration') or 0),
            "stream_url": stream_url,
            "storyboards": storyboards,
            "thumb": thumbs.get('hq'),
            "thumbs": thumbs,
        }
    except Exception:
        return None


def fetch_via_piped(vid, budget=5.0):
    if not PIPED_INSTANCES:
        return None
    start = time.time()
    with ThreadPoolExecutor(max_workers=len(PIPED_INSTANCES)) as ex:
        futures = {ex.submit(_try_piped, inst, vid, 5): inst
                   for inst in PIPED_INSTANCES}
        try:
            for fut in as_completed(futures, timeout=budget):
                try:
                    res = fut.result()
                except Exception:
                    res = None
                if res and (res['storyboards'] or res['stream_url']):
                    for f in futures:
                        if not f.done():
                            f.cancel()
                    return res
                if time.time() - start > budget:
                    break
        except Exception:
            pass
    return None


# ==================== Thumbnail multi ====================
def fetch_thumbnail_multi(vid):
    """
    YouTube có 5 thumbnail: 0.jpg (0%), 1.jpg (25%), 2.jpg (50%),
    3.jpg (75%), hqdefault.jpg (50% chất lượng cao).
    Dùng 5 ảnh này để tạo 'fake motion' khi cycle.
    """
    urls = {
        "0": f"https://i.ytimg.com/vi/{vid}/0.jpg",
        "1": f"https://i.ytimg.com/vi/{vid}/1.jpg",
        "2": f"https://i.ytimg.com/vi/{vid}/2.jpg",
        "3": f"https://i.ytimg.com/vi/{vid}/3.jpg",
        "hq": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        "maxres": f"https://i.ytimg.com/vi/{vid}/maxresdefault.jpg",
    }
    available = {}

    def check(item):
        key, url = item
        try:
            r = requests.head(url, timeout=3,
                            headers={"User-Agent": WEB_UA})
            if r.status_code == 200:
                return key, url
        except Exception:
            pass
        return None

    with ThreadPoolExecutor(max_workers=len(urls)) as ex:
        for res in ex.map(check, urls.items()):
            if res:
                available[res[0]] = res[1]

    if not available:
        return None
    return {
        "ok": True, "source": "thumbnail_x5",
        "title": None, "duration": 0,
        "stream_url": None, "storyboards": [],
        "thumb": available.get('hq') or available.get('maxres'),
        "thumbs": available,
    }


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
def fetch_video_data(vid, budget=9.0):
    start = time.time()
    attempts = {}

    def remaining():
        return max(1.5, budget - (time.time() - start))

    # 1) yt-dlp
    if yt_dlp:
        try:
            r = fetch_via_ytdlp(vid)
            if r:
                r["elapsed"] = round(time.time() - start, 2)
                return r
            attempts["ytdlp"] = "fail"
        except Exception as e:
            attempts["ytdlp"] = str(e)[:100]
    else:
        attempts["ytdlp"] = "not_installed"

    # 2) Invidious + Piped song song
    try:
        with ThreadPoolExecutor(max_workers=2) as ex:
            f_inv = ex.submit(fetch_via_invidious, vid,
                            min(6.0, remaining()))
            f_pip = ex.submit(fetch_via_piped, vid,
                            min(5.0, remaining()))
            inv = pip = None
            try:
                inv = f_inv.result(timeout=remaining())
            except Exception:
                pass
            if inv:
                inv["elapsed"] = round(time.time() - start, 2)
                return inv
            try:
                pip = f_pip.result(timeout=remaining())
            except Exception:
                pass
            if pip:
                pip["elapsed"] = round(time.time() - start, 2)
                return pip
        attempts["invidious"] = "fail"
        attempts["piped"] = "fail"
    except Exception as e:
        attempts["aggregator"] = str(e)[:100]

    # 3) Thumbnail multi (LUÔN thành công nếu video tồn tại)
    title_o = oembed_title(vid)
    attempts["oembed"] = title_o or "fail"
    r = fetch_thumbnail_multi(vid)
    if r:
        if title_o:
            r["title"] = title_o
        r["elapsed"] = round(time.time() - start, 2)
        return r

    return {"ok": False, "code": "ALL_FAILED",
            "error": "Không lấy được bất kỳ dữ liệu nào.",
            "attempts": attempts}


# ==================== Frame render ====================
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


def thumbnail_to_frame(thumb_url):
    try:
        r = requests.get(thumb_url, timeout=6,
                        headers={"User-Agent": WEB_UA})
        r.raise_for_status()
        img = Image.open(io.BytesIO(r.content)).convert("RGB")
        # Crop center sang 4:3 để fill khung, không méo
        w, h = img.size
        target_ar = 320 / 240  # 1.333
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
    except Exception as e:
        app.logger.warning("thumb err: %s", e)
        return None


def thumbnail_frame_from_state(thumbs, t_sec):
    """
    Cycle qua 5 thumbnail để tạo 'fake motion' 0.5 fps.
    Thứ tự: 0 -> 1 -> 2 -> 3 -> hq -> 0 -> ...
    Mỗi ảnh giữ 2s.
    """
    if not thumbs:
        return None
    order = ["0", "1", "2", "3", "hq", "maxres"]
    available = [k for k in order if k in thumbs]
    if not available:
        return None
    idx = int(t_sec / 2.0) % len(available)
    return thumbnail_to_frame(thumbs[available[idx]])


# ==================== Routes ====================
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
    # Không trả stream_url/storyboard details quá dài
    if result.get("stream_url"):
        result["stream_url_preview"] = result["stream_url"][:120]
        result["stream_url"] = "(hidden)"
    if result.get("storyboards"):
        result["storyboards_count"] = len(result["storyboards"])
        result["storyboards"] = [
            {k: v for k, v in sb.items() if k != "base"}
            for sb in result["storyboards"]
        ]
    if result.get("thumbs"):
        result["thumbs_keys"] = list(result["thumbs"].keys())
        result["thumbs"] = "(hidden)"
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
        "thumbs": data.get("thumbs") or {},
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
        "has_thumbnail": bool(data.get("thumb") or data.get("thumbs")),
        "thumbnail_count": len(data.get("thumbs") or {}),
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
    thumbs = payload.get("thumbs") or {}
    thumb_single = payload.get("thumb") or ""

    # 1) Storyboard (mượt nhất)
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

    # 2) Thumbnail multi (fake motion 0.5 fps)
    if thumbs:
        img = thumbnail_frame_from_state(thumbs, t_sec)
        if img:
            resp = Response(img, mimetype="image/jpeg")
            resp.headers["X-Frame-Source"] = "thumbnail_x5"
            resp.headers["Cache-Control"] = "no-store"
            return resp

    # 3) Thumbnail đơn
    if thumb_single:
        img = thumbnail_to_frame(thumb_single)
        if img:
            resp = Response(img, mimetype="image/jpeg")
            resp.headers["X-Frame-Source"] = "thumbnail"
            resp.headers["Cache-Control"] = "no-store"
            return resp

    return jsonify({"ok": False,
                    "error": "Không tạo được frame"}), 502


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=3000, debug=True)
