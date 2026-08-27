#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
视频转精灵表（Video → Sprite Sheet）批处理脚本
================================================
四阶段流水线：抽帧 → 去背景 → 清洗与裁剪 → 拼接精灵表。

依赖：opencv-python、Pillow、numpy（见 requirements.txt，pip install -r requirements.txt）

使用示例：
  # 1) 默认参数：白底去背，每 2 帧抽 1 帧，8 列拼表
  python sprite_sheet.py ./animation.mp4

  # 2) 每 0.5 秒抽 1 帧，指定去背容差，只处理前 10 秒
  python sprite_sheet.py ./animation.mp4 -o ./out --mode second --interval 0.5 \
      --start 0 --end 10 --bg-color 255,255,255 --tolerance 25

  # 3) 指定画布尺寸与网格布局
  python sprite_sheet.py ./animation.mp4 -o ./out --canvas-w 128 --canvas-h 128 \
      --cols 10 --gap 2 --margin 4

输出：
  - 输出目录/sprite_sheet.png  （透明 PNG 精灵表）
  - 输出目录/frames/*.png      （尺寸统一的 RGBA 序列帧，--no-keep-frames 关闭）
  - 输出目录/run.log           （完整运行日志）
"""

import argparse
import logging
import math
import os
import sys
import time

# 修复 Windows 终端中文乱码：Python 3.7+ 支持 UTF-8 模式，
# 启动早于任何日志输出，保证控制台与文件均以 UTF-8 输出
if sys.platform == 'win32' and not sys.flags.utf8_mode:
    os.environ.setdefault('PYTHONUTF8', '1')
    # 显式重绑标准流，避免重定向到管道时回退到 GBK 编码
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except (AttributeError, ValueError):
        pass

import cv2
import numpy as np
from PIL import Image

logger = logging.getLogger('sprite_sheet')


def parse_args(argv=None):
    """解析命令行参数，返回 Namespace。

    所有参数均有合理默认值；--interval 的默认值随 --mode 不同而不同，
    故此处先用 None 占位，在 validate_args 中按模式补齐。
    """
    parser = argparse.ArgumentParser(
        description='视频转精灵表批处理脚本：抽帧 → 去背景 → 清洗裁剪 → 拼接精灵表',
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    parser.add_argument('video', help='输入视频文件路径')
    parser.add_argument('-o', '--output', default='./sprite_sheet_output',
                        help='输出目录（不存在则自动创建）')
    parser.add_argument('--mode', choices=['frame', 'second'], default='frame',
                        help='抽帧间隔模式：frame=按帧数，second=按秒数')
    parser.add_argument('--interval', type=float, default=None,
                        help='抽帧间隔。frame 模式为「每 N 帧取 1 帧」，second 模式为「每 N 秒取 1 帧」。'
                             '默认：frame=2，second=0.1')
    parser.add_argument('--start', type=float, default=0.0,
                        help='开始抽帧时间（秒）')
    parser.add_argument('--end', type=float, default=None,
                        help='结束抽帧时间（秒），默认视频总时长')
    parser.add_argument('--fps', type=float, default=0,
                        help='手动覆盖视频帧率（0=自动读取元数据）；视频元数据缺失或异常时建议指定')
    parser.add_argument('--bg-color', default='255,255,255',
                        help='背景色 RGB，格式 "R,G,B"')
    parser.add_argument('--tolerance', type=int, default=30,
                        help='背景判定容差（0-441，RGB 欧氏距离），建议 10-50')
    parser.add_argument('--feather', type=int, default=0,
                        help='边缘羽化宽度（像素），0=硬边无羽化')
    parser.add_argument('--alpha-cut', type=int, default=40,
                        help='透明度截断阈值（0-255）：处理后 alpha 低于该值的像素强制置 0，清除半透明残留')
    parser.add_argument('--top-n', type=int, default=1,
                        help='保留面积最大的前 N 个连通域作为主体，其余丢弃')
    parser.add_argument('--min-area', type=int, default=200,
                        help='连通域面积小于该值视为噪点/水印，直接丢弃')
    parser.add_argument('--canvas-w', type=int, default=0,
                        help='画布宽度（0=自动取所有帧主体边界框的最大宽度）')
    parser.add_argument('--canvas-h', type=int, default=0,
                        help='画布高度（0=自动取所有帧主体边界框的最大高度）')
    parser.add_argument('--cols', type=int, default=8,
                        help='精灵表网格列数')
    parser.add_argument('--gap', type=int, default=2,
                        help='帧间距（像素）')
    parser.add_argument('--margin', type=int, default=4,
                        help='精灵表外边距（像素）')
    # 参数合法性校验（放在 add_argument 之后、parse_args 之前，
    # 使报错信息由本模块统一给出，而非各参数重复声明）
    _ = argparse.ArgumentParser(add_help=False)
    _.add_argument('--tolerance', type=int, choices=range(0, 442), metavar='0-441')
    _.add_argument('--alpha-cut', type=int, choices=range(0, 256), metavar='0-255')
    _ = None
    parser.add_argument('--keep-frames', dest='keep_frames', action='store_true', default=True,
                        help='是否保留处理后的中间序列帧（存于 输出目录/frames/）')
    parser.add_argument('--no-keep-frames', dest='keep_frames', action='store_false',
                        help='不保留中间序列帧')
    return parser.parse_args(argv)


def validate_args(args):
    """校验参数合法性；非法输入（负数间隔、越界时间、非法背景色等）给出清晰报错后退出。"""
    errors = []

    def check(cond, msg):
        if not cond:
            errors.append(msg)

    # 解析背景色 "R,G,B"
    try:
        parts = [int(p.strip()) for p in args.bg_color.split(',')]
        if len(parts) != 3 or not all(0 <= v <= 255 for v in parts):
            raise ValueError
        args.bg_rgb = tuple(parts)
    except (ValueError, AttributeError):
        errors.append(f'非法背景色: {args.bg_color!r}，应为 "R,G,B"（每通道 0-255）')

    if args.interval is None:  # 默认值随模式而定
        args.interval = 2 if args.mode == 'frame' else 0.1
    check(args.interval > 0, f'抽帧间隔必须 > 0，收到: {args.interval}')
    check(args.start >= 0, f'开始时间不能为负，收到: {args.start}')
    if args.end is not None:
        check(args.end > args.start, f'结束时间必须大于开始时间，收到 start={args.start}, end={args.end}')
    check(args.fps >= 0, f'fps 不能为负，收到: {args.fps}')
    check(0 <= args.tolerance <= 441, f'容差必须在 0-441 之间，收到: {args.tolerance}')
    check(args.feather >= 0, f'羽化宽度不能为负，收到: {args.feather}')
    check(0 <= args.alpha_cut <= 255, f'透明度截断阈值必须在 0-255 之间，收到: {args.alpha_cut}')
    check(args.top_n >= 1, f'top-n 至少为 1，收到: {args.top_n}')
    check(args.min_area >= 1, f'min-area 至少为 1，收到: {args.min_area}')
    check(args.canvas_w >= 0, f'canvas-w 不能为负，收到: {args.canvas_w}')
    check(args.canvas_h >= 0, f'canvas-h 不能为负，收到: {args.canvas_h}')
    check(args.cols >= 1, f'列数至少为 1，收到: {args.cols}')
    check(args.gap >= 0, f'帧间距不能为负，收到: {args.gap}')
    check(args.margin >= 0, f'外边距不能为负，收到: {args.margin}')

    if errors:
        for e in errors:
            print(f'[参数错误] {e}', file=sys.stderr)
        sys.exit(2)


def load_video_meta(video_path, args):
    """读取视频元数据：总帧数与帧率。

    - 若 --fps > 0，直接使用手动覆盖值；
    - 否则读取元数据 fps，元数据缺失或异常（<=0 / 非有限值）时报错退出。
    返回 (cap, total_frames, fps)；cap 为已打开的 VideoCapture。
    """
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        raise RuntimeError(f'无法打开视频文件: {video_path}')

    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))

    if args.fps > 0:
        fps = args.fps
    else:
        fps = cap.get(cv2.CAP_PROP_FPS)
        if not fps or not math.isfinite(fps) or fps <= 0:
            cap.release()
            raise RuntimeError(
                f'无法从视频元数据读取有效帧率（fps={fps}），'
                '请通过 --fps 参数手动指定帧率。')
    return cap, total_frames, fps


def extract_frames(cap, total_frames, fps, args, stats):
    """阶段 1：抽帧。

    将 --start / --end（秒）换算为帧号区间，--end 超出总帧数时自动截断；
    按 --mode 计算实际取帧步长；逐帧读取，读取失败的帧计入「损坏帧」并跳过。
    返回抽帧得到的 (原始帧号, BGR数组) 列表，暂存内存、不落盘。
    """
    start_frame = max(0, min(total_frames, int(round(args.start * fps))))
    if args.end is not None:
        end_frame = min(total_frames, int(round(args.end * fps)))  # 超出总帧数自动截断
    else:
        end_frame = total_frames
    if end_frame <= start_frame:
        raise RuntimeError(
            f'抽帧区间为空: start_frame={start_frame}（≈{start_frame / fps:.2f}s）'
            f', end_frame={end_frame}（≈{end_frame / fps:.2f}s）。'
            '请检查 --start / --end 是否超出视频实际时长。')

    # 计算取帧步长：frame 模式「每 N 帧取 1」，second 模式「每 N 秒取 1」
    if args.mode == 'frame':
        step = max(1, int(args.interval))
    else:
        step = max(1, int(round(args.interval * fps)))

    sample_indices = range(start_frame, end_frame, step)
    stats['attempted'] = len(sample_indices)
    logger.info('抽帧区间: [%d, %d) 帧（%.2fs - %.2fs），步长 %d，尝试 %d 帧',
                start_frame, end_frame, start_frame / fps, end_frame / fps,
                step, stats['attempted'])

    frames = []
    for idx in sample_indices:
        cap.set(cv2.CAP_PROP_POS_FRAMES, idx)  # 跳到目标帧
        ret, frame = cap.read()
        if not ret or frame is None:
            stats['damaged'] += 1
            logger.warning('损坏帧: 第 %d 帧读取失败，已跳过', idx)
            continue
        frames.append((idx, frame))
    stats['sampled'] = len(frames)
    logger.info('抽帧完成: 实际抽得 %d 帧（损坏 %d 帧）', stats['sampled'], stats['damaged'])
    return frames


def remove_background(bgr_frame, args):
    """阶段 2：抠图/去背景。

    对单帧 BGR 图像逐像素计算与背景色的 RGB 欧氏距离：
      - distance <= tolerance                    → alpha = 0（背景）
      - distance > tolerance                     → alpha = 255（前景）
      - tolerance < distance <= tolerance+feather 且 feather>0 → 按距离线性插值 0-255（羽化抗锯齿）
    颜色分量保持原值不变；最后执行 alpha 截断（alpha < alpha-cut 置 0）。
    返回 RGBA 图像（PIL Image）。
    """
    rgb = cv2.cvtColor(bgr_frame, cv2.COLOR_BGR2RGB)          # BGR → RGB，色彩保持原值
    bg = np.array(args.bg_rgb, dtype=np.float32)
    diff = np.sqrt(((rgb.astype(np.float32) - bg) ** 2).sum(axis=2))  # 与背景色的 RGB 欧氏距离

    alpha = np.zeros(rgb.shape[:2], dtype=np.uint8)
    alpha[diff > args.tolerance] = 255
    if args.feather > 0:
        # 羽化带：tolerance ~ tolerance+feather 内的像素按距离线性插值出 0-255 的 alpha
        band = (diff > args.tolerance) & (diff <= args.tolerance + args.feather)
        t = (diff[band] - args.tolerance) / float(args.feather)
        alpha[band] = (t * 255).astype(np.uint8)

    # 透明度截断：清除半透明残留（浅水印、边缘杂色）
    alpha[alpha < args.alpha_cut] = 0

    rgba = np.dstack([rgb, alpha])
    return Image.fromarray(rgba, 'RGBA')


def clean_and_crop(rgba, args):
    """阶段 3 之「处理并统计」：连通域分析清洗并裁剪单帧。

    1. 由 alpha 通道生成二值掩膜（alpha>0 为前景）；
    2. connectedComponentsWithStats 做 8 邻域连通域分析；
    3. 丢弃面积 < min-area 的连通域（噪点/细小水印），按面积从大到小保留前 top-n 个
       作为主体，其余连通域对应像素的 alpha 置 0；
    4. 若没有任何剩余前景像素 → 空帧，返回 None；
    5. 将保留主体裁剪到其外接边界框，返回裁剪后的 RGBA 小图。
    """
    rgba_np = np.array(rgba)
    alpha = rgba_np[..., 3].copy()
    mask = (alpha > 0).astype(np.uint8)
    num_labels, labels, stats_cc, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)

    # 收集满足面积下限的连通域，按面积降序取前 top-n 个
    comps = [(stats_cc[i, cv2.CC_STAT_AREA], i) for i in range(1, num_labels)
             if stats_cc[i, cv2.CC_STAT_AREA] >= args.min_area]
    comps.sort(key=lambda x: x[0], reverse=True)
    keep_ids = {i for _, i in comps[:args.top_n]}
    if not keep_ids:
        return None  # 没有任何剩余前景像素 → 空帧

    # 非主体连通域对应的像素 alpha 置 0
    keep_mask = np.zeros(alpha.shape, dtype=bool)
    for i in keep_ids:
        keep_mask |= (labels == i)
    alpha[~keep_mask] = 0

    rgba_np[..., 3] = alpha
    ys, xs = np.where(keep_mask)
    x0, x1, y0, y1 = xs.min(), xs.max() + 1, ys.min(), ys.max() + 1
    return Image.fromarray(rgba_np[y0:y1, x0:x1], 'RGBA')  # 裁剪到外接边界框


def compute_canvas_size(cropped_sizes, args):
    """阶段 3 之「计算画布」：确定统一画布尺寸。

    - 若 --canvas-w / --canvas-h 均 > 0，使用用户指定值；
    - 否则取所有成功帧裁剪后宽度的最大值 / 高度的最大值。
    返回 (canvas_w, canvas_h)。
    """
    max_w = max((w for w, _ in cropped_sizes), default=0)
    max_h = max((h for _, h in cropped_sizes), default=0)
    canvas_w = args.canvas_w if args.canvas_w > 0 else max_w
    canvas_h = args.canvas_h if args.canvas_h > 0 else max_h
    return canvas_w, canvas_h


def compose_frames(cropped_frames, canvas_w, canvas_h, stats):
    """阶段 3 之「居中合成」：将各帧主体以边界框中心对齐画布中心，
    粘贴到统一尺寸的透明画布上。

    若用户指定画布小于某帧主体尺寸（放不下），该帧记警告并跳过，不做缩放
    （缩放会破坏像素级一致性）。返回尺寸完全一致的 RGBA 序列帧列表。
    """
    composed = []
    for frame_no, img in cropped_frames:
        if img.width > canvas_w or img.height > canvas_h:
            stats['too_small'] += 1
            logger.warning('画布过小: 第 %d 帧主体尺寸 %dx%d 超过画布 %dx%d，已跳过（不做缩放）',
                           frame_no, img.width, img.height, canvas_w, canvas_h)
            continue
        canvas = Image.new('RGBA', (canvas_w, canvas_h), (0, 0, 0, 0))
        x = (canvas_w - img.width) // 2    # 边界框中心对齐画布中心
        y = (canvas_h - img.height) // 2
        canvas.paste(img, (x, y), img)
        composed.append(canvas)
    return composed


def build_sprite_sheet(frames, cols, gap, margin):
    """阶段 4：拼接精灵表。

    按 --cols 列排布（行数 = ceil(总帧数/cols)，最后一行取余数），
    从左到右、从上到下放置各帧；单元格 = 画布尺寸，相邻单元格间距 gap，整图外边距 margin。
    返回整张 RGBA 大图（保留 alpha 透明通道）。
    """
    canvas_w, canvas_h = frames[0].size
    rows = math.ceil(len(frames) / cols)
    total_w = margin * 2 + cols * canvas_w + (cols - 1) * gap
    total_h = margin * 2 + rows * canvas_h + (rows - 1) * gap
    sheet = Image.new('RGBA', (total_w, total_h), (0, 0, 0, 0))
    for idx, frame in enumerate(frames):
        r, c = divmod(idx, cols)
        x = margin + c * (canvas_w + gap)
        y = margin + r * (canvas_h + gap)
        sheet.paste(frame, (x, y), frame)
    return sheet


def setup_logging(output_dir):
    """配置日志：同时输出到控制台与 输出目录/run.log。"""
    os.makedirs(output_dir, exist_ok=True)
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', '%H:%M:%S')
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    logger.addHandler(console)

    file_handler = logging.FileHandler(os.path.join(output_dir, 'run.log'), encoding='utf-8')
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)
    return logger


def main():
    """串联整体流程：抽帧 → 去背景 → 清洗裁剪 → 拼接精灵表。"""
    args = parse_args()
    validate_args(args)

    if not os.path.isfile(args.video):
        print(f'[致命错误] 输入视频文件不存在: {args.video}', file=sys.stderr)
        sys.exit(1)

    t0 = time.time()
    # 输出目录已存在时直接复用（幂等），所有中间文件只写于输出目录内
    os.makedirs(args.output, exist_ok=True)
    setup_logging(args.output)

    stats = {
        'total': 0,       # 视频总帧数
        'attempted': 0,   # 尝试抽帧数
        'sampled': 0,     # 实际抽帧数（成功读取、进入处理管线）
        'success': 0,     # 成功帧数（最终进入精灵表的帧）
        'damaged': 0,     # 损坏帧数
        'empty': 0,       # 空帧数
        'too_small': 0,   # 画布过小跳过数
        'failed': 0,      # 处理异常帧数
        'canvas': (0, 0), # 最终画布尺寸
    }

    logger.info('========== 开始处理: %s ==========', args.video)
    logger.info('参数: mode=%s interval=%s start=%s end=%s fps=%s bg=%s tolerance=%s '
                'feather=%s alpha_cut=%s top_n=%s min_area=%s canvas=%sx%s cols=%s gap=%s margin=%s',
                args.mode, args.interval, args.start, args.end, args.fps, args.bg_color,
                args.tolerance, args.feather, args.alpha_cut, args.top_n, args.min_area,
                args.canvas_w, args.canvas_h, args.cols, args.gap, args.margin)

    # 阶段 1：抽帧
    try:
        cap, total_frames, fps = load_video_meta(args.video, args)
    except RuntimeError as e:
        logger.error('致命错误: %s', e)
        sys.exit(1)
    stats['total'] = total_frames
    bgr_frames = extract_frames(cap, total_frames, fps, args, stats)
    cap.release()

    # 阶段 2 + 3（处理并统计）：逐帧去背景、清洗、裁剪，记录尺寸
    cropped_frames = []   # (原始帧号, 裁剪后 RGBA 小图)
    cropped_sizes = []    # (w, h)，用于计算自动画布
    for frame_no, bgr in bgr_frames:
        try:
            rgba = remove_background(bgr, args)
            cropped = clean_and_crop(rgba, args)
            if cropped is None:
                stats['empty'] += 1
                logger.warning('空帧: 第 %d 帧去背景后无前景像素，已跳过', frame_no)
                continue
            cropped_frames.append((frame_no, cropped))
            cropped_sizes.append(cropped.size)
        except Exception as e:
            stats['failed'] += 1
            logger.exception('帧处理异常: 第 %d 帧（%s），已跳过', frame_no, e)

    # 阶段 3 之「计算画布 + 居中合成」
    canvas_w, canvas_h = compute_canvas_size(cropped_sizes, args)
    stats['canvas'] = (canvas_w, canvas_h)
    logger.info('画布尺寸: %dx%d', canvas_w, canvas_h)
    composed = compose_frames(cropped_frames, canvas_w, canvas_h, stats)
    stats['success'] = len(composed)

    if not composed:
        logger.error('致命错误: 没有任何帧成功处理，无法生成精灵表')
        sys.exit(1)

    # 阶段 4：拼接精灵表并保存
    sheet = build_sprite_sheet(composed, args.cols, args.gap, args.margin)
    sheet_path = os.path.join(args.output, 'sprite_sheet.png')
    sheet.save(sheet_path, 'PNG')
    logger.info('精灵表已生成: %s（%dx%d）', sheet_path, sheet.width, sheet.height)

    # 可选：保留中间序列帧（尺寸统一的 RGBA 帧，与精灵表单元格一一对应）
    if args.keep_frames:
        frames_dir = os.path.join(args.output, 'frames')
        os.makedirs(frames_dir, exist_ok=True)
        for i, frame in enumerate(composed):
            frame.save(os.path.join(frames_dir, f'frame_{i:06d}.png'), 'PNG')
        logger.info('中间序列帧已保存: %s（%d 张）', frames_dir, len(composed))

    # 统计信息（控制台与日志同时输出）
    elapsed = time.time() - t0
    logger.info('========== 处理完成 ==========')
    logger.info('视频总帧数: %d', stats['total'])
    logger.info('实际抽帧数: %d（尝试 %d 帧）', stats['sampled'], stats['attempted'])
    logger.info('损坏帧数: %d', stats['damaged'])
    logger.info('成功帧数: %d（空帧 %d，画布过小跳过 %d，处理异常 %d）',
                stats['success'], stats['empty'], stats['too_small'], stats['failed'])
    logger.info('最终画布尺寸: %dx%d', *stats['canvas'])
    logger.info('精灵表尺寸: %dx%d', sheet.width, sheet.height)
    logger.info('输出文件: %s', sheet_path)
    logger.info('总耗时: %.2f 秒', elapsed)


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        print(f'[致命错误] {e}', file=sys.stderr)
        sys.exit(1)
