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

CORS_PROXIES_GET = [
    "https://api.allorigins.win/raw?url={}",
    "https://api.codetabs.com/v1/proxy?quest={}",
    "https://corsproxy.io/?url={}",
]
CORS_PROXIES_POST = [
    "https://api.allorigins.win/raw?url={}",
    "https://corsproxy.io/?url={}",
]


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


# ---------- JSON parsing ----------
def _balanced_json(text, start, max_len=3_000_000):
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


def extract_player_json_from_html(html):
    if not html:
        return None
    for m in re.finditer(
            r'(?:var\s+)?(?:window\.)?["\']?ytInitialPlayerResponse'
            r'["\']?\s*[:=]\s*', html):
        start = html.find("{", m.end())
        if start == -1:
            continue
        pj = _balanced_json(html, start)
        if isinstance(pj, dict) and pj.get("videoDetails"):
            return pj
    return None


def parse_pbj_response(text):
    try:
        data = json.loads(text)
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
                pr = plr.get("response")
                if isinstance(pr, dict) and pr.get("videoDetails"):
                    return pr
    elif isinstance(data, dict):
        pr = data.get("playerResponse")
        if isinstance(pr, dict) and pr.get("videoDetails"):
            return pr
    return None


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


# ---------- 4 tầng fetch ----------
def try_direct_player(vid):
    url = (f"https://www.youtube.com/youtubei/v1/player"
           f"?key={INNERTUBE_KEY}&prettyPrint=false")
    try:
        s = new_session()
        r = s.post(url, json=build_player_body(vid),
                   headers=build_player_headers(), timeout=8)
        if r.status_code == 200:
            j = r.json()
            if j.get("videoDetails"):
                return j
        app.logger.warning("direct: HTTP %s", r.status_code)
    except Exception as e:
        app.logger.warning("direct err: %s", e)
    return None


def try_proxy_player(vid):
    url = (f"https://www.youtube.com/youtubei/v1/player"
           f"?key={INNERTUBE_KEY}&prettyPrint=false")
    enc = quote(url, safe="")
    body = build_player_body(vid)
    headers = build_player_headers()
    for tpl in CORS_PROXIES_POST:
        try:
            r = requests.post(tpl.format(enc), json=body,
                              headers=headers, timeout=15)
            if r.status_code == 200:
                try:
                    j = json.loads(r.text)
                    if isinstance(j, dict) and j.get("videoDetails"):
                        return j
                except Exception:
                    pass
            app.logger.warning("proxy %s: HTTP %s",
                               tpl.split("/")[2], r.status_code)
        except Exception as e:
            app.logger.warning("proxy %s err: %s",
                               tpl.split("/")[2], e)
    return None


def try_pbj(vid):
    """GET youtube.com/watch?v=X&pbj=1 → YouTube trả JSON (player response)."""
    url = f"https://www.youtube.com/watch?v={vid}&pbj=1&hl=en&gl=US"
    enc = quote(url, safe="")
    urls = [url] + [tpl.format(enc) for tpl in CORS_PROXIES_GET]

    def fetch(u):
        try:
            r = requests.get(u, timeout=10, headers={
                "User-Agent": WEB_UA,
                "Accept": "application/json, */*",
                "Accept-Language": "en-US,en;q=0.9",
            })
            if r.status_code == 200 and len(r.text) > 5000:
                return r.text
        except Exception:
            pass
        return None

    start = time.time()
    with ThreadPoolExecutor(max_workers=len(urls)) as ex:
        futures = {ex.submit(fetch, u): u for u in urls}
        try:
            for fut in as_completed(futures, timeout=12):
                text = fut.result()
                if text:
                    pj = parse_pbj_response(text)
                    if pj:
                        return pj
                if time.time() - start > 12:
                    break
        except Exception:
            pass
    return None


def try_html(vid):
    watch = (f"https://www.youtube.com/watch?v={vid}"
             f"&hl=en&gl=US&bpctr=9999999999")
    embed = f"https://www.youtube.com/embed/{vid}?hl=en&gl=US"
    urls = [watch, embed]
    for tpl in CORS_PROXIES_GET:
        urls.append(tpl.format(quote(watch, safe="")))
        urls.append(tpl.format(quote(embed, safe="")))

    def fetch(u):
        try:
            r = requests.get(u, timeout=10, headers={
                "User-Agent": WEB_UA,
                "Accept": "text/html,*/*",
                "Accept-Language": "en-US,en;q=0.9",
            })
            if r.status_code == 200 and len(r.text) > 20000:
                return r.text
        except Exception:
            pass
        return None

    start = time.time()
    with ThreadPoolExecutor(max_workers=len(urls)) as ex:
        futures = {ex.submit(fetch, u): u for u in urls}
        try:
            for fut in as_completed(futures, timeout=12):
                text = fut.result()
                if text:
                    pj = extract_player_json_from_html(text)
                    if pj:
                        return pj
                if time.time() - start > 12:
                    break
        except Exception:
            pass
    return None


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


def fetch_video_data(vid):
    attempts = {}
    pj = None
    source = None

    for name, fn in (
        ("direct_player", try_direct_player),
        ("proxy_player", try_proxy_player),
        ("pbj", try_pbj),
        ("html", try_html),
    ):
        try:
            result = fn(vid)
            if result:
                pj = result
                source = name
                app.logger.info("got player via %s", name)
                break
            attempts[name] = "no result"
        except Exception as e:
            attempts[name] = str(e)[:100]

    if not pj:
        return {"ok": False, "code": "ALL_FAILED",
                "error": ("Cả 4 cách đều fail (direct_player, "
                          "proxy_player, pbj, html). Chạy "
                          "/api/_debug?v=xxx để xem chi tiết."),
                "attempts": attempts}

    details = pj.get("videoDetails") or {}
    sb = extract_storyboards(pj)
    stream = extract_stream_url(pj)
    ps = pj.get("playabilityStatus") or {}

    if not sb and not stream:
        return {"ok": False, "code": ps.get("status", "NO_DATA"),
                "error": ps.get("reason", "Không có storyboard/stream"),
                "source": source, "attempts": attempts}

    return {"ok": True, "source": source,
            "title": details.get("title", "Unknown"),
            "duration": int(details.get("lengthSeconds") or 0),
            "stream_url": stream, "storyboards": sb}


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
        r = requests.get(url, timeout=8, headers={"User-Agent": WEB_UA})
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
    """Test TẤT CẢ 4 chiến lược, trả kết quả chi tiết."""
    vid = request.args.get("v", "eUMl-SOk7Yk")
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
        return jsonify({"ok": False, "error": "invalid video id"}), 400

    results = {}

    # 1. Direct POST
    try:
        url = (f"https://www.youtube.com/youtubei/v1/player"
               f"?key={INNERTUBE_KEY}&prettyPrint=false")
        s = new_session()
        r = s.post(url, json=build_player_body(vid),
                   headers=build_player_headers(), timeout=8)
        results["direct_player"] = {
            "status": r.status_code,
            "len": len(r.text),
            "has_videoDetails": '"videoDetails"' in r.text,
            "preview": r.text[:200],
        }
    except Exception as e:
        results["direct_player"] = {"error": str(e)[:200]}

    # 2. Proxy POST
    for tpl in CORS_PROXIES_POST:
        name = tpl.split("/")[2]
        try:
            url = (f"https://www.youtube.com/youtubei/v1/player"
                   f"?key={INNERTUBE_KEY}&prettyPrint=false")
            enc = quote(url, safe="")
            r = requests.post(tpl.format(enc), json=build_player_body(vid),
                              headers=build_player_headers(), timeout=15)
            results[f"proxy_player:{name}"] = {
                "status": r.status_code,
                "len": len(r.text),
                "has_videoDetails": '"videoDetails"' in r.text,
                "preview": r.text[:200],
            }
        except Exception as e:
            results[f"proxy_player:{name}"] = {"error": str(e)[:200]}

    # 3. pbj GET
    try:
        url = f"https://www.youtube.com/watch?v={vid}&pbj=1&hl=en&gl=US"
        s = new_session()
        r = s.get(url, timeout=10,
                  headers={"Accept": "application/json, */*"})
        results["pbj_direct"] = {
            "status": r.status_code,
            "len": len(r.text),
            "has_playerResponse": '"playerResponse"' in r.text,
            "preview": r.text[:200],
        }
    except Exception as e:
        results["pbj_direct"] = {"error": str(e)[:200]}

    return jsonify({"video_id": vid, "results": results})


@app.route("/api/search")
@app.route("/search")
def api_search():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"ok": False, "error": "Thiếu q"}), 400

    video_id = get_video_id(q)
    if not video_id:
        return jsonify({"ok": False,
                        "error": ("Dán URL YouTube trực tiếp "
                                  "(hỗ trợ tên video đã tắt vì cần "
                                  "thêm round-trip proxy).")}), 400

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
