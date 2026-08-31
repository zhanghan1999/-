#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sprite_core.py —— 视频转精灵表 · 纯处理引擎
=============================================
四阶段流水线：抽帧 → 去背景 → 清洗与裁剪 → 拼接精灵表。

本模块为「纯处理引擎」，禁止 import tkinter：
GUI（sprite_gui.py）与 CLI（sprite_cli.py）共用本引擎，保证两种入口对同一视频
的处理结果完全一致。

核心入口：
    stats = process_pipeline(config, on_progress, on_log, cancel_event)

依赖：opencv-python、Pillow、numpy（见 requirements.txt）
"""

import json
import logging
import math
import os
import time
from dataclasses import asdict, dataclass, field
from typing import Iterator, Optional, Tuple

import cv2
import numpy as np
from PIL import Image

logger = logging.getLogger('sprite_core')


# ---------------------------------------------------------------- 数据类

@dataclass
class Config:
    """处理参数配置，字段与命令行/GUI 参数一一对应，含全部默认值。"""
    video_path: str                    # 输入视频文件路径
    output_dir: str = './sprite_sheet_output'   # 输出目录
    mode: str = 'frame'                # 抽帧模式：frame=每N帧抽1帧 / second=每N秒抽1帧 / fps=按目标FPS
    interval: float = 2.0              # frame: N 帧；second: N 秒
    target_fps: float = 12.0           # fps 模式的目标输出帧率
    start_time: Optional[float] = 0.0  # 开始抽帧时间（秒），None 视为 0
    end_time: Optional[float] = None   # 结束抽帧时间（秒），None 表示不限（视频总时长）
    fps_override: float = 0.0          # 手动覆盖视频帧率（0=自动读取元数据）
    bg_color: Tuple[int, int, int] = (255, 255, 255)  # 背景色 RGB
    tolerance: int = 30                # 背景判定容差（RGB 欧氏距离，0-441）
    feather: int = 0                   # 边缘羽化宽度（像素），0=硬边
    alpha_cut: int = 40                # 透明度截断阈值（0-255）
    top_n: int = 1                     # 保留面积最大的前 N 个连通域
    min_area: int = 200                # 连通域最小面积（噪点/水印过滤）
    canvas_w: int = 0                  # 画布宽度（0=自动取所有帧主体最大宽度）
    canvas_h: int = 0                  # 画布高度（0=自动取所有帧主体最大高度）
    cols: int = 8                      # 精灵表网格列数
    gap: int = 2                       # 帧间距（像素）
    margin: int = 4                    # 精灵表外边距（像素）
    keep_frames: bool = True           # 是否保留中间序列帧（输出目录/frames/）


@dataclass
class Stats:
    """处理统计结果。"""
    total_frames: int = 0        # 视频总帧数
    attempted_frames: int = 0    # 尝试抽帧数（计划样本数）
    sampled_frames: int = 0      # 实际抽帧数（成功读取进入处理管线的帧数）
    success_frames: int = 0      # 成功帧数（最终进入精灵表的帧数）
    damaged_frames: int = 0      # 损坏帧数（读取失败）
    empty_frames: int = 0        # 空帧数（无前景像素）
    too_small_frames: int = 0    # 画布过小跳过数（不缩放）
    failed_frames: int = 0       # 处理异常帧数
    canvas_size: Tuple[int, int] = (0, 0)      # 最终画布尺寸
    sheet_size: Tuple[int, int] = (0, 0)       # 精灵表尺寸
    output_path: str = ''        # 精灵表输出文件完整路径
    batch_dir: str = ''          # 本次处理所属批次目录（缓存目录/批次名）
    elapsed: float = 0.0         # 总耗时（秒）
    cancelled: bool = False      # 是否被用户取消


class _CallbackHandler(logging.Handler):
    """把日志行转发给外部回调 on_log(text) 的 logging Handler。"""

    def __init__(self, on_log):
        super().__init__()
        self.on_log = on_log

    def emit(self, record):
        try:
            self.on_log(self.format(record))
        except Exception:
            pass


def setup_core_logging(output_dir, queue=None, console=False):
    """配置 sprite_core 日志。

    - 始终写入 输出目录/run.log（每次运行覆盖，UTF-8）；
    - queue 非 None 时，日志行入队为 ("log", text) 消息（供 GUI 消费）；
    - console 为 True 时同时输出到控制台（供 CLI 使用）。
    重复调用会先清空旧 handler。
    """
    logger.setLevel(logging.INFO)
    for h in list(logger.handlers):
        logger.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass

    file_fmt = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', '%H:%M:%S')
    os.makedirs(output_dir, exist_ok=True)
    fh = logging.FileHandler(os.path.join(output_dir, 'run.log'), mode='w', encoding='utf-8')
    fh.setFormatter(file_fmt)
    logger.addHandler(fh)

    if queue is not None:
        class QueueHandler(logging.Handler):
            """线程安全地把格式化后的日志行入队到 UI 队列。"""

            def emit(self, record):
                try:
                    queue.put(('log', self.format(record)))
                except Exception:
                    pass
        qh = QueueHandler()
        qh.setFormatter(logging.Formatter('[%(levelname)s] %(message)s'))
        logger.addHandler(qh)

    if console:
        ch = logging.StreamHandler()
        ch.setFormatter(file_fmt)
        logger.addHandler(ch)


# ---------------------------------------------------------------- 阶段 1：抽帧

def load_video_meta(video_path, config):
    """读取视频元数据：总帧数与帧率。

    - 若 config.fps_override > 0，直接使用手动覆盖值；
    - 否则读取元数据 fps，元数据缺失或异常（<=0 / 非有限值）时报致命错误。
    返回 (cap, total_frames, fps)，cap 为已打开的 VideoCapture。
    """
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        raise RuntimeError(f'无法打开视频文件: {video_path}')
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    if config.fps_override > 0:
        fps = config.fps_override
    else:
        fps = cap.get(cv2.CAP_PROP_FPS)
        if not fps or not math.isfinite(fps) or fps <= 0:
            cap.release()
            raise RuntimeError(
                f'无法从视频元数据读取有效帧率（fps={fps}），'
                '请通过 --fps 参数（CLI）或更换视频（GUI）处理。')
    return cap, total_frames, fps


def extract_frames(cap, total_frames, fps, config, stats):
    """阶段 1：抽帧（生成器）。

    将 start/end（秒）换算为帧号区间，end 超出总帧数时自动截断；
    按模式计算取帧步长并逐帧读取，读取失败的帧计入「损坏帧」并跳过。
    每成功读取一帧，yield (原始帧号, BGR数组) —— 由调用方边读边消费。
    """
    start = config.start_time or 0.0
    start_frame = max(0, min(total_frames, int(round(start * fps))))
    if config.end_time is not None:
        end_frame = min(total_frames, int(round(config.end_time * fps)))
    else:
        end_frame = total_frames
    if end_frame <= start_frame:
        raise RuntimeError(
            f'抽帧区间为空: start_frame={start_frame}（≈{start_frame / fps:.2f}s）, '
            f'end_frame={end_frame}（≈{end_frame / fps:.2f}s）。'
            '请检查开始/结束时间是否超出视频实际时长。')

    # 步长换算：frame=每 N 帧取 1；second=每 N 秒取 1；fps=按目标 FPS 折算
    if config.mode == 'frame':
        step = max(1, int(config.interval))
    elif config.mode == 'second':
        step = max(1, int(round(config.interval * fps)))
    else:  # 'fps'
        step = max(1, int(round(fps / config.target_fps)))

    indices = list(range(start_frame, end_frame, step))
    stats.attempted_frames = len(indices)
    logger.info('抽帧区间: [%d, %d) 帧（%.2fs - %.2fs），模式=%s 步长=%d，尝试 %d 帧',
                start_frame, end_frame, start_frame / fps, end_frame / fps,
                config.mode, step, len(indices))

    for idx in indices:
        cap.set(cv2.CAP_PROP_POS_FRAMES, idx)   # 跳到目标帧
        ret, frame = cap.read()
        if not ret or frame is None:
            stats.damaged_frames += 1
            logger.warning('损坏帧: 第 %d 帧读取失败，已跳过', idx)
            continue
        yield idx, frame
    logger.info('抽帧完成: 实际抽得 %d 帧（损坏 %d 帧）',
                stats.attempted_frames - stats.damaged_frames, stats.damaged_frames)


# ---------------------------------------------------------------- 阶段 2：去背景

def remove_background(bgr_frame, config):
    """阶段 2：抠图/去背景。

    逐像素计算与背景色的 RGB 欧氏距离：
      - distance <= tolerance                     → alpha = 0（背景）
      - distance > tolerance                      → alpha = 255（前景）
      - tolerance < distance <= tolerance+feather 且 feather>0 → 线性插值 0-255（羽化抗锯齿）
    颜色分量保持原值不变；最后执行 alpha 截断（alpha < alpha_cut 置 0）。
    返回 RGBA 图像（PIL Image）。
    """
    rgb = cv2.cvtColor(bgr_frame, cv2.COLOR_BGR2RGB)
    bg = np.array(config.bg_color, dtype=np.float32)
    diff = np.sqrt(((rgb.astype(np.float32) - bg) ** 2).sum(axis=2))  # RGB 欧氏距离

    alpha = np.zeros(rgb.shape[:2], dtype=np.uint8)
    alpha[diff > config.tolerance] = 255
    if config.feather > 0:
        # 羽化带：tolerance ~ tolerance+feather 内的像素按距离线性插值出 0-255 的 alpha
        band = (diff > config.tolerance) & (diff <= config.tolerance + config.feather)
        t = (diff[band] - config.tolerance) / float(config.feather)
        alpha[band] = (t * 255).astype(np.uint8)

    # 透明度截断：清除半透明残留（浅水印、边缘杂色）
    alpha[alpha < config.alpha_cut] = 0

    rgba = np.dstack([rgb, alpha])
    return Image.fromarray(rgba, 'RGBA')


# ---------------------------------------------------------------- 阶段 3：清洗与裁剪

def clean_and_crop(rgba, config):
    """阶段 3：连通域分析清洗并裁剪单帧。

    1. 由 alpha 通道生成二值掩膜（alpha>0 为前景）；
    2. cv2.connectedComponentsWithStats 做 8 邻域连通域分析；
    3. 丢弃面积 < min_area 的连通域，按面积从大到小保留前 top_n 个作为主体，
       其余连通域对应像素 alpha 置 0；
    4. 若无任何剩余前景像素 → 空帧，返回 None；
    5. 将保留主体裁剪到其外接边界框，返回裁剪后的 RGBA 小图。
    """
    rgba_np = np.array(rgba)
    alpha = rgba_np[..., 3].copy()
    mask = (alpha > 0).astype(np.uint8)
    num_labels, labels, stats_cc, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)

    # 收集满足面积下限的连通域，按面积降序取前 top_n 个
    comps = [(stats_cc[i, cv2.CC_STAT_AREA], i) for i in range(1, num_labels)
             if stats_cc[i, cv2.CC_STAT_AREA] >= config.min_area]
    comps.sort(key=lambda x: x[0], reverse=True)
    keep_ids = {i for _, i in comps[:config.top_n]}
    if not keep_ids:
        return None  # 空帧

    # 非主体连通域对应的像素 alpha 置 0
    keep_mask = np.zeros(alpha.shape, dtype=bool)
    for i in keep_ids:
        keep_mask |= (labels == i)
    alpha[~keep_mask] = 0

    rgba_np[..., 3] = alpha
    ys, xs = np.where(keep_mask)
    x0, x1, y0, y1 = xs.min(), xs.max() + 1, ys.min(), ys.max() + 1
    return Image.fromarray(rgba_np[y0:y1, x0:x1], 'RGBA')


def compute_canvas_size(cropped_sizes, config):
    """阶段 3：确定统一画布尺寸。

    - 若 canvas_w / canvas_h 均 > 0，使用用户指定值；
    - 否则取所有成功帧裁剪后宽度的最大值 / 高度的最大值。
    """
    max_w = max((w for w, _ in cropped_sizes), default=0)
    max_h = max((h for _, h in cropped_sizes), default=0)
    canvas_w = config.canvas_w if config.canvas_w > 0 else max_w
    canvas_h = config.canvas_h if config.canvas_h > 0 else max_h
    return canvas_w, canvas_h


def compose_frames(cropped_frames, canvas_w, canvas_h, stats):
    """阶段 3：将各帧主体以边界框中心对齐画布中心，粘贴到统一尺寸的透明画布上。

    若画布小于某帧主体尺寸（放不下），该帧记警告并跳过，不做缩放
    （缩放会破坏像素级一致性）。返回尺寸完全一致的 RGBA 序列帧列表。
    """
    composed = []
    for frame_no, img in cropped_frames:
        if img.width > canvas_w or img.height > canvas_h:
            stats.too_small_frames += 1
            logger.warning('画布过小: 第 %d 帧主体尺寸 %dx%d 超过画布 %dx%d，已跳过（不缩放）',
                           frame_no, img.width, img.height, canvas_w, canvas_h)
            continue
        canvas = Image.new('RGBA', (canvas_w, canvas_h), (0, 0, 0, 0))
        x = (canvas_w - img.width) // 2    # 边界框中心对齐画布中心
        y = (canvas_h - img.height) // 2
        canvas.paste(img, (x, y), img)
        composed.append(canvas)
    return composed


# ---------------------------------------------------------------- 阶段 4：拼接精灵表

def build_sprite_sheet(frames, cols, gap, margin):
    """阶段 4：拼接精灵表。

    按 cols 列排布（行数 = ceil(总帧数/cols)，最后一行取余数），
    从左到右、从上到下放置各帧；单元格 = 画布尺寸，相邻间距 gap，整图外边距 margin。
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


# ---------------------------------------------------------------- 总入口

def _config_desc(config):
    """生成一行参数摘要，用于日志。"""
    return (f'mode={config.mode} interval={config.interval} target_fps={config.target_fps} '
            f'start={config.start_time} end={config.end_time} fps_override={config.fps_override} '
            f'bg={config.bg_color} tolerance={config.tolerance} feather={config.feather} '
            f'alpha_cut={config.alpha_cut} top_n={config.top_n} min_area={config.min_area} '
            f'canvas={config.canvas_w}x{config.canvas_h} cols={config.cols} '
            f'gap={config.gap} margin={config.margin} keep_frames={config.keep_frames}')


def _log_summary(stats):
    """输出处理统计汇总块。"""
    logger.info('========== 处理汇总 ==========')
    logger.info('视频总帧数: %d', stats.total_frames)
    logger.info('实际抽帧数: %d（尝试 %d 帧，损坏 %d 帧）',
                stats.sampled_frames, stats.attempted_frames, stats.damaged_frames)
    logger.info('成功帧数: %d（空帧 %d，画布过小跳过 %d，处理异常 %d）',
                stats.success_frames, stats.empty_frames,
                stats.too_small_frames, stats.failed_frames)
    logger.info('画布尺寸: %dx%d', *stats.canvas_size)
    logger.info('精灵表尺寸: %dx%d', *stats.sheet_size)
    logger.info('输出文件: %s', stats.output_path)
    logger.info('总耗时: %.2f 秒', stats.elapsed)
    if stats.cancelled:
        logger.info('处理被取消（已保留已生成结果）')


def _write_meta(config, stats):
    """把本次处理参数快照与统计写入 批次目录/meta.json（供图廊展示）。

    在 process_pipeline 内统一写，CLI/GUI 行为一致；失败仅告警不中断。
    """
    try:
        meta = {
            'video_path': config.video_path,
            'video_name': os.path.splitext(os.path.basename(config.video_path))[0],
            'created': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(stats.elapsed)),
            'params': asdict(config),
            'stats': {
                'sheet_size': list(stats.sheet_size),
                'canvas_size': list(stats.canvas_size),
                'success_frames': stats.success_frames,
                'total_frames': stats.total_frames,
                'attempted_frames': stats.attempted_frames,
                'damaged_frames': stats.damaged_frames,
                'empty_frames': stats.empty_frames,
                'too_small_frames': stats.too_small_frames,
                'failed_frames': stats.failed_frames,
                'elapsed': round(stats.elapsed, 2),
                'cancelled': stats.cancelled,
            },
        }
        with open(os.path.join(config.output_dir, 'meta.json'), 'w', encoding='utf-8') as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning('meta.json 写入失败: %s', e)


def list_cache_entries(cache_root):
    """扫描缓存根目录一级子目录，返回图廊条目列表。

    规则：只识别一级子目录中存在 sprite_sheet.png 的批次（命名约定），
    手动放入缓存目录、符合该约定的文件夹也能被识别。
    返回 [{batch_dir, sheet_path, meta_path, created, video_name, params, stats}]
    按批次目录创建时间倒序排列；meta 缺失时返回空字典。
    """
    entries = []
    if not cache_root or not os.path.isdir(cache_root):
        return entries
    for name in os.listdir(cache_root):
        batch_dir = os.path.join(cache_root, name)
        sheet_path = os.path.join(batch_dir, 'sprite_sheet.png')
        if not (os.path.isdir(batch_dir) and os.path.isfile(sheet_path)):
            continue
        meta_path = os.path.join(batch_dir, 'meta.json')
        meta = {}
        try:
            with open(meta_path, 'r', encoding='utf-8') as f:
                meta = json.load(f)
        except Exception:
            pass
        try:
            created = os.path.getmtime(batch_dir)
        except OSError:
            created = 0
        entries.append({
            'batch_dir': batch_dir,
            'name': name,
            'sheet_path': sheet_path,
            'meta_path': meta_path,
            'created': created,
            'video_name': meta.get('video_name', name),
            'params': meta.get('params', {}),
            'stats': meta.get('stats', {}),
            'meta': meta,
        })
    entries.sort(key=lambda e: e['created'], reverse=True)
    return entries


def process_pipeline(config, on_progress=None, on_log=None, cancel_event=None):
    """总入口：抽帧 → 去背景 → 清洗裁剪 → 拼接精灵表，返回 Stats。

    - on_progress(cur, total)：每处理一帧回调一次，用于驱动进度条；
    - on_log(text)：日志回调（不传则依赖 logging handler 分发）；
    - cancel_event：threading.Event，处理循环每帧检查，置位则尽快停止
      （协作式取消；cv2.read 为阻塞调用，取消在下一帧迭代生效）。
    致命错误（视频打不开等）以 RuntimeError 抛出，由调用方决定去向。
    """
    t0 = time.time()
    stats = Stats()

    # on_log 回调：以临时 Handler 接入 logging，随函数结束自动移除
    cb = None
    if on_log is not None:
        cb = _CallbackHandler(on_log)
        cb.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', '%H:%M:%S'))
        logger.addHandler(cb)

    cap = None
    try:
        # 阶段 1：读取元数据
        cap, total_frames, fps = load_video_meta(config.video_path, config)
        stats.total_frames = total_frames
        logger.info('========== 开始处理: %s ==========', config.video_path)
        logger.info('参数: %s', _config_desc(config))

        # 阶段 1（抽帧） + 阶段 2/3（去背景、清洗裁剪）：边读边处理
        cropped_frames = []   # (原始帧号, 裁剪后 RGBA 小图)
        cropped_sizes = []    # (w, h)，用于计算自动画布
        for idx, bgr in extract_frames(cap, total_frames, fps, config, stats):
            if cancel_event is not None and cancel_event.is_set():
                stats.cancelled = True
                logger.warning('收到取消请求，处理中止（保留已生成结果）')
                break
            try:
                rgba = remove_background(bgr, config)
                cropped = clean_and_crop(rgba, config)
            except Exception as e:
                stats.failed_frames += 1
                logger.exception('帧处理异常: 第 %d 帧（%s），已跳过', idx, e)
                continue
            if cropped is None:
                stats.empty_frames += 1
                logger.warning('空帧: 第 %d 帧去背景后无前景像素，已跳过', idx)
                continue
            cropped_frames.append((idx, cropped))
            cropped_sizes.append(cropped.size)
            if on_progress:
                on_progress(len(cropped_frames), stats.attempted_frames)

        # 阶段 3：计算画布 + 居中合成
        canvas_w, canvas_h = compute_canvas_size(cropped_sizes, config)
        stats.canvas_size = (canvas_w, canvas_h)
        logger.info('画布尺寸: %dx%d', canvas_w, canvas_h)
        composed = compose_frames(cropped_frames, canvas_w, canvas_h, stats)
        stats.sampled_frames = stats.attempted_frames - stats.damaged_frames
        stats.success_frames = len(composed)
        if not composed:
            raise RuntimeError('没有任何帧成功处理，无法生成精灵表')

        # 阶段 4：拼接精灵表并保存
        sheet = build_sprite_sheet(composed, config.cols, config.gap, config.margin)
        stats.sheet_size = sheet.size
        os.makedirs(config.output_dir, exist_ok=True)
        stats.output_path = os.path.join(config.output_dir, 'sprite_sheet.png')
        sheet.save(stats.output_path, 'PNG')
        logger.info('精灵表已生成: %s（%dx%d）', stats.output_path, *sheet.size)

        # 可选：保留中间序列帧（尺寸统一的 RGBA 帧，与精灵表单元格一一对应）
        if config.keep_frames:
            frames_dir = os.path.join(config.output_dir, 'frames')
            os.makedirs(frames_dir, exist_ok=True)
            for i, frame in enumerate(composed):
                frame.save(os.path.join(frames_dir, 'frame_%06d.png' % i), 'PNG')
            logger.info('中间序列帧已保存: %s（%d 张）', frames_dir, len(composed))

        stats.elapsed = time.time() - t0
        stats.batch_dir = config.output_dir
        _write_meta(config, stats)
        _log_summary(stats)
        return stats
    finally:
        if cap is not None:
            cap.release()
        if cb is not None:
            logger.removeHandler(cb)
