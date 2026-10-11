# 音乐下载工具

自研接口的国内音乐下载工具，支持 **网易云音乐 / QQ音乐 / 酷狗音乐** 三大平台的分享链接下载。**完全不依赖 yt-dlp**，各平台均走自研 HTTP 接口（各平台逆向接口 + 加密/签名 + 歌词解密），最终打包为单个 exe。

> ⚠ 本工具**不提供任何 VIP / 版权绕过能力**：能下载什么取决于你扫码登录账号的权益，VIP/受限曲目会被检测并跳过。

## 功能

- 单曲 + 歌单批量下载
- 歌词 `.lrc`
- 封面下载 + 元数据嵌入（标题 / 歌手 / 专辑 / 封面）
- 输出统一转 **320k MP3**（ffmpeg）

## 平台状态

| 平台 | 状态 | 说明 |
|------|------|------|
| 酷狗音乐 | ✅ 已实现 | 元数据/歌词已验证；直链需本机（云服务器触发验证码）|
| 网易云音乐 | ✅ 已实现 | 免费曲目匿名可下 320k；登录可下付费曲目 |
| QQ音乐 | ✅ 已实现 | 免费曲目匿名可下 320k；登录可下付费曲目 |

> 酷狗音乐扫码需用 **「酷狗概念版」App**，普通酷狗 App 扫不了。

## 运行

```powershell
$py = "C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"
& $py music_downloader.py            # 源码运行
```

打包：

```powershell
& $py -m PyInstaller --noconfirm --clean "音乐下载工具.spec"
```

## 目录结构

```
music_downloader.py     # 主 GUI 壳 + 统一编排器 + 通用工具
platform_kugou.py       # 酷狗：扫码登录 + privilege_lite + v5/url + LRC
platform_netease.py     # 网易云：旧 /api/* 接口 + 扫码登录 + 直链降级 + LRC
platform_qqmusic.py     # QQ音乐：musicu sign 签名 + ptlogin 扫码 + vkey 直链 + LRC
bin/                    # ffmpeg.exe + ffprobe.exe（手动放置，gitignore）
```

## 依赖

`pycryptodome`（AES/DES3/RSA）、`qrcode`（二维码生成）、`Pillow`（图片显示）。HTTP 一律用标准库 `urllib`，零第三方请求库。
