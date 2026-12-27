# -*- coding: utf-8 -*-
"""把 PNG 图标做成多尺寸 ICO，四角白色区域抠成透明"""
from PIL import Image, ImageDraw

SRC = "图标_原图.png"
OUT = "报文解析上位机.ico"

img = Image.open(SRC).convert("RGBA")
w, h = img.size
print("原图:", img.size)

# 从四个角把连通的白底刷成透明，圆角外的白就去掉了；图内部的白线不受影响
for xy in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
    ImageDraw.floodfill(img, xy, (255, 255, 255, 0), thresh=45)

# 统一裁成正方形并按最大边长缩放
side = min(w, h)
img = img.crop(((w - side) // 2, (h - side) // 2, (w + side) // 2, (h + side) // 2))
base = img.resize((256, 256), Image.LANCZOS)
base.save(OUT, format="ICO", sizes=[(256, 256), (128, 128), (64, 64), (48, 48),
                                    (32, 32), (24, 24), (16, 16)])
print("已生成:", OUT)
for s in (32, 48, 64):
    base.resize((s, s), Image.LANCZOS).save("图标预览_%d.png" % s)
base.resize((256, 256), Image.LANCZOS).save("图标预览_256.png")
print("预览图已导出")
