import os
import json
import tempfile
import subprocess
from flask import Flask, request, jsonify, Response, render_template
import yt_dlp
import imageio_ffmpeg

# Xác định đường dẫn tuyệt đối tới thư mục gốc dự án (tương thích cả Local lẫn Vercel)
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE_DIR = os.path.join(BASE_DIR, 'templates')

app = Flask(__name__, template_folder=TEMPLATE_DIR)

# Tự động chọn thư mục tạm phù hợp (Windows Temp hoặc /tmp trên Vercel)
STATE_FILE = os.path.join(tempfile.gettempdir(), 'yt_esp32_state.json')
FFMPEG_BIN = imageio_ffmpeg.get_ffmpeg_exe()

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
    ydl_opts = {
        'format': 'best[ext=mp4][height<=360]/worst[ext=mp4]/best',
        'noplaylist': True,
        'quiet': True,
        'no_warnings': True,
        'default_search': 'ytsearch1',
        'extract_flat': False,
        # Giả lập client di động để tránh lỗi "The page needs to be reloaded"
        'extractor_args': {
            'youtube': {
                'player_client': ['android', 'ios', 'web']
            }
        }
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(query, download=False)
            if 'entries' in info and len(info['entries']) > 0:
                video = info['entries'][0]
            else:
                video = info

            stream_url = video.get('url')
            if not stream_url:
                return jsonify({"error": "Khong trich xuat duoc luong video"}), 500

            state = {
                "query": query,
                "title": video.get('title', query),
                "stream_url": stream_url,
                "duration": video.get('duration', 60),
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

    # Cập nhật mốc thời gian hiện tại để giao diện Web đồng bộ xem trước
    state["current_t"] = round(t, 2)
    save_state(state)

    # Nhảy thẳng đến giây thứ t (-ss trước -i giúp fast seek không tải cả video)
    # Xuất ra đúng 1 khung hình JPEG 320x240 nén nhẹ (-q:v 12) cho ESP32 thường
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
