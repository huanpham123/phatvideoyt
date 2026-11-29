# api/index.py
"""Flask API: YouTube metadata/stream extraction and 320x240 JPEG frames.

Important deployment notes:
- Set YT_PROXY in the Render environment. There is deliberately no hard-coded
  proxy credential fallback in this file.
- All outbound requests made by this app (yt-dlp, requests, thumbnails,
  storyboards, relay requests and FFmpeg) use YT_PROXY. The app fails closed
  rather than silently connecting directly when YT_PROXY is missing.
- This code does not attempt to evade YouTube bot checks, rotate proxy IPs,
  spoof device identities, or bypass access restrictions. A proxy cannot
  guarantee that YouTube will provide a playable stream.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import logging
import importlib.metadata
import os
import re
import shutil
import subprocess
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Iterable, Optional, Tuple
from urllib.parse import quote, urlsplit

import requests
from flask import Flask, Response, jsonify, render_template, request
from PIL import Image, UnidentifiedImageError
from requests.exceptions import (
    ConnectTimeout,
    ConnectionError as RequestsConnectionError,
    HTTPError,
    ProxyError,
    ReadTimeout,
    RequestException,
    SSLError,
    Timeout,
)

try:
    import yt_dlp
    from yt_dlp.utils import DownloadError
except ImportError:  # Let /_ping explain the missing optional dependency.
    yt_dlp = None
    DownloadError = Exception  # type: ignore[misc,assignment]


# ---------------------------------------------------------------------------
# Flask / logging
# ---------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__, template_folder=os.path.join(BASE_DIR, "..", "templates"))
app.config["JSON_SORT_KEYS"] = False

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper())


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
        return max(minimum, min(maximum, value))
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


# Do not hard-code a proxy password in source control. Put the complete URL in
# Render > Environment > YT_PROXY and rotate any credential previously pasted
# into chats, logs, screenshots, source files, or Git history.
YT_PROXY = os.getenv("YT_PROXY", "").strip() or None
REQUIRE_PROXY = _env_bool("REQUIRE_PROXY", True)

# Optional relay. Requests to this URL also go through YT_PROXY. Note that a
# Worker makes its own outbound YouTube request from the Worker network; the
# Render proxy only proxies the Render -> Worker leg.
WORKER_URL = os.getenv("WORKER_URL", "").strip() or None

WEB_UA = os.getenv(
    "YT_USER_AGENT",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36",
)

HTTP_TIMEOUT = _env_int("YT_HTTP_TIMEOUT", 15, 3, 60)
YTDLP_TIMEOUT = _env_int("YTDLP_TIMEOUT", 25, 5, 120)
FFMPEG_TIMEOUT = _env_int("FFMPEG_TIMEOUT", 30, 5, 120)
STATE_TTL_SECONDS = _env_int("STATE_TTL_SECONDS", 7200, 60, 86400)
MAX_IMAGE_BYTES = _env_int("MAX_IMAGE_BYTES", 12 * 1024 * 1024, 1024, 50 * 1024 * 1024)

# Optional documented yt-dlp client selection. Leave empty to let the installed
# yt-dlp version choose its maintained defaults. If set, supply a comma-separated
# list of documented client names; this is for compatibility testing, not bot
# verification bypass. Example: YT_PLAYER_CLIENTS=web,web_safari
YT_PLAYER_CLIENTS = [
    item.strip() for item in os.getenv("YT_PLAYER_CLIENTS", "").split(",")
    if item.strip()
]

# A long random secret should be configured in Render as STATE_SECRET.
_STATE_SECRET_RAW = os.getenv("STATE_SECRET", "").strip()
STATE_SECRET_IS_CONFIGURED = bool(_STATE_SECRET_RAW)
SECRET = (_STATE_SECRET_RAW or "development-only-change-this-secret").encode("utf-8")


# ---------------------------------------------------------------------------
# Error classification / safe diagnostics
# ---------------------------------------------------------------------------
class ProxyConfigurationError(RuntimeError):
    pass


def _safe_error_text(value: Any, limit: int = 500) -> str:
    """Remove URL userinfo before returning exception messages to clients."""
    text = str(value or "")
    # Hide credentials in URLs such as http://user:pass@host:port.
    text = re.sub(
        r"(https?://)([^/@\s]+)@",
        r"\1***:***@",
        text,
        flags=re.IGNORECASE,
    )
    # Also hide common proxy URL query-style secrets.
    text = re.sub(r"(?i)(password|passwd|token)=([^&\s]+)", r"\1=***", text)
    return text[:limit]


def classify_network_error(exc: BaseException) -> Dict[str, str]:
    raw = str(exc)
    low = raw.lower()

    if isinstance(exc, ProxyError) or "proxyerror" in low or "proxy error" in low:
        if "407" in low or "proxy authentication" in low:
            code = "proxy_auth_407"
            message = "Proxy từ chối xác thực (HTTP 407). Kiểm tra username/password và whitelist IP trên nhà cung cấp proxy."
        else:
            code = "proxy_connection_error"
            message = "Không thể kết nối qua proxy. Kiểm tra host/port, trạng thái proxy và firewall."
    elif isinstance(exc, (ConnectTimeout, ReadTimeout, Timeout)) or "timed out" in low or "timeout" in low:
        code = "proxy_or_network_timeout"
        message = "Kết nối bị timeout. Kiểm tra proxy, thời gian phản hồi và giới hạn mạng của hosting."
    elif isinstance(exc, SSLError) or "ssl" in low or "tls" in low:
        code = "tls_error"
        message = "Lỗi bắt tay TLS/SSL qua đường mạng hoặc proxy."
    elif isinstance(exc, RequestsConnectionError):
        code = "connection_error"
        message = "Không thiết lập được kết nối TCP tới đích hoặc proxy."
    elif isinstance(exc, HTTPError):
        code = "http_error"
        message = "Máy chủ trả về mã HTTP lỗi."
    else:
        code = "request_error"
        message = "Lỗi mạng trong khi thực hiện request."

    return {"code": code, "message": message, "detail": _safe_error_text(raw)}


def require_proxy() -> str:
    if not YT_PROXY:
        if REQUIRE_PROXY:
            raise ProxyConfigurationError(
                "YT_PROXY chưa được cấu hình. Hãy thêm biến môi trường YT_PROXY trên Render."
            )
        return ""
    return YT_PROXY


def _proxy_map() -> Dict[str, str]:
    proxy = require_proxy()
    return {"http": proxy, "https": proxy} if proxy else {}


def make_session() -> requests.Session:
    """Create a requests session which cannot silently fall back to direct egress."""
    session = requests.Session()
    session.trust_env = False  # Do not inherit unknown proxy settings from host.
    session.headers.update(
        {
            "User-Agent": WEB_UA,
            "Accept-Language": "en-US,en;q=0.9,vi;q=0.7",
            "Accept": "*/*",
        }
    )
    session.proxies.update(_proxy_map())
    return session


def request_via_proxy(
    method: str,
    url: str,
    *,
    timeout: Optional[int] = None,
    headers: Optional[Dict[str, str]] = None,
    stream: bool = False,
    allow_redirects: bool = True,
    **kwargs: Any,
) -> requests.Response:
    """All requests-based outbound HTTP goes through the configured proxy."""
    session = make_session()
    try:
        response = session.request(
            method=method.upper(),
            url=url,
            timeout=timeout or HTTP_TIMEOUT,
            headers=headers,
            stream=stream,
            allow_redirects=allow_redirects,
            **kwargs,
        )
        return response
    finally:
        # Keep response usable by caller; closing the session is safe after a
        # response has been received, but streaming responses need the adapter.
        # All uses below consume the body before leaving the helper's caller.
        session.close()


def proxy_connectivity_test(timeout: int = 10) -> Dict[str, Any]:
    """Check proxy -> YouTube connectivity; this does not test video extraction."""
    started = time.time()
    try:
        response = request_via_proxy(
            "GET",
            "https://www.youtube.com/generate_204",
            timeout=timeout,
            allow_redirects=True,
        )
        status = response.status_code
        response.close()
        result = {
            "ok": status in (200, 204, 301, 302),
            "stage": "proxy_to_youtube",
            "http_status": status,
            "elapsed": round(time.time() - started, 2),
        }
        if status == 407:
            result.update({"code": "proxy_auth_407", "error": "Proxy xác thực thất bại (407)."})
        elif status in (403, 429):
            result.update(
                {
                    "code": f"youtube_http_{status}",
                    "error": f"Proxy kết nối được nhưng YouTube trả HTTP {status}; IP có thể bị hạn chế hoặc rate-limit.",
                }
            )
        elif not result["ok"]:
            result.update({"code": f"http_{status}", "error": f"YouTube trả HTTP {status}."})
        return result
    except ProxyConfigurationError as exc:
        return {"ok": False, "stage": "proxy_config", "code": "proxy_not_configured", "error": str(exc)}
    except RequestException as exc:
        return {"ok": False, "stage": "proxy_to_youtube", **classify_network_error(exc)}
    except Exception as exc:  # Defensive diagnostic boundary.
        return {
            "ok": False,
            "stage": "proxy_to_youtube",
            "code": "unexpected_error",
            "error": _safe_error_text(exc),
        }


# ---------------------------------------------------------------------------
# Signed state token
# ---------------------------------------------------------------------------
def make_state(payload: Dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    sig = hmac.new(SECRET, raw, hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(sig + raw).decode("ascii").rstrip("=")


def read_state(token: str) -> Dict[str, Any]:
    try:
        padding = "=" * (-len(token) % 4)
        data = base64.urlsafe_b64decode(token + padding)
        if len(data) <= 16:
            return {}
        sig, raw = data[:16], data[16:]
        expected = hmac.new(SECRET, raw, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(sig, expected):
            return {}
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            return {}
        created = int(payload.get("ts") or 0)
        if not created or time.time() - created > STATE_TTL_SECONDS:
            return {}
        return payload
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# YouTube page/player JSON parsing (metadata/storyboard fallback only)
# ---------------------------------------------------------------------------
def _balanced_json(text: str, start: int, max_len: int = 5_000_000) -> Optional[Dict[str, Any]]:
    depth = 0
    in_string = False
    escaped = False
    end = -1
    stop = min(len(text), start + max_len)
    for index in range(start, stop):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                end = index + 1
                break
    if end < 0:
        return None
    try:
        value = json.loads(text[start:end])
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        return None


def extract_player_from_html(html: str) -> Optional[Dict[str, Any]]:
    if not html:
        return None
    patterns = (
        r"ytInitialPlayerResponse\s*=\s*",
        r'"ytInitialPlayerResponse"\s*:\s*',
    )
    for pattern in patterns:
        match = re.search(pattern, html)
        if not match:
            continue
        start = html.find("{", match.end())
        if start >= 0:
            player = _balanced_json(html, start)
            if player and player.get("videoDetails"):
                return player
    return None


def extract_storyboards(player: Dict[str, Any]) -> list[Dict[str, Any]]:
    try:
        spec = (
            (player.get("storyboards") or {})
            .get("playerStoryboardSpecRenderer", {})
            .get("spec")
        )
        if not spec:
            return []
        parts = spec.split("|")
        base = parts[0]
        output: list[Dict[str, Any]] = []
        for level_index, part in enumerate(parts[1:]):
            fields = part.split("#")
            if len(fields) < 8:
                continue
            try:
                output.append(
                    {
                        "level": level_index,
                        "w": int(fields[0]),
                        "h": int(fields[1]),
                        "count": int(fields[2]),
                        "cols": int(fields[3]),
                        "rows": int(fields[4]),
                        "interval": int(fields[5]),
                        "name": fields[6],
                        "sig": fields[7],
                        "base": base,
                    }
                )
            except (TypeError, ValueError):
                continue
        return output
    except Exception:
        app.logger.exception("storyboard metadata parse failed")
        return []


def extract_stream_url_from_player(player: Dict[str, Any]) -> Optional[str]:
    """Only use explicit URLs; yt-dlp is responsible for deciphering signatures."""
    streaming = player.get("streamingData") or {}
    formats = list(streaming.get("formats") or []) + list(streaming.get("adaptiveFormats") or [])
    for item in formats:
        if item.get("url") and "signatureCipher" not in item and "cipher" not in item:
            return item["url"]
    return None


def _build_player_result(player: Dict[str, Any], source: str) -> Optional[Dict[str, Any]]:
    if not player:
        return None
    details = player.get("videoDetails") or {}
    stream_url = extract_stream_url_from_player(player)
    storyboards = extract_storyboards(player)
    status = player.get("playabilityStatus") or {}
    if not stream_url and not storyboards:
        return None
    try:
        duration = int(details.get("lengthSeconds") or 0)
    except (TypeError, ValueError):
        duration = 0
    return {
        "ok": True,
        "source": source,
        "title": details.get("title") or "Unknown",
        "duration": duration,
        "stream_url": stream_url,
        "stream_headers": {"User-Agent": WEB_UA, "Referer": "https://www.youtube.com/"},
        "storyboards": storyboards,
        "playability_status": status.get("status"),
        "playability_reason": _safe_error_text(status.get("reason"), 250) if status.get("reason") else None,
    }


# ---------------------------------------------------------------------------
# yt-dlp
# ---------------------------------------------------------------------------
def _ytdlp_options() -> Dict[str, Any]:
    proxy = require_proxy()
    options: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "cachedir": False,
        "noprogress": True,
        "socket_timeout": YTDLP_TIMEOUT,
        "retries": 1,
        "fragment_retries": 1,
        "extractor_retries": 1,
        "ignoreerrors": False,
        "nocheckcertificate": False,
        # Prefer a single H.264/MP4 video stream suitable for server-side frame
        # extraction. Fall back to other available formats when necessary.
        "format": (
            "best[height<=360][ext=mp4]/"
            "bestvideo[height<=360][ext=mp4]/"
            "best[height<=480]/best"
        ),
        "format_sort": ["res:360", "vcodec:h264", "ext:mp4", "br"],
        "http_headers": {
            "User-Agent": WEB_UA,
            "Accept-Language": "en-US,en;q=0.9,vi;q=0.7",
            "Referer": "https://www.youtube.com/",
        },
        "proxy": proxy,
    }

    # Do not hard-code a rotating list of clients. yt-dlp's current defaults
    # are maintained with the extractor; an explicit client list is optional
    # for compatibility debugging and can be set in Render if required.
    if YT_PLAYER_CLIENTS:
        options["extractor_args"] = {
            "youtube": {"player_client": YT_PLAYER_CLIENTS}
        }
    return options


def _select_ytdlp_stream(info: Dict[str, Any]) -> Tuple[Optional[str], Dict[str, str]]:
    candidates: list[Dict[str, Any]] = []
    for key in ("requested_downloads", "requested_formats", "formats"):
        value = info.get(key)
        if isinstance(value, list):
            candidates.extend(item for item in value if isinstance(item, dict))

    # A selected single-format result often exposes info['url'] directly.
    if info.get("url"):
        selected_headers = info.get("http_headers") or {}
        return str(info["url"]), _normalize_http_headers(selected_headers)

    # For multi-format results, select the first video-bearing format.
    candidates.sort(
        key=lambda item: (
            0 if item.get("vcodec") not in (None, "none") else 1,
            0 if item.get("ext") == "mp4" else 1,
            abs(int(item.get("height") or 360) - 360),
        )
    )
    for item in candidates:
        url = item.get("url")
        if url and item.get("vcodec") != "none":
            headers = item.get("http_headers") or info.get("http_headers") or {}
            return str(url), _normalize_http_headers(headers)

    return None, {}


def _normalize_http_headers(headers: Any) -> Dict[str, str]:
    allowed = {"user-agent", "referer", "origin", "accept", "accept-language"}
    result: Dict[str, str] = {}
    if isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).lower() in allowed and value is not None:
                result[str(key)] = str(value)
    result.setdefault("User-Agent", WEB_UA)
    result.setdefault("Referer", "https://www.youtube.com/")
    return result


def classify_ytdlp_error(exc: BaseException) -> Dict[str, str]:
    detail = _safe_error_text(exc, 700)
    low = detail.lower()

    if "407" in low or "proxy authentication" in low:
        return {
            "code": "proxy_auth_407",
            "message": "Proxy Webshare trả HTTP 407: thông tin xác thực không hợp lệ hoặc IP chưa được cho phép.",
            "detail": detail,
        }
    if "proxyerror" in low or "tunnel connection failed" in low or "proxy connection" in low:
        return {
            "code": "proxy_connection_error",
            "message": "yt-dlp không kết nối được qua proxy.",
            "detail": detail,
        }
    if "timed out" in low or "timeout" in low:
        return {
            "code": "proxy_or_network_timeout",
            "message": "yt-dlp bị timeout khi kết nối hoặc đọc dữ liệu.",
            "detail": detail,
        }
    if "http error 403" in low or "403: forbidden" in low or "status code 403" in low:
        return {
            "code": "youtube_http_403",
            "message": "YouTube/CDN trả HTTP 403. Link có thể hết hạn, IP bị hạn chế hoặc yêu cầu HTTP headers/cookie hợp lệ.",
            "detail": detail,
        }
    if "sign in to confirm you’re not a bot" in low or "sign in to confirm you are not a bot" in low or "not a bot" in low:
        return {
            "code": "youtube_bot_check",
            "message": "YouTube yêu cầu xác minh người dùng. Proxy không đảm bảo vượt qua được bước này.",
            "detail": detail,
        }
    if "requested format is not available" in low or "no video formats found" in low:
        return {
            "code": "format_unavailable",
            "message": "Không có định dạng video phù hợp với bộ lọc format hiện tại.",
            "detail": detail,
        }
    if "nsig extraction failed" in low or "signature extraction failed" in low or "challenge solving failed" in low:
        return {
            "code": "signature_or_js_challenge_error",
            "message": "yt-dlp không giải được chữ ký/challenge của player. Hãy cập nhật yt-dlp và cài JS runtime theo tài liệu chính thức.",
            "detail": detail,
        }
    if "private video" in low or "video is private" in low:
        return {"code": "video_private", "message": "Video đang ở chế độ riêng tư.", "detail": detail}
    if "video unavailable" in low or "this video is unavailable" in low:
        return {"code": "video_unavailable", "message": "YouTube báo video không khả dụng.", "detail": detail}
    return {"code": "ytdlp_extract_error", "message": "yt-dlp không trích xuất được video.", "detail": detail}


def try_ytdlp(video_id: str) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    if yt_dlp is None:
        return None, {"ok": False, "code": "ytdlp_not_installed", "error": "Chưa cài package yt-dlp."}
    try:
        options = _ytdlp_options()
    except ProxyConfigurationError as exc:
        return None, {"ok": False, "code": "proxy_not_configured", "error": str(exc)}

    url = f"https://www.youtube.com/watch?v={video_id}"
    started = time.time()
    try:
        with yt_dlp.YoutubeDL(options) as downloader:
            info = downloader.extract_info(url, download=False)
        if not isinstance(info, dict):
            return None, {
                "ok": False,
                "code": "invalid_extractor_result",
                "error": "yt-dlp trả về kết quả không phải object video.",
                "elapsed": round(time.time() - started, 2),
            }

        stream_url, headers = _select_ytdlp_stream(info)
        if not stream_url:
            return None, {
                "ok": False,
                "code": "stream_url_missing",
                "error": "yt-dlp đọc được metadata nhưng không tìm thấy URL stream video.",
                "format_count": len(info.get("formats") or []),
                "elapsed": round(time.time() - started, 2),
            }

        try:
            duration = int(info.get("duration") or 0)
        except (TypeError, ValueError):
            duration = 0
        result = {
            "ok": True,
            "source": "ytdlp_proxy",
            "title": info.get("title") or "Unknown",
            "duration": duration,
            "stream_url": stream_url,
            "stream_headers": headers,
            "storyboards": _extract_storyboards_from_ytdlp(info),
            "format_id": info.get("format_id"),
            "ext": info.get("ext"),
            "height": info.get("height"),
            "elapsed": round(time.time() - started, 2),
        }
        return result, {"ok": True, "code": "ok", "elapsed": result["elapsed"]}
    except Exception as exc:
        classified = classify_ytdlp_error(exc)
        classified["ok"] = False
        classified["elapsed"] = round(time.time() - started, 2)
        app.logger.warning("yt-dlp failed: %s | %s", classified["code"], classified.get("detail"))
        return None, classified


def _extract_storyboards_from_ytdlp(info: Dict[str, Any]) -> list[Dict[str, Any]]:
    output: list[Dict[str, Any]] = []
    for index, storyboard in enumerate(info.get("storyboards") or []):
        template = storyboard.get("url")
        if not template:
            continue
        parsed = urlsplit(template)
        base = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        sig = ""
        if parsed.query:
            query_parts = parsed.query.split("=", 1)
            sig = query_parts[1] if len(query_parts) == 2 else parsed.query
        output.append(
            {
                "level": index,
                "w": int(storyboard.get("thumbnailWidth") or 160),
                "h": int(storyboard.get("thumbnailHeight") or 90),
                "count": int(storyboard.get("thumbnailCount") or 100),
                "cols": int(storyboard.get("columns") or 5),
                "rows": int(storyboard.get("rows") or 5),
                "interval": int(storyboard.get("interval") or 2000),
                "name": "sb",
                "sig": sig,
                "base": base,
            }
        )
    return output


# ---------------------------------------------------------------------------
# Optional HTML/storyboard fallbacks (all requests go through YT_PROXY)
# ---------------------------------------------------------------------------
def _read_response_text(response: requests.Response, max_bytes: int = 6 * 1024 * 1024) -> str:
    chunks = []
    total = 0
    for chunk in response.iter_content(chunk_size=64 * 1024, decode_unicode=False):
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            break
        chunks.append(chunk)
    return b"".join(chunks).decode(response.encoding or "utf-8", errors="replace")


def _get_player_from_url(url: str, source: str) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    started = time.time()
    try:
        response = request_via_proxy(
            "GET",
            url,
            timeout=HTTP_TIMEOUT,
            headers={"Referer": "https://www.youtube.com/"},
        )
        status = response.status_code
        if status != 200:
            response.close()
            code = "youtube_http_403" if status == 403 else f"http_{status}"
            return None, {
                "ok": False,
                "code": code,
                "error": f"Request {source} nhận HTTP {status}.",
                "elapsed": round(time.time() - started, 2),
            }
        text = _read_response_text(response)
        response.close()
        player = extract_player_from_html(text)
        if not player:
            return None, {
                "ok": False,
                "code": "player_json_not_found",
                "error": f"Không tìm thấy ytInitialPlayerResponse trong HTML ({len(text)} ký tự).",
                "elapsed": round(time.time() - started, 2),
            }
        result = _build_player_result(player, source)
        if not result:
            status_obj = player.get("playabilityStatus") or {}
            return None, {
                "ok": False,
                "code": "no_stream_or_storyboard",
                "error": "HTML có player response nhưng không có URL stream thẳng/storyboard; URL mã hóa chữ ký cần yt-dlp xử lý.",
                "playability_status": status_obj.get("status"),
                "playability_reason": _safe_error_text(status_obj.get("reason"), 250),
                "elapsed": round(time.time() - started, 2),
            }
        return result, {"ok": True, "code": "ok", "elapsed": round(time.time() - started, 2)}
    except ProxyConfigurationError as exc:
        return None, {"ok": False, "code": "proxy_not_configured", "error": str(exc)}
    except RequestException as exc:
        return None, {"ok": False, **classify_network_error(exc)}
    except Exception as exc:
        return None, {"ok": False, "code": "unexpected_error", "error": _safe_error_text(exc)}


def try_watch_page(video_id: str) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    url = f"https://www.youtube.com/watch?v={video_id}&hl=en&gl=US"
    return _get_player_from_url(url, "watch_page_proxy")


def try_embed_page(video_id: str) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    url = f"https://www.youtube.com/embed/{video_id}?hl=en&gl=US"
    return _get_player_from_url(url, "embed_page_proxy")


def try_worker_watch_page(video_id: str) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    if not WORKER_URL:
        return None, {"ok": False, "code": "worker_not_configured", "error": "WORKER_URL chưa được cấu hình."}
    try:
        target = f"https://www.youtube.com/watch?v={video_id}&hl=en&gl=US"
        worker_url = WORKER_URL.format(quote(target, safe=""))
        response = request_via_proxy("GET", worker_url, timeout=HTTP_TIMEOUT)
        status = response.status_code
        if status != 200:
            response.close()
            return None, {"ok": False, "code": f"worker_http_{status}", "error": f"Worker trả HTTP {status}."}
        html = _read_response_text(response)
        response.close()
        player = extract_player_from_html(html)
        if not player:
            return None, {
                "ok": False,
                "code": "worker_player_json_not_found",
                "error": "Worker trả nội dung nhưng không tìm thấy player response.",
            }
        result = _build_player_result(player, "worker_storyboard_fallback")
        if not result:
            return None, {
                "ok": False,
                "code": "worker_no_stream_or_storyboard",
                "error": "Worker có player response nhưng không có URL stream trực tiếp hoặc storyboard.",
            }
        return result, {"ok": True, "code": "ok"}
    except ProxyConfigurationError as exc:
        return None, {"ok": False, "code": "proxy_not_configured", "error": str(exc)}
    except RequestException as exc:
        return None, {"ok": False, **classify_network_error(exc)}
    except Exception as exc:
        return None, {"ok": False, "code": "worker_error", "error": _safe_error_text(exc)}


# ---------------------------------------------------------------------------
# Frame extraction helpers
# ---------------------------------------------------------------------------
def ffmpeg_path() -> Optional[str]:
    binary = shutil.which("ffmpeg")
    if binary:
        return binary
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def _ffmpeg_headers_arg(headers: Dict[str, str]) -> str:
    lines = []
    for key, value in _normalize_http_headers(headers).items():
        # Prevent header injection through extracted metadata.
        if "\r" not in key + value and "\n" not in key + value:
            lines.append(f"{key}: {value}\r\n")
    return "".join(lines)


def ffmpeg_extract_frame(
    stream_url: str,
    seconds: float,
    quality: int = 7,
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[Optional[bytes], Dict[str, Any]]:
    binary = ffmpeg_path()
    if not binary:
        return None, {
            "ok": False,
            "code": "ffmpeg_not_installed",
            "error": "Không tìm thấy FFmpeg. Cài imageio-ffmpeg hoặc cung cấp binary ffmpeg.",
        }
    try:
        proxy = require_proxy()
    except ProxyConfigurationError as exc:
        return None, {"ok": False, "code": "proxy_not_configured", "error": str(exc)}

    safe_headers = _normalize_http_headers(headers or {})
    started = time.time()
    with tempfile.TemporaryDirectory(prefix="ytframe_") as temp_dir:
        output_path = os.path.join(temp_dir, "frame.jpg")
        command = [binary, "-hide_banner", "-loglevel", "error", "-nostdin"]
        command += ["-ss", f"{max(0.0, seconds):.3f}"]
        command += ["-rw_timeout", "20000000"]
        # FFmpeg's HTTP protocol supports this option. Keep it before -i so
        # reads from googlevideo.com are proxied as well.
        if proxy:
            command += ["-http_proxy", proxy]
        header_arg = _ffmpeg_headers_arg(safe_headers)
        if header_arg:
            command += ["-headers", header_arg]
        command += ["-i", stream_url]
        command += [
            "-map", "0:v:0",
            "-frames:v", "1",
            "-vf",
            "scale=320:240:force_original_aspect_ratio=decrease,pad=320:240:(ow-iw)/2:(oh-ih)/2:color=black",
            "-q:v", str(max(2, min(31, int(quality)))),
            "-f", "image2",
            "-y", output_path,
        ]
        try:
            completed = subprocess.run(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=FFMPEG_TIMEOUT,
                check=False,
            )
            if completed.returncode != 0:
                stderr = (completed.stderr or b"").decode("utf-8", errors="replace")
                low = stderr.lower()
                if "407" in low or "proxy authentication" in low:
                    code = "proxy_auth_407"
                    message = "FFmpeg nhận HTTP 407 từ proxy khi tải googlevideo.com."
                elif "403 forbidden" in low or "http error 403" in low:
                    code = "googlevideo_http_403"
                    message = "googlevideo.com từ chối stream (403); URL có thể hết hạn hoặc cần headers/cookie phù hợp."
                elif "timed out" in low or "timeout" in low:
                    code = "ffmpeg_network_timeout"
                    message = "FFmpeg timeout khi mở stream qua proxy."
                else:
                    code = "ffmpeg_input_or_decode_error"
                    message = "FFmpeg không mở/giải mã được URL stream."
                return None, {
                    "ok": False,
                    "code": code,
                    "error": message,
                    "detail": _safe_error_text(stderr, 1000),
                    "elapsed": round(time.time() - started, 2),
                }
            if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
                return None, {"ok": False, "code": "ffmpeg_empty_output", "error": "FFmpeg chạy xong nhưng không tạo được JPEG."}
            with open(output_path, "rb") as handle:
                data = handle.read()
            return data, {"ok": True, "code": "ok", "elapsed": round(time.time() - started, 2)}
        except subprocess.TimeoutExpired:
            return None, {
                "ok": False,
                "code": "ffmpeg_timeout",
                "error": f"FFmpeg chạy quá {FFMPEG_TIMEOUT} giây.",
            }
        except Exception as exc:
            return None, {"ok": False, "code": "ffmpeg_exception", "error": _safe_error_text(exc)}


def storyboard_extract_frame(level: Dict[str, Any], seconds: float) -> Tuple[Optional[bytes], Dict[str, Any]]:
    try:
        interval = max(1, int(level.get("interval") or 2000)) / 1000.0
        count = max(1, int(level.get("count") or 1))
        index = max(0, min(int(max(0.0, seconds) // interval), count - 1))
        cols = max(1, int(level.get("cols") or 5))
        rows = max(1, int(level.get("rows") or 5))
        per_sheet = cols * rows
        cell = index % per_sheet
        row, col = divmod(cell, cols)
        url = str(level["base"]).replace("$L", str(level.get("level", 0))).replace("$N", str(index // per_sheet))
        signature = level.get("sig")
        if signature:
            url += ("&" if "?" in url else "?") + "sqp=" + quote(str(signature), safe="")

        response = request_via_proxy("GET", url, timeout=HTTP_TIMEOUT)
        if response.status_code != 200:
            status = response.status_code
            response.close()
            return None, {"ok": False, "code": f"storyboard_http_{status}", "error": f"Tải storyboard trả HTTP {status}."}
        content = response.content
        response.close()
        if len(content) > MAX_IMAGE_BYTES:
            return None, {"ok": False, "code": "storyboard_too_large", "error": "Ảnh storyboard vượt giới hạn kích thước."}

        with Image.open(io.BytesIO(content)) as source:
            image = source.convert("RGB")
        width = int(level.get("w") or 160)
        height = int(level.get("h") or 90)
        left, top = col * width, row * height
        crop = image.crop((left, top, left + width, top + height))
        crop = crop.resize((320, 240), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        crop.save(output, format="JPEG", quality=72, optimize=True)
        return output.getvalue(), {"ok": True, "code": "ok"}
    except ProxyConfigurationError as exc:
        return None, {"ok": False, "code": "proxy_not_configured", "error": str(exc)}
    except (RequestException, UnidentifiedImageError, OSError, KeyError, ValueError) as exc:
        if isinstance(exc, RequestException):
            return None, {"ok": False, **classify_network_error(exc)}
        return None, {"ok": False, "code": "storyboard_error", "error": _safe_error_text(exc)}


def _thumbnail_urls(video_id: str) -> Dict[str, str]:
    return {
        "0": f"https://i.ytimg.com/vi/{video_id}/0.jpg",
        "1": f"https://i.ytimg.com/vi/{video_id}/1.jpg",
        "2": f"https://i.ytimg.com/vi/{video_id}/2.jpg",
        "3": f"https://i.ytimg.com/vi/{video_id}/3.jpg",
        "hq": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
    }


def fetch_thumbnail_multi(video_id: str) -> Tuple[Optional[Dict[str, str]], Dict[str, Any]]:
    urls = _thumbnail_urls(video_id)
    available: Dict[str, str] = {}
    failures: list[str] = []

    def check(item: Tuple[str, str]) -> Tuple[Optional[Tuple[str, str]], Optional[str]]:
        key, url = item
        try:
            response = request_via_proxy("HEAD", url, timeout=8)
            status = response.status_code
            response.close()
            if status == 200:
                return (key, url), None
            return None, f"{key}:HTTP_{status}"
        except Exception as exc:
            return None, f"{key}:{classify_network_error(exc)['code']}"

    try:
        with ThreadPoolExecutor(max_workers=5) as executor:
            for found, error in executor.map(check, urls.items()):
                if found:
                    available[found[0]] = found[1]
                elif error:
                    failures.append(error)
        return (available or None), {
            "ok": bool(available),
            "code": "ok" if available else "no_thumbnail",
            "available_count": len(available),
            "failures": failures[:5],
        }
    except ProxyConfigurationError as exc:
        return None, {"ok": False, "code": "proxy_not_configured", "error": str(exc)}


def thumbnail_to_frame(url: str) -> Tuple[Optional[bytes], Dict[str, Any]]:
    try:
        response = request_via_proxy("GET", url, timeout=HTTP_TIMEOUT)
        if response.status_code != 200:
            status = response.status_code
            response.close()
            return None, {"ok": False, "code": f"thumbnail_http_{status}", "error": f"Thumbnail trả HTTP {status}."}
        content = response.content
        response.close()
        if len(content) > MAX_IMAGE_BYTES:
            return None, {"ok": False, "code": "thumbnail_too_large", "error": "Thumbnail vượt giới hạn kích thước."}
        with Image.open(io.BytesIO(content)) as source:
            image = source.convert("RGB")
        width, height = image.size
        target_ratio = 4 / 3
        current_ratio = width / max(1, height)
        if current_ratio > target_ratio:
            new_width = int(height * target_ratio)
            left = (width - new_width) // 2
            image = image.crop((left, 0, left + new_width, height))
        else:
            new_height = int(width / target_ratio)
            top = (height - new_height) // 2
            image = image.crop((0, top, width, top + new_height))
        image = image.resize((320, 240), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        image.save(output, format="JPEG", quality=72, optimize=True)
        return output.getvalue(), {"ok": True, "code": "ok"}
    except ProxyConfigurationError as exc:
        return None, {"ok": False, "code": "proxy_not_configured", "error": str(exc)}
    except RequestException as exc:
        return None, {"ok": False, **classify_network_error(exc)}
    except Exception as exc:
        return None, {"ok": False, "code": "thumbnail_error", "error": _safe_error_text(exc)}


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def fetch_video_data(video_id: str, include_proxy_probe: bool = False) -> Dict[str, Any]:
    started = time.time()
    attempts: Dict[str, Any] = {}

    if include_proxy_probe:
        attempts["proxy_probe"] = proxy_connectivity_test()

    if yt_dlp is not None:
        result, status = try_ytdlp(video_id)
        attempts["ytdlp_proxy"] = status
        if result:
            result["attempts"] = attempts
            result["elapsed"] = round(time.time() - started, 2)
            return result
    else:
        attempts["ytdlp_proxy"] = {
            "ok": False,
            "code": "ytdlp_not_installed",
            "error": "yt-dlp chưa được cài trong môi trường Render.",
        }

    # HTML fallbacks can supply metadata/storyboards. They cannot decode
    # signatureCipher; that is why yt-dlp is the primary stream extractor.
    for name, function in (
        ("watch_page_proxy", try_watch_page),
        ("embed_page_proxy", try_embed_page),
    ):
        fallback, status = function(video_id)
        attempts[name] = status
        if fallback:
            fallback["attempts"] = attempts
            fallback["elapsed"] = round(time.time() - started, 2)
            return fallback

    # Worker fallback is optional and is not treated as evidence that Render's
    # proxy was used for the Worker's own outbound fetch to YouTube.
    if WORKER_URL:
        fallback, status = try_worker_watch_page(video_id)
        attempts["worker_watch_page"] = status
        if fallback:
            fallback["attempts"] = attempts
            fallback["elapsed"] = round(time.time() - started, 2)
            return fallback

    thumbs, thumb_status = fetch_thumbnail_multi(video_id)
    attempts["thumbnail_probe"] = thumb_status
    if thumbs:
        return {
            "ok": True,
            "source": "thumbnail_x5",
            "title": None,
            "duration": 0,
            "stream_url": None,
            "stream_headers": {},
            "storyboards": [],
            "thumbs": thumbs,
            "attempts": attempts,
            "elapsed": round(time.time() - started, 2),
        }

    return {
        "ok": False,
        "code": "ALL_FAILED",
        "error": "Không lấy được stream, storyboard hoặc thumbnail.",
        "attempts": attempts,
        "elapsed": round(time.time() - started, 2),
    }


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
def get_video_id(value: str) -> Optional[str]:
    text = (value or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", text):
        return text
    match = re.search(
        r"(?:v=|youtu\.be/|/shorts/|/embed/)([A-Za-z0-9_-]{11})",
        text,
    )
    return match.group(1) if match else None


def _package_installed(package_name: str) -> bool:
    try:
        importlib.metadata.version(package_name)
        return True
    except importlib.metadata.PackageNotFoundError:
        return False


def _redact_result_for_debug(result: Dict[str, Any]) -> Dict[str, Any]:
    safe = dict(result)
    stream_url = safe.get("stream_url")
    if stream_url:
        safe["stream_preview"] = "(URL stream đã ẩn; domain=" + (urlsplit(stream_url).hostname or "unknown") + ")"
        safe["stream_url"] = "(hidden)"
    if safe.get("stream_headers"):
        safe["stream_headers"] = "(hidden)"
    if safe.get("storyboards"):
        safe["sb_count"] = len(safe["storyboards"])
        safe["storyboards"] = "(hidden)"
    if safe.get("thumbs"):
        safe["thumbs"] = list(safe["thumbs"].keys())
    return safe


@app.errorhandler(Exception)
def handle_unexpected_exception(exc: Exception):
    app.logger.error("Unhandled request exception: %s\n%s", exc, traceback.format_exc())
    return jsonify(
        {
            "ok": False,
            "code": "internal_server_error",
            "error": _safe_error_text(exc, 300),
        }
    ), 500


@app.route("/")
@app.route("/index.html")
def index():
    try:
        return render_template("index.html")
    except Exception:
        return (
            "ESP32 YouTube API is running. The templates/index.html file was not found.",
            200,
            {"Content-Type": "text/plain; charset=utf-8"},
        )


@app.route("/_ping")
@app.route("/api/_ping")
def ping():
    return jsonify(
        {
            "ok": True,
            "ts": int(time.time()),
            "host": "render",
            "python": os.sys.version.split()[0],
            "ytdlp_loaded": yt_dlp is not None,
            "ytdlp_version": getattr(yt_dlp.version, "__version__", None) if yt_dlp else None,
            "ffmpeg": ffmpeg_path() or "not_found",
            "js_runtime": shutil.which("deno") or shutil.which("node") or "not_found",
            "yt_dlp_ejs_installed": _package_installed("yt-dlp-ejs"),
            "worker_configured": bool(WORKER_URL),
            "proxy_configured": bool(YT_PROXY),
            "proxy_required": REQUIRE_PROXY,
            "state_secret_configured": STATE_SECRET_IS_CONFIGURED,
            "player_client_override": YT_PLAYER_CLIENTS or None,
        }
    )


@app.route("/api/_debug")
@app.route("/_debug")
def api_debug():
    video_id = request.args.get("v", "eUMl-SOk7Yk").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        return jsonify({"ok": False, "code": "invalid_video_id", "error": "Video ID phải gồm đúng 11 ký tự hợp lệ."}), 400
    result = fetch_video_data(video_id, include_proxy_probe=True)
    # Optional end-to-end diagnostic: this additionally contacts the extracted
    # googlevideo.com URL through FFmpeg + YT_PROXY. It is opt-in because it may
    # take several seconds and consumes proxy bandwidth.
    if request.args.get("frame", "0") == "1" and result.get("stream_url"):
        _, frame_status = ffmpeg_extract_frame(
            result["stream_url"],
            0.0,
            quality=10,
            headers=result.get("stream_headers") or {},
        )
        result["frame_probe"] = frame_status
    return jsonify(_redact_result_for_debug(result))


@app.route("/api/search")
@app.route("/search")
def api_search():
    query = request.args.get("q", "").strip()
    if not query:
        return jsonify({"ok": False, "code": "missing_query", "error": "Thiếu tham số q."}), 400
    video_id = get_video_id(query)
    if not video_id:
        return jsonify({"ok": False, "code": "invalid_youtube_url", "error": "Hãy dán URL YouTube hoặc Video ID 11 ký tự."}), 400

    data = fetch_video_data(video_id)
    if not data.get("ok"):
        return jsonify(
            {
                "ok": False,
                "error": data.get("error", "Không lấy được video."),
                "code": data.get("code"),
                "attempts": data.get("attempts"),
                "video_id": video_id,
            }
        ), 502

    storyboards = data.get("storyboards") or []
    storyboard_info = None
    if storyboards:
        best = min(
            storyboards,
            key=lambda item: abs(int(item.get("w") or 160) - 320) + abs(int(item.get("h") or 90) - 240),
        )
        storyboard_info = {
            "level": best["level"],
            "levels": [
                {
                    key: level.get(key)
                    for key in (
                        "level", "w", "h", "count", "cols", "rows",
                        "interval", "name", "sig", "base",
                    )
                }
                for level in storyboards
            ],
        }

    state = make_state(
        {
            "v": video_id,
            "t": data.get("title") or "Unknown",
            "d": data.get("duration") or 0,
            "s": data.get("stream_url") or "",
            "sh": data.get("stream_headers") or {},
            "sb": storyboard_info,
            "th": data.get("thumbs") or {},
            "ts": int(time.time()),
        }
    )

    return jsonify(
        {
            "ok": True,
            "video_id": video_id,
            "title": data.get("title") or "Unknown",
            "duration": data.get("duration") or 0,
            "has_stream": bool(data.get("stream_url")),
            "has_storyboard": bool(storyboard_info),
            "has_thumbnail": bool(data.get("thumbs")),
            "thumbnail_count": len(data.get("thumbs") or {}),
            "source": data.get("source"),
            "elapsed": data.get("elapsed"),
            "attempts": data.get("attempts"),
            "state": state,
        }
    )


@app.route("/api/frame")
@app.route("/frame")
def api_frame():
    token = request.args.get("state", "")
    try:
        seconds = max(0.0, float(request.args.get("t", "0")))
    except (TypeError, ValueError):
        seconds = 0.0

    payload = read_state(token)
    if not payload:
        return jsonify({"ok": False, "code": "invalid_or_expired_state", "error": "State không hợp lệ hoặc đã hết hạn."}), 400

    stream_url = payload.get("s") or ""
    stream_headers = payload.get("sh") or {}
    storyboard_info = payload.get("sb")
    thumbnails = payload.get("th") or {}

    if stream_url:
        image_bytes, status = ffmpeg_extract_frame(
            stream_url,
            seconds,
            quality=7,
            headers=stream_headers,
        )
        if image_bytes:
            response = Response(image_bytes, mimetype="image/jpeg")
            response.headers["X-Frame-Source"] = "stream"
            response.headers["Cache-Control"] = "no-store"
            return response
        app.logger.warning("ffmpeg frame failed: %s", status)

    if storyboard_info and storyboard_info.get("levels"):
        levels = storyboard_info["levels"]
        target = next(
            (level for level in levels if level.get("level") == storyboard_info.get("level")),
            levels[0],
        )
        image_bytes, status = storyboard_extract_frame(target, seconds)
        if image_bytes:
            response = Response(image_bytes, mimetype="image/jpeg")
            response.headers["X-Frame-Source"] = "storyboard"
            response.headers["Cache-Control"] = "no-store"
            return response
        app.logger.warning("storyboard frame failed: %s", status)

    if thumbnails:
        order = ["0", "1", "2", "3", "hq"]
        available = [key for key in order if key in thumbnails]
        if available:
            index = int(seconds / 2.0) % len(available)
            image_bytes, status = thumbnail_to_frame(thumbnails[available[index]])
            if image_bytes:
                response = Response(image_bytes, mimetype="image/jpeg")
                response.headers["X-Frame-Source"] = "thumbnail"
                response.headers["Cache-Control"] = "no-store"
                return response
            app.logger.warning("thumbnail frame failed: %s", status)

    return jsonify(
        {
            "ok": False,
            "code": "frame_unavailable",
            "error": "Không tạo được frame từ stream, storyboard hoặc thumbnail. Xem log Render để biết bước lỗi.",
        }
    ), 502


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "3000")),
        debug=False,
    )
