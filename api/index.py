# api/index.py
import os, io, re, json, time, base64, hashlib, hmac, traceback
from urllib.parse import quote
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from flask import Flask, request, jsonify, render_template, Response
from PIL import Image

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

INNERTUBE_KEY = "AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8"
DEFAULT_VISITOR = "Cgtoa3F4cjNaS0FFMiigpcisBg%3D%3D"
CLIENT_VER = "2.20241120.01.00"

# Ưu tiên proxy nhanh nhất trước (codetabs thường nhanh nhất)
CORS_PROXIES_POST = [
    "https://api.codetabs.com/v1/proxy?quest={}",
    "https://api.allorigins.win/raw?url={}",
    "https://corsproxy.io/?url={}",
]
CORS_PROXIES_GET = [
    "https://api.codetabs.com/v1/proxy?quest={}",
    "https://api.allorigins.win/raw?url={}",
    "https://corsproxy.io/?url={}",
]

# Budget cứng cho toàn bộ /api/search (phải < 10s của Hobby)
SEARCH_BUDGET = 7.0


def new_session():
    s = requests.Session()
    s.headers.update({"User-Agent": WEB_UA,
                      "Accept-Language": "en-US,en;q=0.9"})
    s.cookies.set("CONSENT", "YES+cb.20210328-17-p0.en+FX+000",
                  domain=".youtube.com")
    s.cookies.set("SOCS", "CAI", domain=".youtube.com")
    s.cookies.set("PREF", "hl=en&gl=US", domain=".youtube.com")
    return s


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


# ---------- Player body / headers ----------
def build_player_body(vid):
    return {
        "context": {
            "client": {
                "clientName": "WEB",
                "clientVersion": CLIENT_VER,
                "hl": "en", "gl": "US",
                "visitorData": DEFAULT_VISITOR,
            },
            "user": {"lockedSafetyMode": False},
            "request": {"useSsl": True},
        },
        "videoId": vid,
        "contentCheckOk": True, "racyCheckOk": True,
    }


def build_player_headers():
    return {
        "Content-Type": "application/json",
        "User-Agent": WEB_UA,
        "X-YouTube-Client-Name": "1",
        "X-YouTube-Client-Version": CLIENT_VER,
        "X-Goog-Visitor-Id": DEFAULT_VISITOR,
        "Origin": "https://www.youtube.com",
        "Referer": "https://www.youtube.com/",
        "Accept-Language": "en-US,en;q=0.9",
    }


# ---------- 1 request = 1 proxy ----------
def _try_proxy_post(vid, tpl, timeout):
    """POST /youtubei/v1/player qua proxy. Return player_json hoặc None."""
    try:
        url = (f"https://www.youtube.com/youtubei/v1/player"
               f"?key={INNERTUBE_KEY}&prettyPrint=false")
        enc = quote(url, safe="")
        r = requests.post(tpl.format(enc),
                          json=build_player_body(vid),
                          headers=build_player_headers(),
                          timeout=min(timeout, 5.0))
        if r.status_code == 200:
            try:
                j = r.json()
                if isinstance(j, dict) and j.get("videoDetails"):
                    return j
            except Exception:
                pass
        app.logger.info("proxy_post %s -> HTTP %s len=%s",
                        tpl.split("/")[2], r.status_code, len(r.text))
    except Exception as e:
        app.logger.info("proxy_post %s err: %s",
                        tpl.split("/")[2], e)
    return None


def _try_proxy_pbj(vid, tpl, timeout):
    """GET youtube.com/watch?v=X&pbj=1 qua proxy. Return player_json hoặc None."""
    try:
        url = (f"https://www.youtube.com/watch?v={vid}"
               f"&pbj=1&hl=en&gl=US")
        enc = quote(url, safe="")
        r = requests.get(tpl.format(enc),
                         headers={"User-Agent": WEB_UA,
                                  "Accept": "application/json, */*"},
                         timeout=min(timeout, 5.0))
        if r.status_code == 200 and len(r.text) > 2000:
            try:
                data = json.loads(r.text)
            except Exception:
                return None
            if isinstance(data, list):
                for item in data:
                    if not isinstance(item, dict):
                        continue
                    pr = item.get("playerResponse")
                    if isinstance(pr, dict) and pr.get("videoDetails"):
                        return pr
                    plr = item.get("player") or {}
                    if isinstance(plr, dict):
                        pr2 = plr.get("response")
                        if isinstance(pr2, dict) and pr2.get("videoDetails"):
                            return pr2
    except Exception as e:
        app.logger.info("proxy_pbj %s err: %s",
                        tpl.split("/")[2], e)
    return None


# ---------- Extract ----------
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
    mp4 = [f for f in formats
           if "video/mp4" in (f.get("mimeType") or "") and f.get("url")]
    if mp4:
        mp4.sort(key=lambda f: int(f.get("height") or 999))
        return mp4[0]["url"]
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


def process_player(pj, source):
    """Return dict nếu player có data dùng được, None nếu không."""
    details = pj.get("videoDetails") or {}
    sb = extract_storyboards(pj)
    stream = extract_stream_url(pj)
    if not sb and not stream:
        return None
    return {
        "ok": True,
        "source": source,
        "title": details.get("title", "Unknown"),
        "duration": int(details.get("lengthSeconds") or 0),
        "stream_url": stream,
        "storyboards": sb,
    }


# ---------- RACE tất cả proxy song song ----------
def fetch_video_data(vid, budget=SEARCH_BUDGET):
    """
    Race TẤT CẢ proxy cùng lúc. First valid result wins.
    Budget cứng = 7s (an toàn cho Hobby 10s).
    """
    start = time.time()

    def rem():
        return max(0.5, budget - (time.time() - start))

    tasks = {}
    for i, tpl in enumerate(CORS_PROXIES_POST):
        name = f"post_{i}_{tpl.split('/')[2]}"
        tasks[name] = (lambda t=tpl: _try_proxy_post(vid, t, rem()))
    for i, tpl in enumerate(CORS_PROXIES_GET):
        name = f"pbj_{i}_{tpl.split('/')[2]}"
        tasks[name] = (lambda t=tpl: _try_proxy_pbj(vid, t, rem()))

    attempts = {}
    winner = None
    winner_name = None

    with ThreadPoolExecutor(max_workers=len(tasks)) as ex:
        futures = {ex.submit(fn): name for name, fn in tasks.items()}
        try:
            for fut in as_completed(futures, timeout=budget):
                name = futures[fut]
                try:
                    pj = fut.result(timeout=0.05)
                except Exception as e:
                    attempts[name] = f"exc:{str(e)[:60]}"
                    continue
                if pj is None:
                    attempts[name] = "no_player"
                    continue
                data = process_player(pj, name)
                if data:
                    winner = data
                    winner_name = name
                    for f in futures:
                        if not f.done():
                            f.cancel()
                    break
                else:
                    attempts[name] = "no_sb_stream"
                if rem() <= 0.5:
                    break
        except Exception as e:
            attempts["_race"] = f"timeout:{str(e)[:60]}"

    if winner:
        app.logger.info("winner=%s after %.2fs",
                        winner_name, time.time() - start)
        return winner

    return {
        "ok": False,
        "code": "ALL_FAILED",
        "error": (f"Tất cả {len(tasks)} proxy fail/timeout trong "
                  f"{budget:.0f}s. Thử lại sau 30s."),
        "attempts": attempts,
    }


# ---------- Storyboard frame (rất nhanh, CDN i.ytimg.com) ----------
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
        r = requests.get(url, timeout=5, headers={"User-Agent": WEB_UA})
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


def get_video_id(text):
    text = text.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", text):
        return text
    m = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/)"
                  r"([A-Za-z0-9_-]{11})", text)
    return m.group(1) if m else None


# ---------- Routes ----------
@app.route("/")
@app.route("/index.html")
def index():
    return render_template("index.html")


@app.route("/_ping")
@app.route("/api/_ping")
def ping():
    return jsonify({"ok": True, "msg": "alive", "ts": int(time.time())})


@app.route("/api/_debug")
@app.route("/_debug")
def api_debug():
    """Chạy fetch_video_data và trả chi tiết attempts."""
    vid = request.args.get("v", "eUMl-SOk7Yk")
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
        return jsonify({"ok": False, "error": "invalid video id"}), 400
    t0 = time.time()
    result = fetch_video_data(vid)
    result["elapsed"] = round(time.time() - t0, 2)
    return jsonify(result)


@app.route("/api/search")
@app.route("/search")
def api_search():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"ok": False, "error": "Thiếu q"}), 400

    video_id = get_video_id(q)
    if not video_id:
        return jsonify({
            "ok": False,
            "error": ("Dán URL YouTube trực tiếp "
                      "(VD: https://youtu.be/xxx). "
                      "Tên video không hỗ trợ để tránh timeout."),
        }), 400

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
        "s": data.get("stream_url") or "", "sb": sb_info,
        "ts": int(time.time()),
    })

    return jsonify({
        "ok": True,
        "video_id": video_id,
        "title": data["title"],
        "duration": data["duration"],
        "has_stream": bool(data.get("stream_url")),
        "has_storyboard": bool(sb_info),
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
        return jsonify({"ok": False, "error": "State không hợp lệ"}), 400

    sb_info = payload.get("sb")
    if not sb_info or not sb_info.get("levels"):
        return jsonify({"ok": False,
                        "error": "Video không có storyboard"}), 502

    lvls = sb_info["levels"]
    target = next((L for L in lvls
                   if L["level"] == sb_info.get("level")), lvls[0])
    img = storyboard_extract_frame(target, t_sec)
    if img is None:
        return jsonify({"ok": False,
                        "error": "Storyboard frame fail"}), 502

    resp = Response(img, mimetype="image/jpeg")
    resp.headers["X-Frame-Source"] = "storyboard"
    resp.headers["Cache-Control"] = "no-store"
    return resp


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=3000, debug=True)
