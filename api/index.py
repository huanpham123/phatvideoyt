import os
import re
import json
import urllib.request
import urllib.parse
import tempfile
import subprocess
from flask import Flask, request, jsonify, Response, render_template
import imageio_ffmpeg

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE_DIR = os.path.join(BASE_DIR, 'templates')

app = Flask(__name__, template_folder=TEMPLATE_DIR)

TEMP_DIR = tempfile.gettempdir()
STATE_FILE = os.path.join(TEMP_DIR, 'yt_esp32_state.json')
FFMPEG_BIN = imageio_ffmpeg.get_ffmpeg_exe()

# Các node API Cobalt công cộng hỗ trợ trích xuất MP4 trực tiếp
COBALT_INSTANCES = [
    "https://api.cobalt.tools/",
    "https://cobalt-api.kwiatekmiki.com/",
    "https://co.wuk.sh/"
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
        "video_id": "",
        "title": "Chưa có video nào được chọn",
        "stream_url": "",
        "duration": 180,
        "current_t": 0.0
    }

def save_state(state):
    with open(STATE_FILE, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False)

def search_youtube_id(query):
    """Tìm videoId và tiêu đề từ trang tìm kiếm công khai của YouTube"""
    encoded_q = urllib.parse.quote(query)
    url = f"https://www.youtube.com/results?search_query={encoded_q}"
    req = urllib.request.Request(url, headers={
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36',
        'Accept-Language': 'vi-VN,vi;q=0.9,en;q=0.8'
    })
    with urllib.request.urlopen(req, timeout=10) as resp:
        html = resp.read().decode('utf-8', errors='ignore')

    video_ids = list(dict.fromkeys(re.findall(r'"videoId":"([a-zA-Z0-9_-]{11})"', html)))
    if not video_ids:
        return None

    vid = video_ids[0]
    title = query
    title_match = re.search(r'"videoId":"' + re.escape(vid) + r'".*?"title":\{"runs":\[\{"text":"(.*?)"\}\]', html)
    if title_match:
        try:
            title = json.loads(f'"{title_match.group(1)}"')
        except Exception:
            title = title_match.group(1)

    return {"video_id": vid, "title": title}

def get_stream_via_cobalt(video_id):
    """Gọi Cobalt API để lấy link MP4 360p trực tiếp"""
    yt_url = f"https://www.youtube.com/watch?v={video_id}"
    payload = json.dumps({
        "url": yt_url,
        "videoQuality": "360",
        "youtubeVideoCodec": "h264",
        "filenameStyle": "basic"
    }).encode('utf-8')

    for api_url in COBALT_INSTANCES:
        try:
            req = urllib.request.Request(
                api_url,
                data=payload,
                headers={
                    'Accept': 'application/json',
                    'Content-Type': 'application/json',
                    'User-Agent': 'Mozilla/5.0'
                },
                method='POST'
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode('utf-8'))
                if data.get("status") in ("tunnel", "redirect", "stream") and data.get("url"):
                    return data["url"]
        except Exception:
            continue
    return None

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
        yt_info = search_youtube_id(query)
        if not yt_info:
            return jsonify({"error": "Khong tim thay video tren YouTube"}), 404

        video_id = yt_info["video_id"]
        stream_url = get_stream_via_cobalt(video_id)
        if not stream_url:
            return jsonify({"error": "Khong lay duoc luong MP4 tu cac node trung gian"}), 503

        state = {
            "query": query,
            "video_id": video_id,
            "title": yt_info["title"],
            "stream_url": stream_url,
            "duration": 180,
            "current_t": 0.0
        }
        save_state(state)

        return jsonify({
            "status": "ok",
            "video_id": video_id,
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

    state["current_t"] = round(t, 2)
    save_state(state)

    cmd = [
        FFMPEG_BIN,
        '-user_agent', 'Mozilla/5.0',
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
