# -*- coding: utf-8 -*-
"""音乐下载工具：网易云 / QQ音乐 / 酷狗 三平台自研下载器。

独立项目（D:\\Code\\音乐下载工具），不依赖 yt-dlp，四个平台走自研 HTTP 接口。
通用 UI 常量/工具复制自 First Project 的 copy_capture.py（跨项目复制，非 import）。
工具内部拆模块（music_downloader.py 主壳 + platform_*.py 各平台纯函数），
PyInstaller 打包成单个 exe。

线程模型（对齐 main.py / copy_capture.py）：网络/下载/解密全部在后台线程，
线程不碰 Tk 控件，只把消息推入 msg_q，主线程 _poll_queue 用 root.after 消费。
"""

import os
import re
import io
import sys
import json
import queue
import shutil
import colorsys
import threading
import tempfile
import subprocess
import urllib.request
import urllib.parse

import tkinter as tk
from tkinter import ttk, scrolledtext, filedialog, messagebox

import platform_kugou
import platform_netease
import platform_qqmusic

APP_TITLE = "音乐下载工具"
APP_VERSION = "1.0"

URL_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+")


# ---------------------------------------------------------------------------
# 颜色 / 字符串工具（复制自 copy_capture.py，与另两个工具保持一致）
# ---------------------------------------------------------------------------
ACCENTS = {
    "蓝": "#007AFF",
    "绿": "#34C759",
    "紫": "#AF52DE",
    "橙": "#FF9500",
    "红": "#FF3B30",
    "粉": "#FF2D55",
}

THEMES = {
    "浅色": {
        "bg": "#F5F5F7", "surface": "#FFFFFF", "text": "#1D1D1F",
        "secondary": "#6E6E73", "border": "#D2D2D7", "field_bg": "#FFFFFF",
        "success": "#34C759", "warn": "#FF9500", "danger": "#FF3B30",
    },
    "深色": {
        "bg": "#1C1C1E", "surface": "#2C2C2E", "text": "#F5F5F7",
        "secondary": "#98989D", "border": "#3A3A3C", "field_bg": "#2C2C2E",
        "success": "#30D158", "warn": "#FF9F0A", "danger": "#FF453A",
    },
}


def darken(hex_color, factor):
    h = hex_color.lstrip("#")
    if len(h) != 6:
        return hex_color
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return "#{:02x}{:02x}{:02x}".format(int(r * factor), int(g * factor), int(b * factor))


def contrast_fg(hex_color):
    h = hex_color.lstrip("#")
    if len(h) != 6:
        return "#1D1D1F"
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    return "#1D1D1F" if lum > 160 else "#FFFFFF"


def _clamp255(x):
    return max(0, min(255, int(round(x))))


def parse_color(s):
    s = (s or "").strip()
    if not s:
        return None
    if s.startswith("#"):
        h = s[1:]
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        if len(h) == 6:
            try:
                int(h, 16)
                return "#" + h.lower()
            except ValueError:
                return None
        return None
    m = re.match(
        r"^\s*(rgb|hsl)\s*\(\s*([\d.]+)\s*%?\s*[,，]\s*([\d.]+)\s*%?\s*"
        r"[,，]\s*([\d.]+)\s*%?\s*\)\s*$", s, re.I)
    if not m:
        return None
    kind = m.group(1).lower()
    a = float(m.group(2))
    b = float(m.group(3))
    c = float(m.group(4))
    if kind == "rgb":
        return "#{:02x}{:02x}{:02x}".format(_clamp255(a), _clamp255(b), _clamp255(c))
    h = (a % 360) / 360.0
    sat = max(0.0, min(100.0, b)) / 100.0
    lig = max(0.0, min(100.0, c)) / 100.0
    r, g, bl = colorsys.hls_to_rgb(h, lig, sat)
    return "#{:02x}{:02x}{:02x}".format(int(r * 255 + 0.5), int(g * 255 + 0.5), int(bl * 255 + 0.5))


def sanitize_name(name):
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", str(name))
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:80]


def fmt_size(num):
    if num is None:
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            return f"{num:.1f}{unit}"
        num /= 1024
    return f"{num:.1f}B"


def fmt_speed(bps):
    if bps is None:
        return ""
    return fmt_size(bps) + "/s"


def fmt_eta(seconds):
    if seconds is None:
        return ""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}秒"
    m, s = divmod(seconds, 60)
    if m < 60:
        return f"{m}分{s:02d}秒"
    h, m = divmod(m, 60)
    return f"{h}时{m:02d}分"


def _fmt_duration(seconds):
    if not seconds:
        return ""
    seconds = int(seconds)
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


class LogForwarder:
    """把日志转发到 GUI 队列，供主线程展示。"""

    def __init__(self, msg_q):
        self.msg_q = msg_q

    def debug(self, msg):
        self._emit(msg)

    def info(self, msg):
        self._emit(msg)

    def warning(self, msg):
        self._emit(f"[警告] {msg}")

    def error(self, msg):
        self._emit(f"[错误] {msg}")

    def _emit(self, msg):
        if msg and str(msg).strip():
            self.msg_q.put(("log", str(msg)))


def _app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def _config_path():
    return os.path.join(_app_dir(), "music_config.json")


def find_ffmpeg():
    local_bin = os.path.join(_app_dir(), "bin", "ffmpeg.exe")
    if os.path.isfile(local_bin):
        return local_bin
    bundle_dir = getattr(sys, "_MEIPASS", None)
    if bundle_dir:
        b = os.path.join(bundle_dir, "ffmpeg.exe")
        if os.path.isfile(b):
            return b
    found = shutil.which("ffmpeg")
    if found:
        return found
    candidates = [
        r"C:\ffmpeg\bin\ffmpeg.exe",
        r"C:\ffmpeg\ffmpeg.exe",
        r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
def _load_config():
    defaults = {
        "theme": "浅色", "accent": "蓝", "accent_value": "",
        "output_dir": "",
        "download_lrc": True, "download_cover": True, "embed_meta": True,
        # {platform_key: auth_dict}，登录成功后持久化
        "platform_auth": {},
    }
    try:
        with open(_config_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return dict(defaults)
        cfg = dict(defaults)
        cfg.update(data)
        if cfg["theme"] not in THEMES:
            cfg["theme"] = "浅色"
        if cfg["accent"] not in (list(ACCENTS.keys()) + ["自定义…"]):
            cfg["accent"] = "蓝"
        for key in ("download_lrc", "download_cover", "embed_meta"):
            if not isinstance(cfg[key], bool):
                cfg[key] = defaults[key]
        for key in ("output_dir", "accent_value"):
            if not isinstance(cfg.get(key), str):
                cfg[key] = ""
        if not isinstance(cfg.get("platform_auth"), dict):
            cfg["platform_auth"] = {}
        return cfg
    except Exception:
        return dict(defaults)


def _save_config(cfg):
    try:
        with open(_config_path(), "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


class _Cancelled(Exception):
    pass


# ---------------------------------------------------------------------------
# 平台注册：酷狗 + 网易云 + QQ音乐
# ---------------------------------------------------------------------------
PLATFORMS = [platform_kugou, platform_netease, platform_qqmusic]


# ---------------------------------------------------------------------------
# 通用 HTTP / 下载
# ---------------------------------------------------------------------------
def _http_bytes(url, method="GET", body=None, headers=None, timeout=30):
    """urllib 请求，返回 (body_bytes, resp_headers)。"""
    data = body
    if isinstance(body, dict):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(), dict(resp.headers)


def _http_json(url, method="GET", body=None, headers=None, timeout=30):
    data, _ = _http_bytes(url, method=method, body=body, headers=headers, timeout=timeout)
    if not data:
        return None
    return json.loads(data.decode("utf-8", "replace"))


def _download_file(url, dest, headers=None, progress_cb=None, stop_event=None, timeout=120):
    """流式下载到 dest，报告 (done, total) 进度。"""
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        with open(dest, "wb") as f:
            while True:
                if stop_event is not None and stop_event.is_set():
                    raise _Cancelled()
                chunk = resp.read(65536)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if progress_cb is not None:
                    progress_cb(done, total)
    return dest


# ---------------------------------------------------------------------------
# 转码 / 输出
# ---------------------------------------------------------------------------
def transcode_to_mp3(audio_path, meta, cover_path, out_mp3, ffmpeg):
    """用 ffmpeg 转 320k MP3 + 写 ID3 元数据 + 嵌封面。cover_path 为 None 则不嵌。"""
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg，无法转码 MP3")
    cmd = [ffmpeg, "-y", "-i", audio_path]
    if cover_path and os.path.isfile(cover_path):
        cmd += ["-i", cover_path]
        cmd += ["-map", "0:a:0", "-map", "1:v:0"]
    else:
        cmd += ["-map", "0:a:0"]
    cmd += ["-c:a", "libmp3lame", "-b:a", "320k"]
    if cover_path and os.path.isfile(cover_path):
        cmd += ["-c:v", "mjpeg", "-disposition:v", "attached_pic"]
    cmd += ["-id3v2_version", "3"]
    for tag, key in (("title", "title"), ("artist", "artist"),
                     ("album", "album"), ("album_artist", "album_artist")):
        val = (meta or {}).get(key)
        if val:
            cmd += ["-metadata", f"{tag}={val}"]
    cmd += [out_mp3]
    proc = subprocess.run(cmd, capture_output=True,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"ffmpeg 转码失败：{err[-500:]}")
    return out_mp3


def write_lrc(out_dir, title, lrc_text):
    path = os.path.join(out_dir, title + ".lrc")
    with open(path, "w", encoding="utf-8") as f:
        f.write(lrc_text if lrc_text.endswith("\n") else lrc_text + "\n")
    return path


# ---------------------------------------------------------------------------
# 编排器（纯函数，无 GUI 依赖，可离线测试）
# ---------------------------------------------------------------------------
def identify_url(url):
    """返回 (platform_module, parsed) 或 None。"""
    for p in PLATFORMS:
        parsed = p.parse_url(url)
        if parsed:
            return p, parsed
    return None


def _download_one_song(platform, song_id, auth, out_dir, cfg, logger, stop_event, progress_cb):
    """下载单曲到 out_dir。返回 result dict。"""
    logger.info(f"[{platform.PLATFORM_NAME}] 获取歌曲信息 {song_id} ...")
    meta = platform.fetch_song(song_id, auth)
    title = meta.get("title") or str(song_id)
    artist = meta.get("artist") or "未知歌手"
    album = meta.get("album") or ""

    logger.info(f"[{platform.PLATFORM_NAME}] 获取下载地址 ...")
    audio_url, extra = platform.fetch_audio(song_id, auth)
    if not audio_url:
        return {"ok": False, "files": [], "error": "未获取到可下载地址（可能 VIP/版权限制或登录态失效）"}

    base = sanitize_name(f"{artist} - {title}") if artist else sanitize_name(title)
    ext = (extra or {}).get("ext") or os.path.splitext(urllib.parse.urlparse(audio_url).path)[1] or ".m4a"
    tmp_audio = os.path.join(tempfile.gettempdir(), base + ext)
    headers = (extra or {}).get("headers")

    try:
        logger.info(f"[{platform.PLATFORM_NAME}] 下载音频 ...")
        _download_file(audio_url, tmp_audio, headers=headers,
                       progress_cb=progress_cb, stop_event=stop_event)

        if (extra or {}).get("decrypt"):
            logger.info(f"[{platform.PLATFORM_NAME}] 解密音频 ...")
            dec = os.path.join(tempfile.gettempdir(), base + ".dec" + ext)
            platform.decrypt_file(tmp_audio, extra["decrypt"], dec)
            os.remove(tmp_audio)
            tmp_audio = dec

        cover_path = None
        if cfg.get("download_cover") and meta.get("cover_url"):
            cover_path = os.path.join(tempfile.gettempdir(), base + "_cover.jpg")
            try:
                _download_file(meta["cover_url"], cover_path,
                               headers=headers, stop_event=stop_event)
            except Exception:
                cover_path = None

        ffmpeg = find_ffmpeg()
        out_mp3 = os.path.join(out_dir, base + ".mp3")
        logger.info(f"[{platform.PLATFORM_NAME}] 转码 MP3 + 写入元数据 ...")
        meta_full = {"title": title, "artist": artist, "album": album,
                     "album_artist": artist}
        transcode_to_mp3(tmp_audio, meta_full,
                         cover_path if cfg.get("embed_meta") else None, out_mp3, ffmpeg)

        files = [out_mp3]

        if cfg.get("download_lrc"):
            try:
                lrc = platform.fetch_lyrics(song_id, auth)
                if lrc:
                    files.append(write_lrc(out_dir, base, lrc))
                    logger.info(f"[{platform.PLATFORM_NAME}] 已保存歌词")
            except Exception as e:
                logger.warning(f"[{platform.PLATFORM_NAME}] 歌词获取失败：{e}")

        return {"ok": True, "files": files, "error": ""}
    except _Cancelled:
        raise
    except Exception as e:
        return {"ok": False, "files": [], "error": str(e)}
    finally:
        for p in (tmp_audio,):
            try:
                if os.path.isfile(p):
                    os.remove(p)
            except Exception:
                pass


def download_song(url, cfg, logger, stop_event, progress_cb):
    ident = identify_url(url)
    if ident is None:
        return {"ok": False, "files": [], "error": "无法识别的链接"}
    platform, parsed = ident
    if parsed.get("kind") != "song":
        return {"ok": False, "files": [], "error": "该链接是歌单，请使用歌单下载"}

    auth = cfg.get("platform_auth", {}).get(platform.PLATFORM_KEY)
    if getattr(platform, "REQUIRES_LOGIN", True) and not platform.is_logged_in(auth):
        return {"ok": False, "files": [], "error": f"请先登录 {platform.PLATFORM_NAME}",
                "need_login": platform.PLATFORM_KEY}

    out_dir = cfg.get("output_dir") or os.path.join(os.path.expanduser("~"), "Downloads", "音乐下载")
    os.makedirs(out_dir, exist_ok=True)
    return _download_one_song(platform, parsed["id"], auth, out_dir, cfg, logger, stop_event, progress_cb)


def download_playlist(url, cfg, logger, stop_event, progress_cb):
    ident = identify_url(url)
    if ident is None:
        return {"ok": False, "files": [], "error": "无法识别的链接"}
    platform, parsed = ident
    if parsed.get("kind") != "playlist":
        return {"ok": False, "files": [], "error": "该链接是单曲，请使用单曲下载"}

    auth = cfg.get("platform_auth", {}).get(platform.PLATFORM_KEY)
    if getattr(platform, "REQUIRES_LOGIN", True) and not platform.is_logged_in(auth):
        return {"ok": False, "files": [], "error": f"请先登录 {platform.PLATFORM_NAME}",
                "need_login": platform.PLATFORM_KEY}

    logger.info(f"[{platform.PLATFORM_NAME}] 获取歌单 ...")
    title, song_ids = platform.fetch_playlist(parsed["id"], auth)
    logger.info(f"[{platform.PLATFORM_NAME}] 歌单《{title}》共 {len(song_ids)} 首")

    root_dir = cfg.get("output_dir") or os.path.join(os.path.expanduser("~"), "Downloads", "音乐下载")
    out_dir = os.path.join(root_dir, sanitize_name(title) or "歌单")
    os.makedirs(out_dir, exist_ok=True)

    ok = 0
    failed = []
    files = []
    for i, sid in enumerate(song_ids, 1):
        if stop_event.is_set():
            break
        logger.info(f"[{platform.PLATFORM_NAME}] ({i}/{len(song_ids)}) 下载 {sid} ...")
        r = _download_one_song(platform, sid, auth, out_dir, cfg, logger, stop_event, progress_cb)
        if r["ok"]:
            ok += 1
            files.extend(r["files"])
        else:
            failed.append((sid, r["error"]))
            logger.error(f"[{platform.PLATFORM_NAME}] {sid} 失败：{r['error']}")

    return {"ok": ok > 0, "files": files, "error": "",
            "summary": f"成功 {ok} / {len(song_ids)}", "failed": failed}


# ---------------------------------------------------------------------------
# GUI 壳
# ---------------------------------------------------------------------------
class MusicApp:
    def __init__(self, root):
        self.root = root
        self.root.title(f"{APP_TITLE}  v{APP_VERSION}")
        self.root.geometry("960x860")
        self.root.minsize(780, 720)

        self.msg_q = queue.Queue()
        self.logger = LogForwarder(self.msg_q)
        self.stop_flag = threading.Event()
        self.thread = None
        self.busy = False
        self.login_wins = {}  # platform_key -> Toplevel

        self.style = ttk.Style(self.root)
        try:
            self.style.theme_use("clam")
        except tk.TclError:
            pass

        cfg = _load_config()
        self.cfg = cfg
        self.theme_name = tk.StringVar(value=cfg.get("theme", "浅色"))
        self.accent_name = tk.StringVar(value=cfg.get("accent", "蓝"))
        self.accent_value = tk.StringVar(value=cfg.get("accent_value", ""))
        self.output_dir_var = tk.StringVar(value=cfg.get("output_dir", ""))
        self.download_lrc_var = tk.BooleanVar(value=cfg.get("download_lrc", True))
        self.download_cover_var = tk.BooleanVar(value=cfg.get("download_cover", True))
        self.embed_meta_var = tk.BooleanVar(value=cfg.get("embed_meta", True))
        self.ffmpeg_var = tk.StringVar()
        self.login_state_vars = {}  # platform_key -> StringVar
        self.theme_colors = {}

        self._build_ui()
        self._apply_theme()
        self._refresh_login_state()
        detected = find_ffmpeg()
        if detected:
            self.ffmpeg_var.set(detected)
        self.root.after(100, self._poll_queue)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------- UI
    def _build_ui(self):
        pad = {"padx": 10, "pady": 4}

        header = ttk.Frame(self.root)
        header.pack(fill="x", padx=16, pady=(12, 0))
        ttk.Label(header, text=APP_TITLE, style="Header.TLabel").pack(anchor="w")
        ttk.Label(header, text="粘贴音乐分享链接，下载 网易云 / QQ音乐 / 酷狗 的歌曲与歌词（自研接口）",
                  style="Sub.TLabel").pack(anchor="w")

        # 外观
        appear = ttk.Frame(self.root)
        appear.pack(fill="x", padx=16, pady=(4, 2))
        ttk.Label(appear, text="主题", style="Muted.TLabel").pack(side="left")
        self.theme_combo = ttk.Combobox(appear, textvariable=self.theme_name,
                                        state="readonly", values=list(THEMES.keys()), width=6)
        self.theme_combo.pack(side="left", padx=(3, 10))
        ttk.Label(appear, text="强调色", style="Muted.TLabel").pack(side="left")
        self.accent_combo = ttk.Combobox(appear, textvariable=self.accent_name,
                                         state="readonly",
                                         values=list(ACCENTS.keys()) + ["自定义…"], width=6)
        self.accent_combo.pack(side="left", padx=(3, 0))
        self.accent_entry = ttk.Entry(appear, textvariable=self.accent_value, width=14)
        self.accent_entry.pack(side="left", padx=(4, 0))
        self.theme_combo.bind("<<ComboboxSelected>>", self._on_appearance_change)
        self.accent_combo.bind("<<ComboboxSelected>>", self._on_appearance_change)
        self.accent_entry.bind("<Return>", self._on_custom_color)
        self.accent_entry.bind("<FocusOut>", self._on_custom_color)

        # 平台登录区
        login_frame = ttk.LabelFrame(self.root, text="平台登录（扫码）")
        login_frame.pack(fill="x", padx=16, pady=6)
        row = ttk.Frame(login_frame)
        row.pack(fill="x", padx=10, pady=6)
        for p in PLATFORMS:
            cell = ttk.Frame(row)
            cell.pack(side="left", padx=(0, 14))
            state_var = tk.StringVar(value="未登录")
            self.login_state_vars[p.PLATFORM_KEY] = state_var
            ttk.Label(cell, text=p.PLATFORM_NAME, style="Muted.TLabel").pack(anchor="w")
            ttk.Button(cell, text="登录", width=8,
                       command=lambda m=p: self._open_login(m)).pack(side="left")
            ttk.Label(cell, textvariable=state_var, width=12).pack(side="left", padx=(4, 0))
            if getattr(p, "LOGIN_NOTE", None):
                ttk.Label(cell, text=p.LOGIN_NOTE, style="Warn.TLabel").pack(anchor="w")

        # 链接输入
        link_frame = ttk.LabelFrame(self.root, text="音乐链接（单曲或歌单，可多行）")
        link_frame.pack(fill="x", padx=16, pady=6)
        self.url_text = tk.Text(link_frame, height=3, wrap="none", font=("Consolas", 10))
        self.url_text.pack(fill="x", padx=10, pady=(6, 2))

        # 下载选项
        opt_frame = ttk.LabelFrame(self.root, text="下载选项")
        opt_frame.pack(fill="x", padx=16, pady=6)

        r = ttk.Frame(opt_frame)
        r.pack(fill="x", padx=10, pady=5)
        ttk.Label(r, text="输出目录：").pack(side="left")
        default_dir = os.path.join(os.path.expanduser("~"), "Downloads", "音乐下载")
        if not self.output_dir_var.get():
            self.output_dir_var.set(default_dir)
        self.output_entry = ttk.Entry(r, textvariable=self.output_dir_var, width=58)
        self.output_entry.pack(side="left", padx=(0, 6))
        ttk.Button(r, text="浏览…", command=self._choose_dir).pack(side="left")
        self.output_entry.bind("<FocusOut>", lambda e: self._persist_settings())

        r = ttk.Frame(opt_frame)
        r.pack(fill="x", padx=10, pady=5)
        ttk.Checkbutton(r, text="下载歌词 .lrc", variable=self.download_lrc_var,
                        command=self._persist_settings).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(r, text="下载封面", variable=self.download_cover_var,
                        command=self._persist_settings).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(r, text="嵌入元数据/封面", variable=self.embed_meta_var,
                        command=self._persist_settings).pack(side="left")

        # 操作
        act = ttk.Frame(self.root)
        act.pack(fill="x", padx=16, pady=8)
        self.download_btn = ttk.Button(act, text="开始下载", command=self._start_download)
        self.download_btn.pack(side="left")
        self.stop_btn = ttk.Button(act, text="停止", command=self._stop, state="disabled")
        self.stop_btn.pack(side="left", padx=(8, 0))
        self.progress_var = tk.StringVar(value="")
        ttk.Label(act, textvariable=self.progress_var, style="Muted.TLabel").pack(side="left", padx=(16, 0))

        # 日志
        log_frame = ttk.LabelFrame(self.root, text="日志")
        log_frame.pack(fill="both", expand=True, padx=16, pady=(0, 16))
        self.log_text = scrolledtext.ScrolledText(log_frame, height=10, state="disabled",
                                                  wrap="word", font=("Consolas", 9))
        self.log_text.pack(fill="both", expand=True, padx=10, pady=(6, 10))

    def _apply_theme(self):
        theme = THEMES.get(self.theme_name.get(), THEMES["浅色"])
        self.theme_colors = theme
        acc = self.accent_name.get()
        accent = ACCENTS.get(acc, "#007AFF") if acc != "自定义…" else parse_color(self.accent_value.get())
        if not accent:
            accent = "#007AFF"

        self.root.configure(bg=theme["bg"])
        self.style.configure(".", background=theme["bg"], foreground=theme["text"],
                             fieldbackground=theme["field_bg"], bordercolor=theme["border"],
                             lightcolor=theme["bg"], darkcolor=theme["bg"])
        self.style.configure("TFrame", background=theme["bg"])
        self.style.configure("TLabel", background=theme["bg"], foreground=theme["text"])
        self.style.configure("Header.TLabel", background=theme["bg"], foreground=theme["text"],
                             font=("Segoe UI", 16, "bold"))
        self.style.configure("Sub.TLabel", background=theme["bg"], foreground=theme["secondary"],
                             font=("Segoe UI", 9))
        self.style.configure("Muted.TLabel", background=theme["bg"], foreground=theme["secondary"])
        self.style.configure("Warn.TLabel", background=theme["bg"], foreground=theme["warn"])
        self.style.configure("TLabelFrame", background=theme["bg"], foreground=theme["text"],
                             bordercolor=theme["border"])
        self.style.configure("TLabelFrame.Label", background=theme["bg"], foreground=theme["text"])
        self.style.configure("TCheckbutton", background=theme["bg"], foreground=theme["text"])
        self.style.map("TCheckbutton", background=[("active", theme["bg"])])
        self.style.configure("TButton", background=accent, foreground=contrast_fg(accent),
                             borderwidth=0, focusthickness=0, padding=(10, 4))
        self.style.map("TButton",
                       background=[("active", darken(accent, 0.9)),
                                   ("disabled", theme["surface"])],
                       foreground=[("disabled", theme["secondary"])])
        self.style.configure("TEntry", fieldbackground=theme["field_bg"], foreground=theme["text"],
                             insertcolor=theme["text"])
        self.style.configure("TCombobox", fieldbackground=theme["field_bg"], foreground=theme["text"])
        self.style.configure("Vertical.TScrollbar", background=theme["border"])

    def _on_appearance_change(self, _e=None):
        self._apply_theme()
        self._persist_settings()

    def _on_custom_color(self, _e=None):
        if self.accent_name.get() == "自定义…":
            self._apply_theme()
        self._persist_settings()

    def _choose_dir(self):
        d = filedialog.askdirectory(initialdir=self.output_dir_var.get() or os.path.expanduser("~"))
        if d:
            self.output_dir_var.set(d)
            self._persist_settings()

    def _persist_settings(self):
        cfg = _load_config()
        cfg["theme"] = self.theme_name.get()
        cfg["accent"] = self.accent_name.get()
        cfg["accent_value"] = self.accent_value.get()
        cfg["output_dir"] = self.output_dir_var.get()
        cfg["download_lrc"] = self.download_lrc_var.get()
        cfg["download_cover"] = self.download_cover_var.get()
        cfg["embed_meta"] = self.embed_meta_var.get()
        cfg["platform_auth"] = self.cfg.get("platform_auth", {})
        self.cfg = cfg
        _save_config(cfg)

    def _save_auth(self, platform_key, auth):
        cfg = _load_config()
        cfg.setdefault("platform_auth", {})[platform_key] = auth
        self.cfg = cfg
        _save_config(cfg)

    def _refresh_login_state(self):
        auth_map = self.cfg.get("platform_auth", {})
        for p in PLATFORMS:
            var = self.login_state_vars.get(p.PLATFORM_KEY)
            if var is None:
                continue
            auth = auth_map.get(p.PLATFORM_KEY)
            if p.is_logged_in(auth):
                var.set("✓ 已登录")
            elif getattr(p, "REQUIRES_LOGIN", True):
                var.set("未登录")
            else:
                var.set("免费可下")

    # ------------------------------------------------------------- 登录
    def _try_one_click_login(self, platform):
        """一键登录：读本机客户端登录态。返回 (成功, 原因)；成功时已保存并刷新。"""
        one_click = getattr(platform, "login_one_click", None)
        if one_click is None:
            return False, ""
        try:
            result = one_click()
        except Exception as e:
            result = {"error": str(e)}
        result = result or {}
        if platform.is_logged_in(result):
            self._save_auth(platform.PLATFORM_KEY, result)
            self._refresh_login_state()
            self._append_log(f"{platform.PLATFORM_NAME} 一键登录成功（已读取本机客户端登录态）")
            return True, ""
        return False, result.get("error", "未检测到登录态")

    def _do_one_click_login(self, platform, win):
        ok, reason = self._try_one_click_login(platform)
        if ok:
            if win.winfo_exists():
                win.status_var.set("登录成功")
                win.after(600, lambda: self._on_login_window_close(win))
        else:
            if win.winfo_exists():
                win.status_var.set(reason or "未检测到本机客户端登录态")

    def _do_manual_cookie(self, platform, win):
        """弹窗让用户粘贴 Cookie，验证后保存。"""
        from tkinter import simpledialog
        # 提示文案
        hint_map = {
            "netease": (
                "请从浏览器 (music.163.com 已登录状态) DevTools 复制 Cookie 字符串粘贴。\n"
                "方法：F12 → Network → 刷新页面 → 随便点一个请求 → "
                "Request Headers 里的 Cookie: 整行复制。\n"
                "Cookie 里必须包含 MUSIC_U=..."
            ),
            "qqmusic": (
                "请从浏览器 (y.qq.com 已登录状态) DevTools 复制 Cookie 字符串粘贴。\n"
                "方法：F12 → Network → 刷新页面 → 随便点一个请求 → "
                "Request Headers 里的 Cookie: 整行复制。\n"
                "Cookie 里必须包含 uin=... 和 qqmusic_key=..."
            ),
            "kugou": (
                "请从浏览器 (kugou.com 已登录状态) DevTools 复制 Cookie 字符串粘贴。"
            ),
        }
        hint = hint_map.get(platform.PLATFORM_KEY, "请粘贴 Cookie 字符串：")
        dlg = tk.Toplevel(win)
        dlg.title(f"手动输入 {platform.PLATFORM_NAME} Cookie")
        dlg.transient(win)
        dlg.grab_set()
        dlg.resizable(False, False)
        ttk.Label(dlg, text=hint, wraplength=440, justify="left").pack(
            padx=16, pady=(14, 8))
        txt = tk.Text(dlg, width=60, height=6, font=("Consolas", 9))
        txt.pack(padx=16, pady=(0, 8))
        msg_var = tk.StringVar(value="")
        ttk.Label(dlg, textvariable=msg_var, style="Warn.TLabel",
                  wraplength=440).pack(padx=16)
        btns = ttk.Frame(dlg); btns.pack(padx=16, pady=(8, 14), fill="x")

        def on_ok():
            s = txt.get("1.0", "end").strip()
            login_fn = getattr(platform, "login_cookie", None)
            auth = login_fn(s) if login_fn else None
            if not auth:
                msg_var.set("Cookie 无效或缺少必要字段，请检查后重试")
                return
            self._save_auth(platform.PLATFORM_KEY, auth)
            self._refresh_login_state()
            self._append_log(f"{platform.PLATFORM_NAME} 手动登录成功")
            if win.winfo_exists():
                win.status_var.set("登录成功")
                win.after(400, lambda: self._on_login_window_close(win))
            dlg.destroy()

        ttk.Button(btns, text="确定", command=on_ok).pack(side="right", padx=(6, 0))
        ttk.Button(btns, text="取消", command=dlg.destroy).pack(side="right")
        dlg.wait_window()

    def _open_login(self, platform):
        if platform.PLATFORM_KEY in self.login_wins:
            win = self.login_wins[platform.PLATFORM_KEY]
            if win.winfo_exists():
                win.lift()
                return

        # 一键登录：扫码回调域名已下线，优先读本机客户端登录态
        one_click_ok, one_click_reason = self._try_one_click_login(platform)
        if one_click_ok:
            return

        win = tk.Toplevel(self.root)
        win.title(f"{platform.PLATFORM_NAME} 登录")
        win.resizable(False, False)
        win.configure(bg=self.theme_colors.get("bg", "#F5F5F7"))
        self.login_wins[platform.PLATFORM_KEY] = win

        ttk.Label(win, text=f"{platform.PLATFORM_NAME} 登录",
                  style="Header.TLabel").pack(padx=20, pady=(16, 4))
        if getattr(platform, "LOGIN_NOTE", None):
            ttk.Label(win, text=platform.LOGIN_NOTE, style="Warn.TLabel",
                      wraplength=340, justify="left").pack(padx=20)

        if getattr(platform, "login_one_click", None) is not None:
            ttk.Button(win, text=f"一键登录（读取本机{platform.PLATFORM_NAME}客户端）",
                       command=lambda: self._do_one_click_login(platform, win)).pack(padx=20, pady=(8, 0))

        win.qr_label = ttk.Label(win, text="正在生成二维码…")
        win.qr_label.pack(padx=20, pady=12)
        win.status_var = tk.StringVar(value=one_click_reason or "准备中…")
        ttk.Label(win, textvariable=win.status_var, wraplength=340,
                  justify="left").pack(padx=20, pady=(0, 4))
        btn_row = ttk.Frame(win); btn_row.pack(padx=20, pady=(0, 16))
        ttk.Button(btn_row, text="刷新二维码",
                   command=lambda: self._start_login_worker(platform, win)).pack(side="left")
        ttk.Button(btn_row, text="手动输入 Cookie",
                   command=lambda: self._do_manual_cookie(platform, win)).pack(side="left", padx=(8, 0))

        win.protocol("WM_DELETE_WINDOW", lambda w=win: self._on_login_window_close(w))

        self._start_login_worker(platform, win)

    def _start_login_worker(self, platform, win):
        """（重新）发起扫码登录：停旧线程 → 生成新二维码 → 轮询。"""
        old_stop = getattr(win, "login_stop", None)
        if old_stop is not None:
            old_stop.set()
        stop = threading.Event()
        win.login_stop = stop
        if win.winfo_exists():
            win.status_var.set("正在生成二维码…")

        def worker():
            try:
                qr_bytes, session = platform.login_qr()
                if stop.is_set():
                    return
                note = session.get("note", "") if isinstance(session, dict) else ""
                self.msg_q.put(("login_qr", win, qr_bytes, note))
                auth = platform.login_poll(session, stop)
                if stop.is_set():
                    return
                if auth and auth.get("__error__") == "risk":
                    # 网易云 8821 等安全风控
                    msg = ("扫码登录被服务器安全风控拦截。"
                           "请关闭此窗口后点「手动输入 Cookie」登录："
                           "在浏览器登录 music.163.com，F12→Application→Cookies 复制 MUSIC_U 值。")
                    self.msg_q.put(("login_fail", win, msg))
                elif auth:
                    self.msg_q.put(("login_ok", win, platform.PLATFORM_KEY, auth))
                else:
                    self.msg_q.put(("login_fail", win, "二维码已过期，请点击「刷新二维码」重试"))
            except Exception as e:
                if not stop.is_set():
                    self.msg_q.put(("login_fail", win, f"登录失败：{e}"))

        threading.Thread(target=worker, daemon=True).start()

    def _on_login_window_close(self, win):
        stop = getattr(win, "login_stop", None)
        if stop is not None:
            stop.set()
        if win in self.login_wins.values():
            for k, v in list(self.login_wins.items()):
                if v is win:
                    del self.login_wins[k]
        try:
            win.destroy()
        except tk.TclError:
            pass

    # ------------------------------------------------------------- 下载
    def _build_cfg(self):
        return {
            "output_dir": self.output_dir_var.get(),
            "download_lrc": self.download_lrc_var.get(),
            "download_cover": self.download_cover_var.get(),
            "embed_meta": self.embed_meta_var.get(),
            "platform_auth": self.cfg.get("platform_auth", {}),
        }

    def _start_download(self):
        if self.busy:
            return
        raw = self.url_text.get("1.0", "end").strip()
        urls = [u for u in URL_RE.findall(raw)]
        if not urls:
            messagebox.showwarning("提示", "请先粘贴音乐分享链接")
            return
        self._persist_settings()
        self.busy = True
        self.stop_flag.clear()
        self.download_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.progress_var.set("")
        cfg = self._build_cfg()

        def worker():
            for url in urls:
                if self.stop_flag.is_set():
                    break
                self.msg_q.put(("log", f"处理链接：{url}"))
                try:
                    parsed = identify_url(url)
                    if parsed is None:
                        self.msg_q.put(("error", f"无法识别的链接：{url}"))
                        continue
                    platform, info = parsed
                    if info.get("kind") == "playlist":
                        r = download_playlist(url, cfg, self.logger, self.stop_flag,
                                              lambda d, t: self.msg_q.put(("progress", d, t)))
                    else:
                        r = download_song(url, cfg, self.logger, self.stop_flag,
                                          lambda d, t: self.msg_q.put(("progress", d, t)))
                    if r.get("need_login"):
                        self.msg_q.put(("need_login", r["need_login"]))
                        self.msg_q.put(("error", r["error"]))
                        continue
                    if r["ok"]:
                        for f in r.get("files", []):
                            self.msg_q.put(("result", f))
                        if r.get("summary"):
                            self.msg_q.put(("log", r["summary"]))
                    else:
                        self.msg_q.put(("error", r["error"]))
                except _Cancelled:
                    self.msg_q.put(("log", "已停止"))
                except Exception as e:
                    self.msg_q.put(("error", str(e)))
            self.msg_q.put(("done", None))

        self.thread = threading.Thread(target=worker, daemon=True)
        self.thread.start()

    def _stop(self):
        self.stop_flag.set()
        self._append_log("正在停止…")

    def _on_close(self):
        self.stop_flag.set()
        self.root.destroy()

    # ------------------------------------------------------------- 消息轮询
    def _poll_queue(self):
        try:
            while True:
                msg = self.msg_q.get_nowait()
                kind = msg[0]
                if kind == "log":
                    self._append_log(msg[1])
                elif kind == "progress":
                    done, total = msg[1], msg[2]
                    if total:
                        pct = done / total * 100
                        self.progress_var.set(f"下载中 {pct:.0f}%  {fmt_size(done)} / {fmt_size(total)}")
                    else:
                        self.progress_var.set(f"下载中 {fmt_size(done)}")
                elif kind == "result":
                    self._append_log(f"✓ 已保存：{msg[1]}")
                elif kind == "error":
                    self._append_log(f"[错误] {msg[1]}")
                elif kind == "need_login":
                    self._append_log(f"⚠ 需要登录平台：{msg[1]}")
                elif kind == "done":
                    self._on_done()
                elif kind == "login_qr":
                    self._show_login_qr(msg[1], msg[2], msg[3] if len(msg) > 3 else "")
                elif kind == "login_ok":
                    self._on_login_ok(msg[1], msg[2], msg[3])
                elif kind == "login_fail":
                    self._on_login_fail(msg[1], msg[2])
        except queue.Empty:
            pass
        self.root.after(100, self._poll_queue)

    def _show_login_qr(self, win, qr_bytes, note=""):
        if not win.winfo_exists():
            return
        try:
            from PIL import Image, ImageTk
            img = Image.open(io.BytesIO(qr_bytes))
            photo = ImageTk.PhotoImage(img)
            win.qr_label.configure(image=photo, text="")
            win.qr_label.image = photo
            if note:
                win.status_var.set(note)
            else:
                win.status_var.set("请用手机 App 扫码登录")
        except Exception as e:
            win.qr_label.configure(text=f"二维码显示失败：{e}")

    def _on_login_ok(self, win, platform_key, auth):
        self._save_auth(platform_key, auth)
        self._refresh_login_state()
        if win.winfo_exists():
            win.status_var.set("登录成功")
            win.after(600, lambda: self._on_login_window_close(win))

    def _on_login_fail(self, win, msg):
        if win.winfo_exists():
            win.status_var.set(msg)

    def _on_done(self):
        self.busy = False
        self.download_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        if self.progress_var.get().startswith("下载中"):
            self.progress_var.set("")

    def _append_log(self, text):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")


def main():
    root = tk.Tk()
    MusicApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
