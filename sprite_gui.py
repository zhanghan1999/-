#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sprite_gui.py —— 视频转精灵表 · 中文图形界面（Tkinter + ttk）
================================================================
窗口标题「视频转精灵表工具」，全中文界面。处理引擎为 sprite_core.py
（纯处理引擎，与 CLI 共用），本模块仅负责界面与交互。

启动：python sprite_gui.py

交互要点：
- 视频文件：浏览按钮选择，或安装 tkinterdnd2 后直接拖入窗口（未安装自动降级）；
- 输出目录：默认取视频所在目录（未选视频时取桌面）；
- 处理运行于后台线程，UI 更新一律经 queue.Queue 消息队列 + root.after 轮询，
  界面全程不假死；「停止/取消」为协作式取消；
- 处理中锁定全部参数控件，防止中途改参；窗口关闭时有确认保护。
"""

import os
import queue
import sys
import threading
from datetime import datetime

# 修复 Windows 终端/子进程中文编码（PyCharm 等环境下重定向时避免 GBK 乱码）
if sys.platform == 'win32' and not sys.flags.utf8_mode:
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except (AttributeError, ValueError):
        pass

# 可选依赖：文件拖拽（未安装时自动降级为仅浏览按钮，程序照常可用）
try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    _HAVE_DND = True
except Exception:
    _HAVE_DND = False

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import sprite_core as core


# 颜色常量（RGB 元组 → Tk 十六进制）
def _to_hex(rgb):
    return '#%02x%02x%02x' % rgb


def _now():
    return datetime.now().strftime('%H:%M:%S')


class SpriteGui:
    """主窗口。"""

    def __init__(self, root):
        self.root = root
        self.root.title('视频转精灵表工具')
        self.root.geometry('920x700')
        self.root.minsize(780, 560)
        self.msg_queue = queue.Queue()     # 工作线程 → 主线程 的消息队列
        self.worker = None                 # 后台处理线程
        self.cancel_event = threading.Event()
        self.processing = False
        self.done_output_dir = None        # 最近一次处理的输出目录（供「打开输出目录」）

        # 视频元数据（用于「按目标 FPS」模式换算）
        self.video_fps = 0.0

        self._build_ui()
        self._restore_controls()

    # ------------------------------------------------------------ UI 构建

    def _build_ui(self):
        pad = {'padx': 8, 'pady': 4}
        outer = ttk.Frame(self.root, padding=8)
        outer.pack(fill='both', expand=True)

        # 顶部：视频与输出
        box = ttk.LabelFrame(outer, text='视频与输出', padding=8)
        box.pack(fill='x', **pad)
        ttk.Label(box, text='视频文件:').grid(row=0, column=0, sticky='w')
        self.var_video = tk.StringVar()
        self.ent_video = ttk.Entry(box, textvariable=self.var_video, state='readonly')
        self.ent_video.grid(row=0, column=1, sticky='we', padx=4)
        ttk.Button(box, text='浏览…', command=self.browse_video).grid(row=0, column=2, padx=4)
        ttk.Label(box, text='输出目录:').grid(row=1, column=0, sticky='w', pady=(6, 0))
        self.var_output = tk.StringVar()
        self.ent_output = ttk.Entry(box, textvariable=self.var_output, state='readonly')
        self.ent_output.grid(row=1, column=1, sticky='we', padx=4, pady=(6, 0))
        ttk.Button(box, text='浏览…', command=self.browse_output).grid(row=1, column=2, padx=4, pady=(6, 0))
        box.columnconfigure(1, weight=1)

        # 抽帧设置
        box = ttk.LabelFrame(outer, text='抽帧设置', padding=8)
        box.pack(fill='x', **pad)
        ttk.Label(box, text='抽帧模式:').grid(row=0, column=0, sticky='w')
        self.mode_combo = ttk.Combobox(
            box, state='readonly', width=20,
            values=['每 N 帧抽 1 帧', '每 N 秒抽 1 帧', '按目标 FPS'])
        self.mode_combo.current(0)
        self.mode_combo.grid(row=0, column=1, sticky='w', padx=4)
        self.mode_combo.bind('<<ComboboxSelected>>', lambda e: self._sync_mode_widgets())

        self.frame = ttk.Frame(box)
        self.frame.grid(row=1, column=0, columnspan=3, sticky='w', pady=(6, 0))

        # 帧/秒 共用 Spinbox（每次切换重建）
        self.spin_interval = None
        # 「按目标 FPS」滑块容器（每次切换重建）
        self.fps_frame = ttk.Frame(self.frame)
        self.fps_scale = ttk.Scale(self.fps_frame, from_=1, to=30, orient='horizontal')
        self.fps_scale.set(12)
        self.fps_scale.configure(command=lambda v: self._fps_label_refresh())
        self.fps_scale.pack(side='left', fill='x', expand=True)
        self.fps_label = ttk.Label(self.fps_frame, width=28, text='')
        self.fps_label.pack(side='left', padx=6)

        ttk.Label(box, text='开始时间（秒）:').grid(row=2, column=0, sticky='w', pady=(6, 0))
        self.var_start = tk.StringVar(value='')
        ttk.Entry(box, textvariable=self.var_start, width=12).grid(row=2, column=1, sticky='w', padx=4, pady=(6, 0))
        ttk.Label(box, text='结束时间（秒）:').grid(row=2, column=2, sticky='w', pady=(6, 0))
        self.var_end = tk.StringVar(value='')
        ttk.Entry(box, textvariable=self.var_end, width=12).grid(row=2, column=3, sticky='w', padx=4, pady=(6, 0))
        ttk.Label(box, text='（留空 = 不限）').grid(row=2, column=4, sticky='w', pady=(6, 0))
        self._sync_mode_widgets()

        # 背景去除
        box = ttk.LabelFrame(outer, text='背景去除', padding=8)
        box.pack(fill='x', **pad)
        ttk.Label(box, text='背景色 RGB:').grid(row=0, column=0, sticky='w')
        self.bg_vars = [tk.IntVar(value=255), tk.IntVar(value=255), tk.IntVar(value=255)]
        self.bg_spins = []
        for i, var in enumerate(self.bg_vars):
            sp = ttk.Spinbox(box, from_=0, to=255, textvariable=var, width=5,
                             command=lambda: self._refresh_bg_preview())
            sp.grid(row=0, column=1 + i, padx=2)
            sp.bind('<KeyRelease>', lambda e: self._refresh_bg_preview())
            self.bg_spins.append(sp)
        # 色块实时预览，点击弹拾色器
        self.bg_canvas = tk.Canvas(box, width=32, height=24, highlightthickness=1,
                                   highlightbackground='#999', cursor='hand2')
        self.bg_canvas.grid(row=0, column=4, padx=(10, 4))
        self.bg_canvas.bind('<Button-1>', lambda e: self._pick_color())
        ttk.Label(box, text='（点击色块可拾色）').grid(row=0, column=5, sticky='w')
        ttk.Label(box, text='容差阈值:').grid(row=1, column=0, sticky='w', pady=(6, 0))
        self.var_tol = tk.IntVar(value=30)
        self.tol_scale = ttk.Scale(box, from_=0, to=100, variable=self.var_tol,
                                   command=lambda v: self._tol_label_refresh())
        self.tol_scale.grid(row=1, column=1, columnspan=3, sticky='we', padx=4, pady=(6, 0))
        self.tol_label = ttk.Label(box, text='30（建议 10-50）', width=18)
        self.tol_label.grid(row=1, column=4, sticky='w', pady=(6, 0))
        self._refresh_bg_preview()

        # 精灵表设置
        box = ttk.LabelFrame(outer, text='精灵表设置', padding=8)
        box.pack(fill='x', **pad)
        ttk.Label(box, text='网格列数:').grid(row=0, column=0, sticky='w')
        self.var_cols = tk.IntVar(value=8)
        ttk.Spinbox(box, from_=1, to=20, textvariable=self.var_cols, width=5).grid(row=0, column=1, padx=4)
        ttk.Label(box, text='帧间距:').grid(row=0, column=2, sticky='w')
        self.var_gap = tk.IntVar(value=2)
        ttk.Spinbox(box, from_=0, to=50, textvariable=self.var_gap, width=5).grid(row=0, column=3, padx=4)
        ttk.Label(box, text='外边距:').grid(row=0, column=4, sticky='w')
        self.var_margin = tk.IntVar(value=4)
        ttk.Spinbox(box, from_=0, to=50, textvariable=self.var_margin, width=5).grid(row=0, column=5, padx=4)
        ttk.Label(box, text='画布尺寸:').grid(row=1, column=0, sticky='w', pady=(6, 0))
        self.var_auto_canvas = tk.BooleanVar(value=True)
        ttk.Checkbutton(box, text='自动计算（推荐）', variable=self.var_auto_canvas,
                        command=self._sync_canvas_widgets).grid(row=1, column=1, columnspan=2, sticky='w', pady=(6, 0))
        self.var_cw = tk.IntVar(value=128)
        self.var_ch = tk.IntVar(value=128)
        ttk.Label(box, text='宽:').grid(row=1, column=3, sticky='e', pady=(6, 0))
        self.spin_cw = ttk.Spinbox(box, from_=1, to=4096, textvariable=self.var_cw, width=6)
        self.spin_cw.grid(row=1, column=4, padx=2, pady=(6, 0))
        ttk.Label(box, text='高:').grid(row=1, column=5, sticky='e', pady=(6, 0))
        self.spin_ch = ttk.Spinbox(box, from_=1, to=4096, textvariable=self.var_ch, width=6)
        self.spin_ch.grid(row=1, column=6, padx=2, pady=(6, 0))
        self._sync_canvas_widgets()

        # 高级参数（默认折叠）
        self.adv = ttk.Labelframe(outer, text='高级参数（可选）▸', padding=8)
        self.adv.pack(fill='x', **pad)
        self.adv.grid_columnconfigure(1, weight=1)
        self.adv.body = ttk.Frame(self.adv)
        self.adv.body.grid(row=0, column=0, columnspan=4, sticky='we')
        ttk.Label(self.adv.body, text='羽化宽度:').grid(row=0, column=0, sticky='w')
        self.var_feather = tk.IntVar(value=0)
        ttk.Spinbox(self.adv.body, from_=0, to=20, textvariable=self.var_feather, width=5).grid(row=0, column=1, sticky='w', padx=4)
        ttk.Label(self.adv.body, text='Alpha 截断阈值:').grid(row=0, column=2, sticky='w', padx=(10, 0))
        self.var_alpha_cut = tk.IntVar(value=40)
        ttk.Spinbox(self.adv.body, from_=0, to=255, textvariable=self.var_alpha_cut, width=5).grid(row=0, column=3, sticky='w', padx=4)
        ttk.Label(self.adv.body, text='最小连通域面积:').grid(row=1, column=0, sticky='w', pady=(6, 0))
        self.var_min_area = tk.IntVar(value=200)
        ttk.Spinbox(self.adv.body, from_=0, to=100000, increment=50, textvariable=self.var_min_area, width=7).grid(row=1, column=1, sticky='w', padx=4, pady=(6, 0))
        ttk.Label(self.adv.body, text='保留主体数:').grid(row=1, column=2, sticky='w', padx=(10, 0), pady=(6, 0))
        self.var_top_n = tk.IntVar(value=1)
        ttk.Spinbox(self.adv.body, from_=1, to=5, textvariable=self.var_top_n, width=5).grid(row=1, column=3, sticky='w', padx=4, pady=(6, 0))
        self.var_keep_frames = tk.BooleanVar(value=True)
        ttk.Checkbutton(self.adv.body, text='保留中间帧（frames/）', variable=self.var_keep_frames)\
            .grid(row=2, column=0, columnspan=4, sticky='w', pady=(6, 0))
        self.adv_toggle = True
        self.adv.body.grid_remove()
        self.adv.bind('<Button-1>', lambda e: self._toggle_adv())

        # 底部按钮行
        btnrow = ttk.Frame(outer)
        btnrow.pack(fill='x', **pad)
        self.btn_start = ttk.Button(btnrow, text='开始处理', command=self.start_processing)
        self.btn_start.pack(side='left')
        self.btn_cancel = ttk.Button(btnrow, text='停止/取消', command=self.cancel_processing, state='disabled')
        self.btn_cancel.pack(side='left', padx=8)
        self.btn_open = ttk.Button(btnrow, text='打开输出目录', command=self.open_output_dir, state='disabled')
        self.btn_open.pack(side='left')

        # 进度条 + 状态栏
        progrow = ttk.Frame(outer)
        progrow.pack(fill='x', **pad)
        self.progress = ttk.Progressbar(progrow, mode='determinate')
        self.progress.pack(side='left', fill='x', expand=True)
        self.prog_label = ttk.Label(progrow, text='就绪')
        self.prog_label.pack(side='left', padx=8)
        self.status = ttk.Label(outer, text='就绪', anchor='w')
        self.status.pack(fill='x', **pad)

        # 日志区
        logbox = ttk.LabelFrame(outer, text='运行日志', padding=4)
        logbox.pack(fill='both', expand=True, **pad)
        self.txt_log = tk.Text(logbox, height=8, state='disabled', wrap='word')
        self.txt_log.pack(side='left', fill='both', expand=True)
        sb = ttk.Scrollbar(logbox, command=self.txt_log.yview)
        sb.pack(side='right', fill='y')
        self.txt_log.configure(yscrollcommand=sb.set)

        # 拖拽支持（可选）：仅当根窗口为 TkinterDnD 且方法可用时启用，否则静默降级
        if _HAVE_DND and hasattr(self.root, 'drop_target_register'):
            try:
                self.root.drop_target_register(DND_FILES)
                self.root.dnd_bind('<<Drop>>', self._on_drop)
            except Exception:
                pass

        # 主线程轮询消息队列
        self.root.after(100, self._poll_queue)
        # 关闭保护
        self.root.protocol('WM_DELETE_WINDOW', self._on_close)

    # ------------------------------------------------------------ UI 联动

    def _refresh_bg_preview(self):
        try:
            rgb = tuple(v.get() for v in self.bg_vars)
        except Exception:
            return
        self.bg_canvas.configure(bg=_to_hex(rgb))

    def _pick_color(self):
        rgb = tuple(v.get() for v in self.bg_vars)
        rgb_hex = _to_hex(rgb)
        try:
            color = tk.colorchooser.askcolor(color=rgb_hex, parent=self.root)
        except Exception:
            color = None
        if color and color[0]:
            r, g, b = [int(c) for c in color[0]]
            for var, val in zip(self.bg_vars, (r, g, b)):
                var.set(val)
            self._refresh_bg_preview()

    def _tol_label_refresh(self):
        self.tol_label.configure(text='%d（建议 10-50）' % self.var_tol.get())

    def _sync_mode_widgets(self):
        """切换抽帧模式时重建间隔输入控件：
        帧/秒模式用 Spinbox；按目标 FPS 模式用滑块并实时显示换算结果。"""
        for w in self.frame.winfo_children():
            w.destroy()
        self.spin_interval = None  # 重建期间先清空，避免残留旧 Spinbox 引用
        mode = self.mode_combo.get()
        if mode == '每 N 帧抽 1 帧':
            ttk.Label(self.frame, text='间隔数值（帧）:').pack(side='left')
            self.spin_interval = ttk.Spinbox(self.frame, from_=1, to=100, width=6)
            self.spin_interval.set(2)
            self.spin_interval.pack(side='left', padx=4)
            ttk.Label(self.frame, text='每 N 帧取 1 帧').pack(side='left')
        elif mode == '每 N 秒抽 1 帧':
            ttk.Label(self.frame, text='间隔数值（秒）:').pack(side='left')
            self.spin_interval = ttk.Spinbox(self.frame, from_=0.05, to=10, increment=0.05, width=8)
            self.spin_interval.set(0.1)
            self.spin_interval.pack(side='left', padx=4)
            ttk.Label(self.frame, text='每 N 秒取 1 帧').pack(side='left')
        else:
            ttk.Label(self.frame, text='目标 FPS:').pack(side='left')
            self.fps_frame = ttk.Frame(self.frame)
            self.fps_frame.pack(side='left', fill='x', expand=True, padx=4)
            self.fps_scale = ttk.Scale(self.fps_frame, from_=1, to=30, orient='horizontal')
            self.fps_scale.set(12)
            self.fps_scale.configure(command=lambda v: self._fps_label_refresh())
            self.fps_scale.pack(side='left', fill='x', expand=True)
            self.fps_label = ttk.Label(self.fps_frame, width=28, text='')
            self.fps_label.pack(side='left', padx=6)
            self.fps_label.bind('<Button-1>', lambda e: self._fps_label_refresh())
        self._fps_label_refresh()

    def _fps_label_refresh(self):
        """更新「按目标 FPS」模式下的换算提示，需读取视频 fps。"""
        if self.mode_combo.get() == '按目标 FPS':
            target = int(self.fps_scale.get())
            if self.video_fps and self.video_fps > 0:
                step = max(1, int(round(self.video_fps / target)))
                text = '≈ 每 %d 帧抽 1 帧（源 %.0f fps）' % (step, self.video_fps)
            else:
                text = '（请先选择视频）'
            self.fps_label.configure(text=text)

    def _sync_canvas_widgets(self):
        auto = self.var_auto_canvas.get()
        state = 'disabled' if auto else 'normal'
        self.spin_cw.configure(state=state)
        self.spin_ch.configure(state=state)

    def _toggle_adv(self):
        if self.adv_toggle:
            self.adv.body.grid()
            self.adv.configure(text='高级参数（可选）▾')
        else:
            self.adv.body.grid_remove()
            self.adv.configure(text='高级参数（可选）▸')
        self.adv_toggle = not self.adv_toggle

    # ------------------------------------------------------------ 文件选择

    def _on_drop(self, event):
        files = self.root.tk.splitlist(event.data)
        if not files:
            return
        path = files[0]
        if path.lower().endswith(('.mp4', '.avi', '.mov', '.mkv', '.webm', '.flv')):
            self.var_video.set(path)
            self._on_video_selected()
        else:
            messagebox.showwarning('视频转精灵表工具',
                                   '不支持的视频格式：%s\n支持 mp4/avi/mov/mkv/webm/flv' % os.path.basename(path))

    def browse_video(self):
        path = filedialog.askopenfilename(
            parent=self.root,
            title='选择视频文件',
            filetypes=[('视频文件', '*.mp4 *.avi *.mov *.mkv *.webm *.flv'), ('所有文件', '*.*')])
        if path:
            self.var_video.set(path)
            self._on_video_selected()

    def browse_output(self):
        path = filedialog.askdirectory(parent=self.root, title='选择输出目录')
        if path:
            self.var_output.set(path)

    def _on_video_selected(self):
        """选中视频后：启用开始按钮、读取 fps、若输出目录未指定则取视频所在目录。"""
        path = self.var_video.get().strip()
        self.btn_start.configure(state='normal' if path else 'disabled')
        # 读取 fps（失败则保持 0，不影响流程）
        try:
            cap = __import__('cv2').VideoCapture(path)
            self.video_fps = cap.get(__import__('cv2').CAP_PROP_FPS) or 0.0
            cap.release()
        except Exception:
            self.video_fps = 0.0
        self._fps_label_refresh()
        if not self.var_output.get().strip():
            self.var_output.set(os.path.dirname(path))

    # ------------------------------------------------------------ 处理流程

    def _gather_config(self):
        """从控件收集并校验参数，返回 Config；不合法时弹窗提示并返回 None。"""
        video = self.var_video.get().strip()
        output = self.var_output.get().strip()
        if not video:
            messagebox.showerror('视频转精灵表工具', '请先选择视频文件')
            return None
        if not os.path.isfile(video):
            messagebox.showerror('视频转精灵表工具', '视频文件不存在：\n%s' % video)
            return None
        if not output:
            messagebox.showerror('视频转精灵表工具', '请选择输出目录')
            return None
        # 尝试创建输出目录（不可写则报错）
        try:
            os.makedirs(output, exist_ok=True)
        except Exception as e:
            messagebox.showerror('视频转精灵表工具', '输出目录不可用：\n%s\n（%s）' % (output, e))
            return None

        # 抽帧模式与间隔
        mode_map = {'每 N 帧抽 1 帧': 'frame', '每 N 秒抽 1 帧': 'second', '按目标 FPS': 'fps'}
        mode = mode_map[self.mode_combo.get()]
        interval = 2.0
        target_fps = 12.0
        try:
            if mode == 'frame':
                interval = float(self.spin_interval.get())
            elif mode == 'second':
                interval = float(self.spin_interval.get())
            else:
                target_fps = float(int(self.fps_scale.get()))
            if interval <= 0:
                raise ValueError
        except ValueError:
            messagebox.showerror('视频转精灵表工具', '间隔数值必须是合法正数')
            return None

        # 开始/结束时间（留空 = 不限）
        start = None
        end = None
        try:
            if self.var_start.get().strip():
                start = float(self.var_start.get().strip())
            if self.var_end.get().strip():
                end = float(self.var_end.get().strip())
        except ValueError:
            messagebox.showerror('视频转精灵表工具', '开始/结束时间必须是数字或留空')
            return None
        if start is not None and start < 0:
            messagebox.showerror('视频转精灵表工具', '开始时间不能为负数')
            return None
        if start is not None and end is not None and start >= end:
            messagebox.showerror('视频转精灵表工具', '开始时间必须小于结束时间')
            return None

        # 画布尺寸
        if self.var_auto_canvas.get():
            cw, ch = 0, 0
        else:
            try:
                cw = int(self.var_cw.get())
                ch = int(self.var_ch.get())
            except (tk.TclError, ValueError):
                messagebox.showerror('视频转精灵表工具', '画布宽/高必须为正整数')
                return None
            if cw <= 0 or ch <= 0:
                messagebox.showerror('视频转精灵表工具', '画布宽/高必须为正整数')
                return None

        # 其余参数（有合法默认值的直接读取）
        try:
            cols = max(1, int(self.var_cols.get()))
            gap = max(0, int(self.var_gap.get()))
            margin = max(0, int(self.var_margin.get()))
            tolerance = int(self.var_tol.get())
            feather = max(0, int(self.var_feather.get()))
            alpha_cut = max(0, min(255, int(self.var_alpha_cut.get())))
            min_area = max(0, int(self.var_min_area.get()))
            top_n = max(1, int(self.var_top_n.get()))
        except (tk.TclError, ValueError):
            messagebox.showerror('视频转精灵表工具', '存在非法数值参数，请检查输入')
            return None

        bg = tuple(v.get() for v in self.bg_vars)
        return core.Config(
            video_path=video, output_dir=output,
            mode=mode, interval=interval, target_fps=target_fps,
            start_time=start, end_time=end,
            bg_color=bg, tolerance=tolerance, feather=feather, alpha_cut=alpha_cut,
            top_n=top_n, min_area=min_area,
            canvas_w=cw, canvas_h=ch,
            cols=cols, gap=gap, margin=margin, keep_frames=self.var_keep_frames.get(),
        )

    def start_processing(self):
        if self.processing:
            return
        config = self._gather_config()
        if config is None:
            return
        self.cancel_event.clear()
        self.processing = True

        # 锁定参数控件
        self._set_controls_enabled(False)
        self.btn_cancel.configure(state='normal')
        self.btn_start.configure(state='disabled')
        self.status.configure(text='处理中…')
        self.progress.configure(value=0)
        self.prog_label.configure(text='处理中：第 0 / ? 帧')
        self._append_log('===== 开始处理：%s =====' % config.video_path)
        self._append_log('输出目录：%s' % config.output_dir)

        # 配置引擎日志：写入 run.log + 入队 UI
        core.setup_core_logging(config.output_dir, queue=self.msg_queue)

        # 启动后台线程
        self.worker = threading.Thread(target=self._run_worker, args=(config,), daemon=True)
        self.worker.start()

    def _run_worker(self, config):
        """后台线程：调用处理引擎，进度/日志经消息队列回传。"""
        try:
            stats = core.process_pipeline(
                config,
                on_progress=lambda cur, total: self.msg_queue.put(('progress', cur, total)),
                cancel_event=self.cancel_event,
            )
            self.msg_queue.put(('done', stats))
        except Exception as e:
            self.msg_queue.put(('error', str(e)))

    def cancel_processing(self):
        if self.processing:
            self.cancel_event.set()
            self.status.configure(text='正在取消…')

    def open_output_dir(self):
        if self.done_output_dir and os.path.isdir(self.done_output_dir):
            try:
                if sys.platform == 'win32':
                    os.startfile(self.done_output_dir)
                elif sys.platform == 'darwin':
                    os.system('open "%s"' % self.done_output_dir)
                else:
                    os.system('xdg-open "%s"' % self.done_output_dir)
            except Exception as e:
                messagebox.showerror('视频转精灵表工具', '无法打开输出目录：%s' % e)

    # ------------------------------------------------------------ 控件状态

    def _iter_param_widgets(self):
        """所有在「处理中」需要禁用的参数控件（遍历所有 LabelFrame 下的可输入控件）。"""
        for f in (self.root.winfo_children()[0].winfo_children()):
            for child in f.winfo_children():
                if isinstance(child, (ttk.LabelFrame, ttk.Labelframe)):
                    yield child

    def _set_controls_enabled(self, enabled):
        """处理中禁用全部参数控件与浏览按钮，结束后恢复。"""
        state = 'normal' if enabled else 'disabled'
        # 视频/输出相关
        for btn in (self.ent_video.master.winfo_children()):
            if isinstance(btn, ttk.Button):
                btn.configure(state=state)
        # 顶层：除按钮行/进度/日志区外的参数区
        outer = self.root.winfo_children()[0]
        for child in outer.winfo_children():
            if isinstance(child, (ttk.LabelFrame, ttk.Labelframe)):
                self._set_frame_enabled(child, enabled)
        # 模式联动控件
        self.mode_combo.configure(state='readonly' if enabled else 'disabled')
        if self.spin_interval is not None:
            self.spin_interval.configure(state=state)
        # 模式行内实际存在的控件（滑块/标签等，避免引用已销毁的旧控件）
        try:
            for w in self.frame.winfo_children():
                if isinstance(w, ttk.Scale):
                    w.configure(state=state)
        except Exception:
            pass
        self._sync_canvas_widgets()
        # 若保持参数禁用，则重设画布输入状态（自动勾选时本就禁用）
        if not enabled:
            self.spin_cw.configure(state='disabled')
            self.spin_ch.configure(state='disabled')

    def _set_frame_enabled(self, frame, enabled):
        state = 'normal' if enabled else 'disabled'
        for w in frame.winfo_children():
            if isinstance(w, (ttk.Frame, ttk.Labelframe)):
                self._set_frame_enabled(w, enabled)
            elif isinstance(w, (ttk.Button, ttk.Entry, ttk.Spinbox, ttk.Scale, ttk.Checkbutton)):
                if isinstance(w, ttk.Combobox):
                    w.configure(state='readonly' if enabled else 'disabled')
                else:
                    try:
                        w.configure(state=state)
                    except tk.TclError:
                        pass

    def _restore_controls(self):
        """启动/结束/取消后恢复控件状态。"""
        self.btn_start.configure(state='normal' if self.var_video.get().strip() else 'disabled')
        self.btn_cancel.configure(state='disabled')
        self.btn_open.configure(state='normal' if self.done_output_dir else 'disabled')
        self._set_controls_enabled(True)
        self._sync_canvas_widgets()

    # ------------------------------------------------------------ 消息轮询

    def _poll_queue(self):
        try:
            while True:
                msg = self.msg_queue.get_nowait()
                kind = msg[0]
                if kind == 'progress':
                    self.progress.configure(maximum=msg[2], value=msg[1])
                    self.prog_label.configure(text='处理中：第 %d / %d 帧' % (msg[1], msg[2]))
                elif kind == 'log':
                    self._append_log(msg[1])
                elif kind == 'done':
                    self._on_done(msg[1])
                elif kind == 'error':
                    self._on_error(msg[1])
                elif kind == 'cancel':
                    self._on_cancel()
        except queue.Empty:
            pass
        self.root.after(100, self._poll_queue)

    def _append_log(self, text):
        self.txt_log.configure(state='normal')
        self.txt_log.insert('end', '[%s] %s\n' % (_now(), text))
        self.txt_log.see('end')
        self.txt_log.configure(state='disabled')

    def _on_done(self, stats):
        self.processing = False
        self.done_output_dir = os.path.dirname(stats.output_path) if stats.output_path else None
        self.status.configure(text='已完成')
        self.prog_label.configure(text='已完成')
        self.progress.configure(value=stats.attempted_frames or 1)
        # 统计汇总
        self._append_log('===== 处理完成（耗时 %.2f 秒） =====' % stats.elapsed)
        self._append_log('视频总帧数：%d' % stats.total_frames)
        self._append_log('实际抽帧数：%d（尝试 %d，损坏 %d）' % (
            stats.sampled_frames, stats.attempted_frames, stats.damaged_frames))
        self._append_log('成功帧数：%d（空帧 %d，画布过小跳过 %d，异常 %d）' % (
            stats.success_frames, stats.empty_frames, stats.too_small_frames, stats.failed_frames))
        self._append_log('画布尺寸：%dx%d' % stats.canvas_size)
        self._append_log('精灵表尺寸：%dx%d' % stats.sheet_size)
        self._append_log('输出文件：%s' % stats.output_path)
        self._restore_controls()
        messagebox.showinfo('视频转精灵表工具',
                            '处理完成！\n精灵表：%s\n（用时 %.2f 秒）' % (stats.output_path, stats.elapsed))

    def _on_error(self, msg):
        self.processing = False
        self.status.configure(text='处理失败')
        self._append_log('处理失败：%s' % msg)
        self._restore_controls()
        messagebox.showerror('视频转精灵表工具', '处理失败：\n%s' % msg)

    def _on_cancel(self):
        self.processing = False
        self.status.configure(text='已取消')
        self.prog_label.configure(text='已取消')
        self._append_log('已取消（已保留已生成的结果）')
        self._restore_controls()

    # ------------------------------------------------------------ 关闭保护

    def _on_close(self):
        """窗口关闭：处理中先确认，确认后协作式取消并彻底退出。

        关窗即完全关闭——确认后依次：置位取消事件 → 等后台线程结束 →
        root 销毁 → os._exit 兜底，确保没有残留的后台 python 进程。
        """
        if self.processing:
            if not messagebox.askyesno('视频转精灵表工具', '处理尚未完成，确定退出？'):
                return
            self.cancel_event.set()
            # 等待后台处理线程结束（协作式取消，下一帧迭代生效）
            if self.worker is not None:
                self.worker.join(timeout=5)
        try:
            self.root.destroy()
        except Exception:
            pass
        # 兜底：直接终止进程，保证不残留后台运行
        os._exit(0)


def main():
    root = TkinterDnD.Tk() if _HAVE_DND else tk.Tk()
    SpriteGui(root)
    root.mainloop()
    # mainloop 正常结束（如 root 被外部销毁）后确保进程退出
    os._exit(0)


if __name__ == '__main__':
    main()
