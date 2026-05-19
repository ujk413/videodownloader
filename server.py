from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
import webbrowser
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote


ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"
DOWNLOAD_DIR = ROOT / "downloads"
HOST = "127.0.0.1"
PORT = int(os.environ.get("VIDEO_DOWNLOADER_PORT", "8765"))
YOUTUBE_RE = re.compile(r"(?:youtube\.com|youtu\.be)", re.IGNORECASE)


@dataclass
class Job:
    id: str
    url: str
    title: str
    status: str = "queued"
    progress: float = 0.0
    speed: str = ""
    eta: str = ""
    message: str = "Ожидание запуска"
    created_at: float = field(default_factory=time.time)
    files: list[str] = field(default_factory=list)
    error: str = ""
    events: "queue.Queue[dict[str, Any]]" = field(default_factory=queue.Queue)


jobs: dict[str, Job] = {}
jobs_lock = threading.Lock()


def require_tool(name: str) -> None:
    if shutil.which(name) is None:
        raise RuntimeError(f"Не найден {name}. Установите его и перезапустите сервер.")


def yt_dlp_common_args() -> list[str]:
    args = ["--no-update"]
    runtime = os.environ.get("YTDLP_JS_RUNTIME", "").strip()
    if runtime:
        args.extend(["--js-runtimes", runtime])
    elif shutil.which("deno") is None and shutil.which("node") is not None:
        args.extend(["--js-runtimes", "node"])
    return args


def run_yt_dlp_json(url: str, playlist: bool) -> dict[str, Any]:
    command = ["yt-dlp", *yt_dlp_common_args(), "-J", "--no-warnings"]
    if not playlist:
        command.append("--no-playlist")
    command.append(url)
    result = subprocess.run(
        command,
        cwd=ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "yt-dlp не вернул описание."
        raise RuntimeError(detail)
    return json.loads(result.stdout)


def compact_entry(info: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": info.get("id"),
        "title": info.get("title") or info.get("fulltitle") or "Без названия",
        "webpage_url": info.get("webpage_url") or info.get("url"),
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "uploader": info.get("uploader") or info.get("channel"),
    }


def human_size(value: Any) -> str:
    try:
        size = float(value)
    except (TypeError, ValueError):
        return ""
    units = ["B", "KB", "MB", "GB", "TB"]
    unit = 0
    while size >= 1024 and unit < len(units) - 1:
        size /= 1024
        unit += 1
    return f"{size:.1f} {units[unit]}"


def format_label(fmt: dict[str, Any]) -> str:
    parts: list[str] = []
    height = fmt.get("height")
    width = fmt.get("width")
    fps = fmt.get("fps")
    ext = fmt.get("ext")
    vcodec = fmt.get("vcodec")
    acodec = fmt.get("acodec")
    note = fmt.get("format_note")
    size = fmt.get("filesize") or fmt.get("filesize_approx")

    if height:
        res = f"{height}p"
        if fps:
            res += f"{int(fps)}"
        parts.append(res)
    elif width:
        parts.append(f"{width}px")
    elif note:
        parts.append(str(note))
    else:
        parts.append(str(fmt.get("format_id", "format")))

    if ext:
        parts.append(str(ext).upper())
    if vcodec and vcodec != "none":
        parts.append(str(vcodec).split(".")[0])
    if acodec and acodec != "none":
        parts.append("audio")
    size_label = human_size(size)
    if size_label:
        parts.append(size_label)
    return " · ".join(parts)


def build_format_options(info: dict[str, Any]) -> list[dict[str, str]]:
    options = [
        {
            "id": "best",
            "label": "Лучшее доступное качество",
            "format": "bv*+ba/b",
            "kind": "video",
        },
        {
            "id": "1080",
            "label": "До 1080p",
            "format": "bv*[height<=1080]+ba/b[height<=1080]/b",
            "kind": "video",
        },
        {
            "id": "720",
            "label": "До 720p",
            "format": "bv*[height<=720]+ba/b[height<=720]/b",
            "kind": "video",
        },
        {
            "id": "480",
            "label": "До 480p",
            "format": "bv*[height<=480]+ba/b[height<=480]/b",
            "kind": "video",
        },
        {
            "id": "360",
            "label": "До 360p",
            "format": "bv*[height<=360]+ba/b[height<=360]/b",
            "kind": "video",
        },
        {
            "id": "mp3",
            "label": "Только аудио MP3",
            "format": "ba/b",
            "kind": "audio",
        },
    ]

    seen: set[str] = {option["format"] for option in options}
    formats = info.get("formats") or []
    candidates = []
    for fmt in formats:
        format_id = fmt.get("format_id")
        if not format_id:
            continue
        if fmt.get("vcodec") == "none":
            continue
        height = fmt.get("height") or 0
        candidates.append((height, fmt))

    for _, fmt in sorted(candidates, key=lambda item: item[0], reverse=True):
        format_id = str(fmt["format_id"])
        if format_id in seen:
            continue
        seen.add(format_id)
        if fmt.get("acodec") == "none":
            exact_format = f"{format_id}+ba/b"
        else:
            exact_format = format_id
        options.append(
            {
                "id": f"fmt-{format_id}",
                "label": f"Точный формат: {format_label(fmt)}",
                "format": exact_format,
                "kind": "video",
            }
        )
        if len(options) >= 18:
            break
    return options


def send_event(job: Job, event: dict[str, Any]) -> None:
    job.events.put(event)


def snapshot(job: Job) -> dict[str, Any]:
    return {
        "id": job.id,
        "url": job.url,
        "title": job.title,
        "status": job.status,
        "progress": job.progress,
        "speed": job.speed,
        "eta": job.eta,
        "message": job.message,
        "files": job.files,
        "error": job.error,
    }


PROGRESS_RE = re.compile(
    r"\[download\]\s+(?P<percent>\d+(?:\.\d+)?)%.*?(?:at\s+(?P<speed>\S+))?.*?(?:ETA\s+(?P<eta>\S+))?"
)


def update_job_from_line(job: Job, line: str) -> None:
    clean = line.strip()
    if not clean:
        return

    match = PROGRESS_RE.search(clean)
    if match:
        job.status = "running"
        job.progress = float(match.group("percent"))
        job.speed = match.group("speed") or job.speed
        job.eta = match.group("eta") or job.eta
        job.message = clean
    elif clean.startswith("[download] Destination:"):
        job.status = "running"
        job.message = clean.replace("[download] Destination:", "Файл:")
    elif clean.startswith("[Merger]"):
        job.status = "processing"
        job.message = "Объединяю видео и аудио через ffmpeg"
    elif clean.startswith("[ExtractAudio]"):
        job.status = "processing"
        job.message = "Конвертирую аудио"
    else:
        job.message = clean
    send_event(job, {"type": "job", "job": snapshot(job)})


def collect_files(job_dir: Path) -> list[str]:
    if not job_dir.exists():
        return []
    files = []
    for path in job_dir.iterdir():
        if path.is_file() and not path.name.endswith((".part", ".ytdl")):
            files.append(path.name)
    return sorted(files)


def build_download_command(
    job: Job,
    output_template: str,
    format_expr: str,
    kind: str,
    playlist: bool,
) -> list[str]:
    command = [
        "yt-dlp",
        *yt_dlp_common_args(),
        "--newline",
        "--progress",
        "--windows-filenames",
        "-o",
        output_template,
        "-f",
        format_expr,
    ]
    if not playlist:
        command.append("--no-playlist")
    if kind == "audio":
        command.extend(["--extract-audio", "--audio-format", "mp3", "--audio-quality", "0"])
    else:
        command.extend(["--merge-output-format", "mp4"])
    if YOUTUBE_RE.search(job.url):
        command.extend(["-S", "res,ext:mp4:m4a"])
    command.append(job.url)
    return command


def run_download_command(job: Job, command: list[str]) -> tuple[int, str]:
    lines: list[str] = []
    process = subprocess.Popen(
        command,
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    assert process.stdout is not None
    for line in process.stdout:
        lines.append(line)
        if len(lines) > 80:
            lines.pop(0)
        update_job_from_line(job, line)
    return process.wait(), "".join(lines)


def should_retry_youtube_403(job: Job, output: str, kind: str) -> bool:
    return (
        kind == "video"
        and YOUTUBE_RE.search(job.url) is not None
        and "HTTP Error 403" in output
        and "Forbidden" in output
    )


def worker(job: Job, format_expr: str, kind: str, playlist: bool) -> None:
    job_dir = DOWNLOAD_DIR / job.id
    job_dir.mkdir(parents=True, exist_ok=True)
    output_template = str(job_dir / "%(title).180B [%(id)s].%(ext)s")

    job.status = "running"
    job.message = "Запускаю yt-dlp"
    send_event(job, {"type": "job", "job": snapshot(job)})

    try:
        command = build_download_command(job, output_template, format_expr, kind, playlist)
        return_code, output = run_download_command(job, command)
        if return_code != 0 and should_retry_youtube_403(job, output, kind):
            job.progress = 0.0
            job.speed = ""
            job.eta = ""
            job.message = "YouTube отдал 403 на выбранный поток. Пробую совместимый MP4/720p fallback."
            send_event(job, {"type": "job", "job": snapshot(job)})
            fallback = "best[height<=720][ext=mp4]/18/bv*[height<=720]+ba/b[height<=720]/best[height<=720]/best"
            command = build_download_command(job, output_template, fallback, kind, playlist)
            return_code, output = run_download_command(job, command)

        job.files = collect_files(job_dir)
        if return_code == 0 and job.files:
            job.status = "done"
            job.progress = 100.0
            job.message = "Готово"
        elif return_code == 0:
            job.status = "done"
            job.progress = 100.0
            job.message = "yt-dlp завершился, но готовые файлы не найдены"
        else:
            job.status = "error"
            job.error = f"yt-dlp завершился с кодом {return_code}"
            if "HTTP Error 403" in output:
                job.error += ". YouTube заблокировал выбранный media URL; попробуйте другой формат, обновите yt-dlp или используйте cookies."
            job.message = job.error
    except Exception as exc:
        job.status = "error"
        job.error = str(exc)
        job.message = str(exc)
    finally:
        send_event(job, {"type": "job", "job": snapshot(job)})
        send_event(job, {"type": "end"})


class Handler(SimpleHTTPRequestHandler):
    server_version = "LocalVideoDownloader/1.0"

    def do_GET(self) -> None:
        if self.path == "/" or self.path.startswith("/static/"):
            self.serve_static()
            return
        if self.path.startswith("/api/jobs/") and self.path.endswith("/events"):
            self.serve_events()
            return
        if self.path.startswith("/api/jobs/"):
            self.serve_job()
            return
        if self.path.startswith("/downloads/"):
            self.serve_download()
            return
        self.send_json({"error": "Не найдено"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        if self.path == "/api/info":
            self.handle_info()
            return
        if self.path == "/api/download":
            self.handle_download()
            return
        self.send_json({"error": "Не найдено"}, HTTPStatus.NOT_FOUND)

    def log_message(self, format: str, *args: Any) -> None:
        print(f"[server] {self.address_string()} - {format % args}")

    def read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def send_json(self, payload: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def serve_static(self) -> None:
        if self.path == "/":
            target = STATIC_DIR / "index.html"
        else:
            rel = unquote(self.path.removeprefix("/static/"))
            target = STATIC_DIR / rel
        try:
            resolved = target.resolve()
            if not str(resolved).startswith(str(STATIC_DIR.resolve())) or not resolved.is_file():
                raise FileNotFoundError
            content_type = "text/html; charset=utf-8"
            if resolved.suffix == ".css":
                content_type = "text/css; charset=utf-8"
            elif resolved.suffix == ".js":
                content_type = "application/javascript; charset=utf-8"
            body = resolved.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except FileNotFoundError:
            self.send_json({"error": "Файл не найден"}, HTTPStatus.NOT_FOUND)

    def handle_info(self) -> None:
        try:
            payload = self.read_json()
            url = str(payload.get("url", "")).strip()
            playlist = bool(payload.get("playlist", False))
            if not url:
                raise ValueError("Вставьте ссылку.")
            info = run_yt_dlp_json(url, playlist)
            entries = info.get("entries")
            result = compact_entry(info)
            result["is_playlist"] = bool(entries)
            result["entries"] = [compact_entry(entry) for entry in (entries or [])[:50] if entry]
            result["entry_count"] = len(entries or []) if isinstance(entries, list) else info.get("playlist_count")
            result["formats"] = build_format_options(info if not entries else (entries[0] or info))
            self.send_json(result)
        except Exception as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def handle_download(self) -> None:
        try:
            payload = self.read_json()
            url = str(payload.get("url", "")).strip()
            format_expr = str(payload.get("format", "bv*+ba/b")).strip()
            kind = str(payload.get("kind", "video"))
            playlist = bool(payload.get("playlist", False))
            title = str(payload.get("title", "Загрузка")).strip() or "Загрузка"
            if not url:
                raise ValueError("Вставьте ссылку.")
            if kind not in {"video", "audio"}:
                raise ValueError("Неизвестный тип скачивания.")
            job = Job(id=uuid.uuid4().hex[:12], url=url, title=title)
            with jobs_lock:
                jobs[job.id] = job
            thread = threading.Thread(target=worker, args=(job, format_expr, kind, playlist), daemon=True)
            thread.start()
            self.send_json({"job": snapshot(job)}, HTTPStatus.CREATED)
        except Exception as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def serve_job(self) -> None:
        job_id = self.path.removeprefix("/api/jobs/").split("/", 1)[0]
        with jobs_lock:
            job = jobs.get(job_id)
        if not job:
            self.send_json({"error": "Задача не найдена"}, HTTPStatus.NOT_FOUND)
            return
        job.files = collect_files(DOWNLOAD_DIR / job.id)
        self.send_json({"job": snapshot(job)})

    def serve_events(self) -> None:
        job_id = self.path.removeprefix("/api/jobs/").removesuffix("/events").strip("/")
        with jobs_lock:
            job = jobs.get(job_id)
        if not job:
            self.send_json({"error": "Задача не найдена"}, HTTPStatus.NOT_FOUND)
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        self.write_sse({"type": "job", "job": snapshot(job)})
        while True:
            try:
                event = job.events.get(timeout=15)
            except queue.Empty:
                event = {"type": "ping"}
            self.write_sse(event)
            if event.get("type") == "end":
                break

    def write_sse(self, event: dict[str, Any]) -> None:
        data = json.dumps(event, ensure_ascii=False)
        self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
        self.wfile.flush()

    def serve_download(self) -> None:
        parts = self.path.removeprefix("/downloads/").split("/", 1)
        if len(parts) != 2:
            self.send_json({"error": "Файл не найден"}, HTTPStatus.NOT_FOUND)
            return
        job_id, raw_name = parts
        filename = unquote(raw_name)
        target = DOWNLOAD_DIR / job_id / filename
        try:
            resolved = target.resolve()
            base = (DOWNLOAD_DIR / job_id).resolve()
            if not resolved.is_relative_to(base) or not resolved.is_file():
                raise FileNotFoundError
            ascii_name = resolved.name.encode("ascii", "ignore").decode("ascii") or "download"
            encoded_name = quote(resolved.name)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header(
                "Content-Disposition",
                f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded_name}",
            )
            self.send_header("Content-Length", str(resolved.stat().st_size))
            self.end_headers()
            with resolved.open("rb") as file:
                shutil.copyfileobj(file, self.wfile)
        except FileNotFoundError:
            self.send_json({"error": "Файл не найден"}, HTTPStatus.NOT_FOUND)


def main() -> None:
    DOWNLOAD_DIR.mkdir(exist_ok=True)
    require_tool("yt-dlp")
    require_tool("ffmpeg")
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    url = f"http://localhost:{PORT}"
    print(f"Local Video Downloader: {url}")
    print(f"Downloads: {DOWNLOAD_DIR}")
    if os.environ.get("VIDEO_DOWNLOADER_NO_BROWSER") != "1":
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
