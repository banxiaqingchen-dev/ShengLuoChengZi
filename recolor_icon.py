# -*- coding: utf-8 -*-
"""把声落成字图标的底色从绿色换成蓝色，图形元素（白色书本 / 播放三角 / 字幕线）原样保留。

做法：原图标只由两种基色构成（白 #FFFFFF 与绿 #0DA882）的线性混合，
逐像素求出白色成分占比 t，再用 t 在「白」与「目标蓝」之间重建像素，
即可完整保留抗锯齿边缘，且不动任何形状。

输入：原始绿底图标（--src）
输出：蓝底图标（--dst），逐帧保留原尺寸与像素精度
"""

import argparse
import io
import os
import struct

import numpy as np
from PIL import Image

WHITE = np.array([255.0, 255.0, 255.0])
SRC_GREEN = np.array([13.0, 168.0, 130.0])   # 原底色 #0DA882
DST_BLUE = np.array([37.0, 99.0, 235.0])     # 目标底色 #2563EB


def recolor_frame(img, dst_blue=DST_BLUE):
    """把单帧的绿色底换成蓝色底，白色图形保持不变。"""
    a = np.array(img.convert("RGBA")).astype(float)
    rgb, alpha = a[..., :3], a[..., 3:]

    d = WHITE - SRC_GREEN
    t = np.clip(((rgb - SRC_GREEN) @ d) / (d @ d), 0.0, 1.0)
    recon = SRC_GREEN + t[..., None] * d
    ok = np.linalg.norm(rgb - recon, axis=-1) <= 30.0   # 属于白绿混合链上的像素

    new_rgb = rgb.copy()
    # t=0 表示纯底色（输出目标蓝），t=1 表示纯白（保持不变）
    new_rgb[ok] = dst_blue + t[ok][:, None] * (WHITE - dst_blue)

    out = np.concatenate([new_rgb, alpha], axis=-1)
    return Image.fromarray(np.clip(out, 0, 255).astype(np.uint8), mode="RGBA")


def frames_of(path):
    """读出 ico 的每一帧及其尺寸。"""
    im = Image.open(path)
    sizes = sorted(im.info.get("sizes", []))
    if not sizes:
        sizes = [im.size]
    result = []
    for s in sizes:
        im.size = s
        result.append((s[0], im.convert("RGBA").copy()))
    return result


def write_ico(frames, out_path):
    """按帧写回 ico，每帧单独 PNG 编码，尺寸原样保留。"""
    blobs = []
    for size, img in frames:
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        blobs.append((size, buf.getvalue()))

    header = struct.pack("<HHH", 0, 1, len(blobs))
    offset = 6 + 16 * len(blobs)
    entries, data = b"", b""
    for size, blob in blobs:
        w = 0 if size >= 256 else size
        entries += struct.pack("<BBBBHHII", w, w, 0, 0, 1, 32, len(blob), offset)
        data += blob
        offset += len(blob)

    with open(out_path, "wb") as f:
        f.write(header + entries + data)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True, help="原始绿底 ico")
    ap.add_argument("--dst", required=True, help="输出蓝底 ico")
    ap.add_argument("--hex", default=None, help="目标底色，如 2563EB")
    args = ap.parse_args()

    dst_blue = DST_BLUE
    if args.hex:
        h = args.hex.lstrip("#")
        dst_blue = np.array([int(h[i:i + 2], 16) for i in (0, 2, 4)], dtype=float)

    frames = [(s, recolor_frame(img, dst_blue)) for s, img in frames_of(args.src)]
    write_ico(frames, args.dst)
    print(f"图标已生成：{args.dst}（{os.path.getsize(args.dst)} 字节，{len(frames)} 种尺寸）")


if __name__ == "__main__":
    main()
