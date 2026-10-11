# -*- coding: utf-8 -*-
"""网易云音乐平台模块（旧 /api/* GET 接口，纯函数，无 GUI 依赖）。

2026-10 实测：weapi / eapi 加密接口已被网易云风控（HTTP 200 空 body），
但旧的 `/api/*` 非加密 GET 接口仍然可用，因此本模块全部走旧接口：

- 扫码登录：/api/login/qrcode/unikey → 二维码 → /api/login/qrcode/client/login
  （code 801=待扫、802=已扫待确认、800=过期、803=成功，803 时 Set-Cookie 返回 MUSIC_U）
- 歌曲详情：/api/song/detail?id={id}&ids=[{id}]
- 歌曲直链：/api/song/enhance/player/url?ids=[{id}]&br={br}（br 降级）
- 歌词：/api/song/lyric?os=pc&id={id}&lv=-1&kv=-1&tv=-1（lrc.lyric 直接可用）
- 歌单：/api/playlist/detail?id={id}（playlist.trackIds / tracks）

免费曲目（fee=0）匿名即可拿到 320k 直链；付费曲目（fee=1）需登录后的账号权益，
url 为空时返回 None（检测跳过，不绕过 VIP）。故本平台 **REQUIRES_LOGIN=False**：
未登录也能下载免费曲目，登录仅用于解锁付费曲目。
"""

import re
import json
import time
import urllib.request

PLATFORM_KEY = "netease"
PLATFORM_NAME = "网易云音乐"
REQUIRES_LOGIN = False  # 免费曲目匿名可下，登录为可选（解锁付费曲目）
LOGIN_NOTE = ("网易云 PC 网页扫码已被安全风控拦截（code 8821），即使手机确认也会失败；"
              "请点「手动输入 Cookie」从浏览器 DevTools 复制 MUSIC_U cookie。"
              "免费曲目无需登录即可下载。")

BASE = "https://music.163.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

_SONG_RE = re.compile(r"song[?/]id=(\d+)")
_PLAYLIST_RE = re.compile(r"playlist[?/]id=(\d+)")
_SONG_PATH_RE = re.compile(r"/song/(\d+)")
_PLAYLIST_PATH_RE = re.compile(r"/playlist/(\d+)")


# ---------------------------------------------------------------------------
# HTTP 工具
# ---------------------------------------------------------------------------
def _get_json(path, cookie=None):
    headers = {"User-Agent": UA, "Referer": BASE + "/"}
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(BASE + path, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
    if not raw:
        return {}
    return json.loads(raw.decode("utf-8", "replace"))


def _resolve(url):
    """跟随短链重定向，返回最终 URL（失败返回原 URL）。"""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.geturl()
    except Exception:
        return url


def _extract_musicu(set_cookies):
    """从 Set-Cookie 头列表里提取 MUSIC_U=xxx。"""
    for sc in set_cookies or []:
        for part in sc.split(";"):
            part = part.strip()
            if part.startswith("MUSIC_U="):
                return part
    return None


# ---------------------------------------------------------------------------
# 链接解析
# ---------------------------------------------------------------------------
def parse_url(url):
    if not url:
        return None
    if "music.163.com" not in url and "163cn.tv" not in url and "163.com" not in url:
        return None
    if "163cn.tv" in url:
        url = _resolve(url)
    m = _SONG_RE.search(url) or _SONG_PATH_RE.search(url)
    if m and "playlist" not in url:
        return {"kind": "song", "id": m.group(1)}
    m = _PLAYLIST_RE.search(url) or _PLAYLIST_PATH_RE.search(url)
    if m:
        return {"kind": "playlist", "id": m.group(1)}
    return None


# ---------------------------------------------------------------------------
# 登录（扫码）
# ---------------------------------------------------------------------------
def login_qr():
    """发起扫码登录，返回 (二维码PNG字节, session)。"""
    import qrcode
    import io
    import http.cookiejar

    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    # 先访问首页种引导 cookie（__csrf 等）
    try:
        opener.open(urllib.request.Request(BASE + "/", headers={"User-Agent": UA}), timeout=10).read()
    except Exception:
        pass
    # 用同一 opener 请求 unikey
    req = urllib.request.Request(BASE + "/api/login/qrcode/unikey?type=1",
                                 headers={"User-Agent": UA, "Referer": BASE + "/"})
    with opener.open(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    unikey = data.get("unikey")
    if not unikey:
        raise RuntimeError(f"网易云登录：未获取到 unikey：{data}")
    content = f"https://music.163.com/login?codekey={unikey}"
    img = qrcode.make(content)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue(), {"unikey": unikey, "_cj": cj, "_opener": opener}


def login_poll(session, stop_event):
    unikey = session["unikey"]
    cj = session.get("_cj")
    opener = session.get("_opener")
    if opener is None:
        import http.cookiejar
        cj = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    while not stop_event.is_set():
        data = {}
        try:
            req = urllib.request.Request(
                f"{BASE}/api/login/qrcode/client/login?key={unikey}&type=1",
                headers={"User-Agent": UA, "Referer": BASE + "/"})
            with opener.open(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception:
            data = {}
        code = data.get("code")
        if code == 803:
            # 803 后主动请求一次账户接口，触发所有必要的 cookie 跳转/种入
            try:
                req_acct = urllib.request.Request(
                    BASE + "/api/nuser/account/get",
                    headers={"User-Agent": UA, "Referer": BASE + "/"})
                with opener.open(req_acct, timeout=15) as resp:
                    acct = json.loads(resp.read().decode("utf-8", "replace"))
                profile = acct.get("profile") or acct.get("account") or {}
                nickname = profile.get("nickname") or profile.get("userName") or ""
            except Exception:
                nickname = ""
            # 从 jar 找 MUSIC_U
            music_u = None
            for c in cj:
                if c.name == "MUSIC_U" and c.value:
                    music_u = c.value
                    break
            if music_u:
                parts = []
                for c in cj:
                    parts.append(f"{c.name}={c.value}")
                return {"cookie": "; ".join(parts), "nickname": nickname}
            return None
        if code == 800:
            return None
        if code == 8821:
            # 网易云安全环境风控——扫码请求被服务器判定为非官方客户端，停止轮询
            # 返回特殊标记，由调用方提示用户改用手动 Cookie
            return {"__error__": "risk", "message": data.get("message") or "安全环境风控"}
        time.sleep(2)
    return None


def is_logged_in(auth):
    return bool(auth and auth.get("cookie"))


def login_cookie(cookie_str):
    """用用户从浏览器复制的 Cookie 字符串登录，返回 auth dict 或 None。"""
    cookie_str = _clean_cookie(cookie_str)
    if not cookie_str:
        return None
    # 必须包含 MUSIC_U
    if "MUSIC_U=" not in cookie_str:
        return None
    # 简单验证：请求一次账户接口
    try:
        req = urllib.request.Request(
            BASE + "/api/nuser/account/get",
            headers={"User-Agent": UA, "Referer": BASE + "/", "Cookie": cookie_str})
        with urllib.request.urlopen(req, timeout=15) as resp:
            acct = json.loads(resp.read().decode("utf-8", "replace"))
        if acct.get("code") == 200 and acct.get("profile"):
            nick = acct["profile"].get("nickname") or ""
            return {"cookie": cookie_str, "nickname": nick}
    except Exception:
        pass
    return {"cookie": cookie_str}


# ---------------------------------------------------------------------------
# 歌曲信息 / 直链 / 歌词 / 歌单
# ---------------------------------------------------------------------------
def _clean_cookie(s):
    """清洗浏览器复制过来的 Cookie 串。

    Chrome DevTools 复制 Cookie 头值时，偶尔会把下一个 HTTP 头（如
    "priority\\nu=0, i"）一起复制进来，因为 header 值里出现 \n 就是
    边界了——HTTP 头值本身不允许裸换行，所以第一个 \r/\n 之后都是污染，
    直接截断。然后按 ; 拆分，只保留形如 key=value 且 key 合法的片段。
    """
    if not s:
        return ""
    # HTTP 头值里遇到第一个换行就截断（后面都是 DevTools 复制带进来的下一个头）
    for nl in ("\r\n", "\n", "\r"):
        idx = s.find(nl)
        if idx != -1:
            s = s[:idx]
    # 再把制表符等清成空格
    s = s.replace("\t", " ").strip()
    parts = []
    for piece in s.split(";"):
        piece = piece.strip()
        if "=" in piece:
            k, v = piece.split("=", 1)
            k = k.strip()
            v = v.strip()
            # key 必须是合法 cookie 名：非空、不含空格、不以 : 开头
            if k and not k.startswith(":") and " " not in k and ", " not in v:
                parts.append(f"{k}={v}")
    return "; ".join(parts)


def _cookie(auth):
    return _clean_cookie((auth or {}).get("cookie") or "")


def fetch_song(song_id, auth):
    data = _get_json(f"/api/song/detail?id={song_id}&ids=%5B{song_id}%5D", _cookie(auth))
    songs = data.get("songs") or []
    if not songs:
        return {"title": str(song_id), "artist": "未知歌手", "album": "", "cover_url": ""}
    s = songs[0]
    artists = s.get("artists") or []
    artist = " / ".join(a.get("name") for a in artists if isinstance(a, dict) and a.get("name"))
    album = (s.get("album") or {}).get("name") or ""
    cover = (s.get("album") or {}).get("picUrl") or ""
    return {
        "title": s.get("name") or str(song_id),
        "artist": artist or "未知歌手",
        "album": album,
        "cover_url": cover,
    }


def fetch_audio(song_id, auth):
    """拿歌曲直链，br 降级。返回 (url, extra)。付费曲目无 url 时返回 (None, {})。"""
    cookie = _cookie(auth)
    brs = (999000, 320000, 192000, 128000) if cookie else (320000, 192000, 128000)
    for br in brs:
        data = _get_json(f"/api/song/enhance/player/url?ids=%5B{song_id}%5D&br={br}", cookie)
        arr = data.get("data") or []
        item = arr[0] if arr else {}
        url = item.get("url")
        if url:
            path = url.split("?")[0].lower()
            ext = ".mp3"
            for e in (".flac", ".m4a", ".mp3"):
                if e in path:
                    ext = e
                    break
            headers = {"User-Agent": UA, "Referer": BASE + "/"}
            return url, {"ext": ext, "headers": headers}
    return None, {}


def fetch_lyrics(song_id, auth):
    data = _get_json(f"/api/song/lyric?os=pc&id={song_id}&lv=-1&kv=-1&tv=-1", _cookie(auth))
    lrc = (data.get("lrc") or {}).get("lyric") or ""
    return lrc or None


def fetch_playlist(playlist_id, auth):
    data = _get_json(f"/api/playlist/detail?id={playlist_id}", _cookie(auth))
    # 旧接口 /api/playlist/detail 返回 {"result": {...}}，而 weapi 版返回 {"playlist": {...}}
    playlist = data.get("result") or data.get("playlist") or {}
    title = playlist.get("name") or "网易云歌单"
    ids = [str(t.get("id")) for t in (playlist.get("trackIds") or [])
           if isinstance(t, dict) and t.get("id")]
    if not ids:
        ids = [str(t.get("id")) for t in (playlist.get("tracks") or [])
               if isinstance(t, dict) and t.get("id")]
    return title, ids
