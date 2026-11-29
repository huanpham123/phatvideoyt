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
