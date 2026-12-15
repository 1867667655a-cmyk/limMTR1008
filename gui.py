from __future__ import annotations

import builtins
import inspect
import math
import queue
import re
import sys
import threading
import time
import tkinter as tk
import traceback
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable, Dict, List, Optional, Tuple

from engine import (
    Action,
    Character,
    Coin,
    CombatEngine,
    EventType,
    Skill,
    load_character_from_file,
    load_characters_from_dir,
)

try:
    from engine import UndoSelectionRequest
except ImportError:
    from engine.combat import UndoSelectionRequest

try:
    from engine import NullAudioBackend
except ImportError:
    NullAudioBackend = None  # type: ignore[assignment,misc]

try:
    from PIL import Image, ImageTk

    _HAS_PIL = True
except ImportError:
    Image = None  # type: ignore[assignment]
    ImageTk = None  # type: ignore[assignment]
    _HAS_PIL = False


class BattleAborted(Exception):
    """用户中止战斗或关闭窗口"""


BG_DARK = "#101218"
BG_PANEL = "#181B24"
BG_CARD = "#222634"
BG_CARD_ALT = "#2A2F42"
BG_CARD_SELECTED = "#323A54"
BG_CARD_DEAD = "#17181F"
BG_INPUT = "#2E3448"
FG_TEXT = "#EDF0F5"
FG_MUTED = "#8E96AB"
ACCENT_GOLD = "#E8BA5A"
ACCENT_RED = "#E05A67"
ACCENT_GREEN = "#4CC082"
ACCENT_BLUE = "#5998F7"
ACCENT_PURPLE = "#B37FEB"
BORDER_COLOR = "#343B52"

FONT_NAME = "Microsoft YaHei UI"
PIL_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")
TK_EXTS = (".png", ".gif", ".ppm", ".pgm")
GRID_AVATAR_SIZE = 96

MODE_LABELS = {
    "1": "1. 全员手动选技",
    "2": "2. P1手动 + P2 AI",
    "3": "3. 全员AI自动推演",
}


class _ScopedStdout:
    """仅拦截战斗工作线程的标准输出"""

    def __init__(
        self,
        orig_stdout: Any,
        worker_ident_fn: Callable[[], Optional[int]],
        log_cb: Callable[[str], None],
        recent_lines: List[str],
    ):
        self.orig_stdout = orig_stdout
        self.worker_ident_fn = worker_ident_fn
        self.log_cb = log_cb
        self.recent_lines = recent_lines
        self._buf = ""
        self._lock = threading.RLock()

    def write(self, s: str) -> int:
        if not s:
            return 0
        if threading.get_ident() != self.worker_ident_fn():
            return self.orig_stdout.write(s) if self.orig_stdout else len(s)
        with self._lock:
            self._buf += s
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                clean = line.rstrip("\r")
                if clean.strip():
                    self.recent_lines.append(clean)
                    if len(self.recent_lines) > 25:
                        self.recent_lines.pop(0)
                    self.log_cb(clean)
        return len(s)

    def flush(self) -> None:
        if threading.get_ident() != self.worker_ident_fn():
            if self.orig_stdout:
                self.orig_stdout.flush()
            return
        with self._lock:
            if self._buf.strip():
                clean = self._buf.strip("\r\n")
                self.recent_lines.append(clean)
                if len(self.recent_lines) > 25:
                    self.recent_lines.pop(0)
                self.log_cb(clean)
                self._buf = ""


class GUIRollHandler:
    """GUI 交互式硬币投掷处理器"""

    def __init__(self, app: "GameWindow", auto_delay: float = 0.16):
        self.app = app
        self.auto_delay = auto_delay

    def on_roll_begin(
        self,
        engine: CombatEngine,
        actor: Character,
        skill: Skill,
        base_power: int,
        total_coins: int,
    ) -> None:
        self.app.check_abort()
        self.app.wait_if_paused()
        coins_meta = [
            {
                "value": c.value,
                "probability": c.probability,
                "unbreakable": bool(c.unbreakable or skill.unbreakable),
            }
            for c in getattr(skill, "coins", [])
        ]
        self.app.post_event(
            "roll_begin",
            {
                "actor": actor.name,
                "team": actor.team,
                "skill": skill.name,
                "formula": skill.format_formula(),
                "base_power": base_power,
                "total_coins": total_coins,
                "coins_meta": coins_meta,
            },
        )
        mode_str = "开启" if engine.auto_roll else "关闭"
        if total_coins == 0:
            engine.log(f"  [投掷] {actor.name} [{skill.name}] (基础值: {base_power}, 无变动值)")
        else:
            engine.log(
                f"  [投掷] {actor.name} [{skill.name}] "
                f"(基础值: {base_power}, 共 {total_coins} 枚变动值 | 自动投掷: {mode_str})"
            )

    def before_coin_reveal(
        self,
        engine: CombatEngine,
        actor: Character,
        skill: Skill,
        coin_idx: int,
        total_coins: int,
        coin: Coin,
    ) -> None:
        self.app.check_abort()
        self.app.wait_if_paused()
        if engine.auto_roll:
            try:
                delay = max(0.0, float(self.app.delay_var.get()))
            except Exception:
                delay = max(0.0, self.auto_delay)
            end_t = time.monotonic() + delay
            while time.monotonic() < end_t:
                self.app.check_abort()
                self.app.wait_if_paused()
                if not engine.auto_roll:
                    break
                time.sleep(0.025)

        if not engine.auto_roll:
            self.app.wait_for_coin(
                {
                    "actor": actor.name,
                    "skill": skill.name,
                    "coin_idx": coin_idx,
                    "total_coins": total_coins,
                    "value": coin.value,
                    "probability": coin.probability,
                }
            )

    def after_coin_reveal(
        self,
        engine: CombatEngine,
        actor: Character,
        skill: Skill,
        coin_idx: int,
        total_coins: int,
        coin: Coin,
        triggered: bool,
        added_val: int,
        running_total: int,
    ) -> None:
        self.app.check_abort()
        self.app.wait_if_paused()
        self.app.post_event(
            "coin_reveal",
            {
                "coin_idx": coin_idx,
                "triggered": triggered,
                "added_val": added_val,
                "running_total": running_total,
            },
        )
        face = f"正面 ({added_val:+d})" if triggered else "反面 (+0)"
        engine.log(f"    硬币 {coin_idx}/{total_coins}: [{face}] -> 当前点数: {running_total}")

    def on_roll_end(
        self,
        engine: CombatEngine,
        actor: Character,
        skill: Skill,
        final_total: int,
    ) -> None:
        self.app.check_abort()
        self.app.wait_if_paused()
        self.app.post_event("roll_end", {"final_total": final_total})
        engine.log(f"  [投掷结果] {actor.name} [{skill.name}] 最终点数: {final_total}")
        if engine.auto_roll:
            end_t = time.monotonic() + 0.08
            while time.monotonic() < end_t:
                self.app.check_abort()
                self.app.wait_if_paused()
                time.sleep(0.02)


class GameWindow:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("limMTR 回合制拼点对战引擎")
        self.root.geometry("1340x880")
        self.root.minsize(1100, 760)
        self.root.configure(bg=BG_DARK)

        self.root_dir = Path(__file__).parent
        self.char_dir = self.root_dir / "characters"
        self.bgm_dir = self.root_dir / "bgm"
        self.portrait_dir = self.root_dir / "portraits"
        try:
            self.portrait_dir.mkdir(exist_ok=True)
        except Exception:
            pass

        self.available_files: List[Tuple[Path, str]] = []
        self.external_files: List[Path] = []
        self._char_meta_cache: Dict[Path, Tuple[float, Dict[str, Any]]] = {}
        self._tk_image_cache: Dict[Tuple[str, float, int, int, bool], Any] = {}
        self._warned_no_pil_paths: set[str] = set()

        self.p1_paths: List[Path] = []
        self.p2_paths: List[Path] = []
        self._selected_lib_idx: Optional[int] = None
        self._selected_p1_idx: Optional[int] = None
        self._selected_p2_idx: Optional[int] = None
        self._lib_tile_widgets: List[Dict[str, Any]] = []
        self._lib_grid_cols: int = 0
        self._lib_max_grid_cols_used: int = 0

        self.battle_size_mode_var = tk.StringVar(value="1v1")
        self.mode_var = tk.StringVar(value="2")
        self.auto_roll_var = tk.BooleanVar(value=False)
        self.enable_bgm_var = tk.BooleanVar(value=True)
        self.delay_var = tk.DoubleVar(value=0.16)

        self.engine: Optional[CombatEngine] = None
        self.battle_thread: Optional[threading.Thread] = None
        self._worker_ident: Optional[int] = None
        self.ui_queue: queue.Queue[Tuple[str, Any]] = queue.Queue()
        self._abort_flag = False
        self._battle_finished = False

        self._paused = False
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._saved_phase_before_pause: Optional[Tuple[str, str]] = None

        self._action_event = threading.Event()
        self._action_result: Optional[Action] = None
        self._pending_action_ctx: Optional[Dict[str, Any]] = None

        self._waiting_clash_start = False
        self._clash_start_event = threading.Event()
        self._confirm_selections: List[Action] = []

        self._selection_phase_active = False
        self._can_undo_now = False
        self._undo_requested = False
        self._undo_target_action: Optional[Action] = None
        self._delegate_to_ai_requested = False
        self._dock_substep = "skills"
        self._dock_back_fn: Optional[Callable[[], None]] = None

        self._coin_event = threading.Event()
        self._waiting_coin = False
        self._input_event = threading.Event()
        self._input_result = "0"
        self._recent_stdout_lines: List[str] = []

        self._coin_labels: List[tk.Label] = []
        self._active_dialog: Optional[tk.Toplevel] = None
        self._inspect_dialog: Optional[tk.Toplevel] = None
        self._settings_dialog: Optional[tk.Toplevel] = None

        self._init_styles()
        self.container = tk.Frame(self.root, bg=BG_DARK)
        self.container.pack(fill=tk.BOTH, expand=True)

        self.build_setup_page()

        self.root.bind("<space>", self._on_space_key)
        self.root.bind("<Return>", self._on_return_key)
        self.root.bind("<Escape>", self._on_esc_key)
        self.root.bind("<KeyPress-a>", self._on_a_key)
        self.root.bind("<KeyPress-A>", self._on_a_key)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self.root.after(25, self._poll_ui_queue)

    def _init_styles(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(
            "HP.Horizontal.TProgressbar",
            troughcolor="#12141C",
            background=ACCENT_GREEN,
            bordercolor=BORDER_COLOR,
            lightcolor=ACCENT_GREEN,
            darkcolor=ACCENT_GREEN,
            thickness=11,
        )

    def _clear_container(self) -> None:
        for w in self.container.winfo_children():
            w.destroy()

    @staticmethod
    def _safe_resolve(path: Path) -> Path:
        try:
            return path.resolve()
        except Exception:
            return path

    # ---- 立绘、头部裁剪与通用事件辅助 ----
    def _supported_image_exts(self) -> Tuple[str, ...]:
        return PIL_EXTS if _HAS_PIL else TK_EXTS

    def _find_portrait_path(
        self, char: Optional[Character], source_file: Optional[Path] = None
    ) -> Optional[Path]:
        search_dirs: List[Path] = [
            self.portrait_dir,
            self.root_dir / "assets" / "portraits",
            self.root_dir / "assets",
            self.char_dir,
            self.root_dir,
        ]
        if source_file is not None:
            search_dirs.insert(0, source_file.parent)

        uniq_dirs: List[Path] = []
        seen_dirs: set[Path] = set()
        for d in search_dirs:
            rd = self._safe_resolve(d)
            if rd not in seen_dirs and d.exists() and d.is_dir():
                seen_dirs.add(rd)
                uniq_dirs.append(d)

        candidates: List[Path] = []

        def _append_stem_candidates(stem: str) -> None:
            if not stem:
                return
            for d in uniq_dirs:
                for ext in PIL_EXTS:
                    candidates.append(d / f"{stem}{ext}")

        explicit: Optional[str] = None
        if char is not None:
            explicit = getattr(char, "portrait", None)
            if not explicit and isinstance(getattr(char, "custom_state", None), dict):
                explicit = char.custom_state.get("portrait") or char.custom_state.get("portrait_path")

        if explicit:
            ep = Path(str(explicit))
            candidates.append(ep)
            for d in uniq_dirs:
                candidates.append(d / ep)
            _append_stem_candidates(ep.stem)

        if source_file is not None:
            _append_stem_candidates(source_file.stem)

        if char is not None:
            _append_stem_candidates(char.name)
            cid = getattr(char, "char_id", "") or ""
            if cid:
                _append_stem_candidates(cid)
                base_cid = re.sub(r"_(P\d+)(_\d+)?$", "", cid)
                if base_cid != cid:
                    _append_stem_candidates(base_cid)

        for c in candidates:
            if c.exists() and c.is_file():
                ext = c.suffix.lower()
                if ext in self._supported_image_exts():
                    return self._safe_resolve(c)
                if not _HAS_PIL and ext in PIL_EXTS:
                    key = str(self._safe_resolve(c))
                    if key not in self._warned_no_pil_paths:
                        self._warned_no_pil_paths.add(key)
                        print(
                            f"[提示] 检测到立绘 {c.name}，安装 pillow 后可显示此格式: pip install pillow",
                            file=sys.__stderr__,
                        )
        return None

    @staticmethod
    def _crop_head_pil(img: Any) -> Any:
        """从角色立绘中智能定位并裁剪出头部区域，供方形头像框展示"""
        iw, ih = img.size
        if iw <= 0 or ih <= 0:
            return img

        alpha = img.getchannel("A") if "A" in img.getbands() else None
        has_transparency = False
        mask = None
        bx0, by0, bx1, by1 = 0, 0, iw, ih

        if alpha is not None:
            amin, amax = alpha.getextrema()
            if amin < 240 and amax > 15:
                mask = alpha.point(lambda a: 255 if a > 15 else 0)
                bbox = mask.getbbox()
                if bbox is not None:
                    bx0, by0, bx1, by1 = bbox
                    has_transparency = True

        bw = max(1, bx1 - bx0)
        bh = max(1, by1 - by0)

        head_cx = bx0 + bw / 2.0
        head_w = bw
        if has_transparency and mask is not None:
            top_slice_h = max(4, int(bh * (0.28 if bh >= bw * 1.25 else 0.36)))
            top_mask = mask.crop((bx0, by0, bx1, min(by1, by0 + top_slice_h)))
            tbox = top_mask.getbbox()
            if tbox is not None and (tbox[2] - tbox[0]) >= 4:
                hx0 = bx0 + tbox[0]
                hx1 = bx0 + tbox[2]
                head_cx = (hx0 + hx1) / 2.0
                head_w = hx1 - hx0

        aspect = bh / max(1, bw)
        if has_transparency:
            if head_w < bw * 0.50:
                side = max(int(head_w * 1.26), int(bh * 0.27))
            elif aspect >= 1.75:
                side = max(int(bh * 0.26), int(head_w * 1.08))
            elif aspect >= 1.25:
                side = max(int(bh * 0.38), int(head_w * 1.08))
            elif aspect > 1.05:
                side = max(int(bh * 0.56), int(head_w * 1.08))
            else:
                side = min(bw, bh)
        else:
            if aspect >= 1.75:
                side = int(bh * 0.30)
            elif aspect >= 1.25:
                side = int(bh * 0.44)
            else:
                side = min(bw, bh)

        side = max(16, min(side, max(iw, ih)))

        pad_top = int(side * 0.05) if has_transparency else 0
        y0 = max(0, by0 - pad_top)
        if not has_transparency and y0 + side > ih:
            y0 = max(0, ih - side)

        x0 = int(round(head_cx - side / 2.0))
        if not has_transparency:
            x0 = max(0, min(x0, max(0, iw - side)))
            x1 = min(iw, x0 + side)
            y1 = min(ih, y0 + side)
            return img.crop((x0, y0, x1, y1))

        canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        src_x0 = max(0, x0)
        src_y0 = max(0, y0)
        src_x1 = min(iw, x0 + side)
        src_y1 = min(ih, y0 + side)
        if src_x1 > src_x0 and src_y1 > src_y0:
            patch = img.crop((src_x0, src_y0, src_x1, src_y1))
            canvas.paste(patch, (src_x0 - x0, src_y0 - y0), patch)
        return canvas

    def _load_portrait_photo(
        self,
        portrait_path: Optional[Path],
        max_w: int,
        max_h: int,
        head_only: bool = False,
    ) -> Optional[Any]:
        if portrait_path is None or not portrait_path.exists():
            return None
        max_w = max(16, int(max_w))
        max_h = max(16, int(max_h))
        resolved = self._safe_resolve(portrait_path)
        try:
            mtime = resolved.stat().st_mtime
        except OSError:
            return None

        cache_key = (str(resolved), mtime, max_w, max_h, bool(head_only))
        if cache_key in self._tk_image_cache:
            return self._tk_image_cache[cache_key]

        try:
            if _HAS_PIL and Image is not None and ImageTk is not None:
                with Image.open(resolved) as im:
                    img = im.convert("RGBA")
                    if head_only:
                        img = self._crop_head_pil(img)
                    iw, ih = img.size
                    if iw <= 0 or ih <= 0:
                        return None
                    scale = min(max_w / iw, max_h / ih)
                    new_w = max(1, int(iw * scale))
                    new_h = max(1, int(ih * scale))
                    if head_only and iw <= 96 and ih <= 96 and scale > 1.0:
                        resample = getattr(
                            getattr(Image, "Resampling", Image), "NEAREST", Image.NEAREST
                        )
                    else:
                        resample = getattr(
                            getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC
                        )
                    photo = ImageTk.PhotoImage(img.resize((new_w, new_h), resample))
            else:
                img = tk.PhotoImage(file=str(resolved))
                iw, ih = img.width(), img.height()
                if iw <= 0 or ih <= 0:
                    return None
                if head_only:
                    aspect = ih / max(1, iw)
                    if aspect >= 1.6:
                        side = max(16, int(ih * 0.28))
                    elif aspect >= 1.2:
                        side = max(16, int(ih * 0.44))
                    else:
                        side = min(iw, ih)
                    side = min(side, iw, ih)
                    x0 = max(0, (iw - side) // 2)
                    cropped = tk.PhotoImage()
                    cropped.tk.call(cropped, "copy", img, "-from", x0, 0, x0 + side, side)
                    img = cropped
                    iw, ih = img.width(), img.height()
                    if iw <= 0 or ih <= 0:
                        return None
                if iw > max_w or ih > max_h:
                    factor = max(1, math.ceil(max(iw / max_w, ih / max_h)))
                    img = img.subsample(factor, factor)
                elif head_only and iw < max_w and ih < max_h:
                    z = min(max_w // iw, max_h // ih)
                    if z > 1:
                        img = img.zoom(z, z)
                photo = img

            if len(self._tk_image_cache) > 250:
                self._tk_image_cache.clear()
            self._tk_image_cache[cache_key] = photo
            return photo
        except Exception:
            return None

    def _make_portrait_widget(
        self,
        parent: tk.Widget,
        portrait_path: Optional[Path],
        box_w: int,
        box_h: int,
        bg: str = "#151822",
        border_color: str = BORDER_COLOR,
        q_font_size: int = 20,
        sub_text: str = "",
        alive: bool = True,
        head_only: bool = True,
    ) -> tk.Frame:
        frame = tk.Frame(
            parent,
            bg=bg,
            width=box_w,
            height=box_h,
            highlightbackground=border_color,
            highlightthickness=1,
        )
        frame.pack_propagate(False)

        photo = self._load_portrait_photo(
            portrait_path, max(12, box_w - 4), max(12, box_h - 4), head_only=head_only
        )
        if photo is not None:
            lbl = tk.Label(frame, image=photo, bg=bg)
            lbl._photo_ref = photo  # type: ignore[attr-defined]
            lbl.pack(expand=True, fill=tk.BOTH)
        else:
            inner = tk.Frame(frame, bg=bg)
            inner.place(relx=0.5, rely=0.5, anchor="center")
            tk.Label(
                inner, text="?", bg=bg, fg=FG_MUTED if alive else "#555B6E",
                font=(FONT_NAME, q_font_size, "bold")
            ).pack()
            if sub_text:
                tk.Label(
                    inner, text=sub_text, bg=bg, fg=FG_MUTED, font=(FONT_NAME, 8)
                ).pack(pady=(2, 0))
        return frame

    @staticmethod
    def _bind_recursive(widget: tk.Widget, event_seq: str, callback: Callable[[tk.Event], Any]) -> None:
        widget.bind(event_seq, callback)
        for child in widget.winfo_children():
            GameWindow._bind_recursive(child, event_seq, callback)

    @staticmethod
    def _bind_right_click(widget: tk.Widget, callback: Callable[[], None]) -> None:
        def _handler(event: tk.Event) -> str:
            callback()
            return "break"

        GameWindow._bind_recursive(widget, "<Button-3>", _handler)
        if sys.platform == "darwin":
            GameWindow._bind_recursive(widget, "<Button-2>", _handler)

    @staticmethod
    def _sync_canvas_scrollregion(canvas: tk.Canvas) -> None:
        """确保 scrollregion 高度不小于画布可视高度，避免内容居中及无意义上滑"""
        if not canvas.winfo_exists():
            return
        cw = max(1, canvas.winfo_width())
        ch = max(1, canvas.winfo_height())
        bbox = canvas.bbox("all")
        if bbox is None:
            canvas.configure(scrollregion=(0, 0, cw, ch))
            canvas.yview_moveto(0.0)
            return
        x0, y0, x1, y1 = bbox
        content_w = max(cw, x1 - min(0, x0))
        content_h = max(ch, y1 - min(0, y0))
        canvas.configure(scrollregion=(0, 0, content_w, content_h))
        if (y1 - y0) <= ch:
            canvas.yview_moveto(0.0)

    @staticmethod
    def _bind_mousewheel(canvas: tk.Canvas) -> None:
        def _on_wheel(event: tk.Event) -> None:
            if not canvas.winfo_exists():
                return
            try:
                lo, hi = canvas.yview()
                if lo <= 0.0 and hi >= 1.0:
                    return
            except Exception:
                pass
            delta = getattr(event, "delta", 0)
            if delta:
                canvas.yview_scroll(
                    int(-1 * (delta / 120)) if abs(delta) >= 120 else (-1 if delta > 0 else 1),
                    "units",
                )
            elif getattr(event, "num", None) == 4:
                canvas.yview_scroll(-1, "units")
            elif getattr(event, "num", None) == 5:
                canvas.yview_scroll(1, "units")

        def _enter(_: tk.Event) -> None:
            canvas.bind_all("<MouseWheel>", _on_wheel)
            canvas.bind_all("<Button-4>", _on_wheel)
            canvas.bind_all("<Button-5>", _on_wheel)

        def _leave(_: tk.Event) -> None:
            try:
                canvas.unbind_all("<MouseWheel>")
                canvas.unbind_all("<Button-4>")
                canvas.unbind_all("<Button-5>")
            except Exception:
                pass

        canvas.bind("<Enter>", _enter)
        canvas.bind("<Leave>", _leave)
        canvas.bind("<Destroy>", _leave)

    # ---- 设置弹窗（点击设置按钮或按 Esc 打开/关闭） ----
    def _close_settings_dialog(self) -> None:
        if self._settings_dialog is not None:
            try:
                self._settings_dialog.destroy()
            except Exception:
                pass
            self._settings_dialog = None
        self.root.focus_set()

    def _toggle_settings_dialog(self) -> None:
        if self._settings_dialog is not None and self._settings_dialog.winfo_exists():
            self._close_settings_dialog()
        else:
            self._open_settings_dialog()

    def _open_settings_dialog(self) -> None:
        if self._settings_dialog is not None and self._settings_dialog.winfo_exists():
            self._settings_dialog.lift()
            self._settings_dialog.focus_set()
            return

        dlg = tk.Toplevel(self.root)
        dlg.title("设置 [Esc 关闭]")
        dlg.configure(bg=BG_PANEL)
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.resizable(False, False)
        self._settings_dialog = dlg

        dlg.bind("<Escape>", lambda _e: self._close_settings_dialog())
        dlg.protocol("WM_DELETE_WINDOW", self._close_settings_dialog)

        in_active_battle = self.engine is not None and not self._battle_finished
        on_setup = hasattr(self, "setup_settings_lbl") and self.setup_settings_lbl.winfo_exists()

        hdr = tk.Frame(dlg, bg=BG_CARD, padx=18, pady=12)
        hdr.pack(fill=tk.X)
        tk.Label(
            hdr, text="⚙ 战斗与操控设置", bg=BG_CARD, fg=ACCENT_GOLD,
            font=(FONT_NAME, 13, "bold"), anchor="w"
        ).pack(side=tk.LEFT)
        tk.Label(
            hdr, text="[Esc 关闭]", bg=BG_CARD, fg=FG_MUTED,
            font=(FONT_NAME, 9)
        ).pack(side=tk.RIGHT)

        body = tk.Frame(dlg, bg=BG_PANEL, padx=20, pady=14)
        body.pack(fill=tk.BOTH, expand=True)

        mode_box = tk.Frame(
            body, bg=BG_CARD, padx=14, pady=12,
            highlightbackground=BORDER_COLOR, highlightthickness=1
        )
        mode_box.pack(fill=tk.X, pady=(0, 12))
        tk.Label(
            mode_box,
            text="操控模式" + ("（战中切换立即生效）" if in_active_battle else ""),
            bg=BG_CARD, fg=ACCENT_GOLD, font=(FONT_NAME, 10, "bold"), anchor="w"
        ).pack(fill=tk.X, pady=(0, 6))

        def _on_mode_picked() -> None:
            if in_active_battle:
                self._switch_runtime_mode(self.mode_var.get())
            else:
                self._update_setup_settings_summary()

        for val, txt in (
            ("1", "1. 全员手动选技（P1 与 P2 均由手动选技）"),
            ("2", "2. P1手动 + P2 AI（玩家控制 P1，P2 自动）"),
            ("3", "3. 全员AI自动推演（双方全自动对战）"),
        ):
            rb = tk.Radiobutton(
                mode_box,
                text=txt,
                variable=self.mode_var,
                value=val,
                command=_on_mode_picked,
                bg=BG_CARD,
                fg=FG_TEXT,
                selectcolor=BG_DARK,
                activebackground=BG_CARD,
                activeforeground=ACCENT_GOLD,
                font=(FONT_NAME, 10),
                anchor="w",
                cursor="hand2",
            )
            if self._battle_finished and not on_setup:
                rb.config(state=tk.DISABLED)
            rb.pack(fill=tk.X, pady=3)

        misc_box = tk.Frame(
            body, bg=BG_CARD, padx=14, pady=12,
            highlightbackground=BORDER_COLOR, highlightthickness=1
        )
        misc_box.pack(fill=tk.X, pady=(0, 12))
        tk.Label(
            misc_box, text="投掷与音效", bg=BG_CARD, fg=ACCENT_BLUE,
            font=(FONT_NAME, 10, "bold"), anchor="w"
        ).pack(fill=tk.X, pady=(0, 6))

        if in_active_battle and self.engine is not None:
            battle_auto_var = tk.BooleanVar(value=bool(self.engine.auto_roll))

            def _toggle_battle_auto() -> None:
                if self.engine and not self._battle_finished:
                    cur_want = bool(battle_auto_var.get())
                    if cur_want != self.engine.auto_roll:
                        self._on_toggle_auto()
                    battle_auto_var.set(bool(self.engine.auto_roll))

            tk.Checkbutton(
                misc_box,
                text="开启【自动投掷】[快捷键 A]",
                variable=battle_auto_var,
                command=_toggle_battle_auto,
                bg=BG_CARD,
                fg=ACCENT_GREEN,
                selectcolor=BG_DARK,
                activebackground=BG_CARD,
                activeforeground=ACCENT_GREEN,
                font=(FONT_NAME, 10),
                anchor="w",
                cursor="hand2",
            ).pack(fill=tk.X, pady=3)
        else:
            tk.Checkbutton(
                misc_box,
                text="初始开启【自动投掷】",
                variable=self.auto_roll_var,
                command=self._update_setup_settings_summary,
                bg=BG_CARD,
                fg=ACCENT_GOLD,
                selectcolor=BG_DARK,
                activebackground=BG_CARD,
                activeforeground=ACCENT_GOLD,
                font=(FONT_NAME, 10),
                anchor="w",
                cursor="hand2",
            ).pack(fill=tk.X, pady=3)

        bgm_chk = tk.Checkbutton(
            misc_box,
            text="启用 BGM 音效" + ("（下场战斗生效）" if not on_setup else ""),
            variable=self.enable_bgm_var,
            command=self._update_setup_settings_summary,
            bg=BG_CARD,
            fg=ACCENT_PURPLE,
            selectcolor=BG_DARK,
            activebackground=BG_CARD,
            activeforeground=ACCENT_PURPLE,
            font=(FONT_NAME, 10),
            anchor="w",
            cursor="hand2",
        )
        if not on_setup:
            bgm_chk.config(state=tk.DISABLED)
        bgm_chk.pack(fill=tk.X, pady=3)

        delay_row = tk.Frame(misc_box, bg=BG_CARD)
        delay_row.pack(fill=tk.X, pady=(6, 0))
        tk.Label(
            delay_row, text="自动投掷延迟 (秒):", bg=BG_CARD, fg=FG_MUTED,
            font=(FONT_NAME, 9)
        ).pack(side=tk.LEFT, padx=(0, 8))
        tk.Scale(
            delay_row,
            from_=0.02,
            to=0.50,
            resolution=0.02,
            orient=tk.HORIZONTAL,
            variable=self.delay_var,
            bg=BG_CARD,
            fg=FG_TEXT,
            troughcolor=BG_DARK,
            highlightthickness=0,
            length=180,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)

        tk.Button(
            body,
            text="完成 / 关闭 [Esc]",
            command=self._close_settings_dialog,
            bg=ACCENT_GOLD,
            fg="#111",
            relief=tk.FLAT,
            padx=20,
            pady=8,
            font=(FONT_NAME, 10, "bold"),
            cursor="hand2",
        ).pack(fill=tk.X)

        self._center_toplevel(dlg)
        dlg.focus_set()

    def _update_setup_settings_summary(self) -> None:
        if not hasattr(self, "setup_settings_lbl") or not self.setup_settings_lbl.winfo_exists():
            return
        m_txt = MODE_LABELS.get(self.mode_var.get(), self.mode_var.get())
        auto_txt = "开启" if self.auto_roll_var.get() else "关闭"
        bgm_txt = "开启" if self.enable_bgm_var.get() else "关闭"
        self.setup_settings_lbl.config(
            text=f"当前操控: {m_txt}  |  自动投掷: {auto_txt}  |  BGM: {bgm_txt}"
        )

    # ---- 页面 1：战前阵容配置（KOF 风格纯头像矩阵，无两侧大立绘） ----
    def build_setup_page(self) -> None:
        self._clear_container()

        header = tk.Frame(self.container, bg=BG_PANEL, padx=22, pady=12)
        header.pack(fill=tk.X)
        tk.Label(
            header, text="limMTR · 战前阵容配置", bg=BG_PANEL, fg=ACCENT_GOLD,
            font=(FONT_NAME, 17, "bold")
        ).pack(side=tk.LEFT)

        mode_switch = tk.Frame(
            header, bg=BG_CARD, padx=10, pady=4,
            highlightbackground=BORDER_COLOR, highlightthickness=1
        )
        mode_switch.pack(side=tk.LEFT, padx=22)
        tk.Label(
            mode_switch, text="对战类型:", bg=BG_CARD, fg=FG_MUTED,
            font=(FONT_NAME, 10, "bold")
        ).pack(side=tk.LEFT, padx=(0, 6))
        for txt, val in (("单人 1v1 对战", "1v1"), ("多人对战", "multi")):
            tk.Radiobutton(
                mode_switch, text=txt, variable=self.battle_size_mode_var, value=val,
                command=self._on_battle_size_mode_changed,
                bg=BG_CARD, fg=FG_TEXT, selectcolor=BG_DARK,
                activebackground=BG_CARD, activeforeground=ACCENT_GOLD,
                font=(FONT_NAME, 10, "bold"), cursor="hand2",
            ).pack(side=tk.LEFT, padx=6)

        self.setup_hint_lbl = tk.Label(
            header, text="", bg=BG_PANEL, fg=FG_MUTED, font=(FONT_NAME, 9)
        )
        self.setup_hint_lbl.pack(side=tk.LEFT, padx=10)

        body = tk.Frame(self.container, bg=BG_DARK, padx=20, pady=10)
        body.pack(fill=tk.BOTH, expand=True)

        # 中央全宽：KOF 风格头部头像矩阵（固定从顶部开始排列）
        lib_col = tk.Frame(body, bg=BG_PANEL, bd=1, relief=tk.SOLID)
        lib_col.pack(fill=tk.BOTH, expand=True)

        lib_hdr = tk.Frame(lib_col, bg=BG_PANEL, pady=6)
        lib_hdr.pack(fill=tk.X, padx=14)
        tk.Label(
            lib_hdr, text="角色选择矩阵 (characters/)", bg=BG_PANEL, fg=ACCENT_GOLD,
            font=(FONT_NAME, 12, "bold")
        ).pack(side=tk.LEFT)
        tk.Label(
            lib_hdr,
            text="左键选中 · 双击加 P1（左上角 P1 标志） · 右键加 P2（右上角 P2 标志）",
            bg=BG_PANEL, fg=FG_MUTED, font=(FONT_NAME, 9)
        ).pack(side=tk.RIGHT)

        lib_scroll_wrap = tk.Frame(lib_col, bg="#0F1320")
        lib_scroll_wrap.pack(fill=tk.BOTH, expand=True, padx=14, pady=2)
        self.lib_canvas = tk.Canvas(lib_scroll_wrap, bg="#0F1320", highlightthickness=0)
        lib_scroll = tk.Scrollbar(lib_scroll_wrap, orient=tk.VERTICAL, command=self.lib_canvas.yview)
        self.lib_inner = tk.Frame(self.lib_canvas, bg="#0F1320", padx=8, pady=4)
        self.lib_inner.bind(
            "<Configure>",
            lambda _e: self._sync_canvas_scrollregion(self.lib_canvas),
        )
        self._lib_win_id = self.lib_canvas.create_window((0, 0), window=self.lib_inner, anchor="nw")

        def _on_lib_canvas_configure(e: tk.Event) -> None:
            self.lib_canvas.itemconfigure(self._lib_win_id, width=e.width)
            self._relayout_lib_grid(e.width)
            self._sync_canvas_scrollregion(self.lib_canvas)

        self.lib_canvas.bind("<Configure>", _on_lib_canvas_configure)
        self.lib_canvas.configure(yscrollcommand=lib_scroll.set)
        self.lib_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        lib_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self._bind_mousewheel(self.lib_canvas)

        # 矩阵底部操作条
        lib_ctrl = tk.Frame(lib_col, bg=BG_PANEL, pady=8)
        lib_ctrl.pack(fill=tk.X, padx=14)

        self.lib_selected_lbl = tk.Label(
            lib_ctrl, text="当前选中: 无", bg=BG_CARD, fg=FG_TEXT,
            font=(FONT_NAME, 10, "bold"), padx=12, pady=6, anchor="w"
        )
        self.lib_selected_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 10))

        tk.Button(
            lib_ctrl, text="← 加入 P1", command=lambda: self._add_char("P1"),
            bg=ACCENT_BLUE, fg="#FFF", relief=tk.FLAT, padx=16, pady=6,
            font=(FONT_NAME, 10, "bold"), cursor="hand2"
        ).pack(side=tk.LEFT, padx=(0, 6))
        tk.Button(
            lib_ctrl, text="加入 P2 →", command=lambda: self._add_char("P2"),
            bg=ACCENT_RED, fg="#FFF", relief=tk.FLAT, padx=16, pady=6,
            font=(FONT_NAME, 10, "bold"), cursor="hand2"
        ).pack(side=tk.LEFT, padx=(0, 10))
        tk.Button(
            lib_ctrl, text="刷新目录", command=self._refresh_library,
            bg=BG_INPUT, fg=FG_TEXT, relief=tk.FLAT, padx=12, pady=6,
            font=(FONT_NAME, 9), cursor="hand2"
        ).pack(side=tk.LEFT, padx=(0, 6))
        tk.Button(
            lib_ctrl, text="浏览外部 .py...", command=self._browse_external,
            bg=BG_INPUT, fg=ACCENT_GOLD, relief=tk.FLAT, padx=12, pady=6,
            font=(FONT_NAME, 9), cursor="hand2"
        ).pack(side=tk.LEFT)

        # 紧凑已选阵营条（无大立绘，仅展示小头像与移除/清空）
        teams_bar = tk.Frame(body, bg=BG_DARK)
        teams_bar.pack(fill=tk.X, pady=(10, 0))
        teams_bar.columnconfigure(0, weight=1, uniform="team_strip")
        teams_bar.columnconfigure(1, weight=0)
        teams_bar.columnconfigure(2, weight=1, uniform="team_strip")

        p1_strip = tk.Frame(
            teams_bar, bg=BG_PANEL, padx=10, pady=8,
            highlightbackground=ACCENT_BLUE, highlightthickness=1
        )
        p1_strip.grid(row=0, column=0, sticky="nsew")
        p1_top = tk.Frame(p1_strip, bg=BG_PANEL)
        p1_top.pack(fill=tk.X)
        self.p1_strip_title = tk.Label(
            p1_top, text="P1 已选", bg=BG_PANEL, fg=ACCENT_BLUE,
            font=(FONT_NAME, 10, "bold")
        )
        self.p1_strip_title.pack(side=tk.LEFT)
        tk.Button(
            p1_top, text="清空", command=lambda: self._clear_team("P1"),
            bg=BG_INPUT, fg=ACCENT_RED, relief=tk.FLAT, padx=8, pady=1,
            font=(FONT_NAME, 8, "bold"), cursor="hand2"
        ).pack(side=tk.RIGHT)
        self.p1_strip_inner = tk.Frame(p1_strip, bg=BG_PANEL)
        self.p1_strip_inner.pack(fill=tk.X, pady=(6, 0))

        tk.Label(
            teams_bar, text="VS", bg=BG_DARK, fg=ACCENT_GOLD,
            font=(FONT_NAME, 14, "bold"), padx=12
        ).grid(row=0, column=1)

        p2_strip = tk.Frame(
            teams_bar, bg=BG_PANEL, padx=10, pady=8,
            highlightbackground=ACCENT_RED, highlightthickness=1
        )
        p2_strip.grid(row=0, column=2, sticky="nsew")
        p2_top = tk.Frame(p2_strip, bg=BG_PANEL)
        p2_top.pack(fill=tk.X)
        self.p2_strip_title = tk.Label(
            p2_top, text="P2 已选", bg=BG_PANEL, fg=ACCENT_RED,
            font=(FONT_NAME, 10, "bold")
        )
        self.p2_strip_title.pack(side=tk.LEFT)
        tk.Button(
            p2_top, text="清空", command=lambda: self._clear_team("P2"),
            bg=BG_INPUT, fg=ACCENT_RED, relief=tk.FLAT, padx=8, pady=1,
            font=(FONT_NAME, 8, "bold"), cursor="hand2"
        ).pack(side=tk.RIGHT)
        self.p2_strip_inner = tk.Frame(p2_strip, bg=BG_PANEL)
        self.p2_strip_inner.pack(fill=tk.X, pady=(6, 0))

        # 底部栏：隐藏操控模式至【⚙ 设置 [Esc]】弹窗
        footer = tk.Frame(self.container, bg=BG_PANEL, padx=22, pady=12)
        footer.pack(fill=tk.X)

        left_ctrl = tk.Frame(footer, bg=BG_PANEL)
        left_ctrl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        tk.Button(
            left_ctrl,
            text="⚙ 设置 [Esc]",
            command=self._open_settings_dialog,
            bg=BG_INPUT,
            fg=FG_TEXT,
            activebackground=BG_CARD_SELECTED,
            activeforeground=ACCENT_GOLD,
            relief=tk.FLAT,
            padx=16,
            pady=8,
            font=(FONT_NAME, 10, "bold"),
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 14))

        self.setup_settings_lbl = tk.Label(
            left_ctrl,
            text="",
            bg=BG_PANEL,
            fg=FG_MUTED,
            font=(FONT_NAME, 9, "bold"),
            anchor="w",
        )
        self.setup_settings_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        tk.Button(
            footer, text="开始战斗 ▶", command=self._on_start_clicked,
            bg=ACCENT_GOLD, fg="#111", relief=tk.FLAT, padx=30, pady=10,
            font=(FONT_NAME, 13, "bold"), cursor="hand2"
        ).pack(side=tk.RIGHT)

        self._update_mode_hints()
        self._update_setup_settings_summary()
        self._refresh_library()
        self._refresh_rosters()

    def _update_mode_hints(self) -> None:
        is_1v1 = self.battle_size_mode_var.get() == "1v1"
        if hasattr(self, "setup_hint_lbl"):
            self.setup_hint_lbl.config(
                text=(
                    "1v1 模式：双击头像选为 P1，右键头像选为 P2；左上/右上角标显示队伍归属"
                    if is_1v1
                    else "多人模式：可连续添加多名角色（如 2v3）；点击下方角色芯片可移除"
                )
            )

    def _on_battle_size_mode_changed(self) -> None:
        if self.battle_size_mode_var.get() == "1v1":
            if len(self.p1_paths) > 1:
                self.p1_paths = self.p1_paths[:1]
            if len(self.p2_paths) > 1:
                self.p2_paths = self.p2_paths[:1]
            self._selected_p1_idx = 0 if self.p1_paths else None
            self._selected_p2_idx = 0 if self.p2_paths else None
        self._update_mode_hints()
        self._refresh_rosters()

    def _resolve_character_meta(self, path: Path, force_reload: bool = False) -> Dict[str, Any]:
        resolved = self._safe_resolve(path)
        try:
            mtime = resolved.stat().st_mtime
        except OSError:
            mtime = -1.0

        if not force_reload and resolved in self._char_meta_cache:
            cached_mtime, cached_meta = self._char_meta_cache[resolved]
            if cached_mtime == mtime:
                return cached_meta

        try:
            char = load_character_from_file(resolved, team="P1", search_dir=self.char_dir)
            name = (char.name or "").strip() or path.stem
            portrait_path = self._find_portrait_path(char, source_file=resolved)
            meta = {
                "ok": True,
                "name": name,
                "max_hp": char.max_hp,
                "char_id": char.char_id,
                "portrait_path": portrait_path,
            }
            self._char_meta_cache[resolved] = (mtime, meta)
            return meta
        except Exception:
            return {"ok": False, "name": path.name, "max_hp": 0, "char_id": "", "portrait_path": None}

    def _refresh_library(self) -> None:
        self._tk_image_cache.clear()
        dir_entries = load_characters_from_dir(self.char_dir)
        entries: List[Tuple[Path, bool]] = [(p, False) for p, _ in dir_entries]
        seen_resolved = {self._safe_resolve(p) for p, _ in entries}

        kept_external: List[Path] = []
        for ext_p in self.external_files:
            rp = self._safe_resolve(ext_p)
            if ext_p.exists() and ext_p.is_file() and rp not in seen_resolved:
                entries.append((ext_p, True))
                seen_resolved.add(rp)
                kept_external.append(ext_p)
        self.external_files = kept_external

        resolved_entries: List[Tuple[Path, Dict[str, Any], bool]] = []
        name_counts: Dict[str, int] = {}
        for p, is_ext in entries:
            meta = self._resolve_character_meta(p, force_reload=True)
            resolved_entries.append((p, meta, is_ext))
            if meta["ok"]:
                cname = meta["name"]
                name_counts[cname] = name_counts.get(cname, 0) + 1

        self.available_files = []
        for w in self.lib_inner.winfo_children():
            w.destroy()
        self._lib_tile_widgets.clear()
        self._lib_grid_cols = 0

        for idx, (p, meta, is_ext) in enumerate(resolved_entries):
            if not meta["ok"]:
                disp = f"{p.name} [无效]"
            else:
                disp = meta["name"]
                if name_counts.get(meta["name"], 0) > 1:
                    disp = f"{disp} ({p.name})"
                if is_ext:
                    disp = f"{disp} [外部]"
            self.available_files.append((p, disp))

            tile = tk.Frame(self.lib_inner, bg="#0F1320", cursor="hand2")
            av_canvas = tk.Canvas(
                tile,
                width=GRID_AVATAR_SIZE,
                height=GRID_AVATAR_SIZE,
                bg="#151822",
                highlightthickness=0,
                bd=0,
                cursor="hand2",
            )
            av_canvas.pack()

            photo = self._load_portrait_photo(
                meta["portrait_path"],
                GRID_AVATAR_SIZE - 8,
                GRID_AVATAR_SIZE - 8,
                head_only=True,
            )
            av_canvas._photo_ref = photo  # type: ignore[attr-defined]
            if photo is not None:
                av_canvas.create_image(
                    GRID_AVATAR_SIZE // 2,
                    GRID_AVATAR_SIZE // 2,
                    image=photo,
                    anchor="center",
                    tags=("portrait",),
                )
            else:
                av_canvas.create_text(
                    GRID_AVATAR_SIZE // 2,
                    GRID_AVATAR_SIZE // 2,
                    text="?" if meta["ok"] else "!",
                    fill=FG_MUTED if meta["ok"] else ACCENT_RED,
                    font=(FONT_NAME, 26, "bold"),
                    tags=("portrait",),
                )

            short_name = disp if len(disp) <= 10 else f"{disp[:9]}…"
            name_lbl = tk.Label(
                tile,
                text=short_name,
                bg="#171B2A",
                fg=FG_TEXT if meta["ok"] else ACCENT_RED,
                font=(FONT_NAME, 9, "bold"),
                width=12,
                pady=2,
            )
            name_lbl.pack(fill=tk.X, pady=(1, 0))

            def _on_left(_e: tk.Event, i: int = idx) -> None:
                self._select_library_index(i)

            def _on_dbl(_e: tk.Event, i: int = idx) -> None:
                self._select_library_index(i)
                self._add_char("P1")

            def _on_right(_e: tk.Event, i: int = idx) -> str:
                self._select_library_index(i)
                self._add_char("P2")
                return "break"

            self._bind_recursive(tile, "<Button-1>", _on_left)
            self._bind_recursive(tile, "<Double-Button-1>", _on_dbl)
            self._bind_recursive(tile, "<Button-3>", _on_right)
            if sys.platform == "darwin":
                self._bind_recursive(tile, "<Button-2>", _on_right)

            self._lib_tile_widgets.append(
                {
                    "tile": tile,
                    "canvas": av_canvas,
                    "name_lbl": name_lbl,
                    "idx": idx,
                    "path": self._safe_resolve(p),
                    "meta": meta,
                    "disp": disp,
                    "file_name": p.name,
                }
            )

        if self.available_files:
            if self._selected_lib_idx is None or self._selected_lib_idx >= len(self.available_files):
                self._selected_lib_idx = 0
        else:
            self._selected_lib_idx = None

        self._relayout_lib_grid(force=True)
        self._update_lib_selection_visuals()
        self._refresh_rosters()
        self.root.after_idle(lambda: self._sync_canvas_scrollregion(self.lib_canvas))

    def _relayout_lib_grid(self, width: Optional[int] = None, force: bool = False) -> None:
        if not hasattr(self, "lib_canvas") or not hasattr(self, "lib_inner"):
            return
        avail_w = width if (width and width > 1) else self.lib_canvas.winfo_width()
        if avail_w <= 1:
            avail_w = 1100
        tile_step = GRID_AVATAR_SIZE + 16
        max_cols = max(3, (avail_w - 24) // tile_step)
        n_items = len(self._lib_tile_widgets)
        effective_cols = max(1, min(max_cols, n_items)) if n_items > 0 else max_cols
        if not force and effective_cols == self._lib_grid_cols:
            return
        self._lib_grid_cols = effective_cols

        prev_max = self._lib_max_grid_cols_used
        total_cols_range = max(prev_max, effective_cols + 2, 16)
        for c in range(total_cols_range):
            self.lib_inner.columnconfigure(c, weight=0)

        self.lib_inner.columnconfigure(0, weight=1)
        self.lib_inner.columnconfigure(effective_cols + 1, weight=1)
        self._lib_max_grid_cols_used = effective_cols + 2

        for item in self._lib_tile_widgets:
            r, c = divmod(item["idx"], effective_cols)
            item["tile"].grid(row=r, column=c + 1, padx=6, pady=6, sticky="n")

    def _select_library_index(self, idx: int) -> None:
        if 0 <= idx < len(self.available_files):
            self._selected_lib_idx = idx
            self._update_lib_selection_visuals()

    def _draw_tile_overlay(
        self,
        canvas: tk.Canvas,
        p1_count: int,
        p2_count: int,
        is_selected: bool,
        ok: bool,
    ) -> None:
        canvas.delete("overlay")
        w = GRID_AVATAR_SIZE
        h = GRID_AVATAR_SIZE
        in_p1 = p1_count > 0
        in_p2 = p2_count > 0

        if in_p1 and in_p2:
            mid = w // 2
            canvas.create_line(1, 1, mid, 1, fill=ACCENT_BLUE, width=3, tags=("overlay",))
            canvas.create_line(1, 1, 1, h - 2, fill=ACCENT_BLUE, width=3, tags=("overlay",))
            canvas.create_line(1, h - 2, mid, h - 2, fill=ACCENT_BLUE, width=3, tags=("overlay",))

            canvas.create_line(mid, 1, w - 2, 1, fill=ACCENT_RED, width=3, tags=("overlay",))
            canvas.create_line(w - 2, 1, w - 2, h - 2, fill=ACCENT_RED, width=3, tags=("overlay",))
            canvas.create_line(mid, h - 2, w - 2, h - 2, fill=ACCENT_RED, width=3, tags=("overlay",))
        elif in_p1:
            canvas.create_rectangle(
                1, 1, w - 2, h - 2, outline=ACCENT_BLUE, width=3, tags=("overlay",)
            )
        elif in_p2:
            canvas.create_rectangle(
                1, 1, w - 2, h - 2, outline=ACCENT_RED, width=3, tags=("overlay",)
            )
        else:
            bd_color = ACCENT_GOLD if is_selected else (BORDER_COLOR if ok else ACCENT_RED)
            canvas.create_rectangle(
                1, 1, w - 2, h - 2,
                outline=bd_color,
                width=3 if is_selected else 1,
                tags=("overlay",),
            )

        if is_selected and (in_p1 or in_p2):
            canvas.create_rectangle(
                4, 4, w - 5, h - 5,
                outline=ACCENT_GOLD,
                width=2,
                tags=("overlay",),
            )

        # 左上角边框出现 P1 队伍标志
        if in_p1:
            txt = "P1" if p1_count == 1 else f"P1×{p1_count}"
            bw = 28 if p1_count == 1 else 38
            bh = 18
            canvas.create_polygon(
                0, 0, bw, 0, bw - 4, bh, 0, bh,
                fill=ACCENT_BLUE,
                outline="#FFFFFF",
                width=1,
                tags=("overlay",),
            )
            canvas.create_text(
                (bw - 2) // 2,
                bh // 2,
                text=txt,
                fill="#FFFFFF",
                font=(FONT_NAME, 8, "bold"),
                tags=("overlay",),
            )

        # 右上角边框出现 P2 队伍标志
        if in_p2:
            txt = "P2" if p2_count == 1 else f"P2×{p2_count}"
            bw = 28 if p2_count == 1 else 38
            bh = 18
            canvas.create_polygon(
                w - bw, 0, w, 0, w, bh, w - bw + 4, bh,
                fill=ACCENT_RED,
                outline="#FFFFFF",
                width=1,
                tags=("overlay",),
            )
            canvas.create_text(
                w - (bw - 2) // 2,
                bh // 2,
                text=txt,
                fill="#FFFFFF",
                font=(FONT_NAME, 8, "bold"),
                tags=("overlay",),
            )

    def _update_lib_selection_visuals(self) -> None:
        p1_counts: Dict[Path, int] = {}
        for p in self.p1_paths:
            rp = self._safe_resolve(p)
            p1_counts[rp] = p1_counts.get(rp, 0) + 1

        p2_counts: Dict[Path, int] = {}
        for p in self.p2_paths:
            rp = self._safe_resolve(p)
            p2_counts[rp] = p2_counts.get(rp, 0) + 1

        sel_info_txt = "当前选中: 无"
        sel_info_fg = FG_MUTED

        for item in self._lib_tile_widgets:
            idx = item["idx"]
            rp = item["path"]
            meta = item["meta"]
            is_sel = idx == self._selected_lib_idx
            c1 = p1_counts.get(rp, 0)
            c2 = p2_counts.get(rp, 0)

            self._draw_tile_overlay(item["canvas"], c1, c2, is_sel, meta["ok"])

            lbl: tk.Label = item["name_lbl"]
            if is_sel:
                lbl.config(bg="#363D57", fg=ACCENT_GOLD if meta["ok"] else ACCENT_RED)
            elif c1 > 0 and c2 > 0:
                lbl.config(bg="#27263D", fg=FG_TEXT)
            elif c1 > 0:
                lbl.config(bg="#1B2A44", fg="#A8C8FF")
            elif c2 > 0:
                lbl.config(bg="#3D1F28", fg="#FFB4BC")
            else:
                lbl.config(bg="#171B2A", fg=FG_TEXT if meta["ok"] else ACCENT_RED)

            if is_sel:
                if meta["ok"]:
                    tags = []
                    if c1 > 0:
                        tags.append("P1" if c1 == 1 else f"P1×{c1}")
                    if c2 > 0:
                        tags.append("P2" if c2 == 1 else f"P2×{c2}")
                    team_tag = f"  [{' / '.join(tags)}]" if tags else ""
                    sel_info_txt = (
                        f"已选中: {item['disp']}  |  HP: {meta['max_hp']}  |  {item['file_name']}{team_tag}"
                    )
                    sel_info_fg = ACCENT_GOLD
                else:
                    sel_info_txt = f"加载失败: {item['file_name']}（无效角色卡）"
                    sel_info_fg = ACCENT_RED

        if hasattr(self, "lib_selected_lbl"):
            self.lib_selected_lbl.config(text=sel_info_txt, fg=sel_info_fg)

    def _refresh_rosters(self) -> None:
        if hasattr(self, "p1_strip_inner") and hasattr(self, "p2_strip_inner"):
            self._render_team_strip(
                self.p1_strip_title, self.p1_strip_inner, "P1", self.p1_paths, ACCENT_BLUE
            )
            self._render_team_strip(
                self.p2_strip_title, self.p2_strip_inner, "P2", self.p2_paths, ACCENT_RED
            )
        self._update_lib_selection_visuals()

    def _render_team_strip(
        self,
        title_lbl: tk.Label,
        container: tk.Frame,
        team: str,
        paths: List[Path],
        team_color: str,
    ) -> None:
        is_1v1 = self.battle_size_mode_var.get() == "1v1"
        count_txt = f"（{len(paths)}人）" if paths else "（未选）"
        title_lbl.config(text=f"{team} 阵营 {count_txt}")

        for w in container.winfo_children():
            w.destroy()

        if not paths:
            hint = "双击头像或点击「← 加入 P1」" if team == "P1" else "右键头像或点击「加入 P2 →」"
            tk.Label(
                container, text=f"尚未选择角色（{hint}）",
                bg=BG_PANEL, fg=FG_MUTED, font=(FONT_NAME, 9), pady=6, anchor="w"
            ).pack(fill=tk.X)
            return

        lib_label_map = {self._safe_resolve(p): label for p, label in self.available_files}
        chips_per_row = 3
        row_frame: Optional[tk.Frame] = None

        for idx, path in enumerate(paths):
            if idx % chips_per_row == 0:
                row_frame = tk.Frame(container, bg=BG_PANEL)
                row_frame.pack(fill=tk.X, pady=2)
            assert row_frame is not None

            meta = self._resolve_character_meta(path)
            disp_name = lib_label_map.get(self._safe_resolve(path), meta["name"])
            short_name = disp_name if len(disp_name) <= 10 else f"{disp_name[:9]}…"

            chip = tk.Frame(
                row_frame, bg=BG_CARD_ALT, bd=1, relief=tk.SOLID,
                highlightbackground=team_color, highlightthickness=1,
                padx=6, pady=4, cursor="hand2",
            )
            chip.pack(side=tk.LEFT, padx=(0, 6))

            self._make_portrait_widget(
                chip,
                meta["portrait_path"],
                box_w=32,
                box_h=32,
                bg="#151822",
                border_color=team_color,
                q_font_size=13,
                head_only=True,
            ).pack(side=tk.LEFT, padx=(0, 6))

            prefix = "" if is_1v1 else f"{idx + 1}."
            tk.Label(
                chip,
                text=f"{prefix}{short_name}",
                bg=BG_CARD_ALT,
                fg=FG_TEXT if meta["ok"] else ACCENT_RED,
                font=(FONT_NAME, 9, "bold"),
            ).pack(side=tk.LEFT, padx=(0, 6))

            rm_btn = tk.Label(
                chip, text="✕", bg=BG_CARD_ALT, fg=FG_MUTED,
                font=(FONT_NAME, 9, "bold"), padx=3, cursor="hand2"
            )
            rm_btn.pack(side=tk.RIGHT)
            rm_btn.bind("<Button-1>", lambda _e, t=team, i=idx: self._remove_char_at(t, i))
            self._bind_right_click(chip, lambda t=team, i=idx: self._remove_char_at(t, i))

    def _add_char(self, team: str) -> None:
        if self._selected_lib_idx is None or not (0 <= self._selected_lib_idx < len(self.available_files)):
            return
        path = self.available_files[self._selected_lib_idx][0]
        meta = self._resolve_character_meta(path)
        if not meta["ok"]:
            messagebox.showwarning("无法加入", f"该文件不是有效的角色卡：\n{path.name}")
            return

        is_1v1 = self.battle_size_mode_var.get() == "1v1"
        if team == "P1":
            if is_1v1:
                self.p1_paths = [path]
                self._selected_p1_idx = 0
            else:
                self.p1_paths.append(path)
                self._selected_p1_idx = len(self.p1_paths) - 1
        else:
            if is_1v1:
                self.p2_paths = [path]
                self._selected_p2_idx = 0
            else:
                self.p2_paths.append(path)
                self._selected_p2_idx = len(self.p2_paths) - 1
        self._refresh_rosters()

    def _browse_external(self) -> None:
        fpath = filedialog.askopenfilename(
            title="选择角色卡 (.py)",
            filetypes=[("Python 文件", "*.py"), ("所有文件", "*.*")],
        )
        if not fpath:
            return
        p = Path(fpath)
        resolved = self._safe_resolve(p)

        for idx, (existing_p, _) in enumerate(self.available_files):
            if self._safe_resolve(existing_p) == resolved:
                self._select_library_index(idx)
                return

        meta = self._resolve_character_meta(p, force_reload=True)
        if not meta["ok"]:
            messagebox.showerror("加载失败", f"所选文件不是有效的角色卡：\n{p}")
            return

        if resolved not in {self._safe_resolve(ep) for ep in self.external_files}:
            self.external_files.append(p)
        self._refresh_library()

        for idx, (existing_p, _) in enumerate(self.available_files):
            if self._safe_resolve(existing_p) == resolved:
                self._select_library_index(idx)
                break

    def _remove_char_at(self, team: str, idx: int) -> None:
        lst = self.p1_paths if team == "P1" else self.p2_paths
        if 0 <= idx < len(lst):
            lst.pop(idx)
            if team == "P1":
                self._selected_p1_idx = min(idx, len(lst) - 1) if lst else None
            else:
                self._selected_p2_idx = min(idx, len(lst) - 1) if lst else None
            self._refresh_rosters()

    def _remove_char(self, team: str) -> None:
        lst = self.p1_paths if team == "P1" else self.p2_paths
        if not lst:
            return
        if self.battle_size_mode_var.get() == "1v1":
            self._remove_char_at(team, 0)
            return
        sel = self._selected_p1_idx if team == "P1" else self._selected_p2_idx
        if sel is None or not (0 <= sel < len(lst)):
            sel = len(lst) - 1
        self._remove_char_at(team, sel)

    def _clear_team(self, team: str) -> None:
        if team == "P1":
            self.p1_paths.clear()
            self._selected_p1_idx = None
        else:
            self.p2_paths.clear()
            self._selected_p2_idx = None
        self._refresh_rosters()

    def _on_start_clicked(self) -> None:
        if not self.p1_paths or not self.p2_paths:
            messagebox.showwarning("阵容不完整", "请至少为 P1 和 P2 各加入 1 名角色！")
            return

        roster: List[Character] = []
        name_counts: Dict[str, int] = {}
        try:
            for team, paths in (("P1", self.p1_paths), ("P2", self.p2_paths)):
                for idx, path in enumerate(paths, start=1):
                    char = load_character_from_file(path, team=team, search_dir=self.char_dir)
                    char.char_id = f"{char.char_id}_{team}_{idx}"
                    char.custom_state["_source_path"] = str(self._safe_resolve(path))
                    name_counts[char.name] = name_counts.get(char.name, 0) + 1
                    roster.append(char)

            seen_counter: Dict[str, int] = {}
            for c in roster:
                if name_counts[c.name] > 1:
                    seen_counter[c.name] = seen_counter.get(c.name, 0) + 1
                    c.name = f"{c.name}#{seen_counter[c.name]}({c.team})"

            self._start_battle(roster)
        except Exception as exc:
            messagebox.showerror("启动战斗失败", f"{exc}\n\n{traceback.format_exc()}")

    # ---- 页面 2：战斗主界面 ----
    def build_battle_page(self) -> None:
        self._clear_container()

        top_bar = tk.Frame(self.container, bg=BG_PANEL, padx=16, pady=8)
        top_bar.pack(fill=tk.X)

        self.round_lbl = tk.Label(
            top_bar, text="正在初始化战斗...", bg=BG_PANEL, fg=ACCENT_GOLD,
            font=(FONT_NAME, 13, "bold")
        )
        self.round_lbl.pack(side=tk.LEFT)

        self.phase_lbl = tk.Label(
            top_bar, text="[状态: 准备中]", bg=BG_CARD, fg=ACCENT_BLUE,
            padx=10, pady=2, font=(FONT_NAME, 9, "bold")
        )
        self.phase_lbl.pack(side=tk.LEFT, padx=14)

        self.bgm_lbl = tk.Label(
            top_bar, text="♪ BGM: 无", bg=BG_PANEL, fg=ACCENT_PURPLE,
            font=(FONT_NAME, 10, "bold")
        )
        self.bgm_lbl.pack(side=tk.LEFT, padx=8)

        tk.Button(
            top_bar, text="返回配置", command=self._abort_and_return_setup,
            bg=BG_INPUT, fg=ACCENT_RED, relief=tk.FLAT, padx=12, pady=4,
            font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0
        ).pack(side=tk.RIGHT)

        ctrl_bar = tk.Frame(
            self.container, bg="#151822", padx=16, pady=6,
            highlightbackground=BORDER_COLOR, highlightthickness=1
        )
        ctrl_bar.pack(fill=tk.X)

        self.pause_btn = tk.Button(
            ctrl_bar, text="暂停 [Space]", command=self._on_toggle_pause,
            bg=BG_INPUT, fg=FG_TEXT, relief=tk.FLAT, padx=12, pady=4,
            font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0
        )
        self.pause_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.auto_btn = tk.Button(
            ctrl_bar, text="自动投掷: 关闭 [A]", command=self._on_toggle_auto,
            bg=BG_INPUT, fg=FG_TEXT, relief=tk.FLAT, padx=12, pady=4,
            font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0
        )
        self.auto_btn.pack(side=tk.LEFT, padx=(0, 12))

        self.settings_btn = tk.Button(
            ctrl_bar, text="⚙ 设置 [Esc]", command=self._open_settings_dialog,
            bg=BG_INPUT, fg=FG_TEXT, relief=tk.FLAT, padx=12, pady=4,
            font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0
        )
        self.settings_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.battle_mode_lbl = tk.Label(
            ctrl_bar, text="", bg="#151822", fg=ACCENT_BLUE,
            font=(FONT_NAME, 9, "bold")
        )
        self.battle_mode_lbl.pack(side=tk.LEFT, padx=4)

        self.takeover_btn = tk.Button(
            ctrl_bar, text="▶ 接管P1手动", command=self._on_takeover_manual,
            bg=BG_INPUT, fg=FG_MUTED, relief=tk.FLAT, padx=12, pady=4,
            font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0
        )
        self.takeover_btn.pack(side=tk.RIGHT)

        paned = tk.PanedWindow(
            self.container, orient=tk.VERTICAL, bg=BG_DARK, sashwidth=5, relief=tk.FLAT
        )
        paned.pack(fill=tk.BOTH, expand=True, padx=12, pady=8)

        field_frame = tk.Frame(paned, bg=BG_DARK)
        paned.add(field_frame, minsize=250)
        field_frame.columnconfigure(0, weight=5)
        field_frame.columnconfigure(1, weight=4)
        field_frame.columnconfigure(2, weight=5)
        field_frame.rowconfigure(0, weight=1)

        self.p1_inner = self._create_scrollable_panel(
            field_frame, "P1 队伍（右键角色查看详情/撤回）", ACCENT_BLUE
        )
        self.p1_inner.outer_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 6))

        roll_card = tk.Frame(field_frame, bg=BG_PANEL, bd=1, relief=tk.SOLID, padx=14, pady=12)
        roll_card.grid(row=0, column=1, sticky="nsew", padx=4)

        tk.Label(
            roll_card, text="拼点与投掷舞台", bg=BG_PANEL, fg=FG_MUTED,
            font=(FONT_NAME, 9, "bold")
        ).pack(anchor="w")

        roll_top = tk.Frame(roll_card, bg=BG_PANEL, pady=6)
        roll_top.pack(fill=tk.X)
        self.roll_actor_lbl = tk.Label(
            roll_top, text="等待技能掷骰...", bg=BG_PANEL, fg=ACCENT_GOLD,
            font=(FONT_NAME, 11, "bold"), anchor="w", wraplength=260, justify=tk.LEFT
        )
        self.roll_actor_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.roll_score_lbl = tk.Label(
            roll_top, text="点数: -", bg=BG_PANEL, fg=FG_TEXT,
            font=(FONT_NAME, 13, "bold")
        )
        self.roll_score_lbl.pack(side=tk.RIGHT)

        self.coins_wrap = tk.Frame(roll_card, bg=BG_CARD, padx=10, pady=14)
        self.coins_wrap.pack(fill=tk.BOTH, expand=True, pady=(4, 10))

        self.reveal_btn = tk.Button(
            roll_card, text="揭晓下一枚硬币 [Space / Enter]",
            command=self._on_reveal_clicked,
            state=tk.DISABLED, bg=BG_INPUT, fg=FG_MUTED, relief=tk.FLAT,
            pady=8, font=(FONT_NAME, 10, "bold"), cursor="hand2", takefocus=0
        )
        self.reveal_btn.pack(fill=tk.X)

        self.p2_inner = self._create_scrollable_panel(
            field_frame, "P2 队伍（右键角色查看详情）", ACCENT_RED
        )
        self.p2_inner.outer_frame.grid(row=0, column=2, sticky="nsew", padx=(6, 0))

        self.dock_frame = tk.Frame(paned, bg=BG_PANEL, bd=1, relief=tk.SOLID, padx=14, pady=10)
        paned.add(self.dock_frame, minsize=220)

        dock_hdr = tk.Frame(self.dock_frame, bg=BG_PANEL)
        dock_hdr.pack(fill=tk.X)
        tk.Label(
            dock_hdr, text="【选技操作台】", bg=BG_PANEL, fg=ACCENT_GOLD,
            font=(FONT_NAME, 11, "bold")
        ).pack(side=tk.LEFT)
        self.action_title_lbl = tk.Label(
            dock_hdr, text="等待角色行动...", bg=BG_PANEL, fg=ACCENT_BLUE,
            font=(FONT_NAME, 11, "bold")
        )
        self.action_title_lbl.pack(side=tk.LEFT, padx=10)

        self.action_info_lbl = tk.Label(
            self.dock_frame,
            text="当轮到己方手动角色选技时，这里会显示可点击的技能卡片；全员选完后按 [Space] 开始拼点。",
            bg=BG_PANEL, fg=FG_MUTED, font=(FONT_NAME, 9), anchor="w", justify=tk.LEFT
        )
        self.action_info_lbl.pack(fill=tk.X, pady=(3, 6))

        self.selected_chips_frame = tk.Frame(self.dock_frame, bg=BG_PANEL)

        self.dock_canvas_wrap = tk.Frame(self.dock_frame, bg=BG_PANEL)
        self.dock_canvas_wrap.pack(fill=tk.BOTH, expand=True)
        self.dock_canvas = tk.Canvas(self.dock_canvas_wrap, bg=BG_PANEL, highlightthickness=0)
        dock_scroll = tk.Scrollbar(self.dock_canvas_wrap, orient=tk.VERTICAL, command=self.dock_canvas.yview)
        self.dock_inner = tk.Frame(self.dock_canvas, bg=BG_PANEL)
        self.dock_inner.bind(
            "<Configure>",
            lambda _e: self._sync_canvas_scrollregion(self.dock_canvas),
        )
        self._dock_win_id = self.dock_canvas.create_window((0, 0), window=self.dock_inner, anchor="nw")

        def _on_dock_canvas_configure(e: tk.Event) -> None:
            self.dock_canvas.itemconfigure(self._dock_win_id, width=e.width)
            self._sync_canvas_scrollregion(self.dock_canvas)

        self.dock_canvas.bind("<Configure>", _on_dock_canvas_configure)
        self.dock_canvas.configure(yscrollcommand=dock_scroll.set)
        self.dock_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        dock_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self._bind_mousewheel(self.dock_canvas)

        for w in (
            self.dock_frame, dock_hdr, self.action_title_lbl,
            self.action_info_lbl, self.dock_canvas, self.dock_inner,
        ):
            self._bind_right_click(w, self._on_dock_right_click)

        log_frame = tk.Frame(paned, bg=BG_PANEL, bd=1, relief=tk.SOLID, padx=10, pady=6)
        paned.add(log_frame, minsize=160)
        tk.Label(
            log_frame, text="战斗日志", bg=BG_PANEL, fg=FG_MUTED,
            font=(FONT_NAME, 9, "bold"), anchor="w"
        ).pack(fill=tk.X)

        log_box = tk.Frame(log_frame, bg="#0D0E13")
        log_box.pack(fill=tk.BOTH, expand=True, pady=(4, 0))
        self.log_text = tk.Text(
            log_box, bg="#0D0E13", fg=FG_TEXT, font=("Consolas", 10),
            wrap=tk.WORD, relief=tk.FLAT, state=tk.DISABLED, padx=8, pady=6
        )
        log_scroll = tk.Scrollbar(log_box, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_scroll.set)
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        log_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        self.log_text.tag_configure("round", foreground=ACCENT_GOLD, font=(FONT_NAME, 10, "bold"))
        self.log_text.tag_configure("clash", foreground=ACCENT_BLUE)
        self.log_text.tag_configure("damage", foreground=ACCENT_RED)
        self.log_text.tag_configure("heal", foreground=ACCENT_GREEN)
        self.log_text.tag_configure("special", foreground=ACCENT_GOLD)
        self.log_text.tag_configure("domain", foreground=ACCENT_PURPLE)
        self.log_text.tag_configure("system", foreground="#6ED6D6")
        self.log_text.tag_configure("muted", foreground=FG_MUTED)

    def _create_scrollable_panel(self, parent: tk.Widget, title: str, color: str) -> Any:
        frame = tk.Frame(parent, bg=BG_PANEL, bd=1, relief=tk.SOLID)
        tk.Label(
            frame, text=title, bg=BG_PANEL, fg=color, font=(FONT_NAME, 11, "bold"), pady=7
        ).pack(fill=tk.X)

        canvas = tk.Canvas(frame, bg=BG_PANEL, highlightthickness=0)
        scroll = tk.Scrollbar(frame, orient=tk.VERTICAL, command=canvas.yview)
        inner = tk.Frame(canvas, bg=BG_PANEL)
        inner.bind("<Configure>", lambda _e: self._sync_canvas_scrollregion(canvas))
        win_id = canvas.create_window((0, 0), window=inner, anchor="nw")

        def _on_cfg(e: tk.Event) -> None:
            canvas.itemconfigure(win_id, width=e.width)
            self._sync_canvas_scrollregion(canvas)

        canvas.bind("<Configure>", _on_cfg)
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=6, pady=(0, 6))
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self._bind_mousewheel(canvas)

        inner.outer_frame = frame  # type: ignore[attr-defined]
        return inner

    # ---- 启动后台战斗 ----
    def _start_battle(self, roster: List[Character]) -> None:
        self._close_settings_dialog()
        self._abort_flag = False
        self._battle_finished = False
        self._paused = False
        self._pause_event.set()
        self._saved_phase_before_pause = None

        self._waiting_coin = False
        self._waiting_clash_start = False
        self._selection_phase_active = False
        self._can_undo_now = False
        self._undo_requested = False
        self._delegate_to_ai_requested = False
        self._undo_target_action = None
        self._pending_action_ctx = None
        self._confirm_selections = []

        self._recent_stdout_lines.clear()
        while not self.ui_queue.empty():
            try:
                self.ui_queue.get_nowait()
            except queue.Empty:
                break

        self.build_battle_page()

        roll_handler = GUIRollHandler(self, auto_delay=float(self.delay_var.get()))
        kwargs: Dict[str, Any] = {
            "characters": roster,
            "auto_roll": bool(self.auto_roll_var.get()),
            "roll_handler": roll_handler,
            "logger": lambda msg: self.post_event("log", str(msg)),
            "show_turn_board": False,
            "bgm_dir": self.bgm_dir,
            "confirm_selections_handler": self._gui_confirm_selections,
        }
        if not self.enable_bgm_var.get() and NullAudioBackend is not None:
            kwargs["audio_backend"] = NullAudioBackend()

        sig = inspect.signature(CombatEngine.__init__)
        supported_kwargs = {k: v for k, v in kwargs.items() if k in sig.parameters}
        engine = CombatEngine(**supported_kwargs)

        mode = self.mode_var.get()
        self._apply_engine_mode(engine, mode)

        for ename in (
            "ROUND_START", "TURN_START", "BEFORE_SELECT_ACTION", "AFTER_SELECT_ACTION",
            "RESOLVE_MATCHUPS", "CLASH_START", "CLASH_ROLL", "CLASH_WIN", "CLASH_LOSE",
            "AOE_CONTEST_START", "AOE_START", "UNOPPOSED_ATTACK_START",
            "UNBREAKABLE_ATTACK_START", "TURN_END",
        ):
            et = getattr(EventType, ename, None)
            if et is not None:
                engine.events.subscribe(et, lambda ctx: self.wait_if_paused(), priority=-99999)

        for ename in (
            "GAME_START", "ROUND_START", "TURN_START", "TURN_END", "AFTER_SELECT_ACTION",
            "AFTER_TAKE_DAMAGE", "STATUS_APPLY", "STATUS_REMOVE", "CHARACTER_DEATH",
            "BGM_CHANGED", "AUTO_ROLL_TOGGLED", "PASSIVE_TRIGGERED",
        ):
            et = getattr(EventType, ename, None)
            if et is not None:
                engine.events.subscribe(
                    et, lambda ctx: self.post_event("refresh", None), priority=9999
                )

        for ename in ("RESOLVE_MATCHUPS", "AOE_CONTEST_START", "CLASH_START"):
            et = getattr(EventType, ename, None)
            if et is not None:
                engine.events.subscribe(
                    et, lambda ctx: self.post_event("combat_phase", None), priority=-99998
                )

        self.engine = engine
        self._update_auto_btn(engine.auto_roll)
        self._update_pause_btn(False)
        self._update_mode_buttons()
        self._refresh_board()
        self.root.focus_set()

        def _worker() -> None:
            self._worker_ident = threading.get_ident()
            orig_stdout = sys.stdout
            orig_input = builtins.input
            interceptor = _ScopedStdout(
                orig_stdout=orig_stdout,
                worker_ident_fn=lambda: self._worker_ident,
                log_cb=lambda m: self.post_event("log", m),
                recent_lines=self._recent_stdout_lines,
            )
            sys.stdout = interceptor  # type: ignore[assignment]
            builtins.input = self._gui_input_bridge
            try:
                self.post_event(
                    "log",
                    f"[系统] 战斗启动（模式 {mode}，队伍人数 P1:{len(self.p1_paths)} vs P2:{len(self.p2_paths)}）",
                )
                winner = engine.run_game()
                self.post_event("game_end", winner)
            except BattleAborted:
                pass
            except Exception as exc:
                err_tb = traceback.format_exc()
                self.post_event("log", f"[引擎异常] {exc}\n{err_tb}")
                self.post_event("error", f"{exc}\n\n{err_tb}")
            finally:
                try:
                    interceptor.flush()
                except Exception:
                    pass
                sys.stdout = orig_stdout
                builtins.input = orig_input
                self._worker_ident = None
                if self._abort_flag:
                    try:
                        engine.bgm.stop_all()
                    except Exception:
                        pass

        self.battle_thread = threading.Thread(target=_worker, daemon=True)
        self.battle_thread.start()

    # ---- 线程通信、暂停与战中切换操控 ----
    def post_event(self, kind: str, payload: Any) -> None:
        self.ui_queue.put((kind, payload))

    def check_abort(self) -> None:
        if self._abort_flag:
            raise BattleAborted()

    def wait_if_paused(self) -> None:
        self.check_abort()
        if not self._pause_event.is_set():
            self._pause_event.wait()
            self.check_abort()

    def _make_p1_manual_p2_ai(self) -> Callable[..., Action]:
        def p1_manual_p2_ai(
            eng: CombatEngine, char: Character, slot_idx: int, prev: List[Action]
        ) -> Action:
            if char.team == "P1":
                return self._gui_manual_selector(eng, char, slot_idx, prev)
            return eng._default_ai_select(char, slot_idx, prev)

        return p1_manual_p2_ai

    def _apply_engine_mode(self, engine: CombatEngine, mode: str) -> None:
        if mode == "1":
            engine.manual_selector = self._gui_manual_selector
        elif mode == "2":
            engine.manual_selector = self._make_p1_manual_p2_ai()
        else:
            engine.manual_selector = None

    def _update_mode_buttons(self) -> None:
        cur = self.mode_var.get()
        if hasattr(self, "battle_mode_lbl") and self.battle_mode_lbl.winfo_exists():
            label_txt = MODE_LABELS.get(cur, cur)
            fg = ACCENT_BLUE if cur == "2" else (ACCENT_GOLD if cur == "1" else ACCENT_PURPLE)
            self.battle_mode_lbl.config(
                text=f"操控模式: {label_txt}",
                fg=FG_MUTED if self._battle_finished else fg,
            )

        if hasattr(self, "settings_btn") and self.settings_btn.winfo_exists():
            self.settings_btn.config(
                state=tk.DISABLED if self._battle_finished else tk.NORMAL,
                fg=FG_MUTED if self._battle_finished else FG_TEXT,
            )

        if hasattr(self, "takeover_btn") and self.takeover_btn.winfo_exists():
            if self._battle_finished:
                self.takeover_btn.config(
                    state=tk.DISABLED, bg=BG_INPUT, fg=FG_MUTED, text="▶ 接管P1手动"
                )
            elif cur == "3" or self._paused:
                self.takeover_btn.config(
                    state=tk.NORMAL,
                    bg=ACCENT_GREEN,
                    fg="#111",
                    text="▶ 接管P1手动" if cur == "3" else "▶ 继续并手动操作",
                )
            else:
                self.takeover_btn.config(
                    state=tk.DISABLED, bg=BG_INPUT, fg=FG_MUTED, text="▶ 接管P1手动"
                )

    def _switch_runtime_mode(self, new_mode: str, auto_unpause: bool = False) -> None:
        if not self.engine or self._battle_finished:
            return
        old_mode = self.mode_var.get()
        self.mode_var.set(new_mode)
        self._apply_engine_mode(self.engine, new_mode)
        self._update_mode_buttons()

        if self._pending_action_ctx is not None:
            cur_char: Character = self._pending_action_ctx["char"]
            needs_ai_now = (new_mode == "3") or (new_mode == "2" and cur_char.team != "P1")
            if needs_ai_now:
                self._delegate_to_ai_requested = True
                self._pending_action_ctx = None
                self._can_undo_now = False
                self._render_selected_chips([])
                self._clear_dock()
                self.action_title_lbl.config(text="已交由 AI 选技...", fg=FG_MUTED)
                self.action_info_lbl.config(text="当前行动已切换为 AI 自动决策。", fg=FG_MUTED)
                self._action_event.set()
        elif self._waiting_clash_start and new_mode == "3":
            self._on_start_clash_clicked()

        if old_mode != new_mode:
            auto_txt = "开启" if self.engine.auto_roll else "关闭"
            if new_mode in ("1", "2"):
                hint = (
                    f"将在下一个己方选技节点交由你手动操作"
                    f"（自动投掷当前：{auto_txt}，可按 [A] 切换）"
                )
            else:
                hint = "已交由 AI 自动托管"
            self._append_log(f"[系统] 操控模式切换：{MODE_LABELS.get(new_mode, new_mode)} — {hint}")

        if auto_unpause and self._paused:
            self._set_paused(False)
        elif self._paused and new_mode in ("1", "2") and not auto_unpause:
            self._append_log("[系统] 当前处于暂停状态，按 [Space] 或点击【继续】即可进入手动操作。")

        if self._settings_dialog is None:
            self.root.focus_set()

    def _on_takeover_manual(self) -> None:
        if not self.engine or self._battle_finished:
            return
        cur = self.mode_var.get()
        self._switch_runtime_mode("2" if cur == "3" else cur, auto_unpause=True)

    def _gui_manual_selector(
        self,
        engine: CombatEngine,
        char: Character,
        slot_idx: int,
        previous_selections: List[Action],
    ) -> Action:
        self.check_abort()
        self.wait_if_paused()
        usable = [
            sk
            for sk in char.get_usable_skills(engine)
            if sk.is_aoe or sk.clash_aoe or engine.get_selectable_targets(char, sk, for_ai=False)
        ]
        if not usable:
            self.post_event("log", f"[选技] {char.name} 无可用技能（本回合只能挨打）")
            return Action(actor=char, skill=None, targets=[], consume_from_hand=False)

        self._action_result = None
        self._undo_requested = False
        self._delegate_to_ai_requested = False
        self._undo_target_action = None
        self._action_event.clear()

        self.post_event(
            "request_action",
            {
                "char": char,
                "slot_idx": slot_idx,
                "usable": usable,
                "prev_actions": list(previous_selections),
            },
        )
        self._action_event.wait()
        self.check_abort()
        if self._delegate_to_ai_requested:
            self._delegate_to_ai_requested = False
            return engine._default_ai_select(char, slot_idx, previous_selections)
        if self._undo_requested:
            target_act = self._undo_target_action
            self._undo_requested = False
            self._undo_target_action = None
            raise UndoSelectionRequest(target_act)
        assert self._action_result is not None
        self._action_result.extra["_is_manual"] = True
        return self._action_result

    def _gui_confirm_selections(self, engine: CombatEngine, selections: List[Action]) -> None:
        self.check_abort()
        self.wait_if_paused()
        self._undo_requested = False
        self._undo_target_action = None
        self._clash_start_event.clear()
        self.post_event("confirm_selections", {"selections": list(selections)})
        self._clash_start_event.wait()
        self.check_abort()
        if self._undo_requested:
            target_act = self._undo_target_action
            self._undo_requested = False
            self._undo_target_action = None
            raise UndoSelectionRequest(target_act)

    def wait_for_coin(self, info: Dict[str, Any]) -> None:
        self.check_abort()
        self.wait_if_paused()
        self._coin_event.clear()
        self.post_event("wait_coin", info)
        self._coin_event.wait()
        self.check_abort()

    def _gui_input_bridge(self, prompt: str = "") -> str:
        self.check_abort()
        recent = list(self._recent_stdout_lines[-12:])
        self._input_result = "0"
        self._input_event.clear()
        self.post_event("request_input", {"prompt": prompt, "recent": recent})
        self._input_event.wait()
        self.check_abort()
        return self._input_result

    # ---- UI 队列轮询与刷新 ----
    def _poll_ui_queue(self) -> None:
        try:
            processed = 0
            need_refresh = False
            while processed < 80:
                try:
                    kind, payload = self.ui_queue.get_nowait()
                except queue.Empty:
                    break
                processed += 1

                if kind == "log":
                    self._append_log(payload)
                elif kind == "refresh":
                    need_refresh = True
                elif kind == "combat_phase":
                    self._selection_phase_active = False
                    self._can_undo_now = False
                    need_refresh = True
                elif kind == "roll_begin":
                    self._selection_phase_active = False
                    self._can_undo_now = False
                    self._render_roll_begin(payload)
                    need_refresh = True
                elif kind == "wait_coin":
                    self._render_wait_coin(payload)
                elif kind == "coin_reveal":
                    self._render_coin_reveal(payload)
                elif kind == "roll_end":
                    self._render_roll_end(payload)
                    need_refresh = True
                elif kind == "request_action":
                    self._render_action_dock(payload)
                    need_refresh = True
                elif kind == "confirm_selections":
                    self._render_confirm_selections(payload)
                    need_refresh = True
                elif kind == "request_input":
                    self._open_prompt_dialog(payload)
                elif kind == "game_end":
                    need_refresh = True
                    self._on_game_end(payload)
                elif kind == "error":
                    messagebox.showerror("战斗异常", payload)

            if need_refresh:
                self._refresh_board()
        except Exception as exc:
            err = traceback.format_exc()
            print(err, file=sys.__stderr__)
            try:
                self._append_log(f"[UI异常] {exc}\n{err}")
            except Exception:
                pass
        finally:
            self.root.after(25, self._poll_ui_queue)

    def _append_log(self, msg: str) -> None:
        if not hasattr(self, "log_text"):
            return
        tag = None
        if "================" in msg or "--- 第" in msg or "=== 战斗" in msg:
            tag = "round"
        elif "[系统]" in msg or "[撤回选技]" in msg:
            tag = "system"
        elif "[★" in msg or "[空间斩" in msg or "[也就是说" in msg or "[好不容易" in msg:
            tag = "special"
        elif "[伏魔御厨子]" in msg or "[领域" in msg or "[术式" in msg or "[当前BGM]" in msg:
            tag = "domain"
        elif "[伤害]" in msg or "[阵亡]" in msg or "[烧伤]" in msg or "[流血]" in msg or "[破裂]" in msg or "[腐蚀]" in msg:
            tag = "damage"
        elif "回复" in msg or "[反转术式" in msg:
            tag = "heal"
        elif "[拼点" in msg or "[拦截拼点" in msg or "[迎击" in msg or "[群攻" in msg or "[追击]" in msg:
            tag = "clash"
        elif msg.startswith("    "):
            tag = "muted"

        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, msg + "\n", tag) if tag else self.log_text.insert(tk.END, msg + "\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _refresh_board(self) -> None:
        eng = self.engine
        if not eng or not hasattr(self, "round_lbl"):
            return

        if eng.round_num <= 0:
            self.round_lbl.config(text="战斗初始化中...")
        else:
            self.round_lbl.config(
                text=f"第 {eng.round_num} 轮 · 第 {max(1, eng.turn_in_round)} 回合"
            )

        tr = getattr(eng.bgm, "current_track", None)
        if tr:
            owner_name = tr.owner.name if tr.owner else "场地"
            self.bgm_lbl.config(text=f"♪ BGM: 《{tr.title}》 ({owner_name})")
        else:
            self.bgm_lbl.config(text="♪ BGM: 无")

        self._update_auto_btn(eng.auto_roll)
        self._update_pause_btn(self._paused)
        self._update_mode_buttons()

        chars = list(eng.characters)
        cur_selections = (
            list(getattr(eng, "current_turn_selections", ()))
            if self._selection_phase_active
            else []
        )
        self._render_team_cards(
            self.p1_inner, [c for c in chars if c.team == "P1"], ACCENT_BLUE, cur_selections
        )
        self._render_team_cards(
            self.p2_inner, [c for c in chars if c.team != "P1"], ACCENT_RED, cur_selections
        )

    def _render_team_cards(
        self,
        container: tk.Frame,
        chars: List[Character],
        team_color: str,
        cur_selections: List[Action],
    ) -> None:
        for w in container.winfo_children():
            w.destroy()

        eng = self.engine
        if not eng:
            return

        for c in chars:
            bg = BG_CARD if c.alive else BG_CARD_DEAD
            c_acts = [a for a in cur_selections if a.actor is c]
            manual_acts = [a for a in c_acts if a.extra.get("_is_manual") and a.skill is not None]
            can_undo_this = bool(manual_acts and self._can_undo_now)

            card = tk.Frame(
                container, bg=bg, bd=1, relief=tk.SOLID,
                highlightbackground=ACCENT_GOLD if can_undo_this else BORDER_COLOR,
                highlightthickness=1, padx=10, pady=8,
                cursor="hand2",
            )
            card.pack(fill=tk.X, pady=4, padx=2)

            body_row = tk.Frame(card, bg=bg)
            body_row.pack(fill=tk.X)

            src_str = (
                c.custom_state.get("_source_path")
                if isinstance(getattr(c, "custom_state", None), dict)
                else None
            )
            p_path = self._find_portrait_path(c, source_file=Path(src_str) if src_str else None)
            self._make_portrait_widget(
                body_row, p_path, box_w=64, box_h=64, bg="#151822",
                border_color=team_color if c.alive else BORDER_COLOR,
                q_font_size=22, alive=c.alive, head_only=True,
            ).pack(side=tk.LEFT, padx=(0, 10), anchor="n")

            info_col = tk.Frame(body_row, bg=bg)
            info_col.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

            hdr = tk.Frame(info_col, bg=bg)
            hdr.pack(fill=tk.X)
            tk.Label(
                hdr, text=c.name if c.alive else f"{c.name} [阵亡]",
                bg=bg, fg=team_color if c.alive else FG_MUTED, font=(FONT_NAME, 11, "bold")
            ).pack(side=tk.LEFT)
            tk.Label(
                hdr, text=f"余牌: {len(c.available_skills)}", bg=bg, fg=FG_MUTED, font=(FONT_NAME, 9)
            ).pack(side=tk.RIGHT)

            if c.alive and hasattr(eng, "get_speed"):
                tk.Label(
                    hdr, text=f"速度:{eng.get_speed(c)}", bg="#2C2716", fg=ACCENT_GOLD,
                    padx=6, pady=1, font=(FONT_NAME, 9, "bold")
                ).pack(side=tk.RIGHT, padx=(0, 8))

            hp_pct = max(0, min(100, int((c.hp / max(1, c.max_hp)) * 100)))
            hp_pct_str = eng.format_hp_percent(c) if hasattr(eng, "format_hp_percent") else f"{hp_pct}%"
            hp_row = tk.Frame(info_col, bg=bg)
            hp_row.pack(fill=tk.X, pady=(4, 2))
            ttk.Progressbar(hp_row, style="HP.Horizontal.TProgressbar", maximum=100, value=hp_pct).pack(
                side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8)
            )
            tk.Label(
                hp_row, text=f"{c.hp}/{c.max_hp} ({hp_pct_str})",
                bg=bg, fg=FG_TEXT, font=("Consolas", 9, "bold")
            ).pack(side=tk.RIGHT)

            for p in getattr(c, "passives", []):
                res_chips: List[Tuple[str, str]] = []
                if hasattr(p, "cursed_energy"):
                    res_chips.append((f"咒力:{getattr(p, 'cursed_energy')}", ACCENT_BLUE))
                if hasattr(p, "excitement"):
                    res_chips.append((f"兴致:{getattr(p, 'excitement')}", ACCENT_GOLD))
                if getattr(p, "domain_turns_left", 0) > 0 and not getattr(p, "burnout_active", False):
                    res_chips.append((f"领域:{getattr(p, 'domain_turns_left')}回合", ACCENT_PURPLE))
                if getattr(p, "burnout_active", False):
                    res_chips.append(("术式熔断", ACCENT_RED))
                if res_chips:
                    r_row = tk.Frame(info_col, bg=bg)
                    r_row.pack(fill=tk.X, pady=(2, 1))
                    for rtxt, rfg in res_chips:
                        tk.Label(
                            r_row, text=rtxt, bg="#171923", fg=rfg, padx=5, pady=1,
                            font=(FONT_NAME, 8, "bold")
                        ).pack(side=tk.LEFT, padx=(0, 4))

                if getattr(p, "true_form_triggered", False):
                    parts_row = tk.Frame(info_col, bg=bg)
                    parts_row.pack(fill=tk.X, pady=(2, 1))
                    for attr_name in ("mouth_part", "arms_part"):
                        part = getattr(p, attr_name, None)
                        if part is not None:
                            p_fg = ACCENT_GOLD if part.alive else FG_MUTED
                            p_txt = (
                                f"{part.name}:{part.hp}/{part.max_hp}"
                                if part.alive
                                else f"{part.name}:已破坏"
                            )
                            tk.Label(
                                parts_row, text=p_txt, bg="#171923", fg=p_fg,
                                padx=6, pady=1, font=(FONT_NAME, 8, "bold")
                            ).pack(side=tk.LEFT, padx=(0, 6))

            try:
                statuses = list(c.statuses.items())
            except RuntimeError:
                statuses = []
            if statuses:
                st_wrap = tk.Frame(info_col, bg=bg)
                st_wrap.pack(fill=tk.X, pady=(3, 0))
                row_f = tk.Frame(st_wrap, bg=bg)
                row_f.pack(fill=tk.X)
                for idx, (st_name, st_obj) in enumerate(statuses):
                    if st_obj.is_buff:
                        s_bg, s_fg = "#1C3B2B", ACCENT_GREEN
                    elif st_obj.is_debuff:
                        s_bg, s_fg = "#3E1E24", ACCENT_RED
                    else:
                        s_bg, s_fg = "#252B3B", ACCENT_BLUE
                    tk.Label(
                        row_f, text=f"{st_name}:{st_obj.stacks}",
                        bg=s_bg, fg=s_fg, padx=5, pady=1, font=(FONT_NAME, 8, "bold")
                    ).pack(side=tk.LEFT, padx=(0, 4), pady=1)
                    if (idx + 1) % 4 == 0:
                        row_f = tk.Frame(st_wrap, bg=bg)
                        row_f.pack(fill=tk.X)

            p_str = c.format_triggered_passives(eng)
            if p_str:
                tk.Label(
                    info_col, text=f"被动: {p_str}", bg=bg, fg=ACCENT_GOLD,
                    font=(FONT_NAME, 8), anchor="w", wraplength=240, justify=tk.LEFT
                ).pack(fill=tk.X, pady=(3, 0))

            if c_acts:
                sel_box = tk.Frame(info_col, bg=bg)
                sel_box.pack(fill=tk.X, pady=(4, 0))
                for act in c_acts:
                    sk_txt = (
                        f"{act.skill.name}({act.skill.format_formula()})"
                        if act.skill
                        else "无可用技能"
                    )
                    tgt_txt = ",".join(t.name for t in act.targets) or "-"
                    i_act = act.extra.get("intercept_target_action")
                    mode_tag = f" [拦截 {i_act.actor.name}]" if i_act is not None else ""
                    undo_hint = "  [右键菜单/撤回]" if (act.extra.get("_is_manual") and can_undo_this) else ""
                    tk.Label(
                        sel_box,
                        text=f"已选: {sk_txt} → {tgt_txt}{mode_tag}{undo_hint}",
                        bg="#1B2233" if undo_hint else "#171923",
                        fg=ACCENT_GOLD if undo_hint else FG_MUTED,
                        padx=6, pady=2,
                        font=(FONT_NAME, 8, "bold" if undo_hint else "normal"),
                        anchor="w",
                    ).pack(fill=tk.X, pady=1)

            undo_act = manual_acts[-1] if can_undo_this else None
            self._bind_right_click(
                card,
                lambda ch=c, ua=undo_act: self._open_character_inspect_menu(ch, ua),
            )

    # ---- 投掷舞台与暂停控制 ----
    def _render_roll_begin(self, data: Dict[str, Any]) -> None:
        self._waiting_coin = False
        if not self._paused:
            self.phase_lbl.config(text="[状态: 拼点/掷骰中]", fg=ACCENT_GOLD)
        self.reveal_btn.config(
            state=tk.DISABLED, bg=BG_INPUT, fg=FG_MUTED, text="揭晓下一枚硬币 [Space / Enter]"
        )
        self.roll_actor_lbl.config(text=f"{data['actor']} [{data['skill']}] ({data['formula']})")
        self.roll_score_lbl.config(text=f"基础: {data['base_power']}")

        for w in self.coins_wrap.winfo_children():
            w.destroy()
        self._coin_labels.clear()

        total_coins = data["total_coins"]
        if total_coins == 0:
            tk.Label(
                self.coins_wrap, text="无变动值硬币", bg=BG_CARD, fg=FG_MUTED, font=(FONT_NAME, 9)
            ).pack(side=tk.LEFT)
            return

        coins_meta = data.get("coins_meta", [])
        for i in range(total_coins):
            unb = coins_meta[i]["unbreakable"] if i < len(coins_meta) else False
            bd = ACCENT_RED if unb else BORDER_COLOR
            lbl = tk.Label(
                self.coins_wrap, text=" ? ", bg="#151822", fg=FG_MUTED,
                width=5, pady=6, font=("Consolas", 11, "bold"),
                highlightbackground=bd, highlightthickness=2 if unb else 1
            )
            lbl.pack(side=tk.LEFT, padx=3)
            self._coin_labels.append(lbl)

    def _render_wait_coin(self, data: Dict[str, Any]) -> None:
        self._waiting_coin = True
        if not self._paused:
            self.phase_lbl.config(text="[状态: 等待揭晓硬币]", fg=ACCENT_GOLD)
        idx = data["coin_idx"] - 1
        if 0 <= idx < len(self._coin_labels):
            self._coin_labels[idx].config(bg="#313650", fg=ACCENT_GOLD, text=" ? ")
        self.reveal_btn.config(
            state=tk.NORMAL, bg=ACCENT_GOLD, fg="#111",
            text=f"揭晓第 {data['coin_idx']}/{data['total_coins']} 枚 ({data['value']:+d}, {int(data['probability']*100)}%) [Space]",
        )

    def _render_coin_reveal(self, data: Dict[str, Any]) -> None:
        self._waiting_coin = False
        self.reveal_btn.config(
            state=tk.DISABLED, bg=BG_INPUT, fg=FG_MUTED, text="揭晓下一枚硬币 [Space / Enter]"
        )
        idx = data["coin_idx"] - 1
        if 0 <= idx < len(self._coin_labels):
            if data["triggered"]:
                self._coin_labels[idx].config(bg="#3E3219", fg=ACCENT_GOLD, text=f"{data['added_val']:+d}")
            else:
                self._coin_labels[idx].config(bg="#181A22", fg=FG_MUTED, text=" +0 ")
        self.roll_score_lbl.config(text=f"当前: {data['running_total']}")

    def _render_roll_end(self, data: Dict[str, Any]) -> None:
        self._waiting_coin = False
        self.reveal_btn.config(state=tk.DISABLED, bg=BG_INPUT, fg=FG_MUTED)
        self.roll_score_lbl.config(text=f"最终: {data['final_total']}")

    def _on_reveal_clicked(self) -> None:
        if self._paused:
            self._set_paused(False)
        if self._waiting_coin:
            self._waiting_coin = False
            self._coin_event.set()
        self.root.focus_set()

    def _on_toggle_auto(self) -> None:
        if not self.engine:
            return
        state = self.engine.toggle_auto_roll()
        self._update_auto_btn(state)
        self._append_log(f"[系统] 自动投掷已{'开启' if state else '关闭'}！")
        if state and self._waiting_coin:
            self._waiting_coin = False
            self._coin_event.set()
        if self._settings_dialog is None:
            self.root.focus_set()

    def _update_auto_btn(self, enabled: bool) -> None:
        if not hasattr(self, "auto_btn"):
            return
        if enabled:
            self.auto_btn.config(text="自动投掷: 开启 [A]", bg=ACCENT_GREEN, fg="#111")
        else:
            self.auto_btn.config(text="自动投掷: 关闭 [A]", bg=BG_INPUT, fg=FG_TEXT)

    def _set_paused(self, paused: bool) -> None:
        if self._paused == paused:
            return
        self._paused = paused
        if paused:
            self._pause_event.clear()
            self._update_pause_btn(True)
            if hasattr(self, "phase_lbl"):
                self._saved_phase_before_pause = (
                    self.phase_lbl.cget("text"),
                    self.phase_lbl.cget("fg"),
                )
                self.phase_lbl.config(text="[状态: 已暂停 · 按 Space 继续]", fg=ACCENT_GOLD)
            self._append_log("[系统] 战斗已暂停（按 Space 继续）")
        else:
            self._pause_event.set()
            self._update_pause_btn(False)
            if hasattr(self, "phase_lbl") and self._saved_phase_before_pause:
                txt, fg = self._saved_phase_before_pause
                self.phase_lbl.config(text=txt, fg=fg)
                self._saved_phase_before_pause = None
            self._append_log("[系统] 战斗已继续！")
        self._update_mode_buttons()

    def _on_toggle_pause(self) -> None:
        if not self.engine or self._battle_finished:
            return
        self._set_paused(not self._paused)
        self.root.focus_set()

    def _update_pause_btn(self, paused: bool) -> None:
        if not hasattr(self, "pause_btn"):
            return
        if self._battle_finished:
            self.pause_btn.config(text="暂停 [Space]", state=tk.DISABLED, bg=BG_INPUT, fg=FG_MUTED)
        elif paused:
            self.pause_btn.config(text="继续 [Space]", state=tk.NORMAL, bg=ACCENT_GOLD, fg="#111")
        else:
            self.pause_btn.config(text="暂停 [Space]", state=tk.NORMAL, bg=BG_INPUT, fg=FG_TEXT)

    def _on_esc_key(self, event: tk.Event) -> Optional[str]:
        if self._inspect_dialog is not None and self._inspect_dialog.winfo_exists():
            self._close_inspect_dialog()
            return "break"
        if self._active_dialog is not None and self._active_dialog.winfo_exists():
            return None
        self._toggle_settings_dialog()
        return "break"

    def _on_space_key(self, event: tk.Event) -> Optional[str]:
        if (
            self._active_dialog is not None
            or self._inspect_dialog is not None
            or self._settings_dialog is not None
            or isinstance(event.widget, tk.Entry)
        ):
            return None
        if not self.engine or self._battle_finished:
            return None
        if self._waiting_coin:
            self._on_reveal_clicked()
            return "break"
        if self._waiting_clash_start:
            self._on_start_clash_clicked()
            return "break"
        if self._pending_action_ctx is not None:
            return None
        self._on_toggle_pause()
        return "break"

    def _on_return_key(self, event: tk.Event) -> Optional[str]:
        if (
            self._active_dialog is not None
            or self._inspect_dialog is not None
            or self._settings_dialog is not None
            or isinstance(event.widget, tk.Entry)
        ):
            return None
        if not self.engine or self._battle_finished:
            return None
        if self._waiting_coin:
            self._on_reveal_clicked()
            return "break"
        if self._waiting_clash_start:
            self._on_start_clash_clicked()
            return "break"
        return None

    def _on_a_key(self, event: tk.Event) -> None:
        if (
            self._active_dialog is not None
            or self._inspect_dialog is not None
            or self._settings_dialog is not None
            or isinstance(event.widget, tk.Entry)
        ):
            return
        if self.engine and not self._battle_finished:
            self._on_toggle_auto()

    # ---- 选技操作台、右键快捷撤回、按空格开始拼点 ----
    def _clear_dock(self) -> None:
        for w in self.dock_inner.winfo_children():
            w.destroy()

    def _render_selected_chips(self, actions: List[Action]) -> None:
        for w in self.selected_chips_frame.winfo_children():
            w.destroy()
        if not actions:
            self.selected_chips_frame.pack_forget()
            return

        self.selected_chips_frame.pack(fill=tk.X, pady=(0, 6), before=self.dock_canvas_wrap)
        tk.Label(
            self.selected_chips_frame, text="本回合已选 (右键己方标签可撤回):",
            bg=BG_PANEL, fg=FG_MUTED, font=(FONT_NAME, 8, "bold")
        ).pack(side=tk.LEFT, padx=(0, 6))

        for act in actions:
            is_manual = bool(act.extra.get("_is_manual") and act.skill is not None)
            sk_name = f"{act.skill.name}" if act.skill else "无技能"
            tgts = ",".join(t.name for t in act.targets) or "-"
            chip = tk.Label(
                self.selected_chips_frame,
                text=f"[{act.actor.team}]{act.actor.name}: {sk_name}→{tgts}"
                + (" (右键撤回)" if is_manual else ""),
                bg="#232B3E" if is_manual else BG_CARD,
                fg=ACCENT_GOLD if is_manual else FG_MUTED,
                padx=7, pady=2,
                font=(FONT_NAME, 8, "bold" if is_manual else "normal"),
                highlightbackground=ACCENT_GOLD if is_manual else BORDER_COLOR,
                highlightthickness=1,
                cursor="hand2" if is_manual else "",
            )
            chip.pack(side=tk.LEFT, padx=3, pady=2)
            if is_manual:
                self._bind_right_click(chip, lambda a=act: self._request_undo_action(a))

    def _request_undo_action(self, target_action: Optional[Action]) -> None:
        if not self._can_undo_now or (
            self._pending_action_ctx is None and not self._waiting_clash_start
        ):
            return

        self._can_undo_now = False
        self._undo_requested = True
        self._undo_target_action = target_action
        self._pending_action_ctx = None
        self._render_selected_chips([])
        self._clear_dock()

        if self._waiting_clash_start:
            self._waiting_clash_start = False
            self._clash_start_event.set()
        else:
            self._action_event.set()

    def _request_undo_last_manual(self) -> None:
        if not self._can_undo_now:
            return
        pool: List[Action] = []
        if self._waiting_clash_start:
            pool = self._confirm_selections
        elif self._pending_action_ctx is not None:
            pool = self._pending_action_ctx.get("prev_actions", [])

        last_manual: Optional[Action] = None
        for act in reversed(pool):
            if act.extra.get("_is_manual") and act.skill is not None:
                last_manual = act
                break

        if last_manual is None:
            if self._pending_action_ctx is not None:
                self.action_info_lbl.config(
                    text="当前已是本回合第一位手动选技角色，暂无更早的队友选技可撤回。",
                    fg=ACCENT_GOLD,
                )
            return
        self._request_undo_action(last_manual)

    def _on_dock_right_click(self) -> None:
        if self._waiting_clash_start:
            self._request_undo_last_manual()
            return
        if self._pending_action_ctx is not None:
            if self._dock_substep in ("targets", "interception") and self._dock_back_fn is not None:
                self._dock_back_fn()
                return
            self._request_undo_last_manual()

    def _render_action_dock(self, data: Dict[str, Any]) -> None:
        self._waiting_clash_start = False
        self._selection_phase_active = True
        self._can_undo_now = True
        self._pending_action_ctx = data

        char: Character = data["char"]
        slot_idx: int = data["slot_idx"]
        prev_actions: List[Action] = data.get("prev_actions", [])

        eng = self.engine
        spd = eng.get_speed(char) if (eng and hasattr(eng, "get_speed")) else "?"
        pct = eng.format_hp_percent(char) if (eng and hasattr(eng, "format_hp_percent")) else ""
        team_color = ACCENT_BLUE if char.team == "P1" else ACCENT_RED
        self.phase_lbl.config(text=f"[状态: 等待 {char.name} 选技]", fg=team_color)
        self.action_title_lbl.config(
            text=f"轮到 [{char.team}] {char.name} (速度:{spd} | {pct}) 选择技能 (槽位 {slot_idx + 1})",
            fg=team_color,
        )

        has_prev_manual = any(a.extra.get("_is_manual") and a.skill is not None for a in prev_actions)
        if has_prev_manual:
            self.action_info_lbl.config(
                text="请点击下方技能卡片出招；若选错队友技能，可右键该队友卡片/已选标签或操作台空白处快捷撤回。",
                fg=FG_TEXT,
            )
        else:
            self.action_info_lbl.config(
                text="请点击下方任意技能卡片出招（全员选完技能后按 [Space] 开始拼点）：",
                fg=FG_MUTED,
            )

        self._render_selected_chips(prev_actions)
        self._show_skill_cards()

    def _show_skill_cards(self) -> None:
        self._clear_dock()
        self._dock_substep = "skills"
        self._dock_back_fn = None

        ctx = self._pending_action_ctx
        if not ctx:
            return
        usable: List[Skill] = ctx["usable"]

        for c in range(3):
            self.dock_inner.columnconfigure(c, weight=1)

        for idx, sk in enumerate(usable):
            r, c = divmod(idx, 3)
            flags: List[str] = []
            if sk.clash_aoe:
                flags.append("拼点群攻")
            elif sk.is_aoe:
                flags.append("群攻")
            if not sk.clashable:
                flags.append("不可拼点")
            if sk.has_unbreakable():
                flags.append("不可摧毁")
            flag_str = f" [{'·'.join(flags)}]" if flags else ""

            btn = tk.Button(
                self.dock_inner,
                text=f"{idx}: {sk.name}  [阶:{sk.tier}]\n公式: {sk.format_formula()}{flag_str}",
                command=lambda s=sk: self._on_skill_clicked(s),
                bg=BG_CARD_ALT, fg=FG_TEXT,
                activebackground=ACCENT_GOLD, activeforeground="#111",
                relief=tk.FLAT, padx=12, pady=10,
                font=(FONT_NAME, 10, "bold"),
                justify=tk.LEFT, anchor="w", cursor="hand2", takefocus=0
            )
            btn.grid(row=r, column=c, sticky="nsew", padx=5, pady=5)
            self._bind_right_click(btn, self._on_dock_right_click)

    def _on_skill_clicked(self, skill: Skill) -> None:
        ctx = self._pending_action_ctx
        eng = self.engine
        if not ctx or not eng:
            return
        char: Character = ctx["char"]
        candidates = eng.get_selectable_targets(char, skill, for_ai=False)

        if skill.clash_aoe:
            if len(candidates) <= 1:
                if len(candidates) == 1:
                    self._on_target_chosen(char, skill, candidates[0], candidates)
                else:
                    self._commit_action(Action(actor=char, skill=skill, targets=[]))
                return
            hint = "无差别群攻" if skill.indiscriminate else "群攻"
            self.action_info_lbl.config(
                text=f"已选拼点群攻【{skill.name}】，请选择 1 名拼点对手（胜出后释放{hint}；右键返回重选技能）：",
                fg=ACCENT_GOLD,
            )
            self._show_target_cards(char, skill, candidates)
        elif skill.is_aoe:
            self._commit_action(Action(actor=char, skill=skill, targets=list(candidates)))
        elif skill.target_type == "self":
            self._commit_action(Action(actor=char, skill=skill, targets=[char]))
        else:
            if len(candidates) <= 1:
                if len(candidates) == 1:
                    self._on_target_chosen(char, skill, candidates[0], candidates)
                else:
                    self._commit_action(Action(actor=char, skill=skill, targets=[]))
                return
            self.action_info_lbl.config(
                text=f"已选【{skill.name}({skill.format_formula()})】，请点击下方目标（右键返回重选技能）：",
                fg=ACCENT_GOLD,
            )
            self._show_target_cards(char, skill, candidates)

    def _show_target_cards(
        self, actor: Character, skill: Skill, candidates: List[Character]
    ) -> None:
        self._clear_dock()
        self._dock_substep = "targets"
        self._dock_back_fn = self._show_skill_cards

        tk.Button(
            self.dock_inner, text="← 重新选择技能 [右键]", command=self._show_skill_cards,
            bg=BG_INPUT, fg=ACCENT_GOLD, relief=tk.FLAT, padx=12, pady=6,
            font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0
        ).grid(row=0, column=0, columnspan=3, sticky="w", padx=5, pady=(2, 8))

        for c in range(3):
            self.dock_inner.columnconfigure(c, weight=1)

        eng = self.engine
        for idx, tgt in enumerate(candidates):
            r, c = divmod(idx, 3)
            if tgt is actor:
                side, fg = "自身", ACCENT_GOLD
            elif tgt.team == actor.team:
                side, fg = "友方/队友", ACCENT_GREEN
            else:
                side, fg = "敌方", ACCENT_RED

            spd = eng.get_speed(tgt) if (eng and hasattr(eng, "get_speed")) else "?"
            pct = eng.format_hp_percent(tgt) if (eng and hasattr(eng, "format_hp_percent")) else ""
            st_txt = ", ".join(f"{k}:{v.stacks}" for k, v in tgt.statuses.items())
            st_line = f"\n状态: {st_txt}" if st_txt else ""
            btn = tk.Button(
                self.dock_inner,
                text=f"[{side}] {tgt.name} (速度:{spd} | {pct})\nHP: {tgt.hp}/{tgt.max_hp}{st_line}",
                command=lambda t=tgt: self._on_target_chosen(actor, skill, t, candidates),
                bg=BG_CARD_ALT, fg=fg,
                activebackground=ACCENT_BLUE, activeforeground="#FFF",
                relief=tk.FLAT, padx=12, pady=10,
                font=(FONT_NAME, 10, "bold"),
                justify=tk.LEFT, anchor="w", cursor="hand2", takefocus=0
            )
            btn.grid(row=r + 1, column=c, sticky="nsew", padx=5, pady=5)
            self._bind_right_click(btn, self._on_dock_right_click)

    def _on_target_chosen(
        self, actor: Character, skill: Skill, target: Character, candidates: List[Character]
    ) -> None:
        ctx = self._pending_action_ctx
        eng = self.engine
        if not ctx or not eng:
            return
        prev_actions: List[Action] = ctx.get("prev_actions", [])
        interceptables = (
            eng.get_interceptable_actions(actor, skill, target, prev_actions)
            if hasattr(eng, "get_interceptable_actions")
            else []
        )
        if not interceptables:
            self._commit_action(Action(actor=actor, skill=skill, targets=[target]))
            return

        self._show_interception_cards(actor, skill, target, candidates, interceptables)

    def _show_interception_cards(
        self,
        actor: Character,
        skill: Skill,
        target: Character,
        candidates: List[Character],
        interceptables: List[Action],
    ) -> None:
        self._clear_dock()
        eng = self.engine
        assert eng is not None

        self.action_info_lbl.config(
            text=f"[速度压制] {actor.name}(速度:{eng.get_speed(actor)}) 比 {target.name}(速度:{eng.get_speed(target)}) 更快！请选择攻击方式（右键返回）：",
            fg=ACCENT_GOLD,
        )

        if len(candidates) > 1:
            back_cmd = lambda: self._show_target_cards(actor, skill, candidates)
            back_txt = "← 重新选择目标 [右键]"
        else:
            back_cmd = self._show_skill_cards
            back_txt = "← 重新选择技能 [右键]"

        self._dock_substep = "interception"
        self._dock_back_fn = back_cmd

        tk.Button(
            self.dock_inner, text=back_txt, command=back_cmd,
            bg=BG_INPUT, fg=ACCENT_GOLD, relief=tk.FLAT, padx=12, pady=6,
            font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0
        ).grid(row=0, column=0, columnspan=3, sticky="w", padx=5, pady=(2, 8))

        for c in range(3):
            self.dock_inner.columnconfigure(c, weight=1)

        def _pick(intercept_act: Optional[Action]) -> None:
            act = Action(actor=actor, skill=skill, targets=[target])
            eng.configure_interception(act, intercept_act, interceptables)
            self._commit_action(act)

        b0 = tk.Button(
            self.dock_inner,
            text=f"0: 单方面攻击（不换攻击对象）\n不改变 {target.name} 原目标，直接单方面攻击",
            command=lambda: _pick(None),
            bg=BG_CARD_ALT, fg=ACCENT_BLUE,
            activebackground=ACCENT_BLUE, activeforeground="#FFF",
            relief=tk.FLAT, padx=12, pady=10,
            font=(FONT_NAME, 10, "bold"),
            justify=tk.LEFT, anchor="w", cursor="hand2", takefocus=0
        )
        b0.grid(row=1, column=0, sticky="nsew", padx=5, pady=5)
        self._bind_right_click(b0, self._on_dock_right_click)

        for idx, s_act in enumerate(interceptables, start=1):
            r, c = divmod(idx, 3)
            orig_tgts = ",".join(t.name for t in s_act.targets) or "-"
            assert s_act.skill is not None
            bi = tk.Button(
                self.dock_inner,
                text=(
                    f"{idx}: 拦截拼点 -> 【{s_act.skill.name}({s_act.skill.format_formula()})】\n"
                    f"原目标: {orig_tgts} → 强行拉入与你拼点"
                ),
                command=lambda sa=s_act: _pick(sa),
                bg=BG_CARD_ALT, fg=ACCENT_GOLD,
                activebackground=ACCENT_GOLD, activeforeground="#111",
                relief=tk.FLAT, padx=12, pady=10,
                font=(FONT_NAME, 10, "bold"),
                justify=tk.LEFT, anchor="w", cursor="hand2", takefocus=0
            )
            bi.grid(row=r + 1, column=c, sticky="nsew", padx=5, pady=5)
            self._bind_right_click(bi, self._on_dock_right_click)

    def _commit_action(self, action: Action) -> None:
        self._pending_action_ctx = None
        self._can_undo_now = False
        self._render_selected_chips([])
        self._clear_dock()
        self.phase_lbl.config(text="[状态: 选技处理中]", fg=FG_MUTED)
        self.action_title_lbl.config(text="等待其他角色选技...", fg=FG_MUTED)
        self.action_info_lbl.config(text="等待下一位角色选技或确认开拼...", fg=FG_MUTED)
        self._action_result = action
        self._action_event.set()
        self.root.focus_set()

    def _render_confirm_selections(self, data: Dict[str, Any]) -> None:
        selections: List[Action] = data.get("selections", [])
        self._confirm_selections = selections
        self._pending_action_ctx = None
        self._waiting_clash_start = True
        self._selection_phase_active = True
        self._can_undo_now = True

        self.phase_lbl.config(text="[状态: 选技完成 · 按 Space 开始拼点]", fg=ACCENT_GOLD)
        self.action_title_lbl.config(text="本回合全员选技已完成！", fg=ACCENT_GOLD)
        self.action_info_lbl.config(
            text="请核对双方出招：按 [Space / Enter] 开始拼点，或右键任意己方角色卡片/标签撤回重选。",
            fg=FG_TEXT,
        )

        self._render_selected_chips(selections)
        self._clear_dock()

        for c in range(3):
            self.dock_inner.columnconfigure(c, weight=1)

        ctrl_row = tk.Frame(self.dock_inner, bg=BG_PANEL)
        ctrl_row.grid(row=0, column=0, columnspan=3, sticky="ew", padx=4, pady=(2, 10))

        tk.Button(
            ctrl_row, text="▶ 开始拼点 [Space / Enter]", command=self._on_start_clash_clicked,
            bg=ACCENT_GOLD, fg="#111", activebackground="#F4CA73", activeforeground="#111",
            relief=tk.FLAT, padx=26, pady=10, font=(FONT_NAME, 12, "bold"),
            cursor="hand2", takefocus=0
        ).pack(side=tk.LEFT, padx=(0, 12))

        tk.Button(
            ctrl_row, text="↶ 撤回上一位己方选技 [右键]", command=self._request_undo_last_manual,
            bg=BG_INPUT, fg=ACCENT_BLUE, activebackground=BG_CARD_SELECTED, activeforeground=ACCENT_GOLD,
            relief=tk.FLAT, padx=16, pady=10, font=(FONT_NAME, 10, "bold"),
            cursor="hand2", takefocus=0
        ).pack(side=tk.LEFT)

        eng = self.engine
        for idx, act in enumerate(selections):
            r, c = divmod(idx, 3)
            is_manual = bool(act.extra.get("_is_manual") and act.skill is not None)
            team_fg = ACCENT_BLUE if act.actor.team == "P1" else ACCENT_RED
            spd = eng.get_speed(act.actor) if (eng and hasattr(eng, "get_speed")) else "?"
            if act.skill is not None:
                sk_str = f"{act.skill.name} ({act.skill.format_formula()})"
                tgts = ",".join(
                    f"{t.name}[队友]" if (t.team == act.actor.team and t is not act.actor) else t.name
                    for t in act.targets
                ) or "-"
                i_act = act.extra.get("intercept_target_action")
                extra_tag = f"\n[拦截拼点 -> {i_act.actor.name}]" if i_act is not None else ""
                body_str = f"{sk_str}\n→ {tgts}{extra_tag}"
            else:
                body_str = "无可用技能（只能挨打）"

            card = tk.Frame(
                self.dock_inner,
                bg=BG_CARD_ALT if is_manual else BG_CARD,
                bd=1, relief=tk.SOLID,
                highlightbackground=ACCENT_GOLD if is_manual else BORDER_COLOR,
                highlightthickness=1, padx=10, pady=7,
                cursor="hand2" if is_manual else "",
            )
            card.grid(row=r + 1, column=c, sticky="nsew", padx=5, pady=4)
            hdr_line = f"[{act.actor.team}] {act.actor.name} (速度:{spd})" + ("  [右键撤回]" if is_manual else "")
            tk.Label(
                card, text=hdr_line, bg=card.cget("bg"), fg=team_fg,
                font=(FONT_NAME, 9, "bold"), anchor="w"
            ).pack(fill=tk.X)
            tk.Label(
                card, text=body_str, bg=card.cget("bg"), fg=FG_TEXT if act.skill else FG_MUTED,
                font=(FONT_NAME, 9), anchor="w", justify=tk.LEFT
            ).pack(fill=tk.X, pady=(2, 0))

            if is_manual:
                self._bind_right_click(card, lambda a=act: self._request_undo_action(a))
            else:
                self._bind_right_click(card, self._on_dock_right_click)

        self.root.focus_set()

    def _on_start_clash_clicked(self) -> None:
        if self._paused:
            self._set_paused(False)
        if not self._waiting_clash_start:
            return
        self._waiting_clash_start = False
        self._selection_phase_active = False
        self._can_undo_now = False
        self._confirm_selections = []
        self._render_selected_chips([])
        self._clear_dock()
        self.phase_lbl.config(text="[状态: 拼点结算中]", fg=ACCENT_GOLD)
        self.action_title_lbl.config(text="拼点战斗推演中...", fg=FG_MUTED)
        self.action_info_lbl.config(text="正在结算群攻、拼点与伤害...", fg=FG_MUTED)
        self._refresh_board()
        self._clash_start_event.set()
        self.root.focus_set()

    # ---- 角色技能/被动介绍弹窗 ----
    def _close_inspect_dialog(self) -> None:
        if self._inspect_dialog is not None:
            try:
                self._inspect_dialog.destroy()
            except Exception:
                pass
            self._inspect_dialog = None

    def _center_toplevel(self, dlg: tk.Toplevel) -> None:
        dlg.update_idletasks()
        rw = max(self.root.winfo_width(), 600)
        rh = max(self.root.winfo_height(), 450)
        dw = dlg.winfo_reqwidth() if dlg.winfo_width() <= 1 else dlg.winfo_width()
        dh = dlg.winfo_reqheight() if dlg.winfo_height() <= 1 else dlg.winfo_height()
        x = self.root.winfo_x() + (rw - dw) // 2
        y = self.root.winfo_y() + (rh - dh) // 2
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")

    @staticmethod
    def _format_skill_target_type(skill: Skill) -> str:
        if skill.clash_aoe and skill.indiscriminate:
            return "无差别拼点群攻（敌人+队友）"
        if skill.clash_aoe:
            return "拼点群攻（全体敌人）"
        if skill.indiscriminate or skill.target_type == "all_others":
            return "无差别群攻（除自身外全体）"
        mapping = {
            "single_enemy": "单体目标",
            "all_enemies": "全体敌方",
            "self": "自身",
            "single_ally": "单体友方",
            "other_ally": "其他友方",
            "single_any": "任意单体",
            "all_allies": "全体友方",
            "all_other_allies": "其他友方全体",
            "aoe": "范围群攻",
        }
        return mapping.get(skill.target_type, skill.target_type)

    @staticmethod
    def _get_skill_desc(skill: Skill) -> str:
        if hasattr(skill, "get_description"):
            return skill.get_description()
        desc = (getattr(skill, "description", "") or "").strip()
        if desc:
            return desc
        extra_desc = (skill.extra_data.get("description") or "").strip() if getattr(skill, "extra_data", None) else ""
        if extra_desc:
            return extra_desc
        doc = inspect.getdoc(type(skill)) if type(skill) is not Skill else None
        return doc.strip() if doc else "暂无技能介绍。"

    @staticmethod
    def _get_passive_desc(passive: Any) -> str:
        if hasattr(passive, "get_description"):
            return passive.get_description()
        desc = (getattr(passive, "description", "") or "").strip()
        if desc:
            return desc
        doc = inspect.getdoc(type(passive))
        return doc.strip() if doc else "暂无被动介绍。"

    @staticmethod
    def _get_char_skill_catalog(char: Character) -> List[Dict[str, Any]]:
        if hasattr(char, "get_skill_catalog"):
            return char.get_skill_catalog()
        entries: List[Dict[str, Any]] = []
        for proto, cnt in list(getattr(char, "skill_template", [])):
            entries.append(
                {"skill": proto, "source": "template", "template_count": cnt, "hand_count": 0}
            )
        return entries

    def _open_character_inspect_menu(
        self, char: Character, undo_action: Optional[Action] = None
    ) -> None:
        self._close_inspect_dialog()

        dlg = tk.Toplevel(self.root)
        dlg.title(f"角色详情 - {char.name}")
        dlg.configure(bg=BG_PANEL)
        dlg.transient(self.root)
        dlg.grab_set()
        self._inspect_dialog = dlg

        dlg.bind("<Escape>", lambda _e: self._close_inspect_dialog())
        dlg.protocol("WM_DELETE_WINDOW", self._close_inspect_dialog)

        self._render_inspect_choice_view(dlg, char, undo_action)

    def _render_inspect_choice_view(
        self, dlg: tk.Toplevel, char: Character, undo_action: Optional[Action]
    ) -> None:
        for w in dlg.winfo_children():
            w.destroy()

        dlg.resizable(False, False)
        dlg.minsize(340, 200)
        dlg.geometry("")

        team_fg = ACCENT_BLUE if char.team == "P1" else ACCENT_RED
        catalog = self._get_char_skill_catalog(char)
        passives = list(getattr(char, "passives", []))

        hdr = tk.Frame(dlg, bg=BG_CARD, padx=16, pady=12)
        hdr.pack(fill=tk.X)
        tk.Label(
            hdr,
            text=f"[{char.team}] {char.name}" + (" [阵亡]" if not char.alive else ""),
            bg=BG_CARD, fg=team_fg, font=(FONT_NAME, 12, "bold"), anchor="w",
        ).pack(fill=tk.X)
        tk.Label(
            hdr,
            text=f"HP: {char.hp}/{char.max_hp}  |  余牌: {len(char.available_skills)}",
            bg=BG_CARD, fg=FG_MUTED, font=(FONT_NAME, 9), anchor="w",
        ).pack(fill=tk.X, pady=(3, 0))

        body = tk.Frame(dlg, bg=BG_PANEL, padx=18, pady=14)
        body.pack(fill=tk.BOTH, expand=True)
        tk.Label(
            body, text="请选择要查看的内容：", bg=BG_PANEL, fg=ACCENT_GOLD,
            font=(FONT_NAME, 10, "bold"), anchor="w",
        ).pack(fill=tk.X, pady=(0, 10))

        tk.Button(
            body,
            text=f"⚔ 查看技能介绍 ({len(catalog)} 个技能)",
            command=lambda: self._render_inspect_detail_view(dlg, char, "skills", undo_action),
            bg=BG_CARD_ALT, fg=FG_TEXT,
            activebackground=ACCENT_GOLD, activeforeground="#111",
            relief=tk.FLAT, padx=16, pady=10, font=(FONT_NAME, 10, "bold"),
            anchor="w", cursor="hand2",
        ).pack(fill=tk.X, pady=4)

        tk.Button(
            body,
            text=f"✦ 查看被动介绍 ({len(passives)} 个被动)",
            command=lambda: self._render_inspect_detail_view(dlg, char, "passives", undo_action),
            bg=BG_CARD_ALT, fg=FG_TEXT,
            activebackground=ACCENT_GOLD, activeforeground="#111",
            relief=tk.FLAT, padx=16, pady=10, font=(FONT_NAME, 10, "bold"),
            anchor="w", cursor="hand2",
        ).pack(fill=tk.X, pady=4)

        if undo_action is not None and self._can_undo_now:
            def _do_undo() -> None:
                self._close_inspect_dialog()
                self._request_undo_action(undo_action)

            tk.Button(
                body,
                text="↶ 撤回该角色本回合已选技能",
                command=_do_undo,
                bg="#2C2618", fg=ACCENT_GOLD,
                activebackground=ACCENT_GOLD, activeforeground="#111",
                relief=tk.FLAT, padx=16, pady=9, font=(FONT_NAME, 10, "bold"),
                anchor="w", cursor="hand2",
            ).pack(fill=tk.X, pady=(8, 4))

        tk.Button(
            body,
            text="关闭 [Esc]",
            command=self._close_inspect_dialog,
            bg=BG_INPUT, fg=FG_MUTED, relief=tk.FLAT,
            padx=14, pady=6, font=(FONT_NAME, 9), cursor="hand2",
        ).pack(fill=tk.X, pady=(10, 0))

        self._center_toplevel(dlg)
        dlg.focus_set()

    def _render_inspect_detail_view(
        self,
        dlg: tk.Toplevel,
        char: Character,
        tab: str,
        undo_action: Optional[Action],
    ) -> None:
        for w in dlg.winfo_children():
            w.destroy()

        dlg.resizable(True, True)
        dlg.minsize(560, 420)
        dlg.geometry("680x560")

        team_fg = ACCENT_BLUE if char.team == "P1" else ACCENT_RED
        top = tk.Frame(dlg, bg=BG_CARD, padx=14, pady=10)
        top.pack(fill=tk.X)

        tk.Label(
            top, text=f"[{char.team}] {char.name}", bg=BG_CARD, fg=team_fg,
            font=(FONT_NAME, 12, "bold"),
        ).pack(side=tk.LEFT)

        tk.Button(
            top, text="关闭", command=self._close_inspect_dialog,
            bg=BG_INPUT, fg=FG_TEXT, relief=tk.FLAT, padx=10, pady=4,
            font=(FONT_NAME, 9), cursor="hand2",
        ).pack(side=tk.RIGHT)

        tk.Button(
            top, text="← 返回选择",
            command=lambda: self._render_inspect_choice_view(dlg, char, undo_action),
            bg=BG_INPUT, fg=FG_MUTED, relief=tk.FLAT, padx=10, pady=4,
            font=(FONT_NAME, 9), cursor="hand2",
        ).pack(side=tk.RIGHT, padx=(0, 6))

        tk.Button(
            top, text="✦ 被动介绍",
            command=lambda: self._render_inspect_detail_view(dlg, char, "passives", undo_action),
            bg=ACCENT_GOLD if tab == "passives" else BG_INPUT,
            fg="#111" if tab == "passives" else FG_TEXT,
            relief=tk.FLAT, padx=12, pady=4, font=(FONT_NAME, 9, "bold"), cursor="hand2",
        ).pack(side=tk.RIGHT, padx=(0, 6))

        tk.Button(
            top, text="⚔ 技能介绍",
            command=lambda: self._render_inspect_detail_view(dlg, char, "skills", undo_action),
            bg=ACCENT_GOLD if tab == "skills" else BG_INPUT,
            fg="#111" if tab == "skills" else FG_TEXT,
            relief=tk.FLAT, padx=12, pady=4, font=(FONT_NAME, 9, "bold"), cursor="hand2",
        ).pack(side=tk.RIGHT, padx=(0, 6))

        wrap = tk.Frame(dlg, bg=BG_PANEL, padx=10, pady=10)
        wrap.pack(fill=tk.BOTH, expand=True)

        canvas = tk.Canvas(wrap, bg=BG_PANEL, highlightthickness=0)
        scroll = tk.Scrollbar(wrap, orient=tk.VERTICAL, command=canvas.yview)
        inner = tk.Frame(canvas, bg=BG_PANEL)
        inner.bind("<Configure>", lambda _e: self._sync_canvas_scrollregion(canvas))
        win_id = canvas.create_window((0, 0), window=inner, anchor="nw")

        def _on_detail_cfg(e: tk.Event) -> None:
            canvas.itemconfigure(win_id, width=e.width)
            self._sync_canvas_scrollregion(canvas)

        canvas.bind("<Configure>", _on_detail_cfg)
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)

        def _on_wheel(event: tk.Event) -> None:
            if not canvas.winfo_exists():
                return
            try:
                lo, hi = canvas.yview()
                if lo <= 0.0 and hi >= 1.0:
                    return
            except Exception:
                pass
            delta = getattr(event, "delta", 0)
            if delta:
                canvas.yview_scroll(
                    int(-1 * (delta / 120)) if abs(delta) >= 120 else (-1 if delta > 0 else 1),
                    "units",
                )
            elif getattr(event, "num", None) == 4:
                canvas.yview_scroll(-1, "units")
            elif getattr(event, "num", None) == 5:
                canvas.yview_scroll(1, "units")

        def _enter(_e: tk.Event) -> None:
            canvas.bind_all("<MouseWheel>", _on_wheel)
            canvas.bind_all("<Button-4>", _on_wheel)
            canvas.bind_all("<Button-5>", _on_wheel)

        def _cleanup(_e: tk.Event) -> None:
            try:
                canvas.unbind_all("<MouseWheel>")
                canvas.unbind_all("<Button-4>")
                canvas.unbind_all("<Button-5>")
            except Exception:
                pass

        canvas.bind("<Enter>", _enter)
        canvas.bind("<Leave>", _cleanup)
        canvas.bind("<Destroy>", _cleanup)

        if tab == "skills":
            catalog = self._get_char_skill_catalog(char)
            if not catalog:
                tk.Label(
                    inner, text="该角色暂无技能信息。", bg=BG_PANEL, fg=FG_MUTED,
                    font=(FONT_NAME, 10), pady=30,
                ).pack(fill=tk.X)
            for item in catalog:
                sk: Skill = item["skill"]
                src = item["source"]
                tpl_cnt = item["template_count"]
                hand_cnt = item["hand_count"]

                if src == "template":
                    src_txt = f"牌库 ×{tpl_cnt} · 当前余牌: {hand_cnt}"
                    src_fg = ACCENT_BLUE
                elif src == "hand":
                    src_txt = f"当前手牌 · 余牌: {hand_cnt}"
                    src_fg = ACCENT_GOLD
                else:
                    src_txt = "特殊 / 衍生技能"
                    src_fg = ACCENT_PURPLE

                card = tk.Frame(
                    inner, bg=BG_CARD, bd=1, relief=tk.SOLID,
                    highlightbackground=BORDER_COLOR, highlightthickness=1,
                    padx=12, pady=10,
                )
                card.pack(fill=tk.X, padx=4, pady=5)

                row1 = tk.Frame(card, bg=BG_CARD)
                row1.pack(fill=tk.X)
                tk.Label(
                    row1, text=f"{sk.name}  [阶: {sk.tier}]",
                    bg=BG_CARD, fg=ACCENT_GOLD, font=(FONT_NAME, 11, "bold"),
                ).pack(side=tk.LEFT)
                tk.Label(
                    row1, text=src_txt, bg="#171923", fg=src_fg,
                    padx=7, pady=2, font=(FONT_NAME, 8, "bold"),
                ).pack(side=tk.RIGHT)

                clash_txt = "可拼点" if sk.clashable else "不可拼点"
                unb_txt = (
                    " | 全不可摧毁"
                    if sk.unbreakable
                    else (" | 含不可摧毁红币" if sk.has_unbreakable() else "")
                )
                meta_txt = (
                    f"公式: {sk.format_formula()}   |   目标: {self._format_skill_target_type(sk)}"
                    f"   |   {clash_txt}{unb_txt}"
                )
                tk.Label(
                    card, text=meta_txt, bg=BG_CARD, fg=ACCENT_GREEN,
                    font=(FONT_NAME, 9, "bold"), anchor="w", wraplength=540, justify=tk.LEFT,
                ).pack(fill=tk.X, pady=(4, 2))

                if sk.coins:
                    coin_parts = []
                    for c_idx, coin in enumerate(sk.coins, start=1):
                        val_s = f"{coin.value:+d}"
                        prob_s = f"{int(round(coin.probability * 100))}%"
                        red_s = ", 红币" if (coin.unbreakable or sk.unbreakable) else ""
                        coin_parts.append(f"币{c_idx}: {val_s} ({prob_s}{red_s})")
                    tk.Label(
                        card, text="硬币明细: " + "  |  ".join(coin_parts),
                        bg=BG_CARD, fg=FG_MUTED, font=(FONT_NAME, 8),
                        anchor="w", wraplength=540, justify=tk.LEFT,
                    ).pack(fill=tk.X, pady=(0, 4))

                tk.Label(
                    card, text=self._get_skill_desc(sk),
                    bg=BG_CARD_ALT, fg=FG_TEXT, padx=10, pady=8,
                    font=(FONT_NAME, 9), anchor="w", wraplength=540, justify=tk.LEFT,
                ).pack(fill=tk.X, pady=(2, 0))
        else:
            passives = list(getattr(char, "passives", []))
            if not passives:
                tk.Label(
                    inner, text="该角色暂无被动效果。", bg=BG_PANEL, fg=FG_MUTED,
                    font=(FONT_NAME, 10), pady=30,
                ).pack(fill=tk.X)
            for p in passives:
                is_trig = False
                if self.engine is not None and hasattr(p, "is_triggered"):
                    try:
                        is_trig = bool(p.is_triggered(self.engine, char))
                    except Exception:
                        is_trig = False

                card = tk.Frame(
                    inner, bg=BG_CARD, bd=1, relief=tk.SOLID,
                    highlightbackground=ACCENT_GREEN if is_trig else BORDER_COLOR,
                    highlightthickness=1, padx=12, pady=10,
                )
                card.pack(fill=tk.X, padx=4, pady=5)

                row1 = tk.Frame(card, bg=BG_CARD)
                row1.pack(fill=tk.X)
                tk.Label(
                    row1, text=f"✦ {p.name}", bg=BG_CARD, fg=ACCENT_GOLD,
                    font=(FONT_NAME, 11, "bold"),
                ).pack(side=tk.LEFT)
                tk.Label(
                    row1,
                    text="【当前已触发】" if is_trig else "【常驻 / 未触发】",
                    bg="#1C3B2B" if is_trig else "#171923",
                    fg=ACCENT_GREEN if is_trig else FG_MUTED,
                    padx=7, pady=2, font=(FONT_NAME, 8, "bold"),
                ).pack(side=tk.RIGHT)

                tk.Label(
                    card, text=self._get_passive_desc(p),
                    bg=BG_CARD_ALT, fg=FG_TEXT, padx=10, pady=8,
                    font=(FONT_NAME, 9), anchor="w", wraplength=540, justify=tk.LEFT,
                ).pack(fill=tk.X, pady=(6, 0))

        self._center_toplevel(dlg)
        dlg.focus_set()

    # ---- 外置角色卡弹窗 ----
    def _open_prompt_dialog(self, payload: Dict[str, Any]) -> None:
        prompt: str = payload["prompt"]
        recent: List[str] = payload["recent"]

        parsed_options: List[Tuple[str, str]] = []
        header_lines: List[str] = []
        for line in recent[-6:]:
            m = re.match(r"^\s*(\d+)\s*[:：]\s*(.+)$", line)
            if m:
                parsed_options.append((m.group(1), m.group(2).strip()))
            else:
                header_lines.append(line.strip())

        dlg = tk.Toplevel(self.root)
        dlg.title("战斗选择")
        dlg.configure(bg=BG_PANEL)
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.resizable(False, False)
        self._active_dialog = dlg

        title_txt = header_lines[-1] if header_lines else (prompt.strip() or "请选择")
        tk.Label(
            dlg, text=title_txt, bg=BG_PANEL, fg=ACCENT_GOLD,
            font=(FONT_NAME, 11, "bold"), wraplength=420, justify=tk.LEFT, padx=18, pady=14
        ).pack(fill=tk.X)

        def _submit(val: str) -> None:
            self._input_result = val
            self._active_dialog = None
            dlg.destroy()
            self._input_event.set()
            self.root.focus_set()

        if parsed_options:
            box = tk.Frame(dlg, bg=BG_PANEL, padx=18, pady=6)
            box.pack(fill=tk.X)
            for opt_key, opt_label in parsed_options:
                tk.Button(
                    box, text=f"{opt_key}: {opt_label}",
                    command=lambda k=opt_key: _submit(k),
                    bg=BG_CARD_ALT, fg=FG_TEXT,
                    activebackground=ACCENT_GOLD, activeforeground="#111",
                    relief=tk.FLAT, padx=14, pady=9, font=(FONT_NAME, 10, "bold"),
                    anchor="w", cursor="hand2"
                ).pack(fill=tk.X, pady=4)
        else:
            var = tk.StringVar()
            ent = tk.Entry(dlg, textvariable=var, bg=BG_INPUT, fg=FG_TEXT, font=(FONT_NAME, 11), relief=tk.FLAT)
            ent.pack(fill=tk.X, padx=18, pady=8)
            ent.focus_set()
            ent.bind("<Return>", lambda e: _submit(var.get()))
            tk.Button(
                dlg, text="确认", command=lambda: _submit(var.get()),
                bg=ACCENT_GOLD, fg="#111", relief=tk.FLAT, padx=16, pady=6, font=(FONT_NAME, 10, "bold")
            ).pack(pady=(4, 14))

        dlg.protocol("WM_DELETE_WINDOW", lambda: _submit(parsed_options[0][0] if parsed_options else "0"))
        dlg.update_idletasks()
        x = self.root.winfo_x() + (self.root.winfo_width() - dlg.winfo_width()) // 2
        y = self.root.winfo_y() + (self.root.winfo_height() - dlg.winfo_height()) // 2
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")

    # ---- 结束与清理 ----
    def _on_game_end(self, winner: Optional[str]) -> None:
        self._battle_finished = True
        self._paused = False
        self._pause_event.set()
        self._waiting_coin = False
        self._waiting_clash_start = False
        self._selection_phase_active = False
        self._can_undo_now = False
        self._update_pause_btn(False)
        self._update_mode_buttons()

        self._render_selected_chips([])
        self._clear_dock()
        self.reveal_btn.config(state=tk.DISABLED, bg=BG_INPUT, fg=FG_MUTED)
        win_txt = "平局 (DRAW)" if winner == "DRAW" else f"胜者：{winner} 队伍！"
        self.phase_lbl.config(text="[状态: 战斗结束]", fg=ACCENT_GOLD)
        self.action_title_lbl.config(text=f"战斗结束 · {win_txt}", fg=ACCENT_GOLD)
        self.action_info_lbl.config(text="可以查阅下方日志，或点击按钮返回重新配置阵容。", fg=FG_MUTED)

        tk.Button(
            self.dock_inner, text="返回阵容配置", command=self._abort_and_return_setup,
            bg=ACCENT_GOLD, fg="#111", relief=tk.FLAT, padx=24, pady=10,
            font=(FONT_NAME, 11, "bold"), cursor="hand2", takefocus=0
        ).grid(row=0, column=0, sticky="w", padx=6, pady=6)

        if self.engine and self.engine.bgm.current_track is not None:
            tk.Button(
                self.dock_inner, text="♪ 停止胜者 BGM", command=self._stop_victory_bgm,
                bg=BG_INPUT, fg=ACCENT_PURPLE, relief=tk.FLAT, padx=18, pady=10,
                font=(FONT_NAME, 10, "bold"), cursor="hand2", takefocus=0
            ).grid(row=0, column=1, sticky="w", padx=6, pady=6)

    def _stop_victory_bgm(self) -> None:
        if self.engine:
            try:
                self.engine.bgm.stop_all()
            except Exception:
                pass
        if hasattr(self, "bgm_lbl"):
            self.bgm_lbl.config(text="♪ BGM: 已停止")

    def _release_waits(self) -> None:
        self._abort_flag = True
        self._paused = False
        self._waiting_coin = False
        self._waiting_clash_start = False
        self._selection_phase_active = False
        self._can_undo_now = False
        self._undo_requested = False
        self._delegate_to_ai_requested = False
        self._pause_event.set()
        self._action_event.set()
        self._coin_event.set()
        self._clash_start_event.set()
        self._input_event.set()
        self._close_inspect_dialog()
        self._close_settings_dialog()
        if self._active_dialog is not None:
            try:
                self._active_dialog.destroy()
            except Exception:
                pass
            self._active_dialog = None

    def _abort_and_return_setup(self) -> None:
        self._release_all_waits_and_stop()
        self.build_setup_page()

    def _release_all_waits_and_stop(self) -> None:
        self._release_waits()
        if self.engine:
            try:
                self.engine.bgm.stop_all()
            except Exception:
                pass
        if self.battle_thread and self.battle_thread.is_alive():
            self.battle_thread.join(timeout=0.5)
        self.engine = None

    def _on_close(self) -> None:
        self._release_waits()
        if self.engine:
            try:
                self.engine.bgm.stop_all()
            except Exception:
                pass
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    GameWindow(root)
    root.mainloop()


if __name__ == "__main__":
    main()
