#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sprite_cli.py —— 视频转精灵表 · 命令行入口（高级用法）
=========================================================
复用 sprite_core.process_pipeline（与 GUI 共用同一处理引擎，结果一致）。
参数与基础版一致，另增 --mode fps 与 --target-fps（按目标 FPS 抽帧）。

使用示例：
  # 1) 默认参数：白底去背，每 2 帧抽 1 帧，8 列拼表
  python sprite_cli.py ./animation.mp4

  # 2) 每 0.5 秒抽 1 帧，指定去背容差，只处理前 10 秒
  python sprite_cli.py ./animation.mp4 -o ./out --mode second --interval 0.5 \
      --start 0 --end 10 --bg-color 255,255,255 --tolerance 25

  # 3) 按目标 FPS 抽帧（源视频 24fps 抽成 ~12fps）
  python sprite_cli.py ./animation.mp4 --mode fps --target-fps 12

  # 4) 指定画布尺寸与网格布局
  python sprite_cli.py ./animation.mp4 -o ./out --canvas-w 128 --canvas-h 128 \
      --cols 10 --gap 2 --margin 4

产物：输出目录/sprite_sheet.png（透明 PNG 精灵表）、frames/*.png（可选 RGBA 序列帧）、run.log
"""

import argparse
import re
import sys
import time

# 修复 Windows 终端中文乱码：显式以 UTF-8 输出
if sys.platform == 'win32' and not sys.flags.utf8_mode:
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except (AttributeError, ValueError):
        pass

import sprite_core as core


def parse_args(argv=None):
    """解析命令行参数；--interval 默认值随模式而定，先用 None 占位。"""
    parser = argparse.ArgumentParser(
        description='视频转精灵表批处理（CLI）：抽帧 → 去背景 → 清洗裁剪 → 拼接精灵表',
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    parser.add_argument('video', help='输入视频文件路径')
    parser.add_argument('-o', '--output', default='./sprite_sheet_output',
                        help='输出目录（不存在则自动创建）')
    parser.add_argument('--mode', choices=['frame', 'second', 'fps'], default='frame',
                        help='抽帧模式：frame=每N帧取1帧，second=每N秒取1帧，fps=按目标FPS')
    parser.add_argument('--interval', type=float, default=None,
                        help='抽帧间隔。frame 模式为「每 N 帧取 1 帧」，second 模式为「每 N 秒取 1 帧」。'
                             '默认：frame=2，second=0.1')
    parser.add_argument('--target-fps', type=float, default=12.0,
                        help='目标 FPS（--mode fps 时生效）：源 fps/目标 fps 折算抽帧步长')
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
    parser.add_argument('--keep-frames', dest='keep_frames', action='store_true', default=True,
                        help='是否保留处理后的中间序列帧（存于 输出目录/frames/）')
    parser.add_argument('--no-keep-frames', dest='keep_frames', action='store_false',
                        help='不保留中间序列帧')
    return parser.parse_args(argv)


def validate_args(args):
    """参数合法性校验；非法输入给出清晰报错后退出（退出码 2）。"""
    errors = []

    def check(cond, msg):
        if not cond:
            errors.append(msg)

    try:
        parts = [int(p.strip()) for p in args.bg_color.split(',')]
        if len(parts) != 3 or not all(0 <= v <= 255 for v in parts):
            raise ValueError
        args.bg_rgb = tuple(parts)
    except (ValueError, AttributeError):
        errors.append(f'非法背景色: {args.bg_color!r}，应为 "R,G,B"（每通道 0-255）')

    if args.interval is None:
        args.interval = 2 if args.mode == 'frame' else 0.1
    check(args.interval > 0, f'抽帧间隔必须 > 0，收到: {args.interval}')
    check(args.target_fps > 0, f'目标 FPS 必须 > 0，收到: {args.target_fps}')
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


def main(argv=None):
    args = parse_args(argv)
    validate_args(args)

    if not args.video or not _exists(args.video):
        print(f'[致命错误] 输入视频文件不存在: {args.video}', file=sys.stderr)
        sys.exit(1)

    config = core.Config(
        video_path=args.video,
        output_dir=args.output,
        mode=args.mode,
        interval=args.interval,
        target_fps=args.target_fps,
        start_time=args.start,
        end_time=args.end,
        fps_override=args.fps,
        bg_color=args.bg_rgb,
        tolerance=args.tolerance,
        feather=args.feather,
        alpha_cut=args.alpha_cut,
        top_n=args.top_n,
        min_area=args.min_area,
        canvas_w=args.canvas_w,
        canvas_h=args.canvas_h,
        cols=args.cols,
        gap=args.gap,
        margin=args.margin,
        keep_frames=args.keep_frames,
    )

    # 引擎日志：写 run.log + 控制台
    core.setup_core_logging(config.output_dir, queue=None, console=True)
    # 进度回调：打印一行进度（不换行），出错不中断
    try:
        stats = core.process_pipeline(config)
        print(f'\n[完成] 精灵表: {stats.output_path}（{stats.sheet_size[0]}x{stats.sheet_size[1]}，'
              f'用时 {stats.elapsed:.2f} 秒）')
    except RuntimeError as e:
        print(f'[致命错误] {e}', file=sys.stderr)
        sys.exit(1)


def _exists(path):
    try:
        import os
        return os.path.isfile(path)
    except Exception:
        return True


if __name__ == '__main__':
    main()
