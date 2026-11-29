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

CORS_PROXIES = [
    "https://api.allorigins.win/raw?url={}",
    "https://api.codetabs.com/v1/proxy?quest={}",
    "https://corsproxy.io/?url={}",
]


# ============ SESSION ============
def new_session():
    s = requests.Session()
    s.headers.update({
        "User-Agent": WEB_UA,
        "Accept-Language": "en-US,en;q=0.9",
    })
    s.cookies.set("CONSENT", "YES+cb.20210328-17-p0.en+FX+000",
                  domain=".youtube.com")
    s.cookies.set("SOCS", "CAI", domain=".youtube.com")
    s.cookies.set("PREF", "hl=en&gl=US", domain=".youtube.com")
    return s


# ============ STATE ============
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


# ============ FETCH ============
def _fetch_one(url, timeout):
    try:
        r = requests.get(url, timeout=timeout, headers={
            "User-Agent": WEB_UA,
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        })
        if r.status_code == 200 and len(r.text or "") > 20000:
            return r.text
        app.logger.warning("fetch_one %s -> HTTP %s len=%s",
                           url[:70], r.status_code, len(r.text or ""))
    except Exception as e:
        app.logger.warning("fetch_one %s err: %s", url[:70], e)
    return None


def _race_fetch(urls, total_budget):
    start = time.time()
    with ThreadPoolExecutor(max_workers=len(urls)) as ex:
        futures = {ex.submit(_fetch_one, u, 6.0): u for u in urls}
        try:
            for fut in as_completed(futures,
                                    timeout=max(1, total_budget)):
                body = fut.result()
                if body:
                    for f in futures:
                        f.cancel()
                    return body
                if time.time() - start > total_budget:
                    break
        except Exception as e:
            app.logger.warning("race timeout: %s", e)
    return None


def _is_consent_or_block(html):
    if not html:
        return True
    low = html.lower()
    for m in ("before you continue", "consent.youtube.com",
              "sign in to confirm", "unusual traffic",
              "our systems have detected", "not a bot"):
        if m in low:
            return True
    return False


def fetch_html_parallel(urls, total_budget=6.0):
    body = _race_fetch(urls, total_budget)
    if not body:
        return None
    if not _is_consent_or_block(body):
        return body
    # Retry 1 lần với query ép bypass
    app.logger.warning("consent/block, retry")
    urls2 = [(u + ("&bpctr=9999999999&has_verified=1"
                   if "?" in u else "?bpctr=9999999999&has_verified=1"))
             for u in urls[:4]]
    body2 = _race_fetch(urls2, max(2.0, total_budget - 2.0))
    return body2 or body


def yt_urls_for(video_id):
    watch = f"https://www.youtube.com/watch?v={video_id}&hl=en&gl=US"
    embed = f"https://www.youtube.com/embed/{video_id}?hl=en&gl=US"
    enc_w = quote(watch, safe="")
    enc_e = quote(embed, safe="")
    urls = [watch, embed]
    for tpl in CORS_PROXIES:
        urls.append(tpl.format(enc_w))
        urls.append(tpl.format(enc_e))
    return urls


# ============ PARSE ============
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


def extract_player_json(html):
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
    m = re.search(r'"PLAYER_VARS"\s*:\s*', html)
    if m:
        start = html.find("{", m.end())
        if start != -1:
            pj = _balanced_json(html, start)
            if isinstance(pj, dict) and pj.get("videoDetails"):
                return pj
    return None


def extract_stream_url(pj):
    st = pj.get("streamingData") or {}
    formats = (st.get("formats") or []) + (st.get("adaptiveFormats") or [])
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


# ============ MAIN FETCH ============
def fetch_video_data(video_id):
    html = fetch_html_parallel(yt_urls_for(video_id), total_budget=8.0)
    if not html:
        return {"ok": False,
                "error": "Không fetch được YouTube trong 8s.",
                "code": "FETCH_FAIL"}

    low = html.lower()
    if "before you continue" in low or "consent.youtube.com" in low:
        return {"ok": False, "code": "CONSENT_WALL",
                "error": ("Proxy trả trang CONSENT (EU cookie wall). "
                          "Đổi region Vercel sang sin1/hkg1.")}
    if ("sign in to confirm" in low or "not a bot" in low
            or "unusual traffic" in low):
        return {"ok": False, "code": "BOT_BLOCK",
                "error": "Proxy trả trang BOT-BLOCK. Chờ 2-5 phút."}

    pj = extract_player_json(html)
    if not pj:
        return {"ok": False, "code": "NO_PLAYER_JSON",
                "error": (f"Không có ytInitialPlayerResponse trong "
                          f"HTML ({len(html)}B). Mở /api/_debug để xem."),
                "html_len": len(html),
                "has_ytInitialData": "ytInitialData" in html,
                "has_video_id": video_id in html}

    details = pj.get("videoDetails") or {}
    sb = extract_storyboards(pj)
    stream = extract_stream_url(pj)
    ps = (pj.get("playabilityStatus") or {})
    pstatus = ps.get("status")
    preason = ps.get("reason", "")

    if not sb and not stream:
        if pstatus == "LOGIN_REQUIRED":
            return {"ok": False, "code": "LOGIN_REQUIRED",
                    "error": f"Yêu cầu đăng nhập: {preason}"}
        if pstatus == "AGE_VERIFICATION_REQUIRED":
            return {"ok": False, "code": "AGE_GATE",
                    "error": "Video 18+"}
        if pstatus == "UNPLAYABLE":
            return {"ok": False, "code": "UNPLAYABLE",
                    "error": f"Không phát được: {preason}"}
        return {"ok": False, "code": "NO_STREAM_NO_SB",
                "error": ("Player có videoDetails nhưng không có "
                          "storyboard/stream."),
                "playability_status": pstatus}

    return {"ok": True,
            "title": details.get("title", "Unknown"),
            "duration": int(details.get("lengthSeconds") or 0),
            "stream_url": stream,
            "storyboards": sb}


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


# ============ SEARCH ============
def search_youtube_id(query):
    q = quote(query, safe="")
    urls = [
        f"https://www.youtube.com/results?search_query={q}&hl=en&gl=US",
        f"https://m.youtube.com/results?search_query={q}&hl=en&gl=US",
    ]
    for tpl in CORS_PROXIES:
        urls.append(tpl.format(quote(urls[0], safe="")))
    html = fetch_html_parallel(urls, total_budget=6.0)
    if not html:
        return None
    m = re.search(r'"videoId":"([A-Za-z0-9_-]{11})"', html)
    return m.group(1) if m else None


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
    return jsonify({"ok": True, "msg": "alive", "ts": int(time.time())})


@app.route("/api/_debug")
@app.route("/_debug")
def api_debug():
    vid = request.args.get("v", "eUMl-SOk7Yk")
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
        return jsonify({"ok": False, "error": "video id sai"}), 400
    html = fetch_html_parallel(yt_urls_for(vid), total_budget=8.0)
    if not html:
        return jsonify({"ok": False, "error": "fetch fail"})
    low = html.lower()
    return jsonify({
        "ok": True,
        "len": len(html),
        "markers": {
            "has_ytInitialPlayerResponse":
                "ytInitialPlayerResponse" in html,
            "has_ytInitialData": "ytInitialData" in html,
            "video_id_in_html": vid in html,
            "consent_wall": ("before you continue" in low
                             or "consent.youtube.com" in low),
            "bot_block": ("sign in to confirm" in low
                          or "unusual traffic" in low
                          or "not a bot" in low),
            "age_gate": "age" in low and "restricted" in low,
        },
        "head": html[:3000],
    })


@app.route("/api/search")
@app.route("/search")
def api_search():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"ok": False, "error": "Thiếu q"}), 400

    video_id = get_video_id(q)
    if not video_id:
        video_id = search_youtube_id(q)
        if not video_id:
            return jsonify({
                "ok": False,
                "error": "Không tìm được video theo tên. Dán URL trực tiếp.",
            }), 404

    data = fetch_video_data(video_id)
    if not data.get("ok"):
        return jsonify({
            "ok": False,
            "error": data.get("error", "Unknown"),
            "code": data.get("code"),
            "video_id": video_id,
            "debug": {k: v for k, v in data.items()
                      if k not in ("ok", "error", "code")},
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
