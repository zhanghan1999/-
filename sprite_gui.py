#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sprite_gui.py —— 视频转精灵表 · 中文图形界面（Tkinter + ttk）
================================================================
窗口标题「视频转精灵表工具」，全中文界面。处理引擎为 sprite_core.py
（纯处理引擎，与 CLI 共用），本模块仅负责界面与交互。

界面布局（约 1000×760，最小 860×620）：
  第一行  标题栏（仿 IDEA）：Logo + 标题 + 右侧「⚙ 设置」按钮（下拉菜单）
  第二行  视频选择（唯一常驻输入行）
  中部    可折叠参数区：背景去除 / 精灵表设置 / 高级参数（含开始/停止按钮）
  主内容  输出图廊（缩略图网格，点击看大图，可保存/删除）
  底部    进度条 + 状态栏 + 可折叠运行日志

交互要点：
- 处理运行于后台线程，UI 更新一律经 queue.Queue 消息队列 + root.after 轮询；
- 「停止/取消」为协作式取消；处理中锁定参数控件；窗口关闭有确认保护；
- 处理结果写入项目缓存目录（设置→输出目录 指定根），图廊扫描缓存批次；
- 保存 = 把精灵表 + 序列帧一起导出到用户选择的位置。
"""

import os
import queue
import shutil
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


# 主题色板（现代扁平风格）
_THEME = '#2563EB'            # 主色：靛蓝
_THEME_DARK = '#1D4ED8'       # 主色深（hover/按下）
_THEME_LIGHT = '#DBEAFE'      # 主色浅（选中/高亮底）
_TITLEBAR_BG = '#1F2937'      # 深色标题栏（仿现代 IDE）
_TITLEBAR_FG = '#F9FAFB'      # 标题栏文字
_HOVER_BG = '#EFF1F4'         # 浅灰 hover
_PRESS_BG = '#E2E5EA'         # 按下
_BG = '#F3F4F6'               # 窗口背景
_CARD_BG = '#FFFFFF'          # 卡片背景
_CARD_BORDER = '#E5E7EB'      # 卡片边框
_TEXT = '#1F2937'             # 主文字
_TEXT_SUB = '#6B7280'         # 次要文字
_TEXT_MUTED = '#9CA3AF'       # 弱化文字
_BORDER = '#D1D5DB'           # 输入框边框
_SUCCESS = '#10B981'
_DANGER = '#EF4444'


def setup_theme(root):
    """统一 ttk 样式（现代扁平风），作用于全部 ttk 组件。"""
    style = ttk.Style(root)
    try:
        style.theme_use('vista')  # Windows 原生感较好；fallback 到默认
    except Exception:
        pass
    style.configure('.', font=('Microsoft YaHei UI', 9), foreground=_TEXT)
    style.configure('TFrame', background=_BG)
    style.configure('TLabel', background=_BG, foreground=_TEXT)
    style.configure('Title.TLabel', background=_TITLEBAR_BG, foreground=_TITLEBAR_FG)
    style.configure('Sub.TLabel', background=_BG, foreground=_TEXT_SUB)
    style.configure('Muted.TLabel', background=_BG, foreground=_TEXT_MUTED)

    # 卡片内标签（白底）
    style.configure('Card.TLabel', background=_CARD_BG, foreground=_TEXT)
    style.configure('CardTitle.TLabel', background=_CARD_BG, foreground=_TEXT,
                    font=('Microsoft YaHei UI', 9, 'bold'))
    style.configure('CardSub.TLabel', background=_CARD_BG, foreground=_TEXT_SUB,
                    font=('Microsoft YaHei UI', 8))
    style.configure('CardHint.TLabel', background=_CARD_BG, foreground=_TEXT_MUTED,
                    font=('Microsoft YaHei UI', 8))

    # 输入类控件
    style.configure('TEntry', padding=4)
    style.configure('TSpinbox', padding=3)
    style.configure('TCombobox', padding=3)

    # 主按钮（开始处理）—— 主题色填充
    style.configure('Accent.TButton', background=_THEME, foreground='#FFFFFF',
                    borderwidth=0, focusthickness=0, padding=(16, 7),
                    font=('Microsoft YaHei UI', 10, 'bold'))
    style.map('Accent.TButton',
              background=[('active', _THEME_DARK), ('disabled', '#93C5FD')],
              foreground=[('disabled', '#FFFFFF')])

    # 普通按钮
    style.configure('TButton', padding=(12, 5), background=_CARD_BG)
    style.map('TButton',
              background=[('active', _HOVER_BG)],
              relief=[('pressed', 'sunken')])

    # 次级按钮（图廊卡片内小按钮）
    style.configure('Ghost.TButton', padding=(8, 3), background=_CARD_BG,
                    foreground=_TEXT_SUB, font=('Microsoft YaHei UI', 8))
    style.map('Ghost.TButton',
              background=[('active', _HOVER_BG)],
              foreground=[('active', _THEME)])

    # 折叠区（Labelframe）扁平化
    style.configure('TLabelframe', background=_BG, bordercolor=_CARD_BORDER,
                    relief='solid', borderwidth=1)
    style.configure('TLabelframe.Label', background=_BG, foreground=_TEXT,
                    font=('Microsoft YaHei UI', 9, 'bold'))

    # Checkbutton / Radiobutton
    style.configure('TCheckbutton', background=_BG, foreground=_TEXT)

    # 进度条
    style.configure('TProgressbar', background=_THEME, troughcolor='#E5E7EB',
                    borderwidth=0, thickness=10)

    # 滚动条
    style.configure('Vertical.TScrollbar', background='#D1D5DB', troughcolor=_CARD_BG,
                    borderwidth=0, arrowsize=12)


def _rounded_rect(canvas, x1, y1, x2, y2, r, **kw):
    """在 Canvas 上画圆角矩形（四条弧 + 两个矩形填充）。"""
    canvas.create_arc(x1, y1, x1 + 2 * r, y1 + 2 * r, start=90, extent=90, style='pieslice', **kw)
    canvas.create_arc(x2 - 2 * r, y1, x2, y1 + 2 * r, start=0, extent=90, style='pieslice', **kw)
    canvas.create_arc(x1, y2 - 2 * r, x1 + 2 * r, y2, start=180, extent=90, style='pieslice', **kw)
    canvas.create_arc(x2 - 2 * r, y2 - 2 * r, x2, y2, start=270, extent=90, style='pieslice', **kw)
    canvas.create_rectangle(x1 + r, y1, x2 - r, y1 + r, fill=kw['fill'], outline='')
    canvas.create_rectangle(x1 + r, y2 - r, x2 - r, y2, fill=kw['fill'], outline='')
    canvas.create_rectangle(x1, y1 + r, x2, y2 - r, fill=kw['fill'], outline='')


# ---------------------------------------------------------------- 小组件

def _checkerboard_background(size):
    """生成棋盘格底纹图（透明底纹），用 numpy 向量化，避免逐像素循环卡顿。"""
    import numpy as np
    w, h = size
    # 10px 棋盘格，浅灰底
    yy, xx = np.mgrid[0:h, 0:w]
    cell = ((xx // 10) + (yy // 10)) % 2
    gray = np.where(cell == 0, 200, 220).astype(np.uint8)
    bg = np.dstack([gray, gray, gray, np.full((h, w), 255, np.uint8)])
    from PIL import Image
    return Image.fromarray(bg, 'RGBA')


class ToolTip:
    """简单 tooltip：悬停延迟 300ms 显示，离开/点击销毁。"""

    def __init__(self, widget, text, delay_ms=300):
        self.widget = widget
        self.text = text
        self.delay_ms = delay_ms
        self._after_id = None
        self._tip = None
        widget.bind('<Enter>', self._schedule)
        widget.bind('<Leave>', self._hide)
        widget.bind('<Button-1>', self._hide, add='+')

    def _schedule(self, event=None):
        self._cancel()
        self._after_id = self.widget.after(self.delay_ms, self._show)

    def _cancel(self):
        if self._after_id is not None:
            try:
                self.widget.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

    def _show(self):
        self._after_id = None
        if self._tip is not None:
            return
        try:
            x = self.widget.winfo_rootx()
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
            tip = tk.Toplevel(self.widget)
            tip.wm_overrideredirect(True)
            tip.wm_geometry('+%d+%d' % (x, y))
            lbl = tk.Label(tip, text=self.text, justify='left', bg='#111827',
                           fg='#F9FAFB', relief='flat', borderwidth=0,
                           padx=8, pady=4,
                           font=('Microsoft YaHei UI', 9))
            lbl.pack()
            self._tip = tip
        except Exception:
            self._tip = None

    def _hide(self, event=None):
        self._cancel()
        if self._tip is not None:
            try:
                self._tip.destroy()
            except Exception:
                pass
            self._tip = None


class HoverButton(tk.Canvas):
    """仿现代 IDE 的扁平按钮（Canvas 自绘）：icon+文字、圆角悬停高亮、按下凹陷。

    状态：normal（透明底灰字）/ hover（浅色圆角背景+深字）/ pressed（更深背景+文字下移）。
    支持 tooltip。标题栏用深色背景，文字用浅色。
    """

    def __init__(self, master, text='', icon='', command=None, tooltip=None,
                 bg=_TITLEBAR_BG, fg='#E5E7EB', hover_bg='#374151', press_bg='#4B5563',
                 font=('Microsoft YaHei UI', 10), padx=12, pady=5, **kw):
        self._text = text
        self._icon = icon
        self._command = command
        self._bg = bg
        self._fg = fg
        self._hover_bg = hover_bg
        self._press_bg = press_bg
        self._font = font
        self._padx = padx
        self._pady = pady
        self._state = 'normal'
        super().__init__(master, highlightthickness=0, bd=0, bg=bg, **kw)
        self._measure()
        self.bind('<Enter>', self._on_enter)
        self.bind('<Leave>', self._on_leave)
        self.bind('<Button-1>', self._on_press)
        self.bind('<ButtonRelease-1>', self._on_release)
        if tooltip:
            ToolTip(self, tooltip)
        self._draw()

    def _measure(self):
        """按文字估算宽度/高度。"""
        try:
            label = tk.Label(self, text=self._text, font=self._font)
            self._tw = label.winfo_reqwidth()
            label.destroy()
        except Exception:
            self._tw = len(self._text) * 14
        self._icon_w = 22 if self._icon else 0
        self._h = 26
        self.configure(width=self._icon_w + self._tw + self._padx * 2,
                       height=self._h + self._pady * 2)

    def _draw(self):
        self.delete('all')
        w = self.winfo_width()
        h = self.winfo_height()
        if w <= 1 or h <= 1:  # 尚未布局，用测量值（int）
            w = self._icon_w + self._tw + self._padx * 2
            h = self._h + self._pady * 2
        r = min(8, h // 2)
        if self._state == 'hover':
            _rounded_rect(self, 1, 1, w - 1, h - 1, r, fill=self._hover_bg)
            fg = '#FFFFFF'
            dy = 0
        elif self._state == 'pressed':
            _rounded_rect(self, 1, 1, w - 1, h - 1, r, fill=self._press_bg)
            fg = '#FFFFFF'
            dy = 1  # 文字下移 1px 制造凹陷感
        else:
            fg = self._fg
            dy = 0
        cx = w // 2
        cy = h // 2 + dy
        if self._icon:
            self.create_text(cx - self._tw // 2 - 5, cy, text=self._icon, fill=fg,
                             font=self._font, anchor='center')
        self.create_text(cx, cy, text=self._text, fill=fg, font=self._font, anchor='center')

    def _on_enter(self, e):
        self._state = 'hover'
        self._draw()

    def _on_leave(self, e):
        self._state = 'normal'
        self._draw()

    def _on_press(self, e):
        self._state = 'pressed'
        self._draw()

    def _on_release(self, e):
        was_pressed = self._state == 'pressed'
        self._state = 'normal'
        self._draw()
        if was_pressed and self._command:
            self._command()

    def set_state(self, state):
        """disabled 时淡色显示（仍可点击即忽略）。"""
        self._state = 'normal'
        self._draw()


class CollapsibleFrame(ttk.Labelframe):
    """可折叠参数区：点标题切换展开/收起。白色卡片感、圆角标题。"""

    def __init__(self, master, text='', icon='', default_open=True, **kw):
        super().__init__(master, text='', **kw)
        self._text_orig = text
        self._icon = icon
        self.body = ttk.Frame(self)
        self.body.pack(fill='x', padx=8, pady=6)
        self._open = default_open
        self._refresh_title()
        if not default_open:
            self.body.pack_forget()
        # 标题行整行可点（含箭头、图标、文字）
        self.title_bar = ttk.Frame(self, style='Card.TFrame' if False else 'TFrame')
        self._title_lbl = ttk.Label(self, style='TLabelframe.Label', cursor='hand2')
        self._title_lbl.place(x=10, y=-1)
        self.bind('<Button-1>', lambda e: self._toggle())

    def _toggle(self):
        self._open = not self._open
        if self._open:
            self.body.pack(fill='x', padx=8, pady=6)
        else:
            self.body.pack_forget()
        self._refresh_title()

    def _refresh_title(self):
        arrow = '▾' if self._open else '▸'
        text = '%s  %s%s' % (arrow, (self._icon + ' ' if self._icon else ''), self._text_orig)
        try:
            self._title_lbl.configure(text=text)
        except Exception:
            pass
        self.configure(text=text)

    def set_text(self, text):
        self._text_orig = text
        self._refresh_title()

    def widgets(self):
        """返回 body 内全部子控件（供禁用遍历）。"""
        return self.body.winfo_children()


# ---------------------------------------------------------------- 主窗口

class SpriteGui:
    """主窗口。"""

    def __init__(self, root):
        self.root = root
        self.root.title('视频转精灵表工具')
        self.root.geometry('1000x760')
        self.root.minsize(860, 620)
        self.msg_queue = queue.Queue()     # 工作线程 → 主线程 的消息队列
        self.worker = None                 # 后台处理线程
        self.cancel_event = threading.Event()
        self.processing = False

        # 设置（缓存根目录等）
        self.settings = self._load_settings()
        self.cache_root = self.settings.get('cache_root', '')
        if not self.cache_root:
            self.cache_root = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'sprite_cache')
        try:
            os.makedirs(self.cache_root, exist_ok=True)
        except Exception:
            pass

        # 视频元数据（用于「按目标 FPS」模式换算）
        self.video_fps = 0.0

        # 图廊缓存（保存缩略图 PhotoImage 引用，防止被 GC）
        self._thumbs = []

        self._build_ui()
        self._restore_controls()
        self.refresh_gallery()

    # ------------------------------------------------------------ 设置持久化

    def _settings_path(self):
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'settings.json')

    def _load_settings(self):
        import json
        try:
            with open(self._settings_path(), 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_settings(self):
        import json
        try:
            with open(self._settings_path(), 'w', encoding='utf-8') as f:
                json.dump(self.settings, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    # ------------------------------------------------------------ UI 构建

    def _build_ui(self):
        setup_theme(self.root)
        self.root.configure(bg=_BG)
        outer = tk.Frame(self.root, bg=_BG)
        outer.pack(fill='both', expand=True)

        # ---------- 第一行：深色标题栏（仿现代 IDE） ----------
        titlebar = tk.Frame(outer, bg=_TITLEBAR_BG, height=46)
        titlebar.pack(fill='x')
        titlebar.pack_propagate(False)
        # Logo 徽标（圆角小方块 + 图标）
        logo = tk.Canvas(titlebar, width=28, height=28, bg=_TITLEBAR_BG, highlightthickness=0)
        logo.pack(side='left', padx=(14, 6), pady=9)
        _rounded_rect(logo, 2, 2, 26, 26, 7, fill=_THEME)
        logo.create_text(14, 14, text='✦', fill='#FFFFFF', font=('Segoe UI Emoji', 11))
        tk.Label(titlebar, text='视频转精灵表工具', bg=_TITLEBAR_BG, fg=_TITLEBAR_FG,
                 font=('Microsoft YaHei UI', 12, 'bold')).pack(side='left')
        # 副标题
        tk.Label(titlebar, text='Video → Sprite Sheet', bg=_TITLEBAR_BG, fg='#9CA3AF',
                 font=('Segoe UI', 9)).pack(side='left', padx=(10, 0), pady=2)
        # 右侧设置按钮
        self.btn_settings = HoverButton(titlebar, text=' 设置', icon='⚙',
                                        command=self._toggle_settings_menu,
                                        tooltip='打开设置')
        self.btn_settings.pack(side='right', padx=(0, 14), pady=8)
        self._settings_menu = None

        # ---------- 第二行：视频选择（白色卡片式输入条） ----------
        videocard = tk.Frame(outer, bg=_CARD_BG, highlightthickness=1,
                             highlightbackground=_CARD_BORDER)
        videocard.pack(fill='x', padx=14, pady=(14, 6))
        vrow = tk.Frame(videocard, bg=_CARD_BG)
        vrow.pack(fill='x', padx=10, pady=8)
        tk.Label(vrow, text='🎬 视频文件', bg=_CARD_BG, fg=_TEXT,
                 font=('Microsoft YaHei UI', 9, 'bold')).pack(side='left')
        self.var_video = tk.StringVar()
        self.ent_video = ttk.Entry(vrow, textvariable=self.var_video, state='readonly')
        self.ent_video.pack(side='left', fill='x', expand=True, padx=10)
        self.btn_browse = ttk.Button(vrow, text='浏览…', command=self.browse_video)
        self.btn_browse.pack(side='left')

        # ---------- 可折叠参数区 ----------
        self._build_param_frames(outer)

        # ---------- 按钮行（开始/停止，主按钮醒目） ----------
        btnrow = ttk.Frame(outer, padding=(14, 6))
        btnrow.pack(fill='x')
        self.btn_start = ttk.Button(btnrow, text='▶ 开始处理', style='Accent.TButton',
                                    command=self.start_processing)
        self.btn_start.pack(side='left')
        self.btn_cancel = ttk.Button(btnrow, text='■ 停止/取消', command=self.cancel_processing,
                                     state='disabled')
        self.btn_cancel.pack(side='left', padx=8)

        # ---------- 输出图廊（主内容区，expand） ----------
        gallery_wrap = tk.Frame(outer, bg=_CARD_BG, highlightthickness=1,
                                highlightbackground=_CARD_BORDER)
        gallery_wrap.pack(fill='both', expand=True, padx=14, pady=6)
        gal_head = tk.Frame(gallery_wrap, bg=_CARD_BG)
        gal_head.pack(fill='x', padx=12, pady=(8, 2))
        tk.Label(gal_head, text='🖼 输出图廊', bg=_CARD_BG, fg=_TEXT,
                 font=('Microsoft YaHei UI', 10, 'bold')).pack(side='left')
        self.gal_count = tk.Label(gal_head, text='', bg=_CARD_BG, fg=_TEXT_MUTED,
                                  font=('Microsoft YaHei UI', 9))
        self.gal_count.pack(side='right')
        # 滚动容器
        self.gal_canvas = tk.Canvas(gallery_wrap, highlightthickness=0, bg=_CARD_BG)
        self.gal_vbar = ttk.Scrollbar(gallery_wrap, orient='vertical', command=self.gal_canvas.yview)
        self.gal_canvas.configure(yscrollcommand=self.gal_vbar.set)
        self.gal_vbar.pack(side='right', fill='y')
        self.gal_canvas.pack(side='left', fill='both', expand=True, padx=(4, 0), pady=(0, 4))
        self.gal_inner = tk.Frame(self.gal_canvas, bg=_CARD_BG)
        self._gal_window = self.gal_canvas.create_window((0, 0), window=self.gal_inner, anchor='nw')
        self.gal_inner.bind('<Configure>',
                            lambda e: self.gal_canvas.configure(scrollregion=self.gal_canvas.bbox('all')))
        self.gal_canvas.bind('<Configure>', self._gallery_on_canvas_resize)
        self.gal_inner.bind('<MouseWheel>', lambda e: self.gal_canvas.yview_scroll(int(-e.delta / 120), 'units'))
        self.gal_canvas.bind('<MouseWheel>', lambda e: self.gal_canvas.yview_scroll(int(-e.delta / 120), 'units'))

        # ---------- 进度 + 状态 ----------
        progrow = ttk.Frame(outer, padding=(14, 8))
        progrow.pack(fill='x')
        self.progress = ttk.Progressbar(progrow, mode='determinate')
        self.progress.pack(side='left', fill='x', expand=True)
        # ① 帧计数标签：只显示「第 x / N 帧」，空闲为空，不与状态栏重复
        self.prog_label = ttk.Label(progrow, text='', width=22, style='Sub.TLabel')
        self.prog_label.pack(side='left', padx=10)
        # ② 底部状态栏：唯一的状态指示（就绪/处理中/完成/失败/取消）
        self.status = tk.Label(outer, text='● 就绪', anchor='w', bg=_BG, fg=_TEXT_SUB,
                               font=('Microsoft YaHei UI', 9), padx=14)
        self.status.pack(fill='x')

        # ---------- 运行日志（可折叠，默认折叠） ----------
        self.logframe = CollapsibleFrame(outer, text='运行日志', icon='📄', default_open=False, padding=6)
        self.logframe.pack(fill='x', padx=14, pady=(0, 10))
        self.txt_log = tk.Text(self.logframe.body, height=7, state='disabled', wrap='word',
                               bg='#F9FAFB', fg=_TEXT, relief='flat',
                               font=('Microsoft YaHei UI', 9))
        self.txt_log.pack(side='left', fill='both', expand=True)
        sb = ttk.Scrollbar(self.logframe.body, command=self.txt_log.yview)
        sb.pack(side='right', fill='y')
        self.txt_log.configure(yscrollcommand=sb.set)

        # ---------- 拖拽支持（可选） ----------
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

    def _build_param_frames(self, outer):
        """三个可折叠参数区 + 各自控件。"""
        # ---------- 背景去除（默认展开） ----------
        box = CollapsibleFrame(outer, text='背景去除', icon='🎨', default_open=True, padding=8)
        box.pack(fill='x', padx=14, pady=(6, 0))
        self.coll_bg = box
        ttk.Label(box.body, text='背景色 RGB:').grid(row=0, column=0, sticky='w')
        self.bg_vars = [tk.IntVar(value=255), tk.IntVar(value=255), tk.IntVar(value=255)]
        self.bg_spins = []
        for i, var in enumerate(self.bg_vars):
            sp = ttk.Spinbox(box.body, from_=0, to=255, textvariable=var, width=5,
                             command=lambda: self._refresh_bg_preview())
            sp.grid(row=0, column=1 + i, padx=2)
            sp.bind('<KeyRelease>', lambda e: self._refresh_bg_preview())
            self.bg_spins.append(sp)
        self.bg_canvas = tk.Canvas(box.body, width=32, height=24, highlightthickness=1,
                                   highlightbackground='#999', bg='#FFFFFF', cursor='hand2')
        self.bg_canvas.grid(row=0, column=4, padx=(10, 4))
        self.bg_canvas.bind('<Button-1>', lambda e: self._pick_color())
        ttk.Label(box.body, text='（点击色块可拾色）').grid(row=0, column=5, sticky='w')
        ttk.Label(box.body, text='容差阈值:').grid(row=1, column=0, sticky='w', pady=(6, 0))
        self.var_tol = tk.IntVar(value=30)
        self.tol_scale = ttk.Scale(box.body, from_=0, to=100, variable=self.var_tol,
                                   command=lambda v: self._tol_label_refresh())
        self.tol_scale.grid(row=1, column=1, columnspan=3, sticky='we', padx=4, pady=(6, 0))
        self.tol_label = ttk.Label(box.body, text='30（建议 10-50）', width=18)
        self.tol_label.grid(row=1, column=4, sticky='w', pady=(6, 0))
        self._refresh_bg_preview()

        # ---------- 精灵表设置（默认折叠，腾出图廊空间） ----------
        box = CollapsibleFrame(outer, text='精灵表设置', icon='🧩', default_open=False, padding=8)
        box.pack(fill='x', padx=14, pady=(6, 0))
        self.coll_sheet = box
        ttk.Label(box.body, text='网格列数:').grid(row=0, column=0, sticky='w')
        self.var_cols = tk.IntVar(value=8)
        ttk.Spinbox(box.body, from_=1, to=20, textvariable=self.var_cols, width=5).grid(row=0, column=1, padx=4)
        ttk.Label(box.body, text='帧间距:').grid(row=0, column=2, sticky='w')
        self.var_gap = tk.IntVar(value=2)
        ttk.Spinbox(box.body, from_=0, to=50, textvariable=self.var_gap, width=5).grid(row=0, column=3, padx=4)
        ttk.Label(box.body, text='外边距:').grid(row=0, column=4, sticky='w')
        self.var_margin = tk.IntVar(value=4)
        ttk.Spinbox(box.body, from_=0, to=50, textvariable=self.var_margin, width=5).grid(row=0, column=5, padx=4)
        ttk.Label(box.body, text='画布尺寸:').grid(row=1, column=0, sticky='w', pady=(6, 0))
        self.var_auto_canvas = tk.BooleanVar(value=True)
        ttk.Checkbutton(box.body, text='自动计算（推荐）', variable=self.var_auto_canvas,
                        command=self._sync_canvas_widgets).grid(row=1, column=1, columnspan=2, sticky='w', pady=(6, 0))
        self.var_cw = tk.IntVar(value=128)
        self.var_ch = tk.IntVar(value=128)
        ttk.Label(box.body, text='宽:').grid(row=1, column=3, sticky='e', pady=(6, 0))
        self.spin_cw = ttk.Spinbox(box.body, from_=1, to=4096, textvariable=self.var_cw, width=6)
        self.spin_cw.grid(row=1, column=4, padx=2, pady=(6, 0))
        ttk.Label(box.body, text='高:').grid(row=1, column=5, sticky='e', pady=(6, 0))
        self.spin_ch = ttk.Spinbox(box.body, from_=1, to=4096, textvariable=self.var_ch, width=6)
        self.spin_ch.grid(row=1, column=6, padx=2, pady=(6, 0))
        self._sync_canvas_widgets()

        # ---------- 高级参数（默认折叠） ----------
        box = CollapsibleFrame(outer, text='高级参数（可选）', icon='⚙️', default_open=False, padding=8)
        box.pack(fill='x', padx=14, pady=(6, 0))
        self.coll_adv = box
        ttk.Label(box.body, text='羽化宽度:').grid(row=0, column=0, sticky='w')
        self.var_feather = tk.IntVar(value=0)
        ttk.Spinbox(box.body, from_=0, to=20, textvariable=self.var_feather, width=5).grid(row=0, column=1, sticky='w', padx=4)
        ttk.Label(box.body, text='Alpha 截断阈值:').grid(row=0, column=2, sticky='w', padx=(10, 0))
        self.var_alpha_cut = tk.IntVar(value=40)
        ttk.Spinbox(box.body, from_=0, to=255, textvariable=self.var_alpha_cut, width=5).grid(row=0, column=3, sticky='w', padx=4)
        ttk.Label(box.body, text='最小连通域面积:').grid(row=1, column=0, sticky='w', pady=(6, 0))
        self.var_min_area = tk.IntVar(value=200)
        ttk.Spinbox(box.body, from_=0, to=100000, increment=50, textvariable=self.var_min_area, width=7).grid(row=1, column=1, sticky='w', padx=4, pady=(6, 0))
        ttk.Label(box.body, text='保留主体数:').grid(row=1, column=2, sticky='w', padx=(10, 0), pady=(6, 0))
        self.var_top_n = tk.IntVar(value=1)
        ttk.Spinbox(box.body, from_=1, to=5, textvariable=self.var_top_n, width=5).grid(row=1, column=3, sticky='w', padx=4, pady=(6, 0))
        self.var_keep_frames = tk.BooleanVar(value=True)
        ttk.Checkbutton(box.body, text='保留中间帧（frames/）', variable=self.var_keep_frames)\
            .grid(row=2, column=0, columnspan=4, sticky='w', pady=(6, 0))

    # ------------------------------------------------------------ 抽帧设置弹窗

    def open_frame_settings(self):
        """「设置→抽帧设置」模态弹窗：控件与联动从主页迁入此处。"""
        win = tk.Toplevel(self.root)
        win.title('抽帧设置')
        win.transient(self.root)
        win.resizable(False, False)
        win.grab_set()
        frame = ttk.Frame(win, padding=16)
        frame.pack(fill='both', expand=True)

        ttk.Label(frame, text='抽帧模式:').grid(row=0, column=0, sticky='w')
        mode_map = {'每 N 帧抽 1 帧': 'frame', '每 N 秒抽 1 帧': 'second', '按目标 FPS': 'fps'}
        self.mode_combo = ttk.Combobox(frame, state='readonly', width=20,
                                       values=['每 N 帧抽 1 帧', '每 N 秒抽 1 帧', '按目标 FPS'])
        self.mode_combo.current(0)
        self.mode_combo.grid(row=0, column=1, sticky='w', padx=4)
        self.mode_combo.bind('<<ComboboxSelected>>', lambda e: self._sync_mode_widgets())

        self.frame = ttk.Frame(frame)
        self.frame.grid(row=1, column=0, columnspan=2, sticky='w', pady=(6, 0))
        self.spin_interval = None
        self.fps_scale = None
        self.fps_label = None
        self._sync_mode_widgets()

        ttk.Label(frame, text='开始时间（秒）:').grid(row=2, column=0, sticky='w', pady=(6, 0))
        self.var_start = tk.StringVar(value='')
        ttk.Entry(frame, textvariable=self.var_start, width=12).grid(row=2, column=1, sticky='w', padx=4, pady=(6, 0))
        ttk.Label(frame, text='结束时间（秒）:').grid(row=3, column=0, sticky='w', pady=(6, 0))
        self.var_end = tk.StringVar(value='')
        ttk.Entry(frame, textvariable=self.var_end, width=12).grid(row=3, column=1, sticky='w', padx=4, pady=(6, 0))
        ttk.Label(frame, text='（留空 = 不限）').grid(row=4, column=0, columnspan=2, sticky='w', pady=(2, 0))

        # FPS 换算依赖视频 fps：弹窗打开时若已选视频则刷新提示
        if self.video_fps and self.video_fps > 0:
            self._fps_label_refresh()

        btnrow = ttk.Frame(frame)
        btnrow.grid(row=5, column=0, columnspan=2, sticky='e', pady=(14, 0))

        def _ok():
            # 校验间隔与时间
            err = self._validate_frame_inputs()
            if err:
                messagebox.showerror('抽帧设置', err, parent=win)
                return
            # 记录当前值（处理时读取），保存为最近一次设置
            self.settings['last_frame_settings'] = {
                'mode': self.mode_combo.get(),
                'interval': self.spin_interval.get() if self.spin_interval is not None else None,
                'target_fps': int(self.fps_scale.get()) if self.fps_scale is not None else None,
                'start': self.var_start.get(),
                'end': self.var_end.get(),
            }
            self._save_settings()
            win.destroy()

        ttk.Button(btnrow, text='确定', command=_ok).pack(side='left')
        ttk.Button(btnrow, text='取消', command=win.destroy).pack(side='left', padx=8)

    def _validate_frame_inputs(self):
        """抽帧弹窗输入校验，返回错误信息（无错误返回 None）。"""
        mode_map = {'每 N 帧抽 1 帧': 'frame', '每 N 秒抽 1 帧': 'second', '按目标 FPS': 'fps'}
        mode = mode_map[self.mode_combo.get()]
        try:
            if mode in ('frame', 'second'):
                val = float(self.spin_interval.get())
                if val <= 0:
                    raise ValueError
        except (ValueError, tk.TclError):
            return '间隔数值必须是合法正数'
        try:
            start_s = self.var_start.get().strip()
            end_s = self.var_end.get().strip()
            start = float(start_s) if start_s else None
            end = float(end_s) if end_s else None
        except ValueError:
            return '开始/结束时间必须是数字或留空'
        if start is not None and start < 0:
            return '开始时间不能为负数'
        if start is not None and end is not None and start >= end:
            return '开始时间必须小于结束时间'
        return None

    # ------------------------------------------------------------ 设置菜单 + 输出目录弹窗

    def _toggle_settings_menu(self):
        if self._settings_menu is not None:
            try:
                self._settings_menu.destroy()
            except Exception:
                pass
            self._settings_menu = None
            return
        # 自绘下拉面板：两行（输出目录 / 抽帧设置）
        menu = tk.Toplevel(self.root)
        menu.wm_overrideredirect(True)
        x = self.btn_settings.winfo_rootx()
        y = self.btn_settings.winfo_rooty() + self.btn_settings.winfo_height() + 4
        menu.wm_geometry('+%d+%d' % (x, y))
        menu.configure(bg='#FFFFFF', highlightthickness=1, highlightbackground=_BORDER)
        self._settings_menu = menu

        def _make_item(text, hint, cmd):
            row = tk.Frame(menu, bg='#FFFFFF', cursor='hand2')
            row.pack(fill='x')
            lbl = tk.Label(row, text=text, bg='#FFFFFF', fg=_TEXT,
                           font=('Microsoft YaHei UI', 10), anchor='w')
            lbl.pack(side='left', padx=(12, 6), pady=8)
            hintlbl = tk.Label(row, text=hint, bg='#FFFFFF', fg=_TEXT_MUTED,
                               font=('Microsoft YaHei UI', 9))
            hintlbl.pack(side='right', padx=12)
            for w in (row, lbl, hintlbl):
                w.bind('<Enter>', lambda e, r=row: (r.configure(bg=_HOVER_BG),
                                                    [c.configure(bg=_HOVER_BG) for c in r.winfo_children()]))
                w.bind('<Leave>', lambda e, r=row: (r.configure(bg='#FFFFFF'),
                                                    [c.configure(bg='#FFFFFF') for c in r.winfo_children()]))
                w.bind('<Button-1>', lambda e, c=cmd: self._settings_menu_action(c))
            return row

        _make_item('📂 输出目录…', '设置缓存根目录', 'output')
        _make_item('🎞 抽帧设置…', '设置抽帧参数', 'frames')
        menu.bind('<FocusOut>', lambda e: self._close_settings_menu())

    def _settings_menu_action(self, action):
        self._close_settings_menu()
        if action == 'output':
            self.open_output_settings()
        elif action == 'frames':
            self.open_frame_settings()

    def _close_settings_menu(self):
        if self._settings_menu is not None:
            try:
                self._settings_menu.destroy()
            except Exception:
                pass
            self._settings_menu = None

    def open_output_settings(self):
        """「设置→输出目录」模态弹窗。"""
        win = tk.Toplevel(self.root)
        win.title('输出目录设置')
        win.transient(self.root)
        win.resizable(False, False)
        win.grab_set()
        frame = ttk.Frame(win, padding=16)
        frame.pack(fill='both', expand=True)

        ttk.Label(frame, wraplength=420, justify='left',
                  text='所有处理结果（精灵表、序列帧、日志）将缓存在下方目录中，'
                       '页面图廊会列出其中的精灵表。').grid(row=0, column=0, columnspan=3, sticky='w')
        ttk.Label(frame, text='缓存目录:').grid(row=1, column=0, sticky='w', pady=(10, 0))
        var = tk.StringVar(value=self.cache_root)
        ent = ttk.Entry(frame, textvariable=var, width=42)
        ent.grid(row=1, column=1, sticky='we', padx=4, pady=(10, 0))

        def _browse():
            p = filedialog.askdirectory(parent=win, title='选择缓存目录')
            if p:
                var.set(p)

        ttk.Button(frame, text='浏览…', command=_browse).grid(row=1, column=2, pady=(10, 0))
        var_default = tk.BooleanVar(value=self.settings.get('use_default_cache', True))
        ttk.Checkbutton(frame, text='设为默认（下次启动自动载入）', variable=var_default)\
            .grid(row=2, column=0, columnspan=3, sticky='w', pady=(10, 0))

        btnrow = ttk.Frame(frame)
        btnrow.grid(row=3, column=0, columnspan=3, sticky='e', pady=(14, 0))

        def _ok():
            path = var.get().strip()
            if not path:
                messagebox.showerror('输出目录设置', '请选择或输入缓存目录', parent=win)
                return
            if not os.path.isdir(path):
                # 目录不存在：询问是否创建
                if not messagebox.askyesno('输出目录设置', '目录不存在：\n%s\n是否创建？' % path, parent=win):
                    return
                try:
                    os.makedirs(path, exist_ok=True)
                except Exception as e:
                    messagebox.showerror('输出目录设置', '无法创建目录：%s\n（%s）' % (path, e), parent=win)
                    return
            self.cache_root = path
            self.settings['cache_root'] = path
            self.settings['use_default_cache'] = bool(var_default.get())
            self._save_settings()
            win.destroy()
            self.refresh_gallery()

        ttk.Button(btnrow, text='确定', command=_ok).pack(side='left')
        ttk.Button(btnrow, text='取消', command=win.destroy).pack(side='left', padx=8)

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
        """切换抽帧模式时重建间隔输入控件。"""
        for w in self.frame.winfo_children():
            w.destroy()
        self.spin_interval = None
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
            fps_frame = ttk.Frame(self.frame)
            fps_frame.pack(side='left', fill='x', expand=True, padx=4)
            self.fps_scale = ttk.Scale(fps_frame, from_=1, to=30, orient='horizontal')
            self.fps_scale.set(12)
            self.fps_scale.configure(command=lambda v: self._fps_label_refresh())
            self.fps_scale.pack(side='left', fill='x', expand=True)
            self.fps_label = ttk.Label(fps_frame, width=28, text='')
            self.fps_label.pack(side='left', padx=6)
            self.fps_label.bind('<Button-1>', lambda e: self._fps_label_refresh())
        self._fps_label_refresh()

    def _fps_label_refresh(self):
        # 抽帧设置弹窗未打开时无相关控件，直接跳过
        if not hasattr(self, 'mode_combo') or self.mode_combo is None:
            return
        if self.mode_combo.get() == '按目标 FPS' and self.fps_scale is not None:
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

    def _on_video_selected(self):
        path = self.var_video.get().strip()
        self.btn_start.configure(state='normal' if path else 'disabled')
        try:
            cap = __import__('cv2').VideoCapture(path)
            self.video_fps = cap.get(__import__('cv2').CAP_PROP_FPS) or 0.0
            cap.release()
        except Exception:
            self.video_fps = 0.0
        self._fps_label_refresh()

    # ------------------------------------------------------------ 处理流程

    def _gather_config(self):
        """从控件收集并校验参数，返回 Config；不合法时弹窗提示并返回 None。"""
        video = self.var_video.get().strip()
        if not video:
            messagebox.showerror('视频转精灵表工具', '请先选择视频文件')
            return None
        if not os.path.isfile(video):
            messagebox.showerror('视频转精灵表工具', '视频文件不存在：\n%s' % video)
            return None
        # 缓存根目录校验：不可用则打开「输出目录设置」
        if not self.cache_root:
            messagebox.showerror('视频转精灵表工具', '尚未设置缓存目录，请先在 设置→输出目录 中设置')
            self.open_output_settings()
            return None
        try:
            os.makedirs(self.cache_root, exist_ok=True)
        except Exception as e:
            messagebox.showerror('视频转精灵表工具', '缓存目录不可用：\n%s\n（%s）' % (self.cache_root, e))
            self.open_output_settings()
            return None

        # 生成批次目录名：YYYYMMDD-HHMMSS_<视频名去扩展名>
        ts = datetime.now().strftime('%Y%m%d-%H%M%S')
        video_name = os.path.splitext(os.path.basename(video))[0]
        batch_dir = os.path.join(self.cache_root, '%s_%s' % (ts, video_name))
        try:
            os.makedirs(batch_dir, exist_ok=True)
        except Exception as e:
            messagebox.showerror('视频转精灵表工具', '无法创建批次目录：\n%s\n（%s）' % (batch_dir, e))
            return None

        # 抽帧参数（从「设置→抽帧设置」弹窗保存的最近一次值读取）
        last = self.settings.get('last_frame_settings', {})
        mode_label = last.get('mode', '每 N 帧抽 1 帧')
        mode_map = {'每 N 帧抽 1 帧': 'frame', '每 N 秒抽 1 帧': 'second', '按目标 FPS': 'fps'}
        mode = mode_map.get(mode_label, 'frame')
        interval = 2.0
        target_fps = 12.0
        try:
            if mode in ('frame', 'second'):
                interval = float(last.get('interval') or 2.0)
            elif last.get('target_fps') is not None:
                target_fps = float(last['target_fps'])
            if interval <= 0:
                raise ValueError
        except (ValueError, TypeError):
            messagebox.showerror('视频转精灵表工具', '请先在 设置→抽帧设置 中确认抽帧参数')
            self.open_frame_settings()
            return None

        start = None
        end = None
        try:
            if last.get('start', '').strip():
                start = float(last['start'])
            if last.get('end', '').strip():
                end = float(last['end'])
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

        # 其余参数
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
            video_path=video, output_dir=batch_dir,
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
        self.status.configure(text='处理中…', fg=_THEME)
        self.progress.configure(value=0)
        self.prog_label.configure(text='第 0 / ? 帧', foreground=_THEME)
        self._append_log('===== 开始处理：%s =====' % config.video_path)
        self._append_log('缓存批次：%s' % config.output_dir)

        # 配置引擎日志：写入批次 run.log + 入队 UI
        core.setup_core_logging(config.output_dir, queue=self.msg_queue)

        self.worker = threading.Thread(target=self._run_worker, args=(config,), daemon=True)
        self.worker.start()

    def _run_worker(self, config):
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
            self.status.configure(text='正在取消…', fg=_TEXT_SUB)

    # ------------------------------------------------------------ 输出图廊

    def refresh_gallery(self):
        """重建图廊卡片（处理完成/删除/改缓存根后调用）。"""
        # 清空旧卡片
        for w in self.gal_inner.winfo_children():
            w.destroy()
        self._thumbs = []
        entries = core.list_cache_entries(self.cache_root)
        self.gal_count.configure(text='%d 个结果' % len(entries) if entries else '')
        if not entries:
            empty = tk.Frame(self.gal_inner, bg=_CARD_BG)
            empty.pack(expand=True, fill='both')
            tk.Label(empty, text='🖼', bg=_CARD_BG, fg=_TEXT_MUTED,
                     font=('Segoe UI Emoji', 40)).pack(pady=(60, 6))
            tk.Label(empty, text='处理完成后，精灵表将显示在这里', bg=_CARD_BG, fg=_TEXT_MUTED,
                     font=('Microsoft YaHei UI', 11)).pack()
            tk.Label(empty, text='选择视频 → 开始处理，结果会缓存在 设置→输出目录 指定的目录中',
                     bg=_CARD_BG, fg=_TEXT_MUTED, font=('Microsoft YaHei UI', 9)).pack(pady=(4, 0))
            return
        for entry in entries:
            self._make_card(entry)
        self._layout_cards(list(self.gal_inner.winfo_children()))

    def _layout_cards(self, cards):
        """把卡片按可用宽度自动换行排布。"""
        cards = [c for c in cards if isinstance(c, tk.Frame)]
        if not cards:
            return
        for c in cards:
            c.pack_forget()
        avail = max(self.gal_canvas.winfo_width() - 16, 240)
        per_row = max(1, avail // (224 + 16))
        for i, c in enumerate(cards):
            r, col = divmod(i, per_row)
            c.grid(row=r, column=col, padx=8, pady=10, sticky='n')

    def _gallery_on_canvas_resize(self, e):
        cards = [c for c in self.gal_inner.winfo_children() if isinstance(c, tk.Frame)]
        if cards:
            self._layout_cards(cards)

    def _make_card(self, entry):
        """构建一张图廊卡片（白色、圆角感、hover 高亮）。"""
        card = tk.Frame(self.gal_inner, bg=_CARD_BG, highlightthickness=1,
                        highlightbackground=_CARD_BORDER, width=224, height=196)
        card.pack_propagate(False)
        card.grid_propagate(False)

        # 缩略图
        img = None
        try:
            from PIL import Image, ImageTk
            im = Image.open(entry['sheet_path'])
            im.thumbnail((200, 116), Image.LANCZOS)
            im2 = Image.alpha_composite(_checkerboard_background(im.size), im.convert('RGBA')).convert('RGB')
            img = ImageTk.PhotoImage(im2)
            self._thumbs.append(img)  # 保持引用防 GC
        except Exception:
            img = None
        if img:
            img_frame = tk.Frame(card, bg=_CARD_BG)
            img_frame.pack(fill='x', pady=(8, 2))
            lbl_img = tk.Label(img_frame, image=img, bg=_CARD_BG, cursor='hand2')
            lbl_img.pack()
        else:
            tk.Label(card, text='（无法预览）', bg=_CARD_BG, fg=_TEXT_MUTED).pack(pady=14)

        # 信息行
        video_name = entry['video_name']
        created = datetime.fromtimestamp(entry['created']).strftime('%Y-%m-%d %H:%M') if entry['created'] else ''
        tk.Label(card, text=video_name, bg=_CARD_BG, fg=_TEXT,
                 font=('Microsoft YaHei UI', 9, 'bold')).pack()
        tk.Label(card, text=created, bg=_CARD_BG, fg=_TEXT_MUTED,
                 font=('Microsoft YaHei UI', 8)).pack()

        # 尺寸行（读 meta）
        stats = entry['stats']
        size_txt = ''
        if stats.get('sheet_size'):
            w, h = stats['sheet_size']
            size_txt = '%dx%d' % (w, h)
        if stats.get('success_frames'):
            size_txt += ' · %d帧' % stats['success_frames']
        if entry['params'].get('cols'):
            size_txt += ' · %d列' % entry['params']['cols']
        tk.Label(card, text=size_txt or '', bg=_CARD_BG, fg=_TEXT_SUB,
                 font=('Microsoft YaHei UI', 8)).pack()

        # 按钮行
        btns = tk.Frame(card, bg=_CARD_BG)
        btns.pack(pady=(6, 8))
        ttk.Button(btns, text='👁 查看', style='Ghost.TButton',
                   command=lambda e=entry: self.view_big_image(e)).pack(side='left', padx=3)
        ttk.Button(btns, text='💾 保存', style='Ghost.TButton',
                   command=lambda e=entry: self.save_batch(e)).pack(side='left', padx=3)
        ttk.Button(btns, text='🗑 删除', style='Ghost.TButton',
                   command=lambda e=entry: self.delete_batch(e)).pack(side='left', padx=3)

        # hover 高亮边框（拟「提起」效果）
        def _on_enter(e):
            card.configure(highlightbackground=_THEME)
        def _on_leave(e):
            card.configure(highlightbackground=_CARD_BORDER)
        bind_targets = [card]
        if img:
            bind_targets.append(lbl_img)
        for w in bind_targets:
            w.bind('<Enter>', _on_enter)
            w.bind('<Leave>', _on_leave)
        if img:
            lbl_img.bind('<Double-Button-1>', lambda e, ent=entry: self.view_big_image(ent))
        return card

    def view_big_image(self, entry):
        """弹窗按实际尺寸显示大图（超屏缩放），带保存/删除/关闭。"""
        from PIL import Image, ImageTk
        win = tk.Toplevel(self.root)
        win.title('精灵表预览 - %s' % entry['video_name'])
        win.transient(self.root)
        try:
            im = Image.open(entry['sheet_path'])
        except Exception as e:
            messagebox.showerror('视频转精灵表工具', '无法打开图片：%s' % e, parent=win)
            win.destroy()
            return
        # 超屏缩放
        sw = self.root.winfo_screenwidth() - 80
        sh = self.root.winfo_screenheight() - 140
        if im.width > sw or im.height > sh:
            ratio = min(sw / im.width, sh / im.height)
            im = im.resize((int(im.width * ratio), int(im.height * ratio)), Image.LANCZOS)
        # 棋盘格底纹 + 原图
        im2 = Image.alpha_composite(_checkerboard_background(im.size), im.convert('RGBA')).convert('RGB')
        photo = ImageTk.PhotoImage(im2)
        win._photo = photo  # 防 GC
        lbl = tk.Label(win, image=photo, bg=_BG)
        lbl.pack(padx=10, pady=10)
        # 信息条
        info = ' %s · %s · %s帧 · %d列 · %s×%s ' % (
            entry['video_name'],
            datetime.fromtimestamp(entry['created']).strftime('%Y-%m-%d %H:%M'),
            entry['stats'].get('success_frames', '?'),
            entry['params'].get('cols', '?'),
            entry['stats'].get('sheet_size', ['?', '?'])[0],
            entry['stats'].get('sheet_size', ['?', '?'])[1],
        )
        tk.Label(win, text=info.strip(), bg=_BG, fg=_TEXT_SUB,
                 font=('Microsoft YaHei UI', 9)).pack()
        bar = ttk.Frame(win)
        bar.pack(pady=(8, 10))
        ttk.Button(bar, text='💾 保存…', command=lambda: (self.save_batch(entry), win.destroy())).pack(side='left', padx=4)
        ttk.Button(bar, text='🗑 删除', command=lambda: (self.delete_batch(entry), win.destroy())).pack(side='left', padx=4)
        ttk.Button(bar, text='关闭', command=win.destroy).pack(side='left', padx=4)

    def save_batch(self, entry):
        """保存：选目标目录，把精灵表 + 序列帧一起导出到 目标/<视频名>/。"""
        dest_root = filedialog.askdirectory(parent=self.root, title='选择保存位置')
        if not dest_root:
            return
        dest = os.path.join(dest_root, entry['video_name'])
        try:
            os.makedirs(dest, exist_ok=True)
            shutil.copy2(entry['sheet_path'], os.path.join(dest, 'sprite_sheet.png'))
            src_frames = os.path.join(entry['batch_dir'], 'frames')
            if os.path.isdir(src_frames):
                shutil.copytree(src_frames, os.path.join(dest, 'frames'), dirs_exist_ok=True)
            # 顺带复制 meta.json 供存档
            if os.path.isfile(entry['meta_path']):
                shutil.copy2(entry['meta_path'], os.path.join(dest, 'meta.json'))
        except Exception as e:
            messagebox.showerror('视频转精灵表工具', '保存失败：\n%s' % e)
            return
        messagebox.showinfo('视频转精灵表工具', '已保存到：\n%s\n（精灵表 + 序列帧）' % dest)

    def delete_batch(self, entry):
        """删除缓存批次目录（确认后）。"""
        if not messagebox.askyesno('视频转精灵表工具',
                                   '确定删除该批次？\n%s\n（将同时删除其序列帧与日志）' % entry['batch_dir']):
            return
        try:
            shutil.rmtree(entry['batch_dir'])
        except Exception as e:
            messagebox.showerror('视频转精灵表工具', '删除失败：\n%s' % e)
            return
        self.refresh_gallery()

    # ------------------------------------------------------------ 控件状态

    def _all_param_widgets(self):
        """收集所有需要禁用的参数控件。"""
        widgets = []
        for coll in (self.coll_bg, self.coll_sheet, self.coll_adv):
            for w in coll.widgets():
                widgets.append(w)
        return widgets

    def _set_controls_enabled(self, enabled):
        state = 'normal' if enabled else 'disabled'
        for w in self._all_param_widgets():
            try:
                if isinstance(w, ttk.Combobox):
                    w.configure(state='readonly' if enabled else 'disabled')
                elif isinstance(w, (ttk.Button, ttk.Entry, ttk.Spinbox, ttk.Scale, ttk.Checkbutton)):
                    w.configure(state=state)
            except tk.TclError:
                pass
        # 浏览按钮
        try:
            self.btn_browse.configure(state=state)
        except Exception:
            pass
        # 设置按钮（处理中禁用菜单，抽帧设置不可改）
        self.btn_settings.set_state(enabled)
        self._sync_canvas_widgets()
        if not enabled:
            try:
                self.spin_cw.configure(state='disabled')
                self.spin_ch.configure(state='disabled')
            except Exception:
                pass

    def _restore_controls(self):
        self.btn_start.configure(state='normal' if self.var_video.get().strip() else 'disabled')
        self.btn_cancel.configure(state='disabled')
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
                    self.prog_label.configure(text='第 %d / %d 帧' % (msg[1], msg[2]))
                elif kind == 'log':
                    self._append_log(msg[1])
                elif kind == 'done':
                    self._on_done(msg[1])
                elif kind == 'error':
                    self._on_error(msg[1])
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
        self.status.configure(text='● 已完成', fg=_SUCCESS)
        # 帧计数标签显示最终成功帧数，状态交给底部状态栏
        self.prog_label.configure(text='完成 · %d 帧' % stats.success_frames, foreground=_TEXT_SUB)
        self.progress.configure(value=stats.attempted_frames or 1)
        self._append_log('===== 处理完成（耗时 %.2f 秒） =====' % stats.elapsed)
        self._append_log('视频总帧数：%d' % stats.total_frames)
        self._append_log('实际抽帧数：%d（尝试 %d，损坏 %d）' % (
            stats.sampled_frames, stats.attempted_frames, stats.damaged_frames))
        self._append_log('成功帧数：%d（空帧 %d，画布过小跳过 %d，异常 %d）' % (
            stats.success_frames, stats.empty_frames, stats.too_small_frames, stats.failed_frames))
        self._append_log('画布尺寸：%dx%d' % stats.canvas_size)
        self._append_log('精灵表尺寸：%dx%d' % stats.sheet_size)
        self._append_log('缓存批次：%s' % stats.batch_dir)
        self._restore_controls()
        self.refresh_gallery()
        messagebox.showinfo('视频转精灵表工具',
                            '处理完成！\n已缓存到：%s\n（用时 %.2f 秒）' % (stats.batch_dir, stats.elapsed))

    def _on_error(self, msg):
        self.processing = False
        self.status.configure(text='● 处理失败', fg=_DANGER)
        self._append_log('处理失败：%s' % msg)
        self._restore_controls()
        messagebox.showerror('视频转精灵表工具', '处理失败：\n%s' % msg)

    def _on_cancel(self):
        self.processing = False
        self.status.configure(text='● 已取消', fg=_TEXT_SUB)
        self.prog_label.configure(text='', foreground=_TEXT_SUB)
        self._append_log('已取消（已保留已生成的结果）')
        self._restore_controls()
        self.refresh_gallery()

    # ------------------------------------------------------------ 关闭保护

    def _on_close(self):
        if self.processing:
            if not messagebox.askyesno('视频转精灵表工具', '处理尚未完成，确定退出？'):
                return
            self.cancel_event.set()
            if self.worker is not None:
                self.worker.join(timeout=5)
        try:
            self.root.destroy()
        except Exception:
            pass
        os._exit(0)


def main():
    root = TkinterDnD.Tk() if _HAVE_DND else tk.Tk()
    SpriteGui(root)
    root.mainloop()
    os._exit(0)


if __name__ == '__main__':
    main()
