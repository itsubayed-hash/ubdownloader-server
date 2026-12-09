#!/usr/bin/env python3
"""
UB Downloader backend (local, 127.0.0.1 only).

Uses yt-dlp (in ./venv) + ffmpeg (on PATH) to download videos with audio
from YouTube, Facebook, Instagram and other yt-dlp supported sites for
personal/offline use of content you own or have permission to download.

API:
  GET  /                  dashboard (static/index.html)
  GET  /api/health        {ok, ytdlp, ffmpeg, outdir}
  POST /api/probe         {url} ->
        {title, uploader, duration, thumbnail, extractor, webpage_url}
  POST /api/download      {url, quality} -> {id}   (async job)
  GET  /api/job/<id>      job status/progress/result
  POST /api/job/<id>/cancel
  GET  /api/jobs          jobs + files already in the download folder
  GET  /files/<name>      download a finished file
  POST /api/delete        {name}  delete a finished file
  POST /api/cookies       {text}  save your own cookies.txt (optional, for
                                  Facebook/Instagram login-walled videos)
  GET  /api/cookies       {has_cookies}  (contents are never returned)
"""

import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
VENV_PY = ROOT / "venv" / "bin" / "python"
COOKIES_FILE = ROOT / "cookies.txt"
PORT = int(os.environ.get("PORT", "8898"))


def pick_outdir() -> Path:
    env = os.environ.get("DOWNLOAD_DIR")
    candidates = []
    if env:
        candidates.append(Path(env))
    candidates.append(Path("/sdcard/Download/UBDownloader"))
    candidates.append(ROOT / "downloads")
    for c in candidates:
        try:
            c.mkdir(parents=True, exist_ok=True)
            test = c / ".write-test"
            test.write_text("ok", encoding="utf-8")
            test.unlink()
            return c
        except Exception:
            continue
    return ROOT / "downloads"


OUTDIR = pick_outdir()

jobs = {}
jobs_lock = threading.Lock()


def ytdlp_base_args():
    args = [str(VENV_PY), "-u", "-m", "yt_dlp", "--no-playlist", "--no-warnings", "--newline"]
    # YouTube's JS challenge needs a JS runtime; node is present in this
    # Termux/AntiGem environment. Harmless for other sites.
    args += ["--js-runtimes", "node"]
    _ff = shutil.which("ffmpeg") or "/data/user/0/ai.antigem/files/usr/bin/ffmpeg"
    args += ["--ffmpeg-location", _ff]
    if COOKIES_FILE.exists():
        args += ["--cookies", str(COOKIES_FILE)]
    return args


def friendly_error(log_text: str) -> str:
    low = (log_text or "").lower()
    if "sign in to confirm" in low or "login required" in low or "cookies" in low or "log in" in low:
        return ("This video may require login. Add your browser cookies.txt "
                "in the Cookies section and try again.")
    if "private video" in low:
        return "This video is private and cannot be downloaded."
    if "video unavailable" in low or "removed" in low:
        return "This video is not available (it may be deleted or private)."
    if "unsupported url" in low:
        return "I could not understand this link. Please use a valid YouTube/Facebook/Instagram link."
    if "age" in low and ("restrict" in low or "sign" in low):
        return "This video may require YouTube login / age verification."
    return "Download failed. Please check that the link is correct and try again."


def _unit_to_bytes(num, unit):
    try:
        n = float(num)
    except (TypeError, ValueError):
        return 0
    mult = {
        "B": 1, "KB": 1000, "MB": 1000 ** 2, "GB": 1000 ** 3, "TB": 1000 ** 4,
        "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3, "TiB": 1024 ** 4,
        "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3,
    }.get((unit or "B").strip(), 1)
    return int(n * mult)


def run_download(job_id, url, quality):
    with jobs_lock:
        job = jobs[job_id]
        job["status"] = "downloading"
    fmt_map = {
        "best": ["-f", "bv*+ba/best", "--merge-output-format", "mp4"],
        "1080": ["-f", "bv*[height<=1080]+ba/best[height<=1080]/best", "--merge-output-format", "mp4"],
        "720": ["-f", "bv*[height<=720]+ba/best[height<=720]/best", "--merge-output-format", "mp4"],
        "480": ["-f", "bv*[height<=480]+ba/best[height<=480]/sd/best", "--merge-output-format", "mp4"],
        "360": ["-f", "bv*[height<=360]+ba/best[height<=360]/sd/best", "--merge-output-format", "mp4"],
        "mp3": ["-x", "--audio-format", "mp3", "--audio-quality", "0"],
    }
    fmt = fmt_map.get(quality, fmt_map["best"])
    out_template = str(OUTDIR / "%(title).90B [%(id)s].%(ext)s")
    # NOTE: do not use --print here: with --print yt-dlp suppresses progress
    # lines on stdout, so job progress/speed would never update.
    cmd = ytdlp_base_args() + fmt + ["-o", out_template, url]
    start_mtime = time.time()
    final_path = None
    tail = []
    proc = None
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            cwd=str(ROOT),
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )
        with jobs_lock:
            jobs[job_id]["proc"] = proc
        assert proc.stdout is not None

        def handle_line(raw):
            nonlocal final_path
            line = raw.rstrip("\n").rstrip("\r")
            line = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line)
            if not line:
                return
            with jobs_lock:
                jobs[job_id]["log"] = line
            tail.append(line)
            if len(tail) > 40:
                tail.pop(0)
            m = re.search(
                r"\[download\]\s+(\d+(?:\.\d+)?)%"
                r"(?:\s+of\s+~?\s*([\d.]+)\s*([KMGT]?iB|B))?"
                r"(?:\s+at\s+([\d.]+\s*[KMGT]?iB/s|Unknown B/s))?"
                r"(?:\s+ETA\s+(\S+))?",
                line,
            )
            if m:
                try:
                    pct = float(m.group(1))
                except ValueError:
                    pct = None
                total_b = _unit_to_bytes(m.group(2), m.group(3)) if m.group(2) else 0
                speed_text = (m.group(4) or "").strip()
                speed_bps = 0
                if speed_text and not speed_text.startswith("Unknown"):
                    sm = re.match(r"([\d.]+)\s*([KMGT]?iB)/s", speed_text)
                    if sm:
                        speed_bps = _unit_to_bytes(sm.group(1), sm.group(2))
                with jobs_lock:
                    jobs[job_id]["progress"] = pct
                    jobs[job_id]["log"] = line
                    if total_b:
                        jobs[job_id]["total_bytes"] = total_b
                        if pct is not None:
                            jobs[job_id]["downloaded_bytes"] = int(total_b * pct / 100)
                    if speed_text:
                        jobs[job_id]["speed_text"] = speed_text
                        jobs[job_id]["speed_bps"] = speed_bps
                    if m.group(5):
                        jobs[job_id]["eta_text"] = m.group(5)
            # [Merger] Merging formats into "<final path>" (video+audio merge)
            mm = re.search(r'Merging formats into "([^"]+)"', line)
            if mm:
                final_path = mm.group(1)
            elif "Destination:" in line:
                cand = line.rsplit("Destination:", 1)[1].strip()
                if cand:
                    final_path = cand
            elif line.startswith("/") and os.path.sep in line and not line.startswith("["):
                # bare filepath line from --print after_move:filepath
                final_path = line.strip()

        # Read raw chunks (text-mode iteration buffers progress lines in a
        # server thread; os.read returns yt-dlp output as it is written).
        buf = b""
        while True:
            try:
                chunk = os.read(proc.stdout.fileno(), 8192)
            except InterruptedError:
                continue
            if not chunk:
                break
            buf += chunk
            parts = re.split(br"[\r\n]", buf)
            for part in parts[:-1]:
                handle_line(part.decode("utf-8", "replace"))
            buf = parts[-1]
        if buf:
            handle_line(buf.decode("utf-8", "replace"))
        rc = proc.wait()
        with jobs_lock:
            job = jobs[job_id]
            job["proc"] = None
            if job.get("cancelled"):
                job["status"] = "error"
                job["error"] = "Download was cancelled."
                return
            if rc == 0:
                path = None
                if final_path and Path(final_path).exists():
                    path = Path(final_path)
                else:
                    # Fallback: newest finished file in OUTDIR since start.
                    cands = []
                    if OUTDIR.exists():
                        for p in OUTDIR.iterdir():
                            if p.is_file() and not p.name.endswith(".part"):
                                try:
                                    if p.stat().st_mtime >= start_mtime - 2:
                                        cands.append(p)
                                except OSError:
                                    pass
                    if cands:
                        path = max(cands, key=lambda p: p.stat().st_mtime)
                if path is not None:
                    job["status"] = "done"
                    job["progress"] = 100.0
                    job["filename"] = path.name
                    job["path"] = str(path)
                    try:
                        job["size"] = path.stat().st_size
                    except OSError:
                        job["size"] = 0
                else:
                    job["status"] = "error"
                    job["error"] = "Download seems finished, but the file could not be found."
            else:
                job["status"] = "error"
                job["error"] = friendly_error("\n".join(tail))
                job["detail"] = "\n".join(tail[-8:])
    except Exception as e:
        with jobs_lock:
            if job_id in jobs and not jobs[job_id].get("cancelled"):
                jobs[job_id]["status"] = "error"
                jobs[job_id]["error"] = f"Download failed: {e}"


def list_outdir_files():
    files = []
    if OUTDIR.exists():
        for p in sorted(OUTDIR.iterdir(), key=lambda x: x.stat().st_mtime if x.exists() else 0, reverse=True):
            try:
                if p.is_file() and not p.name.startswith(".") and not p.name.endswith(".part"):
                    st = p.stat()
                    files.append({"name": p.name, "size": st.st_size, "modified": int(st.st_mtime)})
            except OSError:
                continue
    return files


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, data: bytes, content_type: str, status=200, disposition=None):
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            if disposition:
                self.send_header("Content-Disposition", disposition)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, status=200):
        self._send(json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", status)

    def _body_json(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            p = STATIC / "index.html"
            if p.exists():
                self._send(p.read_bytes(), "text/html; charset=utf-8")
            else:
                self._json({"error": "frontend not found"}, 404)
            return
        if path == "/api/health":
            try:
                v = subprocess.run([str(VENV_PY), "-m", "yt_dlp", "--version"],
                                   capture_output=True, text=True, timeout=15)
                ver = (v.stdout or "").strip() or None
            except Exception:
                ver = None
            self._json({"ok": True, "ytdlp": ver,
                        "ffmpeg": shutil.which("ffmpeg") is not None or os.path.exists("/data/user/0/ai.antigem/files/usr/bin/ffmpeg"),
                        "outdir": str(OUTDIR)})
            return
        if path == "/api/jobs":
            with jobs_lock:
                js = [{k: v for k, v in j.items() if k not in ("proc", "path")}
                      for j in jobs.values()]
            js.sort(key=lambda j: j.get("created", 0), reverse=True)
            self._json({"jobs": js[:20], "files": list_outdir_files()})
            return
        if path == "/api/cookies":
            self._json({"has_cookies": COOKIES_FILE.exists() and COOKIES_FILE.stat().st_size > 0})
            return
        m = re.match(r"^/api/job/([0-9a-fA-F-]{36})$", path)
        if m:
            with jobs_lock:
                job = jobs.get(m.group(1))
                if not job:
                    self._json({"error": "job not found"}, 404)
                    return
                out = {k: v for k, v in job.items() if k not in ("proc", "path")}
            self._json(out)
            return
        if path.startswith("/files/"):
            name = urllib.parse.unquote(path[len("/files/"):])
            p = (OUTDIR / Path(name).name).resolve()
            try:
                p.relative_to(OUTDIR.resolve())
            except Exception:
                self._json({"error": "invalid file"}, 400)
                return
            if not p.exists() or not p.is_file():
                self._json({"error": "file not found"}, 404)
                return
            data = p.read_bytes()
            disp = "attachment; filename*=UTF-8''" + urllib.parse.quote(p.name)
            self._send(data, "application/octet-stream", 200, disp)
            return
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        body = self._body_json()
        if path == "/api/probe":
            url = str(body.get("url") or "").strip()
            if not url.lower().startswith(("http://", "https://")):
                self._json({"error": "Please enter a valid video link."}, 400)
                return
            cmd = ytdlp_base_args() + ["--skip-download", "--dump-single-json", url]
            try:
                r = subprocess.run(cmd, capture_output=True, text=True,
                                   encoding="utf-8", errors="replace",
                                   timeout=90, cwd=str(ROOT))
            except subprocess.TimeoutExpired:
                self._json({"error": "Getting video info is taking too long, please try again."}, 504)
                return
            except Exception as e:
                self._json({"error": f"Could not get video info: {e}"}, 502)
                return
            if r.returncode != 0 or not r.stdout.strip():
                self._json({"error": friendly_error(r.stderr or r.stdout),
                            "detail": (r.stderr or "")[-600:]}, 400)
                return
            try:
                info = json.loads(r.stdout)
            except Exception:
                self._json({"error": "Could not read video info, please try again."}, 502)
                return
            if info.get("entries"):
                info = info["entries"][0]
            heights = []
            for f in info.get("formats") or []:
                h = f.get("height")
                if isinstance(h, (int, float)) and h:
                    heights.append(int(h))
            # Per-quality approx sizes for the share sheet (video + best audio).
            _dur = info.get("duration") or 0

            def _fsize(f):
                try:
                    v = f.get("filesize") or f.get("filesize_approx")
                    if v:
                        return int(v)
                except (TypeError, ValueError):
                    pass
                # Estimate from bitrate x duration: many Facebook/Instagram
                # formats carry no filesize, but do carry a bitrate.
                try:
                    tbr = f.get("tbr")
                    if not tbr:
                        tbr = (f.get("vbr") or 0) + (f.get("abr") or 0)
                    d = f.get("duration") or _dur
                    if tbr and d:
                        return int(float(tbr) * 1000 * float(d) / 8)
                except (TypeError, ValueError):
                    pass
                return 0

            all_fmts = info.get("formats") or []
            audios = [f for f in all_fmts
                      if f.get("vcodec") in (None, "none")
                      and f.get("acodec") not in (None, "none")]
            audio_size = _fsize(max(audios, key=_fsize)) if audios else 0

            def _crank(f):
                vc = (f.get("vcodec") or "").lower()
                if vc.startswith("av01"):
                    return 5
                if vc.startswith("vp9") or vc.startswith("vp09"):
                    return 4
                if vc.startswith("avc"):
                    return 3
                if vc.startswith("hvc") or vc.startswith("hev"):
                    return 2
                return 1

            def _pick(cands):
                return max(cands, key=lambda f: (
                    int(f["height"]), _crank(f),
                    float(f.get("fps") or 0), _fsize(f)))

            size_options = []
            for h in (1080, 720, 480, 360):
                vids = [f for f in all_fmts
                        if f.get("height") and f.get("vcodec") not in (None, "none")
                        and int(f["height"]) <= h]
                if not vids:
                    continue
                v = _pick(vids)
                vs = _fsize(v)
                size_options.append({
                    "quality": str(h),
                    "label": f"{h}p",
                    "height": int(v.get("height") or h),
                    "video_filesize": vs,
                    "audio_filesize": audio_size,
                    "total_filesize": (vs + audio_size) if (vs or audio_size) else 0,
                })
            best_vids = [f for f in all_fmts
                         if f.get("height") and f.get("vcodec") not in (None, "none")]
            best_total = 0
            if best_vids:
                bv = _pick(best_vids)
                best_total = _fsize(bv) + audio_size
            if not size_options:
                # Heightless progressive formats (e.g. Facebook sd/hd): no
                # height/bitrate/size metadata — get real sizes via HEAD /
                # Range requests to the CDN URLs.
                def _head_size(f):
                    u = f.get("url") or ""
                    if not u.startswith("http"):
                        return 0
                    hdrs = {}
                    try:
                        ih = f.get("http_headers") or {}
                        if isinstance(ih, dict):
                            hdrs = {str(k): str(v) for k, v in ih.items()}
                    except Exception:
                        hdrs = {}
                    try:
                        req = urllib.request.Request(u, method="HEAD", headers=hdrs)
                        with urllib.request.urlopen(req, timeout=6) as resp:
                            cl = resp.headers.get("Content-Length")
                            if cl and str(cl).isdigit():
                                return int(cl)
                    except Exception:
                        pass
                    try:
                        h2 = dict(hdrs)
                        h2["Range"] = "bytes=0-0"
                        req = urllib.request.Request(u, headers=h2)
                        with urllib.request.urlopen(req, timeout=6) as resp:
                            cr = resp.headers.get("Content-Range") or ""
                            mm = re.search(r"/(\d+)\s*$", cr)
                            if mm:
                                return int(mm.group(1))
                            cl = resp.headers.get("Content-Length")
                            if resp.status == 200 and cl and str(cl).isdigit():
                                return int(cl)
                    except Exception:
                        pass
                    return 0

                hl = [f for f in all_fmts
                      if not f.get("height") and f.get("url")
                      and (f.get("video_ext") not in (None, "none")
                           or f.get("vcodec") not in (None, "none")
                           or str(f.get("format_id", "")).lower() in ("sd", "hd"))]
                if hl:
                    def _resolve(f):
                        return f, (_fsize(f) or _head_size(f))

                    sizes = {}
                    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                        for f, s in ex.map(_resolve, hl):
                            sizes[id(f)] = s

                    def _q(f):
                        try:
                            return float(f.get("quality"))
                        except (TypeError, ValueError):
                            return 0

                    ordered = sorted(hl, key=lambda f: (_q(f), sizes.get(id(f), 0)), reverse=True)
                    if ordered:
                        largest = ordered[0]
                        smallest = ordered[-1]
                        lsize = sizes.get(id(largest), 0)
                        ssize = sizes.get(id(smallest), 0)
                        if lsize or ssize:
                            best_total = lsize
                            if not audio_size and _dur:
                                try:
                                    audio_size = int(192000 * float(_dur) / 8)
                                except (TypeError, ValueError):
                                    audio_size = 0
                            size_options = [
                                {"quality": "1080", "label": "1080p", "height": 0,
                                 "video_filesize": lsize, "audio_filesize": 0,
                                 "total_filesize": lsize},
                                {"quality": "720", "label": "720p", "height": 0,
                                 "video_filesize": lsize, "audio_filesize": 0,
                                 "total_filesize": lsize},
                                {"quality": "480", "label": "480p", "height": 0,
                                 "video_filesize": ssize, "audio_filesize": 0,
                                 "total_filesize": ssize},
                                {"quality": "360", "label": "360p", "height": 0,
                                 "video_filesize": ssize, "audio_filesize": 0,
                                 "total_filesize": ssize},
                            ]
            self._json({
                "title": info.get("title") or "Untitled",
                "uploader": info.get("uploader") or info.get("channel") or "",
                "duration": info.get("duration"),
                "thumbnail": info.get("thumbnail") or "",
                "extractor": info.get("extractor_key") or info.get("extractor") or "",
                "webpage_url": info.get("webpage_url") or url,
                "max_height": max(heights) if heights else None,
                "size_options": size_options,
                "audio_filesize": audio_size,
                "best_filesize": best_total,
            })
            return
        if path == "/api/download":
            url = str(body.get("url") or "").strip()
            quality = str(body.get("quality") or "best")
            if quality not in ("best", "1080", "720", "480", "360", "mp3"):
                quality = "best"
            if not url.lower().startswith(("http://", "https://")):
                self._json({"error": "Please enter a valid video link."}, 400)
                return
            job_id = str(uuid.uuid4())
            with jobs_lock:
                jobs[job_id] = {"id": job_id, "status": "queued", "progress": 0,
                                "url": url, "quality": quality, "created": int(time.time()),
                                "filename": None, "size": 0, "error": None,
                                "downloaded_bytes": 0, "total_bytes": 0,
                                "speed_text": "", "speed_bps": 0, "eta_text": "",
                                "log": "", "cancelled": False, "proc": None}
            t = threading.Thread(target=run_download, args=(job_id, url, quality), daemon=True)
            t.start()
            self._json({"id": job_id})
            return
        m = re.match(r"^/api/job/([0-9a-fA-F-]{36})/cancel$", path)
        if m:
            with jobs_lock:
                job = jobs.get(m.group(1))
                if not job:
                    self._json({"error": "job not found"}, 404)
                    return
                job["cancelled"] = True
                proc = job.get("proc")
            if proc is not None:
                try:
                    proc.terminate()
                except Exception:
                    pass
            self._json({"ok": True})
            return
        if path == "/api/delete":
            name = Path(str(body.get("name") or "")).name
            p = (OUTDIR / name).resolve()
            try:
                p.relative_to(OUTDIR.resolve())
            except Exception:
                self._json({"error": "invalid file"}, 400)
                return
            try:
                if p.exists() and p.is_file():
                    p.unlink()
                self._json({"ok": True})
            except OSError as e:
                self._json({"error": str(e)}, 500)
            return
        if path == "/api/cookies":
            text = str(body.get("text") or "")
            if len(text.strip()) < 20 or "\t" not in text:
                self._json({"error": "That does not look like valid cookies.txt content. Paste the full content exported from your browser."}, 400)
                return
            COOKIES_FILE.write_text(text, encoding="utf-8")
            try:
                os.chmod(COOKIES_FILE, 0o600)
            except OSError:
                pass
            self._json({"ok": True, "has_cookies": True})
            return
        self._json({"error": "not found"}, 404)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


def main():
    try:
        (ROOT / "server.pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
    except Exception:
        pass
    srv = Server(("127.0.0.1", PORT), Handler)
    print(f"UB Downloader on http://127.0.0.1:{PORT}/  outdir: {OUTDIR}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
