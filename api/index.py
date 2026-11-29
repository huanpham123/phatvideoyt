import os
import json
import urllib.request
import urllib.parse
import tempfile
import subprocess
from flask import Flask, request, jsonify, Response, render_template
import yt_dlp
import imageio_ffmpeg

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE_DIR = os.path.join(BASE_DIR, 'templates')

app = Flask(__name__, template_folder=TEMPLATE_DIR)

TEMP_DIR = tempfile.gettempdir()
STATE_FILE = os.path.join(TEMP_DIR, 'yt_esp32_state.json')
FFMPEG_BIN = imageio_ffmpeg.get_ffmpeg_exe()

# Danh sách các server Piped công cộng giúp lấy luồng video không bị YouTube chặn IP Vercel
PIPED_INSTANCES = [
    "https://pipedapi.kavin.rocks",
    "https://pipedapi.adminforge.de",
    "https://api.piped.projectsegfau.lt",
    "https://pipedapi.in.projectsegfau.lt"
]

def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            pass
    return {
        "query": "",
        "title": "Chưa có video nào được chọn",
        "stream_url": "",
        "duration": 0,
        "current_t": 0.0
    }

def save_state(state):
    with open(STATE_FILE, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False)

def fetch_json(url, timeout=8):
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))

def search_via_piped(query):
    """Tìm video và lấy link MP4 trực tiếp qua Piped API (không cần cookies)"""
    encoded_q = urllib.parse.quote(query)
    for base in PIPED_INSTANCES:
        try:
            search_data = fetch_json(f"{base}/search?q={encoded_q}&filter=videos")
            items = search_data.get("items", [])
            if not items:
                continue

            first = items[0]
            video_url = first.get("url", "")
            video_id = video_url.split("v=")[-1] if "v=" in video_url else ""
            if not video_id:
                continue

            streams_data = fetch_json(f"{base}/streams/{video_id}")
            video_streams = streams_data.get("videoStreams", [])
            
            # Chọn luồng MP4 chất lượng thấp (144p/240p/360p) để FFmpeg seek nhanh
            mp4_streams = [
                s for s in video_streams
                if s.get("format") == "MPEG_4" and s.get("url")
            ]
            # Sắp xếp từ độ phân giải thấp đến cao
            mp4_streams.sort(key=lambda x: int(str(x.get("quality", "999p")).replace("p", "") or 999))

            if mp4_streams:
                return {
                    "title": streams_data.get("title", first.get("title", query)),
                    "stream_url": mp4_streams[0]["url"],
                    "duration": streams_data.get("duration", 60)
                }
        except Exception:
            continue
    return None

def search_via_ytdlp(query):
    """Dự phòng dùng yt-dlp với client tv_embedded (ít bị chặn bot hơn web/android)"""
    ydl_opts = {
        'format': 'best[ext=mp4][height<=360]/worst[ext=mp4]/best',
        'noplaylist': True,
        'quiet': True,
        'no_warnings': True,
        'default_search': 'ytsearch1',
        'extractor_args': {
            'youtube': {
                'player_client': ['tv_embedded', 'mweb']
            }
        }
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(query, download=False)
        video = info['entries'][0] if ('entries' in info and info['entries']) else info
        stream_url = video.get('url')
        if not stream_url:
            return None
        return {
            "title": video.get('title', query),
            "stream_url": stream_url,
            "duration": video.get('duration', 60)
        }

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/api/status', methods=['GET'])
def get_status():
    return jsonify(load_state())

@app.route('/api/search', methods=['GET', 'POST'])
def search_video():
    query = request.args.get('q') or (request.json.get('q') if request.is_json else None)
    if not query or not query.strip():
        return jsonify({"error": "Vui long nhap ten video"}), 400

    query = query.strip()

    try:
        # Ưu tiên lấy qua Piped API trước để tránh lỗi chặn IP Vercel
        result = search_via_piped(query)
        
        # Nếu các node Piped bận thì thử lại bằng yt-dlp client tv_embedded
        if not result:
            result = search_via_ytdlp(query)

        if not result or not result.get("stream_url"):
            return jsonify({"error": "Khong lay duoc luong video luc nay, vui long thu lai"}), 500

        state = {
            "query": query,
            "title": result["title"],
            "stream_url": result["stream_url"],
            "duration": result["duration"],
            "current_t": 0.0
        }
        save_state(state)

        return jsonify({
            "status": "ok",
            "title": state["title"],
            "duration": state["duration"]
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/api/frame', methods=['GET'])
def get_frame():
    state = load_state()
    stream_url = state.get("stream_url")
    if not stream_url:
        return jsonify({"error": "Chua co video. Hay goi /api/search truoc"}), 404

    try:
        t = float(request.args.get('t', 0.0))
    except ValueError:
        t = 0.0

    duration = float(state.get("duration") or 60)
    if duration > 0 and t >= duration:
        t = t % duration

    state["current_t"] = round(t, 2)
    save_state(state)

    cmd = [
        FFMPEG_BIN,
        '-ss', str(t),
        '-i', stream_url,
        '-frames:v', '1',
        '-vf', 'scale=320:240:force_original_aspect_ratio=decrease,pad=320:240:(ow-iw)/2:(oh-ih)/2',
        '-q:v', '12',
        '-f', 'image2',
        '-vcodec', 'mjpeg',
        'pipe:1'
    ]

    try:
        process = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15
        )
        if process.returncode != 0 or not process.stdout:
            return jsonify({
                "error": "FFmpeg khong cat duoc frame",
                "detail": process.stderr.decode('utf-8', errors='ignore')[-200:]
            }), 500

        return Response(
            process.stdout,
            mimetype='image/jpeg',
            headers={
                'Cache-Control': 'no-store, no-cache, must-revalidate, max-age=0',
                'Content-Length': str(len(process.stdout))
            }
        )
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timeout khi cat khung hinh"}), 504
    except Exception as e:
        return jsonify({"error": str(e)}), 500

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)
