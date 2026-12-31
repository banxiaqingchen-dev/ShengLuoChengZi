# -*- coding: utf-8 -*-
"""生成声落成字的自定义 .ico 图标文件。

输出：D:\\Whisper\\whisper.ico
设计：深紫渐变背景 + 白色 W 字母 + 音频波形装饰
"""

import math
import os

from PIL import Image, ImageDraw, ImageFont


def draw_icon(size=256):
    """绘制指定尺寸的图标图像。"""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # ── 圆角矩形背景（深紫→靛蓝渐变）──
    r = int(size * 0.18)  # 圆角半径
    margin = int(size * 0.05)
    bg_box = [margin, margin, size - margin - 1, size - margin - 1]

    # 渐变填充（从上到下）
    for y in range(bg_box[1], bg_box[3] + 1):
        ratio = (y - bg_box[1]) / max(1, bg_box[3] - bg_box[1])
        # 深紫 #6366F1 → 靛蓝 #4F46E5
        r_col = int(99 + (79 - 99) * ratio)
        g_col = int(102 + (70 - 102) * ratio)
        b_col = int(241 + (229 - 241) * ratio)
        color = (r_col, g_col, b_col, 255)
        draw.line([bg_box[0] + r, y, bg_box[2] - r, y], fill=color)

    # 四个圆角
    for cx, cy in [(bg_box[0] + r, bg_box[1] + r),
                    (bg_box[2] - r, bg_box[1] + r),
                    (bg_box[0] + r, bg_box[3] - r),
                    (bg_box[2] - r, bg_box[3] - r)]:
        draw.pieslice([cx - r, cy - r, cx + r, cy + r], **_corner_args(cx, cy, bg_box), fill=(79, 70, 229, 255))

    # ── 中央 "W" 字母 ──
    font_size = int(size * 0.48)
    try:
        font = ImageFont.truetype("arial.ttf", font_size)
    except OSError:
        font = ImageFont.load_default()

    text = "W"
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    tx = (size - tw) // 2
    ty = (size - th) // 2 - int(size * 0.04)
    draw.text((tx, ty), text, fill=(255, 255, 255, 255), font=font)

    # ── 底部音频波形装饰（5 条竖线，模拟频谱）──
    wave_y_base = int(size * 0.72)
    wave_width = int(size * 0.56)
    wave_x_start = (size - wave_width) // 2
    bar_count = 5
    gap = wave_width // (bar_count + 1)
    max_h = int(size * 0.12)
    min_h = int(size * 0.04)

    for i in range(bar_count):
        x = wave_x_start + gap * (i + 1)
        # 波形高度模拟：中间高两边低
        h = min_h + int((max_h - min_h) * (1 - abs(i - 2) / 2.2))
        y0 = wave_y_base - h
        y1 = wave_y_base
        # 半透明白色
        draw.rectangle([x - int(size * 0.012), y0, x + int(size * 0.012), y1],
                       fill=(255, 255, 255, 180))

    return img


def _corner_args(cx, cy, box):
    """根据圆心位置返回 pieslice 的起止角度参数。"""
    if cx < (box[0] + box[2]) / 2 and cy < (box[1] + box[3]) / 2:
        return {"start": 180, "end": 270}   # 左上
    elif cx > (box[0] + box[2]) / 2 and cy < (box[1] + box[3]) / 2:
        return {"start": 270, "end": 360}   # 右上
    elif cx < (box[0] + box[2]) / 2 and cy > (box[1] + box[3]) / 2:
        return {"start": 90, "end": 180}    # 左下
    else:
        return {"start": 0, "end": 90}      # 右下


def main():
    out_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "whisper.ico")
    sizes = [16, 24, 32, 48, 64, 128, 256]
    images = []
    for s in sizes:
        images.append(draw_icon(s))
    images[0].save(out_path, format="ICO", sizes=[(s, s) for s in sizes])
    file_size = os.path.getsize(out_path)
    print(f"✅ 图标已生成：{out_path}（{file_size} 字节，{len(sizes)} 种尺寸）")


if __name__ == "__main__":
    main()
