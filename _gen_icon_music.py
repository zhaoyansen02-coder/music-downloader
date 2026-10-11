# -*- coding: utf-8 -*-
"""生成「音乐下载工具」图标：圆角方 + 紫红→橙渐变 + 音符 + 下载箭头。"""
from PIL import Image, ImageDraw, ImageFilter

SIZE = 1024
RADIUS = 230

# 对角渐变配色（左上 → 右下）：紫红 → 橙（区别于视频下载的深蓝→青蓝、文案采集的蓝紫）
C0 = (168, 55, 174)    # #A837AE 紫红
C1 = (255, 122, 46)    # #FF7A2E 橙

# ---- 1. 对角渐变背景 ----
small = 256
grad = Image.new("RGB", (small, small))
px = grad.load()
for y in range(small):
    for x in range(small):
        t = (x + y) / (2 * (small - 1))
        r = int(C0[0] + (C1[0] - C0[0]) * t)
        g = int(C0[1] + (C1[1] - C0[1]) * t)
        b = int(C0[2] + (C1[2] - C0[2]) * t)
        px[x, y] = (r, g, b)
bg = grad.resize((SIZE, SIZE), Image.BILINEAR)

# ---- 2. 左上柔光高光 ----
glow = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
ImageDraw.Draw(glow).ellipse([-320, -420, 620, 520], fill=(255, 255, 255, 34))
glow = glow.filter(ImageFilter.GaussianBlur(160))
base = Image.alpha_composite(bg.convert("RGBA"), glow)

# ---- 3. 圆角 mask 裁剪 ----
mask = Image.new("L", (SIZE, SIZE), 0)
ImageDraw.Draw(mask).rounded_rectangle([0, 0, SIZE - 1, SIZE - 1],
                                       radius=RADIUS, fill=255)
img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
img.paste(base, (0, 0), mask)

d = ImageDraw.Draw(img)
WHITE = (255, 255, 255, 255)

# ---- 4. 八分音符（符头 + 符杆 + 符尾） ----
# 符头（椭圆）
d.ellipse([360, 560, 560, 760], fill=WHITE)
# 符杆（竖线）
d.rounded_rectangle([540, 300, 600, 660], radius=30, fill=WHITE)
# 符尾（右下方弧线，用折线近似）
d.polygon([(540, 300), (700, 340), (700, 500), (560, 460)], fill=WHITE)

# ---- 5. 下载箭头（竖线 + 向下三角尖） ----
d.rounded_rectangle([490, 800, 534, 872], radius=22, fill=WHITE)
d.polygon([(462, 856), (562, 856), (512, 920)], fill=WHITE)

# ---- 6. 保存 ----
img.save("icon_music_preview.png")
img.save("icon_music.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48),
                                  (64, 64), (128, 128), (256, 256)])
print("OK: icon_music.ico + icon_music_preview.png")
