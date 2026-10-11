# -*- coding: utf-8 -*-
"""QQ音乐平台模块（musicu.fcg sign 签名 + ptlogin 扫码，纯函数，无 GUI 依赖）。

2026-10 实测（参照开源实现 luren-dc/QQMusicApi 并真机验证关键环节）：

- sign 签名：sign = "zzc" + MD5("CJBPACrRuNy7" + 紧凑 JSON body)，加在 musicu.fcg body 顶层。
- 扫码登录：GET ssl.ptlogin2.qq.com/ptqrshow 拿二维码 PNG + qrsig cookie
  → hash33(qrsig) 得 ptqrtoken → 轮询 ptqrlogin（ptuiCB 状态码
  66=待扫、67=已扫待确认、65=过期、0=成功）
  → 成功后 check_sig 拿 p_skey → graph.qq.com/authorize 拿 code
  → musicu.fcg QQConnectLogin/QQLogin 换 musicid + musickey。
- 歌曲元数据：c.y.qq.com fcg_play_single_song.fcg
- 歌曲直链：musicu.fcg vkey.GetVkeyServer/CgiGetVkey，filename 前缀 M800=320k、M500=128k，
  取 midurlinfo[0].purl 拼 sip[0] CDN。
- 歌词：c.y.qq.com fcg_query_lyric_new.fcg?nobase64=1 直接返回明文 LRC（无需 QRC 3DES 解密）。
- 歌单：c.y.qq.com fcg_v8_playlist_cp.fcg?newsong=1 取 data.cdlist[0].songlist[].mid。

免费曲目匿名即可拿到完整 320k 直链；付费曲目需登录后的账号权益，purl 为空时返回 None
（检测跳过，不绕过 VIP）。故 REQUIRES_LOGIN=False：未登录也能下载免费曲目，
登录仅用于解锁付费曲目。

⚠ 登录成功后的 check_sig/authorize/QQLogin 链路参数严格照开源实现，需手机 QQ 真机扫码终验。
"""

import re
import json
import time
import random
import hashlib
import urllib.request
import urllib.parse

PLATFORM_KEY = "qqmusic"
PLATFORM_NAME = "QQ音乐"
REQUIRES_LOGIN = False  # 免费曲目匿名可下，登录为可选（解锁付费曲目）
LOGIN_NOTE = ("用「手机 QQ」扫码；若扫码无效，可点「手动输入 Cookie」"
              "从浏览器 DevTools 复制 uin + qqmusic_key。免费曲目无需登录即可下载。")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

APPID = "716027609"
DAID = "383"
PT_3RD_AID = "100497308"
SIGN_KEY = "CJBPACrRuNy7"

_SONG_DETAIL_RE = re.compile(r"songDetail/([0-9A-Za-z]+)")
_PLAYLIST_RE = re.compile(r"playlist/(\d+)")
_DISSTID_RE = re.compile(r"[?&]disstid=(\d+)")
_MID_RE = re.compile(r"[?&]mid=([0-9A-Za-z]+)")
_SONGMID_RE = re.compile(r"[?&]songmid=([0-9A-Za-z]+)")
_SONGID_RE = re.compile(r"[?&]songid=(\d+)")
_SHORT_LINK_RE = re.compile(r"https?://[a-z0-9]*y\.qq\.com/[^?]*\?__=")  # c6.y.qq.com 等短链
_PTUI_RE = re.compile(r"ptuiCB\((.*?)\)")
_PTUI_ARGS_RE = re.compile(r"'((?:\\.|[^']*))'")
_SIGX_RE = re.compile(r"(?:\?|&)ptsigx=(.+?)(?:&|$)")
_UIN_RE = re.compile(r"(?:\?|&)uin=(.+?)(?:&|$)")
_CODE_RE = re.compile(r"(?:\?|&)code=(.+?)(?:&|$)")


def _songid_to_mid(songid):
    """数字 songid → 字母数字 songmid。失败返回 None。"""
    try:
        sid = int(songid)
    except (TypeError, ValueError):
        return None
    try:
        r0 = _musicu({
            "module": "music.pf_song_detail_svr",
            "method": "get_song_detail_yqq",
            "param": {"song_mid": "", "song_id": sid},
        })
        track = ((r0.get("data") or {}).get("track_info") or {})
        mid = track.get("mid")
        if mid and re.match(r"^[0-9A-Za-z]+$", mid):
            return mid
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------
def hash33(s, h=0):
    """QQ hash33：h = (h<<5)+h+ord(c)，最后 & 0x7fffffff。"""
    for ch in s:
        h = (h << 5) + h + ord(ch)
    return 2147483647 & h


def _read(url, cookie=None, referer=None, data=None, follow=True):
    """发请求，返回 (status, headers, body_bytes)。follow=False 时不跟随 302（抛 HTTPError）。"""
    headers = {"User-Agent": UA}
    if cookie:
        headers["Cookie"] = cookie
    if referer:
        headers["Referer"] = referer
    if follow:
        opener = urllib.request.build_opener()
    else:
        class _StopRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(_StopRedirect)
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with opener.open(req, timeout=30) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as e:
        # 不跟随模式下 302/301 也走这里，headers 带 Location / Set-Cookie
        return e.code, e.headers, e.read() if follow else b""


def _resolve(url, referer=None):
    """跟随短链重定向，返回最终 URL（失败返回原 URL）。"""
    try:
        headers = {"User-Agent": UA}
        if referer:
            headers["Referer"] = referer
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.geturl()
    except Exception:
        return url


def _clean_cookie(s):
    """清洗浏览器复制过来的 Cookie 串。

    Chrome DevTools 复制 Cookie 头值时，偶尔会把下一个 HTTP 头（如
    "priority\\nu=0, i"）一起复制进来。HTTP 头值本身不允许裸换行，
    所以第一个 \\r/\\n 之后都是污染，直接截断；然后按 ; 拆分，只保留
    形如 key=value 且 key 合法的片段。
    """
    if not s:
        return ""
    for nl in ("\r\n", "\n", "\r"):
        idx = s.find(nl)
        if idx != -1:
            s = s[:idx]
    s = s.replace("\t", " ").strip()
    parts = []
    for piece in s.split(";"):
        piece = piece.strip()
        if "=" in piece:
            k, v = piece.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k and not k.startswith(":") and " " not in k and ", " not in v:
                parts.append(f"{k}={v}")
    return "; ".join(parts)


def _set_cookies(headers):
    """从 Set-Cookie 头解析 {name: value}。

    同名 cookie 多次出现时，保留最后一个非空值（ptlogin 在同一响应里
    会先给 p_skey 真实值，再发一个 p_skey=;Expires=过去时间 来清掉其他
    域的旧值，必须跳过空值覆盖）。
    """
    jar = {}
    for sc in headers.get_all("Set-Cookie") or []:
        nv = sc.split(";", 1)[0]
        if "=" in nv:
            k, v = nv.split("=", 1)
            k = k.strip()
            v = v.strip()
            # 已有值且新值为空（清除 cookie）：不要覆盖
            if jar.get(k) and not v:
                continue
            # 已有值且是不同域的非空值：保留新值（实际 Set-Cookie 按顺序，后发的是最终要设置的）
            jar[k] = v
    return jar


def _cookie_header(jar):
    return "; ".join(f"{k}={v}" for k, v in jar.items())


# ---------------------------------------------------------------------------
# musicu.fcg
# ---------------------------------------------------------------------------
def _musicu(req_0, auth=None, comm=None):
    """POST musicu.fcg，返回 req_0 对应的 JSON dict。

    可通过 comm 参数覆盖默认 comm；若 comm 为 None 则用 Android 客户端模板
    （ct=11, cv=20090008）。vkey 等公开接口不需要 sign，匿名即可。
    """
    import time as _t
    if comm is None:
        guid = "%032x" % random.getrandbits(128)
        qimei36 = "%036x" % random.getrandbits(144)
        musicid = str((auth or {}).get("musicid") or "0")
        musickey = ((auth or {}).get("musickey") or "")
        comm = {
            "ct": "11", "cv": "20090008", "v": "20090008",
            "chid": "10003505",
            "tmeAppID": "qqmusic",
            "tmeLoginType": "2",
            "authst": musickey,
            "qq": musicid,
            "traceid": f"10002_{musicid}_{int(_t.time())}",
            "QIMEI36": qimei36,
            "OpenUDID": guid,
            "udid": guid,
            "format": "json",
            "inCharset": "utf-8",
            "outCharset": "utf-8",
        }
    body_obj = {"comm": comm, "req_0": req_0}
    body = json.dumps(body_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    st, hdr, raw = _read("https://u.y.qq.com/cgi-bin/musicu.fcg",
                         referer="https://y.qq.com/", data=body)
    if not raw:
        return {}
    return (json.loads(raw.decode("utf-8", "replace")).get("req_0") or {})


def _get_cdn_sip(auth=None):
    """取当前可用的 CDN sip 列表（音频分发地址）。失败返回兜底常量。"""
    try:
        guid = "%032x" % random.getrandbits(128)
        r0 = _musicu({
            "module": "music.audioCdnDispatch.cdnDispatch",
            "method": "GetCdnDispatch",
            "param": {"guid": guid, "uid": "0", "use_new_domain": 1, "use_ipv6": 1},
        }, auth=auth)
        sip = ((r0.get("data") or {}).get("sip")) or []
        if sip:
            return sip
    except Exception:
        pass
    return ["https://isure.stream.qqmusic.qq.com/",
            "https://dl.stream.qqmusic.qq.com/"]


# ---------------------------------------------------------------------------
# 链接解析
# ---------------------------------------------------------------------------
def parse_url(url):
    if not url:
        return None
    if "qq.com" not in url:
        return None
    # 所有 c6.y.qq.com / fcgi-bin/u 短链一律先跟随 HTTP 302
    # （JS 里的二次跳转不跟，但 songid= 参数已能拿到）
    needs_resolve = (
        "c6.y.qq.com" in url or
        "fcgi-bin/u" in url or
        "/u?__" in url or
        _SHORT_LINK_RE.search(url) is not None
    )
    if needs_resolve:
        url = _resolve(url, referer="https://y.qq.com/")

    # 歌单：playlist/{id} 或 ?disstid=xxx（必须先于歌曲匹配，避免 playlist 里有 songid 误匹配）
    m = _PLAYLIST_RE.search(url) or _DISSTID_RE.search(url)
    if m:
        return {"kind": "playlist", "id": m.group(1)}

    # 歌曲：songDetail/{xxx} — xxx 可能是字母数字 songmid，也可能是纯数字 songid
    m = _SONG_DETAIL_RE.search(url)
    if m:
        val = m.group(1)
        if val.isdigit():
            return {"kind": "song", "id": val, "id_type": "songid"}
        return {"kind": "song", "id": val, "id_type": "songmid"}
    # 歌曲：?songmid=xxx 或 ?mid=xxx（i.y.qq.com 旧版播放页）
    m = _SONGMID_RE.search(url) or _MID_RE.search(url)
    if m and ("song" in url.lower() or "playsong" in url.lower() or "detail" in url.lower()):
        return {"kind": "song", "id": m.group(1), "id_type": "songmid"}
    # 歌曲：?songid=xxx（短链 302 到 i.y.qq.com 的 playsong 页）
    m = _SONGID_RE.search(url)
    if m:
        return {"kind": "song", "id": m.group(1), "id_type": "songid"}
    return None


def _resolve_songid(parsed):
    """如果 parsed 是 songid 类型，转换为 songmid；否则原样返回。"""
    if not parsed or parsed.get("kind") != "song":
        return parsed
    id_type = parsed.get("id_type") or "songmid"
    if id_type == "songid":
        mid = _songid_to_mid(parsed["id"])
        if mid:
            return {"kind": "song", "id": mid, "id_type": "songmid"}
        return None
    return parsed


# ---------------------------------------------------------------------------
# 登录（ptlogin 扫码）
# ---------------------------------------------------------------------------
def login_qr():
    """发起扫码登录，返回 (二维码PNG字节, session)。"""
    t = random.random()
    url = (f"https://ssl.ptlogin2.qq.com/ptqrshow?appid={APPID}&e=2&l=M&s=3&d=72"
           f"&v=4&t={t}&daid={DAID}&pt_3rd_aid={PT_3RD_AID}")
    # 用 cookieJar 接住 qrsig
    cj = __import__("http.cookiejar", fromlist=["CookieJar"]).CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    with opener.open(urllib.request.Request(
            url, headers={"User-Agent": UA,
                          "Referer": "https://xui.ptlogin2.qq.com/"}), timeout=20) as resp:
        png = resp.read()
    qrsig = None
    for c in cj:
        if c.name == "qrsig":
            qrsig = c.value
    if not qrsig:
        raise RuntimeError("QQ音乐登录：未获取到 qrsig")
    return png, {"qrsig": qrsig}


def _parse_ptui(text):
    m = _PTUI_RE.search(text)
    if not m:
        return None
    return _PTUI_ARGS_RE.findall(m.group(1))


def _authorize_qq(jump_url):
    """ptqrlogin 成功后，用 jump_url 里的 uin/sigx 完成 check_sig→authorize→QQLogin。"""
    uin_m = _UIN_RE.search(jump_url)
    sigx_m = _SIGX_RE.search(jump_url)
    if not uin_m or not sigx_m:
        return None
    uin, sigx = uin_m.group(1), sigx_m.group(1)

    # 1) check_sig（不跟随 302，从 Set-Cookie 取 p_skey 等）
    s_url = "https://graph.qq.com/oauth2.0/login_jump"
    cs_params = {
        "uin": uin, "pttype": "1", "service": "ptqrlogin", "nodirect": "0",
        "ptsigx": sigx, "s_url": s_url, "ptlang": "2052", "ptredirect": "100",
        "aid": APPID, "daid": DAID, "j_later": "0", "low_login_hour": "0",
        "regmaster": "0", "pt_login_type": "3", "pt_aid": "0", "pt_aaid": "16",
        "pt_light": "0", "pt_3rd_aid": PT_3RD_AID,
    }
    cs_url = "https://ssl.ptlogin2.graph.qq.com/check_sig?" + urllib.parse.urlencode(cs_params)
    code_cs, hdr_cs, _ = _read(cs_url, referer="https://xui.ptlogin2.qq.com/", follow=False)
    cookies = _set_cookies(hdr_cs)
    p_skey = cookies.get("p_skey")
    if not p_skey:
        return None

    # 2) graph.qq.com/authorize（POST，不跟随，从 302 Location 取 code）
    redirect_uri = ("https://y.qq.com/portal/wx_redirect.html?login_type=1"
                    "&surl=https://y.qq.com/")
    auth_form = {
        "response_type": "code", "client_id": PT_3RD_AID,
        "redirect_uri": redirect_uri, "scope": "get_user_info,get_app_friends",
        "state": "state", "switch": "", "from_ptlogin": "1", "src": "1",
        "update_auth": "1", "openapi": "1010_1030",
        "g_tk": str(hash33(p_skey, 5381)),
        "auth_time": str(int(time.time() * 1000)),
        "ui": "%032x" % random.getrandbits(128),
    }
    auth_body = urllib.parse.urlencode(auth_form).encode("utf-8")
    code_a, hdr_a, _ = _read(
        "https://graph.qq.com/oauth2.0/authorize",
        cookie=_cookie_header(cookies), referer="https://graph.qq.com/",
        data=auth_body, follow=False)
    location = (hdr_a.get("Location") if hdr_a else "") or ""
    code_m = _CODE_RE.search(location)
    if not code_m:
        return None
    code = code_m.group(1)

    # 3) QQLogin 换 musicid + musickey
    r0 = _musicu(
        {"module": "QQConnectLogin.LoginServer", "method": "QQLogin",
         "param": {"code": code}},
        comm={"ct": "11", "cv": "20090008", "v": "20090008",
              "tmeAppID": "qqmusic", "tmeLoginType": "2",
              "format": "json", "inCharset": "utf-8", "outCharset": "utf-8"})
    data = r0.get("data") or {}
    # QQ 登录链路字段名可能是 musicid/musickey，也可能是 uin/musicKey/qqmusic_key
    musicid = (data.get("musicid") or data.get("uin") or data.get("musicId")
               or data.get("musicUin") or data.get("userId"))
    musickey = (data.get("musickey") or data.get("musicKey") or data.get("musickeyNew")
                or data.get("qqmusic_key") or data.get("key") or data.get("token"))
    if not musicid or not musickey:
        return None
    try:
        musicid = int(musicid)
    except (TypeError, ValueError):
        pass
    return {"musicid": musicid, "musickey": musickey}


def login_poll(session, stop_event):
    qrsig = session["qrsig"]
    token = hash33(qrsig)
    while not stop_event.is_set():
        u1 = urllib.parse.quote("https://graph.qq.com/oauth2.0/login_jump", safe="")
        url = ("https://ssl.ptlogin2.qq.com/ptqrlogin?u1=%s&ptqrtoken=%d&ptredirect=0"
               "&h=1&t=1&g=1&from_ui=1&ptlang=2052&action=0-0-%.3f&js_ver=20102616"
               "&js_type=1&pt_uistyle=40&aid=%s&daid=%s&pt_3rd_aid=%s&has_onekey=1"
               ) % (u1, token, time.time() * 1000, APPID, DAID, PT_3RD_AID)
        args = None
        try:
            _, _, raw = _read(url, cookie=f"qrsig={qrsig}",
                              referer="https://xui.ptlogin2.qq.com/")
            args = _parse_ptui(raw.decode("utf-8", "replace"))
        except Exception:
            args = None
        if args:
            status = args[0]
            if status == "0":  # 成功
                return _authorize_qq(args[2])
            if status == "65":  # 二维码失效
                return None
        time.sleep(2)
    return None


def is_logged_in(auth):
    return bool(auth and auth.get("musicid") and auth.get("musickey"))


def login_cookie(cookie_str):
    """QQ音乐：从 cookie 字符串里提取 uin + qqmusic_key（musickey），返回 auth 或 None。

    QQ音乐登录态核心两个 cookie：uin=xxx 和 qqmusic_key=xxx（或 qm_keyst=）。
    也支持 musicid + musickey 直接填写（用 = 和 ; 分隔）。
    """
    s = _clean_cookie(cookie_str)
    if not s:
        return None
    # 解析 key=value; key=value 形式
    jar = {}
    for part in s.split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            jar[k.strip()] = v.strip()
    uin = jar.get("uin") or jar.get("qqmusic_uin")
    musickey = jar.get("qqmusic_key") or jar.get("qm_keyst") or jar.get("musickey")
    if uin and musickey:
        # uin 可能以 o0/0o 开头（QQ 号的旧前缀），去掉非数字
        uin_digits = "".join(c for c in str(uin) if c.isdigit())
        try:
            uin_int = int(uin_digits) if uin_digits else 0
        except ValueError:
            uin_int = 0
        return {"musicid": uin_int, "musickey": musickey}
    # 也支持 musicid=xxx; musickey=xxx 格式
    if jar.get("musicid") and jar.get("musickey"):
        try:
            return {"musicid": int(jar["musicid"]), "musickey": jar["musickey"]}
        except ValueError:
            return None
    return None


# ---------------------------------------------------------------------------
# 歌曲信息 / 直链 / 歌词 / 歌单
# ---------------------------------------------------------------------------
def _ensure_songmid(song_id_or_mid):
    """把输入统一为字母数字 songmid：纯数字当作 songid 查询转换，否则直接返回。"""
    s = str(song_id_or_mid or "").strip()
    if not s:
        return None
    if s.isdigit():
        return _songid_to_mid(s)
    return s


def fetch_song(song_id_or_mid, auth):
    songmid = _ensure_songmid(song_id_or_mid)
    if not songmid:
        return {"title": str(song_id_or_mid), "artist": "未知歌手", "album": "", "cover_url": ""}
    # 优先用 pf_song_detail_svr（同时支持 songid→mid 查到的完整元数据）
    try:
        r0 = _musicu({
            "module": "music.pf_song_detail_svr",
            "method": "get_song_detail_yqq",
            "param": {"song_mid": songmid},
        })
        track = ((r0.get("data") or {}).get("track_info") or {})
        if track and track.get("name"):
            singers = track.get("singer") or []
            artist = " / ".join(x.get("name") for x in singers
                                if isinstance(x, dict) and x.get("name"))
            album_obj = track.get("album") or {}
            album = album_obj.get("name") or ""
            albummid = album_obj.get("mid") or ""
            cover_url = ("https://y.qq.com/music/photo_new/T002R300x300M000%s.jpg"
                         % albummid) if albummid else ""
            return {
                "title": track.get("name") or songmid,
                "artist": artist or "未知歌手",
                "album": album,
                "cover_url": cover_url,
            }
    except Exception:
        pass
    # 回退：fcg_play_single_song.fcg
    url = ("https://c.y.qq.com/v8/fcg-bin/fcg_play_single_song.fcg?songmid=%s"
           "&format=json&platform=yqq") % songmid
    _, _, raw = _read(url, referer="https://y.qq.com/")
    try:
        arr = json.loads(raw.decode("utf-8", "replace")).get("data") or []
    except Exception:
        arr = []
    if not arr:
        return {"title": songmid, "artist": "未知歌手", "album": "", "cover_url": ""}
    s = arr[0]
    singers = s.get("singer") or []
    artist = " / ".join(x.get("name") for x in singers
                        if isinstance(x, dict) and x.get("name"))
    album_obj = s.get("album") or {}
    album = album_obj.get("name") or ""
    albummid = album_obj.get("mid") or ""
    cover_url = ("https://y.qq.com/music/photo_new/T002R300x300M000%s.jpg"
                 % albummid) if albummid else ""
    return {
        "title": s.get("name") or songmid,
        "artist": artist or "未知歌手",
        "album": album,
        "cover_url": cover_url,
    }


def fetch_audio(song_id_or_mid, auth):
    """拿歌曲直链，M800(320k)→M500(128k) 降级。purl 为空（付费/版权）返回 (None, {})。"""
    songmid = _ensure_songmid(song_id_or_mid)
    if not songmid:
        return None, {}
    guid = "%032x" % random.getrandbits(128)
    login_uin = str((auth or {}).get("musicid") or "0")
    # 先取 CDN 分发列表（比 vkey 返回的 sip 更新、更全）
    sip = _get_cdn_sip(auth)
    for prefix in ("M800", "M500"):
        # 无 media_mid 时文件名格式：前缀 + mid + mid + .mp3
        filename = "%s%s%s.mp3" % (prefix, songmid, songmid)
        r0 = _musicu({
            "module": "music.vkey.GetVkey",
            "method": "UrlGetVkey",
            "param": {
                "uin": login_uin,
                "filename": [filename],
                "guid": guid,
                "songmid": [songmid],
                "songtype": [0],
                "ctx": 0,
            }}, auth=auth)
        data = r0.get("data") or {}
        info = (data.get("midurlinfo") or [{}])[0]
        purl = info.get("purl") or ""
        result_code = info.get("result")
        if not purl or result_code != 0:
            continue
        # 依次尝试每个 CDN 节点，http/https 都试
        for host in sip + (data.get("sip") or []):
            host = host.rstrip("/")
            for scheme in ("https", "http"):
                if host.startswith("http://") or host.startswith("https://"):
                    full = host + "/" + purl
                    # 按 host 自带协议
                else:
                    full = "%s://%s/%s" % (scheme, host, purl)
                try:
                    headers = {"User-Agent": UA, "Referer": "https://y.qq.com/",
                               "Range": "bytes=0-1023"}
                    req = urllib.request.Request(full, headers=headers)
                    with urllib.request.urlopen(req, timeout=12) as resp:
                        if resp.status in (200, 206):
                            return full, {"ext": ".mp3", "headers": {
                                "User-Agent": UA, "Referer": "https://y.qq.com/"}}
                except Exception:
                    continue
    return None, {}


def fetch_lyrics(song_id_or_mid, auth):
    songmid = _ensure_songmid(song_id_or_mid)
    if not songmid:
        return None
    url = ("https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg?songmid=%s"
           "&format=json&nobase64=1&g_tk=5381") % songmid
    _, _, raw = _read(url, referer="https://y.qq.com/")
    try:
        d = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return None
    if d.get("retcode") not in (0, None):
        return None
    lrc = d.get("lyric") or ""
    return lrc or None


def fetch_playlist(playlist_id, auth):
    url = ("https://c.y.qq.com/v8/fcg-bin/fcg_v8_playlist_cp.fcg?id=%s"
           "&format=json&platform=yqq&newsong=1&inCharset=utf8&outCharset=utf-8"
           ) % playlist_id
    _, _, raw = _read(url, referer="https://y.qq.com/")
    try:
        d = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return "QQ音乐歌单", []
    cd = ((d.get("data") or {}).get("cdlist") or [{}])[0]
    title = cd.get("dissname") or "QQ音乐歌单"
    mids = [s.get("mid") for s in (cd.get("songlist") or [])
            if isinstance(s, dict) and s.get("mid")]
    return title, mids
