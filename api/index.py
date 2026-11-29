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
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from flask import Flask, request, jsonify, render_template, Response
from PIL import Image

app = Flask(__name__, template_folder="../templates")


@app.before_request
def _normalize_path():
    p = request.path or "/"
    for prefix in ("/api/index", "/api/index.py"):
        if p == prefix or p.startswith(prefix + "/"):
            rest = p[len(prefix):] or "/"
            request.environ["PATH_INFO"] = rest
            return


SECRET = os.environ.get("STATE_SECRET",
                        "esp32-yt-tft-secret-key-2024").encode()

WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
          "AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/131.0.0.0 Safari/537.36")

# ---- Public CORS relays (neutral HTTP proxies, không phải YouTube-specific) ----
CORS_PROXIES = [
    "https://api.allorigins.win/raw?url={}",
    "https://api.codetabs.com/v1/proxy?quest={}",
    "https://corsproxy.io/?url={}",
    "https://yacdn.org/proxy/{}",  # không encode
]

# ---- Innertube clients (backup) ----
CLIENTS = [
    {"name": "WEB", "id": 1, "ver": "2.20241120.01.00",
     "ua": WEB_UA, "extra": {}, "need_visitor": False},
    {"name": "WEB_EMBEDDED_PLAYER", "id": 56,
     "ver": "1.20241120.01.00", "ua": WEB_UA,
     "extra": {"clientScreen": "EMBED"}, "need_visitor": True},
    {"name": "ANDROID", "id": 3, "ver": "19.29.37",
     "ua": ("com.google.android.youtube/19.29.37 (Linux; U; "
            "Android 12) gzip"),
     "extra": {"androidSdkVersion": 32, "osName": "Android",
               "osVersion": "12"}, "need_visitor": False},
    {"name": "IOS", "id": 5, "ver": "19.29.1",
     "ua": ("com.google.ios.youtube/19.29.1 (iPhone16,2; "
            "U; CPU iOS 17_5_1 like Mac OS X;)"),
     "extra": {"deviceMake": "Apple", "deviceModel": "iPhone16,2",
               "osName": "iPhone", "osVersion": "17.5.1.21F90"},
     "need_visitor": False},
]


# ---------- Session ----------
def new_session() -> requests.Session:
    s = requests.Session()
    retry = Retry(total=2, backoff_factor=0.3,
                  status_forcelist=[500, 502, 503, 504])
    s.mount("https://", HTTPAdapter(max_retries=retry))
    s.headers.update({
        "User-Agent": WEB_UA,
        "Accept-Language": "en-US,en;q=0.9",
    })
    s.cookies.set("CONSENT", "YES+cb.20210328-17-p0.en+FX+000",
                  domain=".youtube.com")
    s.cookies.set("SOCS", "CAI", domain=".youtube.com")
    s.cookies.set("PREF", "hl=en&gl=US", domain=".youtube.com")
    return s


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


# ---------- Fetch HTML với proxy fallback ----------
def fetch_html(url: str, session: requests.Session,
               timeout: int = 15) -> str | None:
    """
    1. Thử direct (nhanh nếu IP không bị block)
    2. Thử qua từng CORS proxy
    Trả về text HTML hoặc None.
    """
    # Direct
    try:
        r = session.get(url, timeout=timeout, headers={
            "Accept": ("text/html,application/xhtml+xml,application/"
                       "xml;q=0.9,*/*;q=0.8"),
            "Referer": "https://www.youtube.com/",
        })
        if r.status_code == 200 and len(r.text) > 20000:
            if "ytInitialPlayerResponse" in r.text \
               or "videoId" in r.text:
                return r.text
        app.logger.info("direct %s -> HTTP %s len=%s",
                        url[:70], r.status_code, len(r.text))
    except Exception as e:
        app.logger.info("direct %s failed: %s", url[:70], e)

    # Proxies
    encoded = quote(url, safe="")
    for tpl in CORS_PROXIES:
        if "{}" not in tpl:
            continue
        proxy_url = tpl.format(encoded)
        try:
            r = requests.get(
                proxy_url, timeout=timeout + 15,
                headers={"User-Agent": WEB_UA,
                         "Accept": "text/html,*/*"})
            if r.status_code == 200 and len(r.text) > 20000:
                if ("ytInitialPlayerResponse" in r.text
                        or '"videoId"' in r.text):
                    app.logger.info("proxy %s OK (len=%s)",
                                    tpl.split("?")[0], len(r.text))
                    return r.text
                else:
                    app.logger.info(
                        "proxy %s: content không phải YT (len=%s)",
                        tpl.split("?")[0], len(r.text))
            else:
                app.logger.info("proxy %s -> HTTP %s len=%s",
                                tpl.split("?")[0], r.status_code,
                                len(r.text))
        except Exception as e:
            app.logger.info("proxy %s failed: %s",
                            tpl.split("?")[0], e)
    return None


# ---------- Parse ytInitialPlayerResponse ----------
def _extract_json_from_html(html: str, key: str = "ytInitialPlayerResponse") -> dict | None:
    if not html:
        return None
    # Tìm vị trí key, rồi scan từ { đầu tiên cho đến khi depth=0
    patterns = [
        rf'var\s+{re.escape(key)}\s*=\s*',
        rf'{re.escape(key)}"?\s*[:=]\s*',
        rf'"{re.escape(key)}"\s*:\s*',
    ]
    for pat in patterns:
        for m in re.finditer(pat, html):
            start = html.find("{", m.end())
            if start == -1:
                continue
            depth = 0
            end = -1
            in_str = False
            esc = False
            for i in range(start, min(len(html), start + 3_000_000)):
                ch = html[i]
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
            if end > 0:
                try:
                    return json.loads(html[start:end])
                except json.JSONDecodeError:
                    continue
    return None


# ---------- Scrape YouTube ----------
def scrape_watch_page(video_id: str, session: requests.Session) -> dict | None:
    for url in (
        f"https://www.youtube.com/watch?v={video_id}&hl=en&gl=US",
        f"https://m.youtube.com/watch?v={video_id}&hl=en&gl=US",
    ):
        html = fetch_html(url, session)
        if not html:
            continue
        if "Before you continue" in html or "consent.youtube.com" in html:
            app.logger.warning("consent wall tại %s", url[:60])
            continue
        pj = _extract_json_from_html(html, "ytInitialPlayerResponse")
        if pj and pj.get("videoDetails"):
            return pj
    return None


def scrape_embed_page(video_id: str, session: requests.Session) -> dict | None:
    for host in (
        f"https://www.youtube.com/embed/{video_id}?hl=en&gl=US",
        f"https://www.youtube-nocookie.com/embed/{video_id}?hl=en&gl=US",
    ):
        html = fetch_html(host, session)
        if not html:
            continue
        pj = _extract_json_from_html(html, "ytInitialPlayerResponse")
        if pj and pj.get("videoDetails"):
            return pj
        # Embed cũ dùng PLAYER_VARS
        m = re.search(r'"PLAYER_VARS"\s*:\s*', html)
        if m:
            start = html.find("{", m.end())
            if start != -1:
                depth = 0
                for i in range(start, min(len(html), start + 2_000_000)):
                    if html[i] == "{":
                        depth += 1
                    elif html[i] == "}":
                        depth -= 1
                        if depth == 0:
                            try:
                                pj2 = json.loads(html[start:i + 1])
                                if pj2.get("videoDetails"):
                                    return pj2
                            except Exception:
                                pass
                            break
    return None


def search_youtube(query: str, session: requests.Session) -> str | None:
    for url in (
        f"https://www.youtube.com/results?search_query={quote(query)}&hl=en&gl=US",
        f"https://m.youtube.com/results?search_query={quote(query)}&hl=en&gl=US",
    ):
        html = fetch_html(url, session)
        if not html:
            continue
        m = re.search(r'"videoId":"([A-Za-z0-9_-]{11})"', html)
        if m:
            return m.group(1)
    return None


# ---------- Innertube (backup cuối, dùng kèm proxy) ----------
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
        html = fetch_html("https://www.youtube.com/", session, timeout=10)
        if html:
            m = re.search(r'"visitorData":"([^"]+)"', html)
            if m:
                ctx["visitorData"] = m.group(1)
            m = re.search(r'"INNERTUBE_API_KEY":"([^"]+)"', html)
            if m:
                ctx["apiKey"] = m.group(1)
            m = re.search(r'"INNERTUBE_CLIENT_VERSION":"([^"]+)"', html)
            if m:
                ctx["clientVersion"] = m.group(1)
        _ctx_cache["value"] = ctx
        _ctx_cache["ts"] = now
    except Exception:
        pass
    return ctx


def call_player(video_id: str, client: dict, ctx: dict,
                session: requests.Session) -> dict | None:
    client_ctx = {
        "clientName": client["name"], "clientVersion": client["ver"],
        "hl": "en", "gl": "US", "utcOffsetMinutes": 0,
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
        "contentCheckOk": True, "racyCheckOk": True,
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
        r = session.post(url, json=body, headers=headers, timeout=15)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None


# ---------- Extract ----------
def extract_stream_url(pj: dict) -> str | None:
    st = pj.get("streamingData") or {}
    formats = (st.get("formats") or []) + (st.get("adaptiveFormats") or [])
    if not formats:
        return None
    for it in (18, 22, 160, 133, 134, 135):
        for f in formats:
            if int(f.get("itag", 0) or 0) == it and f.get("url"):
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


def extract_storyboards(pj: dict) -> list[dict]:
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


# ---------- Tổng hợp fetch ----------
def fetch_video_data(video_id: str) -> dict:
    s = new_session()

    def build(pj, source):
        d = pj.get("videoDetails") or {}
        return {
            "ok": True, "source": source, "player_json": pj,
            "stream_url": extract_stream_url(pj),
            "storyboards": extract_storyboards(pj),
            "title": d.get("title", "Unknown"),
            "duration": int(d.get("lengthSeconds") or 0),
        }

    # 1) Watch page (via proxy) - ưu tiên số 1
    pj = scrape_watch_page(video_id, s)
    if pj:
        data = build(pj, "watch_page")
        if data["stream_url"] or data["storyboards"]:
            return data
        app.logger.warning("watch_page OK nhưng thiếu stream/sb")

    # 2) Embed page (via proxy)
    pj = scrape_embed_page(video_id, s)
    if pj:
        data = build(pj, "embed_page")
        if data["stream_url"] or data["storyboards"]:
            return data

    # 3) Innertube (backup cuối)
    ctx = get_web_context(s)
    for client in CLIENTS:
        pj = call_player(video_id, client, ctx, s)
        if not pj:
            continue
        data = build(pj, f"innertube:{client['name']}")
        if data["stream_url"] or data["storyboards"]:
            return data

    return {
        "ok": False,
        "error": ("Tất cả nguồn đều thất bại: watch_page, embed_page, "
                  "innertube, kể cả qua CORS proxy. Video có thể bị "
                  "xóa/private, hoặc tất cả proxy đều bị rate limit. "
                  "Thử lại sau 1–2 phút."),
    }


# ---------- Storyboard frame ----------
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
            url = f"{url}?sqp={quote(level['sig'])}"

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
        app.logger.warning("storyboard frame err: %s", e)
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
            "-ss", f"{t:.3f}", "-i", stream_url,
            "-frames:v", "1",
            "-vf", "scale=320:240:force_original_aspect_ratio=decrease,"
                   "pad=320:240:(ow-iw)/2:(oh-ih)/2:color=black",
            "-q:v", str(quality), "-f", "image2", "-y", out,
        ]
        try:
            subprocess.run(cmd, timeout=20, stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE, check=True)
            if os.path.exists(out) and os.path.getsize(out) > 0:
                with open(out, "rb") as f:
                    return f.read()
        except Exception as e:
            app.logger.warning("ffmpeg err: %s", e)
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
                    "path": request.path})


@app.route("/_test")
@app.route("/api/_test")
def test_youtube():
    """Debug: kiểm tra proxy nào hoạt động."""
    vid = request.args.get("v", "eUMl-SOk7Yk")
    result = {}
    s = new_session()
    for name, url in (
        ("watch_direct", f"https://www.youtube.com/watch?v={vid}"),
        ("watch_allorigins",
         "https://api.allorigins.win/raw?url=" +
         quote(f"https://www.youtube.com/watch?v={vid}", safe="")),
        ("watch_codetabs",
         "https://api.codetabs.com/v1/proxy?quest=" +
         quote(f"https://www.youtube.com/watch?v={vid}", safe="")),
        ("watch_corsproxy",
         "https://corsproxy.io/?url=" +
         quote(f"https://www.youtube.com/watch?v={vid}", safe="")),
    ):
        try:
            r = requests.get(url, timeout=20, headers={"User-Agent": WEB_UA})
            txt = r.text or ""
            has_pj = "ytInitialPlayerResponse" in txt
            result[name] = {
                "status": r.status_code,
                "len": len(txt),
                "has_ytInitialPlayerResponse": has_pj,
                "preview": txt[:120],
            }
        except Exception as e:
            result[name] = {"error": str(e)[:200]}
    return jsonify(result)


@app.route("/api/search")
@app.route("/search")
def api_search():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"ok": False, "error": "Thiếu q"}), 400

    video_id = get_video_id(q)
    if not video_id:
        s = new_session()
        video_id = search_youtube(q, s)
        if not video_id:
            return jsonify({
                "ok": False,
                "error": ("Không tìm được video theo tên (search cần "
                          "proxy, có thể bị rate limit). "
                          "Hãy dán URL YouTube trực tiếp vào ô tìm kiếm."),
            }), 404

    data = fetch_video_data(video_id)
    if not data.get("ok"):
        return jsonify({
            "ok": False,
            "error": data.get("error", "Unknown"),
            "video_id": video_id,
        }), 502

    stream_url = data["stream_url"]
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
        "s": stream_url or "", "sb": sb_info,
        "ts": int(time.time()),
    })
    return jsonify({
        "ok": True, "video_id": video_id,
        "title": data["title"], "duration": data["duration"],
        "has_stream": bool(stream_url),
        "has_storyboard": bool(sb_info),
        "source": data["source"], "state": token,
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


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=3000, debug=True)
