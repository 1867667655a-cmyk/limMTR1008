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
    DamageContext,
    EventType,
    Passive,
    Skill,
    StatusEffect,
    load_character_from_file,
    load_characters_from_dir,
)
from engine.sprites import SpriteManager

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
ACCENT_CYAN = "#38D3D3"
ACCENT_PURPLE = "#B37FEB"
BORDER_COLOR = "#343B52"

FONT_NAME = "Microsoft YaHei UI"
PIL_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")
TK_EXTS = (".png", ".gif", ".ppm", ".pgm")
GRID_AVATAR_SIZE = 96

MODE_LABELS = {
    "1": "1. 全员手动选技",
    "2": "2. P1手动 + P2/中立 AI",
    "3": "3. 全员AI自动推演",
}

_SYSTEM_LOG_PREFIXES = (
    "[伤害]", "[阵亡]", "[撤回选技]", "[当前BGM]", "[技能分发]", "[选技]",
    "[群攻", "[无差别群攻]", "[拼点", "[平局", "[不可摧毁", "[掷骰]",
    "[单方面", "[追击]", "[拦截拼点]", "[碎币", "[强制结束回合]",
    "[烧伤]", "[震颤", "[流血]", "[腐蚀]", "[破裂]", "[伤害下降]", "[易损]",
    "[麻痹]", "[呼吸]", "[守护]", "[伤害提升]", "[强壮]", "[投掷",
    "[系统]", "[场上状态]", "===", "---",
)


def _is_kuaidao_skill(skill: Optional[Skill]) -> bool:
    if skill is None:
        return False
    name = (skill.name or "").strip()
    sid = (skill.skill_id or "").strip().lower()
    anim_style = str(getattr(skill, "extra_data", {}).get("anim_style", "")).lower()
    return (
        "快刀乱麻" in name or "快刀亂麻" in name
        or anim_style in ("kuaidao", "skill5")
        or sid in ("kuaidao", "kuaidao_luanma", "skill5", "s5")
    )


def _ease_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - t) ** 3


def _char_team_color(c: Character) -> str:
    if getattr(c, "is_neutral", False):
        return ACCENT_CYAN
    return ACCENT_BLUE if c.team == "P1" else ACCENT_RED


def _char_team_tag(c: Character) -> str:
    return "中立" if getattr(c, "is_neutral", False) else c.team


class _ScopedStdout:
    """仅拦截战斗工作线程的标准输出"""

    def __init__(self, orig_stdout: Any, worker_ident_fn: Callable[[], Optional[int]],
                 log_cb: Callable[[str], None], recent_lines: List[str]):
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

    def on_roll_begin(self, engine: CombatEngine, actor: Character, skill: Skill, base_power: int, total_coins: int) -> None:
        self.app.check_abort()
        self.app.wait_if_paused()
        coins_meta = [
            {"value": c.value, "probability": c.probability, "unbreakable": bool(c.unbreakable or skill.unbreakable)}
            for c in getattr(skill, "coins", [])
        ]
        self.app.post_event("roll_begin", {
            "actor": actor.name, "team": _char_team_tag(actor), "skill": skill.name,
            "formula": skill.format_formula(), "base_power": base_power,
            "total_coins": total_coins, "coins_meta": coins_meta,
        })
        mode_str = "开启" if engine.auto_roll else "关闭"
        if total_coins == 0:
            engine.log(f"  [投掷] {actor.name} [{skill.name}] (基础值: {base_power}, 无变动值)")
        else:
            engine.log(f"  [投掷] {actor.name} [{skill.name}] (基础值: {base_power}, 共 {total_coins} 枚变动值 | 自动投掷: {mode_str})")

    def before_coin_reveal(self, engine: CombatEngine, actor: Character, skill: Skill, coin_idx: int, total_coins: int, coin: Coin) -> None:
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
            self.app.wait_for_coin({
                "actor": actor.name, "skill": skill.name, "coin_idx": coin_idx,
                "total_coins": total_coins, "value": coin.value, "probability": coin.probability,
            })

    def after_coin_reveal(self, engine: CombatEngine, actor: Character, skill: Skill, coin_idx: int,
                          total_coins: int, coin: Coin, triggered: bool, added_val: int, running_total: int) -> None:
        self.app.check_abort()
        self.app.wait_if_paused()
        self.app.post_event("coin_reveal", {
            "coin_idx": coin_idx, "triggered": triggered, "added_val": added_val, "running_total": running_total,
        })
        face = f"正面 ({added_val:+d})" if triggered else "反面 (+0)"
        engine.log(f"    硬币 {coin_idx}/{total_coins}: [{face}] -> 当前点数: {running_total}")

    def on_roll_end(self, engine: CombatEngine, actor: Character, skill: Skill, final_total: int) -> None:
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
        self.root.title("limMTR 回合制拼点对战引擎 · 2D 舞台版")
        self.root.geometry("1360x880")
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

        self.sprite_mgr = SpriteManager(self.root_dir, self.char_dir, self.portrait_dir)
        self.available_files: List[Tuple[Path, str]] = []
        self.external_files: List[Path] = []
        self._char_meta_cache: Dict[Path, Tuple[float, Dict[str, Any]]] = {}
        self._tk_image_cache: Dict[Tuple[str, float, int, int, bool], Any] = {}
        self._warned_no_pil_paths: set[str] = set()

        self.p1_paths: List[Path] = []
        self.p2_paths: List[Path] = []
        self.neutral_paths: List[Path] = []
        self._selected_lib_idx: Optional[int] = None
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
        self._current_chosen_skill: Optional[Skill] = None
        self._current_target_candidates: List[Character] = []

        self._coin_event = threading.Event()
        self._waiting_coin = False
        self._input_event = threading.Event()
        self._input_result = "0"
        self._recent_stdout_lines: List[str] = []

        self._anim_event = threading.Event()
        self._anim_event.set()
        self._active_anim: Optional[Dict[str, Any]] = None
        self._arena_actors: Dict[int, Dict[str, Any]] = {}
        self._arena_hitboxes: List[Tuple[Character, float, float, float, float]] = []
        self._arena_fx: List[Dict[str, Any]] = []
        self._arena_last_tick: float = time.monotonic()
        self._arena_tick_scheduled: bool = False
        self._arena_shake_amp: float = 0.0
        self._clashing_pair: Optional[Tuple[Dict[str, Any], Dict[str, Any]]] = None
        self._focus_actor_ids: Optional[set[int]] = None
        self._pending_offensive_action_id: Optional[int] = None
        self._last_explicit_speech: Tuple[int, str, float] = (0, "", 0.0)
        self._log_visible: bool = False

        self._coin_labels: List[tk.Label] = []
        self._active_dialog: Optional[tk.Toplevel] = None
        self._inspect_dialog: Optional[tk.Toplevel] = None
        self._settings_dialog: Optional[tk.Toplevel] = None

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(
            "HP.Horizontal.TProgressbar", troughcolor="#12141C", background=ACCENT_GREEN,
            bordercolor=BORDER_COLOR, lightcolor=ACCENT_GREEN, darkcolor=ACCENT_GREEN, thickness=11,
        )
        self.container = tk.Frame(self.root, bg=BG_DARK)
        self.container.pack(fill=tk.BOTH, expand=True)
        self.build_setup_page()

        self.root.bind("<space>", self._on_space_key)
        self.root.bind("<Return>", self._on_return_key)
        self.root.bind("<Escape>", self._on_esc_key)
        self.root.bind("<KeyPress-a>", self._on_a_key)
        self.root.bind("<KeyPress-A>", self._on_a_key)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(20, self._poll_ui_queue)

    def _clear_container(self) -> None:
        for w in self.container.winfo_children():
            w.destroy()

    @staticmethod
    def _safe_resolve(path: Path) -> Path:
        try:
            return path.resolve()
        except Exception:
            return path

    # ---- 立绘与通用 UI 辅助 ----
    def _find_portrait_path(self, char: Optional[Character], source_file: Optional[Path] = None) -> Optional[Path]:
        search_dirs = [
            self.portrait_dir, self.root_dir / "assets" / "portraits",
            self.root_dir / "sprites", self.root_dir / "assets" / "sprites",
            self.root_dir / "assets", self.char_dir, self.root_dir,
        ]
        if source_file is not None:
            search_dirs.insert(0, source_file.parent)
        uniq_dirs, seen_dirs = [], set()
        for d in search_dirs:
            rd = self._safe_resolve(d)
            if rd not in seen_dirs and d.exists() and d.is_dir():
                seen_dirs.add(rd)
                uniq_dirs.append(d)

        candidates: List[Path] = []
        supported = PIL_EXTS if _HAS_PIL else TK_EXTS

        def _append_stem(stem: str) -> None:
            if not stem:
                return
            for d in uniq_dirs:
                for ext in PIL_EXTS:
                    candidates.append(d / f"{stem}{ext}")
                sub = d / stem
                if sub.exists() and sub.is_dir():
                    for idle_name in ("idle", "wait", "stand", "default", "0", "1"):
                        for ext in PIL_EXTS:
                            candidates.append(sub / f"{idle_name}{ext}")

        explicit = getattr(char, "portrait", None) if char else None
        if not explicit and char and isinstance(getattr(char, "custom_state", None), dict):
            explicit = char.custom_state.get("portrait") or char.custom_state.get("portrait_path")
        if explicit:
            ep = Path(str(explicit))
            candidates.append(ep)
            for d in uniq_dirs:
                candidates.append(d / ep)
            _append_stem(ep.stem)
        if source_file is not None:
            _append_stem(source_file.stem)
        if char is not None:
            _append_stem(char.name)
            cid = getattr(char, "char_id", "") or ""
            if cid:
                _append_stem(cid)
                base_cid = re.sub(r"_(P\d+|中立)(_\d+)?$", "", cid)
                if base_cid != cid:
                    _append_stem(base_cid)

        for c in candidates:
            if c.exists() and c.is_file():
                ext = c.suffix.lower()
                if ext in supported:
                    return self._safe_resolve(c)
                if not _HAS_PIL and ext in PIL_EXTS:
                    key = str(self._safe_resolve(c))
                    if key not in self._warned_no_pil_paths:
                        self._warned_no_pil_paths.add(key)
                        print(f"[提示] 检测到立绘 {c.name}，安装 pillow 后可显示此格式: pip install pillow", file=sys.__stderr__)
        return None

    @staticmethod
    def _crop_head_pil(img: Any) -> Any:
        iw, ih = img.size
        if iw <= 0 or ih <= 0:
            return img
        alpha = img.getchannel("A") if "A" in img.getbands() else None
        has_tr, mask, (bx0, by0, bx1, by1) = False, None, (0, 0, iw, ih)
        if alpha is not None:
            amin, amax = alpha.getextrema()
            if amin < 240 and amax > 15:
                mask = alpha.point(lambda a: 255 if a > 15 else 0)
                bbox = mask.getbbox()
                if bbox is not None:
                    bx0, by0, bx1, by1 = bbox
                    has_tr = True
        bw, bh = max(1, bx1 - bx0), max(1, by1 - by0)
        head_cx, head_w = bx0 + bw / 2.0, bw
        if has_tr and mask is not None:
            top_slice_h = max(4, int(bh * (0.28 if bh >= bw * 1.25 else 0.36)))
            tbox = mask.crop((bx0, by0, bx1, min(by1, by0 + top_slice_h))).getbbox()
            if tbox is not None and (tbox[2] - tbox[0]) >= 4:
                hx0, hx1 = bx0 + tbox[0], bx0 + tbox[2]
                head_cx, head_w = (hx0 + hx1) / 2.0, hx1 - hx0
        aspect = bh / max(1, bw)
        if has_tr:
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
            side = int(bh * 0.30) if aspect >= 1.75 else (int(bh * 0.44) if aspect >= 1.25 else min(bw, bh))
        side = max(16, min(side, max(iw, ih)))
        y0 = max(0, by0 - (int(side * 0.05) if has_tr else 0))
        if not has_tr and y0 + side > ih:
            y0 = max(0, ih - side)
        x0 = int(round(head_cx - side / 2.0))
        if not has_tr:
            x0 = max(0, min(x0, max(0, iw - side)))
            return img.crop((x0, y0, min(iw, x0 + side), min(ih, y0 + side)))
        canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        sx0, sy0, sx1, sy1 = max(0, x0), max(0, y0), min(iw, x0 + side), min(ih, y0 + side)
        if sx1 > sx0 and sy1 > sy0:
            patch = img.crop((sx0, sy0, sx1, sy1))
            canvas.paste(patch, (sx0 - x0, sy0 - y0), patch)
        return canvas

    def _load_portrait_photo(self, portrait_path: Optional[Path], max_w: int, max_h: int, head_only: bool = False) -> Optional[Any]:
        if portrait_path is None or not portrait_path.exists():
            return None
        max_w, max_h = max(16, int(max_w)), max(16, int(max_h))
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
                    img = self._crop_head_pil(im.convert("RGBA")) if head_only else im.convert("RGBA")
                    iw, ih = img.size
                    if iw <= 0 or ih <= 0:
                        return None
                    scale = min(max_w / iw, max_h / ih)
                    nw, nh = max(1, int(iw * scale)), max(1, int(ih * scale))
                    res_attr = getattr(Image, "Resampling", Image)
                    resample = getattr(res_attr, "NEAREST", Image.NEAREST) if (head_only and iw <= 96 and ih <= 96 and scale > 1.0) else getattr(res_attr, "LANCZOS", Image.BICUBIC)
                    photo = ImageTk.PhotoImage(img.resize((nw, nh), resample))
            else:
                img = tk.PhotoImage(file=str(resolved))
                iw, ih = img.width(), img.height()
                if iw <= 0 or ih <= 0:
                    return None
                if head_only:
                    aspect = ih / max(1, iw)
                    side = min(max(16, int(ih * (0.28 if aspect >= 1.6 else 0.44))) if aspect >= 1.2 else min(iw, ih), iw, ih)
                    x0 = max(0, (iw - side) // 2)
                    cropped = tk.PhotoImage()
                    cropped.tk.call(cropped, "copy", img, "-from", x0, 0, x0 + side, side)
                    img = cropped
                    iw, ih = img.width(), img.height()
                    if iw <= 0 or ih <= 0:
                        return None
                if iw > max_w or ih > max_h:
                    f = max(1, math.ceil(max(iw / max_w, ih / max_h)))
                    img = img.subsample(f, f)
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

    def _make_portrait_widget(self, parent: tk.Widget, portrait_path: Optional[Path], box_w: int, box_h: int,
                              bg: str = "#151822", border_color: str = BORDER_COLOR, q_font_size: int = 20,
                              alive: bool = True, head_only: bool = True) -> tk.Frame:
        frame = tk.Frame(parent, bg=bg, width=box_w, height=box_h, highlightbackground=border_color, highlightthickness=1)
        frame.pack_propagate(False)
        photo = self._load_portrait_photo(portrait_path, max(12, box_w - 4), max(12, box_h - 4), head_only=head_only)
        if photo is not None:
            lbl = tk.Label(frame, image=photo, bg=bg)
            lbl._photo_ref = photo  # type: ignore[attr-defined]
            lbl.pack(expand=True, fill=tk.BOTH)
        else:
            tk.Label(frame, text="?", bg=bg, fg=FG_MUTED if alive else "#555B6E", font=(FONT_NAME, q_font_size, "bold")).place(relx=0.5, rely=0.5, anchor="center")
        return frame

    @staticmethod
    def _bind_recursive(widget: tk.Widget, event_seq: str, callback: Callable[[tk.Event], Any]) -> None:
        widget.bind(event_seq, callback)
        for child in widget.winfo_children():
            GameWindow._bind_recursive(child, event_seq, callback)

    @staticmethod
    def _bind_right_click(widget: tk.Widget, callback: Callable[[], None]) -> None:
        def _handler(_event: tk.Event) -> str:
            callback()
            return "break"
        GameWindow._bind_recursive(widget, "<Button-3>", _handler)
        if sys.platform == "darwin":
            GameWindow._bind_recursive(widget, "<Button-2>", _handler)

    @staticmethod
    def _sync_canvas_scrollregion(canvas: tk.Canvas) -> None:
        if not canvas.winfo_exists():
            return
        cw, ch = max(1, canvas.winfo_width()), max(1, canvas.winfo_height())
        bbox = canvas.bbox("all")
        if bbox is None:
            canvas.configure(scrollregion=(0, 0, cw, ch))
            canvas.yview_moveto(0.0)
            return
        x0, y0, x1, y1 = bbox
        canvas.configure(scrollregion=(0, 0, max(cw, x1 - min(0, x0)), max(ch, y1 - min(0, y0))))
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
                canvas.yview_scroll(int(-1 * (delta / 120)) if abs(delta) >= 120 else (-1 if delta > 0 else 1), "units")
            elif getattr(event, "num", None) in (4, 5):
                canvas.yview_scroll(-1 if event.num == 4 else 1, "units")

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

    # ---- 设置弹窗 ----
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
        tk.Label(hdr, text="⚙ 战斗与操控设置", bg=BG_CARD, fg=ACCENT_GOLD, font=(FONT_NAME, 13, "bold"), anchor="w").pack(side=tk.LEFT)
        tk.Label(hdr, text="[Esc 关闭]", bg=BG_CARD, fg=FG_MUTED, font=(FONT_NAME, 9)).pack(side=tk.RIGHT)

        body = tk.Frame(dlg, bg=BG_PANEL, padx=20, pady=14)
        body.pack(fill=tk.BOTH, expand=True)

        mode_box = tk.Frame(body, bg=BG_CARD, padx=14, pady=12, highlightbackground=BORDER_COLOR, highlightthickness=1)
        mode_box.pack(fill=tk.X, pady=(0, 12))
        tk.Label(mode_box, text="操控模式" + ("（战中切换立即生效）" if in_active_battle else ""),
                 bg=BG_CARD, fg=ACCENT_GOLD, font=(FONT_NAME, 10, "bold"), anchor="w").pack(fill=tk.X, pady=(0, 6))

        def _on_mode_picked() -> None:
            if in_active_battle:
                self._switch_runtime_mode(self.mode_var.get())
            else:
                self._update_setup_settings_summary()

        for val, txt in (("1", "1. 全员手动选技（P1、P2 与中立均由手动选技）"),
                         ("2", "2. P1手动 + P2/中立 AI（玩家控制 P1，其余自动）"),
                         ("3", "3. 全员AI自动推演（全自动对战）")):
            rb = tk.Radiobutton(mode_box, text=txt, variable=self.mode_var, value=val, command=_on_mode_picked,
                                bg=BG_CARD, fg=FG_TEXT, selectcolor=BG_DARK, activebackground=BG_CARD,
                                activeforeground=ACCENT_GOLD, font=(FONT_NAME, 10), anchor="w", cursor="hand2")
            if self._battle_finished and not on_setup:
                rb.config(state=tk.DISABLED)
            rb.pack(fill=tk.X, pady=3)

        misc_box = tk.Frame(body, bg=BG_CARD, padx=14, pady=12, highlightbackground=BORDER_COLOR, highlightthickness=1)
        misc_box.pack(fill=tk.X, pady=(0, 12))
        tk.Label(misc_box, text="投掷与音效", bg=BG_CARD, fg=ACCENT_BLUE, font=(FONT_NAME, 10, "bold"), anchor="w").pack(fill=tk.X, pady=(0, 6))

        if in_active_battle and self.engine is not None:
            b_auto = tk.BooleanVar(value=bool(self.engine.auto_roll))

            def _toggle_b_auto() -> None:
                if self.engine and not self._battle_finished:
                    if bool(b_auto.get()) != self.engine.auto_roll:
                        self._on_toggle_auto()
                    b_auto.set(bool(self.engine.auto_roll))

            tk.Checkbutton(misc_box, text="开启【自动投掷】[快捷键 A]", variable=b_auto, command=_toggle_b_auto,
                           bg=BG_CARD, fg=ACCENT_GREEN, selectcolor=BG_DARK, activebackground=BG_CARD,
                           activeforeground=ACCENT_GREEN, font=(FONT_NAME, 10), anchor="w", cursor="hand2").pack(fill=tk.X, pady=3)
        else:
            tk.Checkbutton(misc_box, text="初始开启【自动投掷】", variable=self.auto_roll_var, command=self._update_setup_settings_summary,
                           bg=BG_CARD, fg=ACCENT_GOLD, selectcolor=BG_DARK, activebackground=BG_CARD,
                           activeforeground=ACCENT_GOLD, font=(FONT_NAME, 10), anchor="w", cursor="hand2").pack(fill=tk.X, pady=3)

        bgm_chk = tk.Checkbutton(misc_box, text="启用 BGM 音效" + ("（下场战斗生效）" if not on_setup else ""),
                                 variable=self.enable_bgm_var, command=self._update_setup_settings_summary,
                                 bg=BG_CARD, fg=ACCENT_PURPLE, selectcolor=BG_DARK, activebackground=BG_CARD,
                                 activeforeground=ACCENT_PURPLE, font=(FONT_NAME, 10), anchor="w", cursor="hand2")
        if not on_setup:
            bgm_chk.config(state=tk.DISABLED)
        bgm_chk.pack(fill=tk.X, pady=3)

        d_row = tk.Frame(misc_box, bg=BG_CARD)
        d_row.pack(fill=tk.X, pady=(6, 0))
        tk.Label(d_row, text="自动投掷延迟 (秒):", bg=BG_CARD, fg=FG_MUTED, font=(FONT_NAME, 9)).pack(side=tk.LEFT, padx=(0, 8))
        tk.Scale(d_row, from_=0.02, to=0.50, resolution=0.02, orient=tk.HORIZONTAL, variable=self.delay_var,
                 bg=BG_CARD, fg=FG_TEXT, troughcolor=BG_DARK, highlightthickness=0, length=180).pack(side=tk.LEFT, fill=tk.X, expand=True)

        tk.Button(body, text="完成 / 关闭 [Esc]", command=self._close_settings_dialog, bg=ACCENT_GOLD, fg="#111",
                  relief=tk.FLAT, padx=20, pady=8, font=(FONT_NAME, 10, "bold"), cursor="hand2").pack(fill=tk.X)
        self._center_toplevel(dlg)
        dlg.focus_set()

    def _update_setup_settings_summary(self) -> None:
        if hasattr(self, "setup_settings_lbl") and self.setup_settings_lbl.winfo_exists():
            m_txt = MODE_LABELS.get(self.mode_var.get(), self.mode_var.get())
            self.setup_settings_lbl.config(
                text=f"当前操控: {m_txt}  |  自动投掷: {'开启' if self.auto_roll_var.get() else '关闭'}  |  BGM: {'开启' if self.enable_bgm_var.get() else '关闭'}"
            )

    # ---- 页面 1：战前阵容配置（支持 P1 / 中立 / P2） ----
    def build_setup_page(self) -> None:
        self._clear_container()
        header = tk.Frame(self.container, bg=BG_PANEL, padx=22, pady=12)
        header.pack(fill=tk.X)
        tk.Label(header, text="limMTR · 战前阵容配置", bg=BG_PANEL, fg=ACCENT_GOLD, font=(FONT_NAME, 17, "bold")).pack(side=tk.LEFT)

        mode_sw = tk.Frame(header, bg=BG_CARD, padx=10, pady=4, highlightbackground=BORDER_COLOR, highlightthickness=1)
        mode_sw.pack(side=tk.LEFT, padx=22)
        tk.Label(mode_sw, text="对战类型:", bg=BG_CARD, fg=FG_MUTED, font=(FONT_NAME, 10, "bold")).pack(side=tk.LEFT, padx=(0, 6))
        for txt, val in (("单人 1v1 对战", "1v1"), ("多人/混战", "multi")):
            tk.Radiobutton(mode_sw, text=txt, variable=self.battle_size_mode_var, value=val,
                           command=self._on_battle_size_mode_changed, bg=BG_CARD, fg=FG_TEXT, selectcolor=BG_DARK,
                           activebackground=BG_CARD, activeforeground=ACCENT_GOLD, font=(FONT_NAME, 10, "bold"), cursor="hand2").pack(side=tk.LEFT, padx=6)

        self.setup_hint_lbl = tk.Label(header, text="", bg=BG_PANEL, fg=FG_MUTED, font=(FONT_NAME, 9))
        self.setup_hint_lbl.pack(side=tk.LEFT, padx=10)

        body = tk.Frame(self.container, bg=BG_DARK, padx=20, pady=10)
        body.pack(fill=tk.BOTH, expand=True)
        lib_col = tk.Frame(body, bg=BG_PANEL, bd=1, relief=tk.SOLID)
        lib_col.pack(fill=tk.BOTH, expand=True)

        lib_hdr = tk.Frame(lib_col, bg=BG_PANEL, pady=6)
        lib_hdr.pack(fill=tk.X, padx=14)
        tk.Label(lib_hdr, text="角色选择矩阵 (characters/)", bg=BG_PANEL, fg=ACCENT_GOLD, font=(FONT_NAME, 12, "bold")).pack(side=tk.LEFT)
        tk.Label(lib_hdr, text="左键选中 · 双击加 P1 · 右键加 P2 · 下方按钮可加【中立】单位", bg=BG_PANEL, fg=FG_MUTED, font=(FONT_NAME, 9)).pack(side=tk.RIGHT)

        lib_wrap = tk.Frame(lib_col, bg="#0F1320")
        lib_wrap.pack(fill=tk.BOTH, expand=True, padx=14, pady=2)
        self.lib_canvas = tk.Canvas(lib_wrap, bg="#0F1320", highlightthickness=0)
        lib_scroll = tk.Scrollbar(lib_wrap, orient=tk.VERTICAL, command=self.lib_canvas.yview)
        self.lib_inner = tk.Frame(self.lib_canvas, bg="#0F1320", padx=8, pady=4)
        self.lib_inner.bind("<Configure>", lambda _e: self._sync_canvas_scrollregion(self.lib_canvas))
        self._lib_win_id = self.lib_canvas.create_window((0, 0), window=self.lib_inner, anchor="nw")
        self.lib_canvas.bind("<Configure>", lambda e: (self.lib_canvas.itemconfigure(self._lib_win_id, width=e.width), self._relayout_lib_grid(e.width), self._sync_canvas_scrollregion(self.lib_canvas)))
        self.lib_canvas.configure(yscrollcommand=lib_scroll.set)
        self.lib_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        lib_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self._bind_mousewheel(self.lib_canvas)

        lib_ctrl = tk.Frame(lib_col, bg=BG_PANEL, pady=8)
        lib_ctrl.pack(fill=tk.X, padx=14)
        self.lib_selected_lbl = tk.Label(lib_ctrl, text="当前选中: 无", bg=BG_CARD, fg=FG_TEXT, font=(FONT_NAME, 10, "bold"), padx=12, pady=6, anchor="w")
        self.lib_selected_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 10))

        for txt, cmd, bg, fg in (("← 加入 P1", lambda: self._add_char("P1"), ACCENT_BLUE, "#FFF"),
                                 ("+ 加入中立", lambda: self._add_char("NEUTRAL"), ACCENT_CYAN, "#111"),
                                 ("加入 P2 →", lambda: self._add_char("P2"), ACCENT_RED, "#FFF"),
                                 ("刷新目录", self._refresh_library, BG_INPUT, FG_TEXT),
                                 ("浏览外部 .py...", self._browse_external, BG_INPUT, ACCENT_GOLD)):
            tk.Button(lib_ctrl, text=txt, command=cmd, bg=bg, fg=fg, relief=tk.FLAT, padx=12, pady=6,
                      font=(FONT_NAME, 10 if ("加入" in txt) else 9, "bold" if ("加入" in txt) else "normal"), cursor="hand2").pack(side=tk.LEFT, padx=(0, 6))

        teams_bar = tk.Frame(body, bg=BG_DARK)
        teams_bar.pack(fill=tk.X, pady=(10, 0))
        teams_bar.columnconfigure(0, weight=1, uniform="team_strip")
        teams_bar.columnconfigure(1, weight=1, uniform="team_strip")
        teams_bar.columnconfigure(2, weight=1, uniform="team_strip")

        for col_idx, team, title_txt, color, attr_t, attr_i in (
            (0, "P1", "P1 阵营", ACCENT_BLUE, "p1_strip_title", "p1_strip_inner"),
            (1, "NEUTRAL", "中立单位 (各自为战)", ACCENT_CYAN, "neu_strip_title", "neu_strip_inner"),
            (2, "P2", "P2 阵营", ACCENT_RED, "p2_strip_title", "p2_strip_inner"),
        ):
            strip = tk.Frame(teams_bar, bg=BG_PANEL, padx=10, pady=8, highlightbackground=color, highlightthickness=1)
            strip.grid(row=0, column=col_idx, sticky="nsew", padx=(0 if col_idx == 0 else 6, 0))
            top = tk.Frame(strip, bg=BG_PANEL)
            top.pack(fill=tk.X)
            lbl = tk.Label(top, text=title_txt, bg=BG_PANEL, fg=color, font=(FONT_NAME, 10, "bold"))
            lbl.pack(side=tk.LEFT)
            setattr(self, attr_t, lbl)
            tk.Button(top, text="清空", command=lambda t=team: self._clear_team(t), bg=BG_INPUT, fg=ACCENT_RED,
                      relief=tk.FLAT, padx=8, pady=1, font=(FONT_NAME, 8, "bold"), cursor="hand2").pack(side=tk.RIGHT)
            inner = tk.Frame(strip, bg=BG_PANEL)
            inner.pack(fill=tk.X, pady=(6, 0))
            setattr(self, attr_i, inner)

        footer = tk.Frame(self.container, bg=BG_PANEL, padx=22, pady=12)
        footer.pack(fill=tk.X)
        left_ctrl = tk.Frame(footer, bg=BG_PANEL)
        left_ctrl.pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Button(left_ctrl, text="⚙ 设置 [Esc]", command=self._open_settings_dialog, bg=BG_INPUT, fg=FG_TEXT,
                  activebackground=BG_CARD_SELECTED, activeforeground=ACCENT_GOLD, relief=tk.FLAT, padx=16, pady=8,
                  font=(FONT_NAME, 10, "bold"), cursor="hand2").pack(side=tk.LEFT, padx=(0, 14))
        self.setup_settings_lbl = tk.Label(left_ctrl, text="", bg=BG_PANEL, fg=FG_MUTED, font=(FONT_NAME, 9, "bold"), anchor="w")
        self.setup_settings_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Button(footer, text="开始战斗 ▶", command=self._on_start_clicked, bg=ACCENT_GOLD, fg="#111",
                  relief=tk.FLAT, padx=30, pady=10, font=(FONT_NAME, 13, "bold"), cursor="hand2").pack(side=tk.RIGHT)

        self._update_mode_hints()
        self._update_setup_settings_summary()
        self._refresh_library()
        self._refresh_rosters()

    def _update_mode_hints(self) -> None:
        if hasattr(self, "setup_hint_lbl"):
            self.setup_hint_lbl.config(
                text="1v1 模式：双击选 P1，右键选 P2；可额外加入中立单位构成三方混战"
                if self.battle_size_mode_var.get() == "1v1"
                else "多人/混战模式：可连续添加多名 P1、P2 或中立角色；点击下方角色芯片可移除"
            )

    def _on_battle_size_mode_changed(self) -> None:
        if self.battle_size_mode_var.get() == "1v1":
            self.p1_paths, self.p2_paths = self.p1_paths[:1], self.p2_paths[:1]
        self._update_mode_hints()
        self._refresh_rosters()

    def _resolve_character_meta(self, path: Path, force_reload: bool = False) -> Dict[str, Any]:
        resolved = self._safe_resolve(path)
        try:
            mtime = resolved.stat().st_mtime
        except OSError:
            mtime = -1.0
        if not force_reload and resolved in self._char_meta_cache and self._char_meta_cache[resolved][0] == mtime:
            return self._char_meta_cache[resolved][1]
        try:
            char = load_character_from_file(resolved, team="P1", search_dir=self.char_dir)
            meta = {
                "ok": True, "name": (char.name or "").strip() or path.stem, "max_hp": char.max_hp,
                "char_id": char.char_id, "action_slots": getattr(char, "action_slots", 1),
                "is_neutral": getattr(char, "is_neutral", False),
                "portrait_path": self._find_portrait_path(char, source_file=resolved),
            }
            self._char_meta_cache[resolved] = (mtime, meta)
            return meta
        except Exception:
            return {"ok": False, "name": path.name, "max_hp": 0, "char_id": "", "action_slots": 1, "is_neutral": False, "portrait_path": None}

    def _refresh_library(self) -> None:
        self._tk_image_cache.clear()
        entries: List[Tuple[Path, bool]] = [(p, False) for p, _ in load_characters_from_dir(self.char_dir)]
        seen = {self._safe_resolve(p) for p, _ in entries}
        kept = []
        for ep in self.external_files:
            rp = self._safe_resolve(ep)
            if ep.exists() and ep.is_file() and rp not in seen:
                entries.append((ep, True))
                seen.add(rp)
                kept.append(ep)
        self.external_files = kept

        resolved_entries, name_counts = [], {}
        for p, is_ext in entries:
            meta = self._resolve_character_meta(p, force_reload=True)
            resolved_entries.append((p, meta, is_ext))
            if meta["ok"]:
                name_counts[meta["name"]] = name_counts.get(meta["name"], 0) + 1

        self.available_files = []
        for w in self.lib_inner.winfo_children():
            w.destroy()
        self._lib_tile_widgets.clear()
        self._lib_grid_cols = 0

        for idx, (p, meta, is_ext) in enumerate(resolved_entries):
            disp = f"{p.name} [无效]" if not meta["ok"] else meta["name"]
            if meta["ok"] and name_counts.get(meta["name"], 0) > 1:
                disp = f"{disp} ({p.name})"
            if meta["ok"] and is_ext:
                disp = f"{disp} [外部]"
            self.available_files.append((p, disp))

            tile = tk.Frame(self.lib_inner, bg="#0F1320", cursor="hand2")
            av = tk.Canvas(tile, width=GRID_AVATAR_SIZE, height=GRID_AVATAR_SIZE, bg="#151822", highlightthickness=0, bd=0, cursor="hand2")
            av.pack()
            photo = self._load_portrait_photo(meta["portrait_path"], GRID_AVATAR_SIZE - 8, GRID_AVATAR_SIZE - 8, head_only=True)
            av._photo_ref = photo  # type: ignore[attr-defined]
            if photo is not None:
                av.create_image(GRID_AVATAR_SIZE // 2, GRID_AVATAR_SIZE // 2, image=photo, anchor="center", tags=("portrait",))
            else:
                av.create_text(GRID_AVATAR_SIZE // 2, GRID_AVATAR_SIZE // 2, text="?" if meta["ok"] else "!",
                               fill=FG_MUTED if meta["ok"] else ACCENT_RED, font=(FONT_NAME, 26, "bold"), tags=("portrait",))
            lbl = tk.Label(tile, text=disp if len(disp) <= 10 else f"{disp[:9]}…", bg="#171B2A",
                           fg=FG_TEXT if meta["ok"] else ACCENT_RED, font=(FONT_NAME, 9, "bold"), width=12, pady=2)
            lbl.pack(fill=tk.X, pady=(1, 0))

            self._bind_recursive(tile, "<Button-1>", lambda _e, i=idx: self._select_library_index(i))
            self._bind_recursive(tile, "<Double-Button-1>", lambda _e, i=idx: (self._select_library_index(i), self._add_char("P1")))
            self._bind_recursive(tile, "<Button-3>", lambda _e, i=idx: (self._select_library_index(i), self._add_char("P2"), "break")[2])
            if sys.platform == "darwin":
                self._bind_recursive(tile, "<Button-2>", lambda _e, i=idx: (self._select_library_index(i), self._add_char("P2"), "break")[2])

            self._lib_tile_widgets.append({"tile": tile, "canvas": av, "name_lbl": lbl, "idx": idx,
                                           "path": self._safe_resolve(p), "meta": meta, "disp": disp, "file_name": p.name})

        self._selected_lib_idx = 0 if (self.available_files and (self._selected_lib_idx is None or self._selected_lib_idx >= len(self.available_files))) else (self._selected_lib_idx if self.available_files else None)
        self._relayout_lib_grid(force=True)
        self._update_lib_selection_visuals()
        self._refresh_rosters()
        self.root.after_idle(lambda: self._sync_canvas_scrollregion(self.lib_canvas))

    def _relayout_lib_grid(self, width: Optional[int] = None, force: bool = False) -> None:
        if not hasattr(self, "lib_canvas") or not hasattr(self, "lib_inner"):
            return
        avail_w = width if (width and width > 1) else (self.lib_canvas.winfo_width() or 1100)
        max_cols = max(3, (avail_w - 24) // (GRID_AVATAR_SIZE + 16))
        n = len(self._lib_tile_widgets)
        eff = max(1, min(max_cols, n)) if n > 0 else max_cols
        if not force and eff == self._lib_grid_cols:
            return
        self._lib_grid_cols = eff
        for c in range(max(self._lib_max_grid_cols_used, eff + 2, 16)):
            self.lib_inner.columnconfigure(c, weight=0)
        self.lib_inner.columnconfigure(0, weight=1)
        self.lib_inner.columnconfigure(eff + 1, weight=1)
        self._lib_max_grid_cols_used = eff + 2
        for item in self._lib_tile_widgets:
            r, c = divmod(item["idx"], eff)
            item["tile"].grid(row=r, column=c + 1, padx=6, pady=6, sticky="n")

    def _select_library_index(self, idx: int) -> None:
        if 0 <= idx < len(self.available_files):
            self._selected_lib_idx = idx
            self._update_lib_selection_visuals()

    def _draw_tile_overlay(self, canvas: tk.Canvas, c1: int, c2: int, cn: int, is_sel: bool, ok: bool) -> None:
        canvas.delete("overlay")
        w, h = GRID_AVATAR_SIZE, GRID_AVATAR_SIZE
        if c1 > 0 and c2 > 0:
            mid = w // 2
            for x0, y0, x1, y1, col in ((1, 1, mid, 1, ACCENT_BLUE), (1, 1, 1, h - 2, ACCENT_BLUE), (1, h - 2, mid, h - 2, ACCENT_BLUE),
                                        (mid, 1, w - 2, 1, ACCENT_RED), (w - 2, 1, w - 2, h - 2, ACCENT_RED), (mid, h - 2, w - 2, h - 2, ACCENT_RED)):
                canvas.create_line(x0, y0, x1, y1, fill=col, width=3, tags=("overlay",))
        elif c1 > 0 or c2 > 0 or cn > 0:
            col = ACCENT_BLUE if c1 > 0 else (ACCENT_RED if c2 > 0 else ACCENT_CYAN)
            canvas.create_rectangle(1, 1, w - 2, h - 2, outline=col, width=3, tags=("overlay",))
        else:
            canvas.create_rectangle(1, 1, w - 2, h - 2, outline=ACCENT_GOLD if is_sel else (BORDER_COLOR if ok else ACCENT_RED), width=3 if is_sel else 1, tags=("overlay",))
        if is_sel and (c1 > 0 or c2 > 0 or cn > 0):
            canvas.create_rectangle(4, 4, w - 5, h - 5, outline=ACCENT_GOLD, width=2, tags=("overlay",))
        if c1 > 0:
            txt, bw = ("P1" if c1 == 1 else f"P1×{c1}"), (28 if c1 == 1 else 38)
            canvas.create_polygon(0, 0, bw, 0, bw - 4, 18, 0, 18, fill=ACCENT_BLUE, outline="#FFF", width=1, tags=("overlay",))
            canvas.create_text((bw - 2) // 2, 9, text=txt, fill="#FFF", font=(FONT_NAME, 8, "bold"), tags=("overlay",))
        if c2 > 0:
            txt, bw = ("P2" if c2 == 1 else f"P2×{c2}"), (28 if c2 == 1 else 38)
            canvas.create_polygon(w - bw, 0, w, 0, w, 18, w - bw + 4, 18, fill=ACCENT_RED, outline="#FFF", width=1, tags=("overlay",))
            canvas.create_text(w - (bw - 2) // 2, 9, text=txt, fill="#FFF", font=(FONT_NAME, 8, "bold"), tags=("overlay",))
        if cn > 0:
            txt, bw = ("中立" if cn == 1 else f"中×{cn}"), (32 if cn == 1 else 40)
            canvas.create_polygon(0, h - 18, bw - 4, h - 18, bw, h, 0, h, fill=ACCENT_CYAN, outline="#111", width=1, tags=("overlay",))
            canvas.create_text((bw - 2) // 2, h - 9, text=txt, fill="#111", font=(FONT_NAME, 8, "bold"), tags=("overlay",))

    def _update_lib_selection_visuals(self) -> None:
        p1_c, p2_c, pn_c = {}, {}, {}
        for lst, mp in ((self.p1_paths, p1_c), (self.p2_paths, p2_c), (self.neutral_paths, pn_c)):
            for p in lst:
                rp = self._safe_resolve(p)
                mp[rp] = mp.get(rp, 0) + 1

        sel_txt, sel_fg = "当前选中: 无", FG_MUTED
        for item in self._lib_tile_widgets:
            idx, rp, meta = item["idx"], item["path"], item["meta"]
            is_sel = idx == self._selected_lib_idx
            c1, c2, cn = p1_c.get(rp, 0), p2_c.get(rp, 0), pn_c.get(rp, 0)
            self._draw_tile_overlay(item["canvas"], c1, c2, cn, is_sel, meta["ok"])
            lbl: tk.Label = item["name_lbl"]
            if is_sel:
                lbl.config(bg="#363D57", fg=ACCENT_GOLD if meta["ok"] else ACCENT_RED)
            elif c1 > 0 and c2 > 0:
                lbl.config(bg="#27263D", fg=FG_TEXT)
            elif c1 > 0:
                lbl.config(bg="#1B2A44", fg="#A8C8FF")
            elif c2 > 0:
                lbl.config(bg="#3D1F28", fg="#FFB4BC")
            elif cn > 0:
                lbl.config(bg="#16353A", fg="#A3F4F4")
            else:
                lbl.config(bg="#171B2A", fg=FG_TEXT if meta["ok"] else ACCENT_RED)
            if is_sel:
                if meta["ok"]:
                    tags = ([("P1" if c1 == 1 else f"P1×{c1}")] if c1 > 0 else []) + ([("P2" if c2 == 1 else f"P2×{c2}")] if c2 > 0 else []) + ([("中立" if cn == 1 else f"中立×{cn}")] if cn > 0 else [])
                    slot_s = f" | 槽位:{meta['action_slots']}" if meta.get("action_slots", 1) > 1 else ""
                    sel_txt = f"已选中: {item['disp']}  |  HP: {meta['max_hp']}{slot_s}  |  {item['file_name']}" + (f"  [{' / '.join(tags)}]" if tags else "")
                    sel_fg = ACCENT_GOLD
                else:
                    sel_txt, sel_fg = f"加载失败: {item['file_name']}（无效角色卡）", ACCENT_RED
        if hasattr(self, "lib_selected_lbl"):
            self.lib_selected_lbl.config(text=sel_txt, fg=sel_fg)

    def _refresh_rosters(self) -> None:
        if hasattr(self, "p1_strip_inner") and hasattr(self, "p2_strip_inner") and hasattr(self, "neu_strip_inner"):
            self._render_team_strip(self.p1_strip_title, self.p1_strip_inner, "P1", "P1 阵营", self.p1_paths, ACCENT_BLUE)
            self._render_team_strip(self.neu_strip_title, self.neu_strip_inner, "NEUTRAL", "中立单位", self.neutral_paths, ACCENT_CYAN)
            self._render_team_strip(self.p2_strip_title, self.p2_strip_inner, "P2", "P2 阵营", self.p2_paths, ACCENT_RED)
        self._update_lib_selection_visuals()

    def _render_team_strip(self, title_lbl: tk.Label, container: tk.Frame, team: str, label_prefix: str, paths: List[Path], team_color: str) -> None:
        title_lbl.config(text=f"{label_prefix} " + (f"（{len(paths)}人）" if paths else "（未选）"))
        for w in container.winfo_children():
            w.destroy()
        if not paths:
            hint = "双击或点「加入 P1」" if team == "P1" else ("右键或点「加入 P2」" if team == "P2" else "点「+ 加入中立」(可空)")
            tk.Label(container, text=f"暂无（{hint}）", bg=BG_PANEL, fg=FG_MUTED, font=(FONT_NAME, 8), pady=6, anchor="w").pack(fill=tk.X)
            return
        lib_map = {self._safe_resolve(p): label for p, label in self.available_files}
        row_f: Optional[tk.Frame] = None
        for idx, path in enumerate(paths):
            if idx % 2 == 0:
                row_f = tk.Frame(container, bg=BG_PANEL)
                row_f.pack(fill=tk.X, pady=2)
            assert row_f is not None
            meta = self._resolve_character_meta(path)
            disp = lib_map.get(self._safe_resolve(path), meta["name"])
            short = disp if len(disp) <= 9 else f"{disp[:8]}…"
            chip = tk.Frame(row_f, bg=BG_CARD_ALT, bd=1, relief=tk.SOLID, highlightbackground=team_color, highlightthickness=1, padx=5, pady=3, cursor="hand2")
            chip.pack(side=tk.LEFT, padx=(0, 6))
            self._make_portrait_widget(chip, meta["portrait_path"], 28, 28, bg="#151822", border_color=team_color, q_font_size=12, head_only=True).pack(side=tk.LEFT, padx=(0, 5))
            tk.Label(chip, text=f"{idx + 1}.{short}" if len(paths) > 1 else short, bg=BG_CARD_ALT, fg=FG_TEXT if meta["ok"] else ACCENT_RED, font=(FONT_NAME, 9, "bold")).pack(side=tk.LEFT, padx=(0, 5))
            rm = tk.Label(chip, text="✕", bg=BG_CARD_ALT, fg=FG_MUTED, font=(FONT_NAME, 9, "bold"), padx=2, cursor="hand2")
            rm.pack(side=tk.RIGHT)
            rm.bind("<Button-1>", lambda _e, t=team, i=idx: self._remove_char_at(t, i))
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
            self.p1_paths = [path] if (is_1v1 and not meta.get("is_neutral")) else [*self.p1_paths, path]
        elif team == "P2":
            self.p2_paths = [path] if (is_1v1 and not meta.get("is_neutral")) else [*self.p2_paths, path]
        else:
            self.neutral_paths.append(path)
        self._refresh_rosters()

    def _browse_external(self) -> None:
        fpath = filedialog.askopenfilename(title="选择角色卡 (.py)", filetypes=[("Python 文件", "*.py"), ("所有文件", "*.*")])
        if not fpath:
            return
        p = Path(fpath)
        resolved = self._safe_resolve(p)
        for idx, (ep, _) in enumerate(self.available_files):
            if self._safe_resolve(ep) == resolved:
                self._select_library_index(idx)
                return
        if not self._resolve_character_meta(p, force_reload=True)["ok"]:
            messagebox.showerror("加载失败", f"所选文件不是有效的角色卡：\n{p}")
            return
        if resolved not in {self._safe_resolve(ep) for ep in self.external_files}:
            self.external_files.append(p)
        self._refresh_library()
        for idx, (ep, _) in enumerate(self.available_files):
            if self._safe_resolve(ep) == resolved:
                self._select_library_index(idx)
                break

    def _remove_char_at(self, team: str, idx: int) -> None:
        lst = self.p1_paths if team == "P1" else (self.p2_paths if team == "P2" else self.neutral_paths)
        if 0 <= idx < len(lst):
            lst.pop(idx)
            self._refresh_rosters()

    def _clear_team(self, team: str) -> None:
        (self.p1_paths if team == "P1" else (self.p2_paths if team == "P2" else self.neutral_paths)).clear()
        self._refresh_rosters()

    def _on_start_clicked(self) -> None:
        total_cnt = len(self.p1_paths) + len(self.p2_paths) + len(self.neutral_paths)
        if total_cnt < 2:
            messagebox.showwarning("阵容不完整", "至少需要 2 名单位才能开战（例如 P1 vs P2，或包含中立单位）！")
            return
        roster: List[Character] = []
        name_counts: Dict[str, int] = {}
        try:
            for team, paths, is_neu in (("P1", self.p1_paths, False), ("P2", self.p2_paths, False), ("中立", self.neutral_paths, True)):
                for idx, path in enumerate(paths, start=1):
                    lk = {"is_neutral": True} if is_neu else {}
                    char = load_character_from_file(path, team=team, search_dir=self.char_dir, **lk)
                    tag = _char_team_tag(char)
                    char.char_id = f"{char.char_id}_{tag}_{idx}"
                    char.custom_state["_source_path"] = str(self._safe_resolve(path))
                    char.custom_state["_orig_name"] = char.name
                    name_counts[char.name] = name_counts.get(char.name, 0) + 1
                    roster.append(char)

            factions = {f"NEUTRAL:{id(c)}" if getattr(c, "is_neutral", False) else c.team for c in roster if c.alive}
            if len(factions) < 2:
                messagebox.showwarning("无法开战", "所有角色属于同一阵营！请至少配置 2 个敌对阵营或加入中立单位。")
                return

            seen_cnt: Dict[str, int] = {}
            for c in roster:
                if name_counts[c.name] > 1:
                    seen_cnt[c.name] = seen_cnt.get(c.name, 0) + 1
                    c.name = f"{c.name}#{seen_cnt[c.name]}({_char_team_tag(c)})"
            self._start_battle(roster)
        except Exception as exc:
            messagebox.showerror("启动战斗失败", f"{exc}\n\n{traceback.format_exc()}")

    # ---- 页面 2：2D 打斗舞台 ----
    def build_battle_page(self) -> None:
        self._clear_container()
        top_bar = tk.Frame(self.container, bg=BG_PANEL, padx=16, pady=8)
        top_bar.pack(fill=tk.X)
        self.round_lbl = tk.Label(top_bar, text="正在初始化战斗...", bg=BG_PANEL, fg=ACCENT_GOLD, font=(FONT_NAME, 13, "bold"))
        self.round_lbl.pack(side=tk.LEFT)
        self.phase_lbl = tk.Label(top_bar, text="[状态: 准备中]", bg=BG_CARD, fg=ACCENT_BLUE, padx=10, pady=2, font=(FONT_NAME, 9, "bold"))
        self.phase_lbl.pack(side=tk.LEFT, padx=14)
        self.bgm_lbl = tk.Label(top_bar, text="♪ BGM: 无", bg=BG_PANEL, fg=ACCENT_PURPLE, font=(FONT_NAME, 10, "bold"))
        self.bgm_lbl.pack(side=tk.LEFT, padx=8)
        tk.Button(top_bar, text="返回配置", command=self._abort_and_return_setup, bg=BG_INPUT, fg=ACCENT_RED,
                  relief=tk.FLAT, padx=12, pady=4, font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0).pack(side=tk.RIGHT)

        ctrl = tk.Frame(self.container, bg="#151822", padx=16, pady=6, highlightbackground=BORDER_COLOR, highlightthickness=1)
        ctrl.pack(fill=tk.X)
        self.pause_btn = tk.Button(ctrl, text="暂停 [Space]", command=self._on_toggle_pause, bg=BG_INPUT, fg=FG_TEXT, relief=tk.FLAT, padx=12, pady=4, font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0)
        self.pause_btn.pack(side=tk.LEFT, padx=(0, 8))
        self.auto_btn = tk.Button(ctrl, text="自动投掷: 关闭 [A]", command=self._on_toggle_auto, bg=BG_INPUT, fg=FG_TEXT, relief=tk.FLAT, padx=12, pady=4, font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0)
        self.auto_btn.pack(side=tk.LEFT, padx=(0, 8))
        self.settings_btn = tk.Button(ctrl, text="⚙ 设置 [Esc]", command=self._open_settings_dialog, bg=BG_INPUT, fg=FG_TEXT, relief=tk.FLAT, padx=12, pady=4, font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0)
        self.settings_btn.pack(side=tk.LEFT, padx=(0, 8))
        self.log_toggle_btn = tk.Button(ctrl, text="📜 战斗日志", command=self._toggle_log_drawer, bg=BG_INPUT, fg=FG_MUTED, relief=tk.FLAT, padx=12, pady=4, font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0)
        self.log_toggle_btn.pack(side=tk.LEFT, padx=(0, 10))
        self.battle_mode_lbl = tk.Label(ctrl, text="", bg="#151822", fg=ACCENT_BLUE, font=(FONT_NAME, 9, "bold"))
        self.battle_mode_lbl.pack(side=tk.LEFT, padx=4)
        self.takeover_btn = tk.Button(ctrl, text="▶ 接管P1手动", command=self._on_takeover_manual, bg=BG_INPUT, fg=FG_MUTED, relief=tk.FLAT, padx=12, pady=4, font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0)
        self.takeover_btn.pack(side=tk.RIGHT)

        self.main_paned = tk.PanedWindow(self.container, orient=tk.VERTICAL, bg=BG_DARK, sashwidth=5, relief=tk.FLAT)
        self.main_paned.pack(fill=tk.BOTH, expand=True, padx=12, pady=8)

        stage_wrap = tk.Frame(self.main_paned, bg="#0C0E15", bd=1, relief=tk.SOLID, highlightbackground=BORDER_COLOR, highlightthickness=1)
        self.main_paned.add(stage_wrap, minsize=380, stretch="always")

        roll_strip = tk.Frame(stage_wrap, bg="#141824", padx=12, pady=6)
        roll_strip.pack(fill=tk.X)
        self.roll_actor_lbl = tk.Label(roll_strip, text="2D 拼点舞台就绪", bg="#141824", fg=ACCENT_GOLD, font=(FONT_NAME, 10, "bold"), anchor="w")
        self.roll_actor_lbl.pack(side=tk.LEFT)
        self.coins_wrap = tk.Frame(roll_strip, bg="#141824")
        self.coins_wrap.pack(side=tk.LEFT, padx=16)
        self.reveal_btn = tk.Button(roll_strip, text="揭晓硬币 [Space]", command=self._on_reveal_clicked, state=tk.DISABLED,
                                    bg=BG_INPUT, fg=FG_MUTED, relief=tk.FLAT, padx=14, pady=3, font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0)
        self.reveal_btn.pack(side=tk.RIGHT, padx=(8, 0))
        self.roll_score_lbl = tk.Label(roll_strip, text="点数: -", bg="#141824", fg=FG_TEXT, font=(FONT_NAME, 11, "bold"))
        self.roll_score_lbl.pack(side=tk.RIGHT, padx=8)

        self.arena_canvas = tk.Canvas(stage_wrap, bg="#0B0D14", highlightthickness=0, bd=0)
        self.arena_canvas.pack(fill=tk.BOTH, expand=True)
        self.arena_canvas.bind("<Configure>", lambda _e: self._on_arena_resize())

        self.dock_frame = tk.Frame(self.main_paned, bg=BG_PANEL, bd=1, relief=tk.SOLID, padx=14, pady=10)
        self.main_paned.add(self.dock_frame, minsize=185)
        dock_hdr = tk.Frame(self.dock_frame, bg=BG_PANEL)
        dock_hdr.pack(fill=tk.X)
        tk.Label(dock_hdr, text="【2D 战斗操控台】", bg=BG_PANEL, fg=ACCENT_GOLD, font=(FONT_NAME, 11, "bold")).pack(side=tk.LEFT)
        self.action_title_lbl = tk.Label(dock_hdr, text="等待角色行动...", bg=BG_PANEL, fg=ACCENT_BLUE, font=(FONT_NAME, 11, "bold"))
        self.action_title_lbl.pack(side=tk.LEFT, padx=10)
        self.action_info_lbl = tk.Label(self.dock_frame, text="轮到己方选技时，请直接点击 2D 舞台上的高亮角色；全员选技完成后按 [Space] 开始拼点。",
                                        bg=BG_PANEL, fg=FG_MUTED, font=(FONT_NAME, 9), anchor="w", justify=tk.LEFT)
        self.action_info_lbl.pack(fill=tk.X, pady=(3, 6))
        self.selected_chips_frame = tk.Frame(self.dock_frame, bg=BG_PANEL)

        dock_wrap = tk.Frame(self.dock_frame, bg=BG_PANEL)
        dock_wrap.pack(fill=tk.BOTH, expand=True)
        self.dock_canvas_wrap = dock_wrap
        self.dock_canvas = tk.Canvas(dock_wrap, bg=BG_PANEL, highlightthickness=0)
        dock_scroll = tk.Scrollbar(dock_wrap, orient=tk.VERTICAL, command=self.dock_canvas.yview)
        self.dock_inner = tk.Frame(self.dock_canvas, bg=BG_PANEL)
        self.dock_inner.bind("<Configure>", lambda _e: self._sync_canvas_scrollregion(self.dock_canvas))
        self._dock_win_id = self.dock_canvas.create_window((0, 0), window=self.dock_inner, anchor="nw")
        self.dock_canvas.bind("<Configure>", lambda e: (self.dock_canvas.itemconfigure(self._dock_win_id, width=e.width), self._sync_canvas_scrollregion(self.dock_canvas)))
        self.dock_canvas.configure(yscrollcommand=dock_scroll.set)
        self.dock_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        dock_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self._bind_mousewheel(self.dock_canvas)
        for w in (self.dock_frame, dock_hdr, self.action_title_lbl, self.action_info_lbl, self.dock_canvas, self.dock_inner):
            self._bind_right_click(w, self._on_dock_right_click)

        self.log_frame = tk.Frame(self.main_paned, bg=BG_PANEL, bd=1, relief=tk.SOLID, padx=10, pady=6)
        tk.Label(self.log_frame, text="战斗详细记录（再次点击「📜 战斗日志」可收起）", bg=BG_PANEL, fg=FG_MUTED, font=(FONT_NAME, 9, "bold"), anchor="w").pack(fill=tk.X)
        log_box = tk.Frame(self.log_frame, bg="#0D0E13")
        log_box.pack(fill=tk.BOTH, expand=True, pady=(4, 0))
        self.log_text = tk.Text(log_box, bg="#0D0E13", fg=FG_TEXT, font=("Consolas", 9), wrap=tk.WORD, relief=tk.FLAT, state=tk.DISABLED, padx=8, pady=6)
        log_scroll = tk.Scrollbar(log_box, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_scroll.set)
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        log_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        for tag, col, fnt in (("round", ACCENT_GOLD, (FONT_NAME, 10, "bold")), ("clash", ACCENT_BLUE, None),
                              ("damage", ACCENT_RED, None), ("heal", ACCENT_GREEN, None), ("special", ACCENT_GOLD, None),
                              ("domain", ACCENT_PURPLE, None), ("system", "#6ED6D6", None), ("muted", FG_MUTED, None)):
            self.log_text.tag_configure(tag, foreground=col, font=fnt) if fnt else self.log_text.tag_configure(tag, foreground=col)
        self._log_visible = False

    def _toggle_log_drawer(self) -> None:
        if not hasattr(self, "main_paned") or not hasattr(self, "log_frame"):
            return
        if self._log_visible:
            try:
                self.main_paned.forget(self.log_frame)
            except Exception:
                pass
            self._log_visible = False
            self.log_toggle_btn.config(bg=BG_INPUT, fg=FG_MUTED)
        else:
            self.main_paned.add(self.log_frame, minsize=140)
            self._log_visible = True
            self.log_toggle_btn.config(bg=ACCENT_BLUE, fg="#FFF")
        self.root.focus_set()

    # ---- 启动战斗与事件同步 ----
    def _start_battle(self, roster: List[Character]) -> None:
        self._close_settings_dialog()
        self._abort_flag = self._battle_finished = self._paused = False
        self._pause_event.set()
        self._saved_phase_before_pause = None
        self._waiting_coin = self._waiting_clash_start = self._selection_phase_active = self._can_undo_now = False
        self._undo_requested = self._delegate_to_ai_requested = False
        self._undo_target_action = self._pending_action_ctx = self._current_chosen_skill = None
        self._confirm_selections, self._current_target_candidates = [], []

        self._anim_event.set()
        self._active_anim = self._clashing_pair = self._focus_actor_ids = self._pending_offensive_action_id = None
        self._arena_actors.clear()
        self._arena_fx.clear()
        self._arena_shake_amp = 0.0
        self.sprite_mgr.clear()
        self._recent_stdout_lines.clear()
        while not self.ui_queue.empty():
            try:
                self.ui_queue.get_nowait()
            except queue.Empty:
                break

        for c in roster:
            src_str = c.custom_state.get("_source_path")
            src_p = Path(src_str) if src_str else None
            self.sprite_mgr.register_character(c, source_file=src_p, fallback_portrait=self._find_portrait_path(c, source_file=src_p))

        self.build_battle_page()
        roll_handler = GUIRollHandler(self, auto_delay=float(self.delay_var.get()))
        kwargs: Dict[str, Any] = {
            "characters": roster, "auto_roll": bool(self.auto_roll_var.get()),
            "roll_handler": roll_handler, "logger": self._emit_worker_log,
            "show_turn_board": False, "bgm_dir": self.bgm_dir,
            "confirm_selections_handler": self._gui_confirm_selections,
        }
        if not self.enable_bgm_var.get() and NullAudioBackend is not None:
            kwargs["audio_backend"] = NullAudioBackend()
        sig = inspect.signature(CombatEngine.__init__)
        engine = CombatEngine(**{k: v for k, v in kwargs.items() if k in sig.parameters})
        mode = self.mode_var.get()
        self._apply_engine_mode(engine, mode)

        for ename in ("ROUND_START", "TURN_START", "BEFORE_SELECT_ACTION", "AFTER_SELECT_ACTION", "RESOLVE_MATCHUPS",
                      "CLASH_START", "CLASH_ROLL", "CLASH_WIN", "CLASH_LOSE", "AOE_CONTEST_START", "AOE_START",
                      "UNOPPOSED_ATTACK_START", "UNBREAKABLE_ATTACK_START", "TURN_END"):
            et = getattr(EventType, ename, None)
            if et is not None:
                engine.events.subscribe(et, lambda _c: self.wait_if_paused(), priority=-99999)

        for ename in ("GAME_START", "ROUND_START", "TURN_START", "TURN_END", "AFTER_SELECT_ACTION",
                      "STATUS_APPLY", "STATUS_REMOVE", "BGM_CHANGED", "AUTO_ROLL_TOGGLED", "PASSIVE_TRIGGERED"):
            et = getattr(EventType, ename, None)
            if et is not None:
                engine.events.subscribe(et, lambda _c: self.post_event("refresh", None), priority=9999)

        engine.events.subscribe(EventType.RESOLVE_MATCHUPS, self._on_evt_combat_phase, priority=-99998)
        engine.events.subscribe(EventType.AOE_CONTEST_START, self._on_evt_combat_phase, priority=-99998)
        engine.events.subscribe(EventType.CLASH_START, self._on_evt_clash_start, priority=50)
        engine.events.subscribe(EventType.CLASH_ROLL, self._on_evt_clash_roll, priority=50)
        engine.events.subscribe(EventType.CLASH_TIE, self._on_evt_clash_tie, priority=50)
        engine.events.subscribe(EventType.CLASH_CANCEL_99, self._on_evt_reset_in_place, priority=50)
        engine.events.subscribe(EventType.CLASH_WIN, self._on_evt_clash_win, priority=900)
        engine.events.subscribe(EventType.UNOPPOSED_ATTACK_START, self._on_evt_unopposed_start, priority=50)
        engine.events.subscribe(EventType.UNBREAKABLE_ATTACK_START, self._on_evt_unopposed_start, priority=50)
        engine.events.subscribe(EventType.AOE_START, self._on_evt_aoe_start, priority=50)
        engine.events.subscribe(EventType.AFTER_SKILL_ROLL, self._on_evt_after_skill_roll, priority=900)
        engine.events.subscribe(EventType.AFTER_TAKE_DAMAGE, self._on_evt_after_take_damage, priority=50)
        engine.events.subscribe(EventType.CHARACTER_DEATH, self._on_evt_char_death, priority=900)
        if hasattr(EventType, "ATTACK_END"):
            engine.events.subscribe(EventType.ATTACK_END, self._on_evt_reset_in_place, priority=900)
        engine.events.subscribe(EventType.AOE_END, self._on_evt_reset_in_place, priority=900)
        engine.events.subscribe(EventType.TURN_END, self._on_evt_turn_end, priority=9998)
        if hasattr(EventType, "CHARACTER_SPEECH"):
            engine.events.subscribe(EventType.CHARACTER_SPEECH, self._on_evt_speech, priority=50)

        self.engine = engine
        self._init_arena_actors(roster)
        self._update_auto_btn(engine.auto_roll)
        self._update_pause_btn(False)
        self._update_mode_buttons()
        self._refresh_board()
        self._start_arena_ticker()
        self.root.focus_set()

        n_p1 = sum(1 for c in roster if not c.is_neutral and c.team == "P1")
        n_p2 = sum(1 for c in roster if not c.is_neutral and c.team != "P1")
        n_neu = sum(1 for c in roster if c.is_neutral)

        def _worker() -> None:
            self._worker_ident = threading.get_ident()
            orig_out, orig_in = sys.stdout, builtins.input
            interceptor = _ScopedStdout(orig_out, lambda: self._worker_ident, self._emit_worker_log, self._recent_stdout_lines)
            sys.stdout = interceptor  # type: ignore[assignment]
            builtins.input = self._gui_input_bridge
            try:
                neu_s = f" 中立:{n_neu}" if n_neu else ""
                self.post_event("log", f"[系统] 战斗启动（模式 {mode}，人数 P1:{n_p1} vs P2:{n_p2}{neu_s}）")
                self.post_event("game_end", engine.run_game())
            except BattleAborted:
                pass
            except Exception as exc:
                tb = traceback.format_exc()
                self.post_event("log", f"[引擎异常] {exc}\n{tb}")
                self.post_event("error", f"{exc}\n\n{tb}")
            finally:
                try:
                    interceptor.flush()
                except Exception:
                    pass
                sys.stdout, builtins.input, self._worker_ident = orig_out, orig_in, None
                if self._abort_flag:
                    try:
                        engine.bgm.stop_all()
                    except Exception:
                        pass

        self.battle_thread = threading.Thread(target=_worker, daemon=True)
        self.battle_thread.start()

    # ---- 2D 动画调度与技能编排（方案 A + 方案 B） ----
    def _trigger_anim_sync(self, kind: str, payload: Dict[str, Any]) -> None:
        self.check_abort()
        self.wait_if_paused()
        self._anim_event.clear()
        self.post_event("arena_anim", {"kind": kind, **payload})
        while not self._anim_event.wait(timeout=0.04):
            self.check_abort()

    def _focus_actors_sync(self, active_chars: List[Optional[Character]]) -> None:
        self._trigger_anim_sync("focus_fade", {"focus_ids": {id(c) for c in active_chars if c is not None}})

    def _get_clash_action_steps(self, char: Character, skill: Optional[Skill]) -> List[Tuple[str, int, float]]:
        n = self.sprite_mgr.get_pose_frame_count(char, "clash_action")
        if n > 0:
            return [*[("clash_action", i, 0.11) for i in range(n)], ("clash", 0, 0.08)]
        if self.sprite_mgr.has_pose(char, "clash"):
            return [("clash", 0, 0.10), ("windup", 0, 0.14), ("clash", 0, 0.10)]
        if _is_kuaidao_skill(skill):
            return [("windup", 0, 0.14), ("idle", 0, 0.10)]
        return [("idle", 0, 0.22)]

    def _resolve_skill_anim_plan(self, actor: Character, skill: Optional[Skill]) -> Dict[str, Any]:
        extra = dict(getattr(skill, "extra_data", None) or {}) if skill else {}
        cfg = self.sprite_mgr.get_skill_config(actor, skill)
        skip_approach = bool(extra.get("skip_approach", cfg.get("skip_approach", False)))
        hit_knockback = float(extra.get("hit_knockback", cfg.get("hit_knockback", 36.0)))
        custom_dir = extra.get("anim_dir") or extra.get("anim_frames") or cfg.get("frames")

        skill_pose, skill_files = self.sprite_mgr.resolve_skill_frames(actor, skill, custom_name=custom_dir)
        raw_steps = extra.get("anim_steps") or cfg.get("steps")
        default_dur = float(extra.get("anim_step_dur", 0.18))

        if isinstance(raw_steps, list) and raw_steps:
            norm_steps: List[Dict[str, Any]] = []
            for idx, item in enumerate(raw_steps):
                if not isinstance(item, dict):
                    continue
                if item.get("pose"):
                    p_name = str(item["pose"])
                    f_idx = self.sprite_mgr.find_frame_index(actor, p_name, item.get("frame", 0))
                elif skill_pose is not None:
                    p_name = skill_pose
                    f_idx = self.sprite_mgr.find_frame_index(actor, p_name, item.get("frame", idx))
                else:
                    p_name = "windup" if idx == 0 else "attack"
                    if not self.sprite_mgr.has_pose(actor, p_name):
                        p_name = "attack" if self.sprite_mgr.has_pose(actor, "attack") else "idle"
                    f_idx = 0
                norm_steps.append({
                    "pose": p_name, "frame_idx": f_idx, "pos": str(item.get("pos", "self")).lower(),
                    "y_offset": float(item.get("y_offset", 0.0)),
                    "dur": max(0.04, float(item.get("dur", default_dur))), "knockback": float(item.get("knockback", 0.0)),
                    "fx": str(item.get("fx", "")).lower(), "lunge": float(item.get("lunge", 0.0)),
                })
            if norm_steps:
                return {"mode": "steps", "steps": norm_steps, "hit_knockback": hit_knockback, "skip_approach": skip_approach}

        if skill_pose is not None and skill_files:
            n = len(skill_files)
            auto_steps = [{
                "pose": skill_pose, "frame_idx": i, "pos": "self", "y_offset": 0.0, "dur": default_dur,
                "knockback": 0.0, "fx": ("slash" if i == n - 1 else ""), "lunge": (24.0 if i == n - 1 else 0.0),
            } for i in range(n)]
            return {"mode": "steps", "steps": auto_steps, "hit_knockback": hit_knockback, "skip_approach": skip_approach}

        if _is_kuaidao_skill(skill) and self.sprite_mgr.has_pose(actor, "skill5_mid"):
            return {"mode": "kuaidao", "steps": [], "hit_knockback": 140.0, "skip_approach": skip_approach}

        opt_a: List[Dict[str, Any]] = []
        if self.sprite_mgr.has_pose(actor, "windup"):
            opt_a.append({"pose": "windup", "frame_idx": 0, "pos": "self", "y_offset": 0.0, "dur": 0.26, "knockback": 0.0, "fx": "", "lunge": 0.0})
        atk_cnt = self.sprite_mgr.get_pose_frame_count(actor, "attack")
        if atk_cnt > 0:
            per_dur = max(0.12, 0.24 / atk_cnt)
            for i in range(atk_cnt):
                opt_a.append({"pose": "attack", "frame_idx": i, "pos": "self", "y_offset": 0.0, "dur": per_dur,
                              "knockback": 0.0, "fx": ("slash" if i == 0 else ""), "lunge": 30.0})
        if not opt_a:
            opt_a.append({"pose": "idle", "frame_idx": 0, "pos": "self", "y_offset": 0.0, "dur": 0.22, "knockback": 0.0, "fx": "slash", "lunge": 24.0})
        return {"mode": "steps", "steps": opt_a, "hit_knockback": hit_knockback, "skip_approach": skip_approach}

    def _trigger_skill_attack_anim(self, act: Action, target: Optional[Character]) -> None:
        plan = self._resolve_skill_anim_plan(act.actor, act.skill)
        act.extra["_anim_windup_done"] = True
        act.extra["_anim_hit_knockback"] = plan["hit_knockback"]
        if plan["mode"] == "kuaidao" and target is not None and target is not act.actor:
            act.extra["_is_kuaidao_anim"] = True
            self._trigger_anim_sync("kuaidao_windup", {"attacker": act.actor, "target": target})
        else:
            self._trigger_anim_sync("skill_anim_seq", {"attacker": act.actor, "target": target, "steps": plan["steps"]})

    def _on_evt_combat_phase(self, ctx: Any) -> None:
        self.post_event("combat_phase", None)

    def _on_evt_clash_start(self, ctx: Any) -> None:
        act1, act2 = ctx.data["action1"], ctx.data["action2"]
        self.post_event("combat_phase", None)
        self._focus_actors_sync([act1.actor, act2.actor])
        self._trigger_anim_sync("clash_approach", {"c1": act1.actor, "c2": act2.actor})

    def _on_evt_clash_roll(self, ctx: Any) -> None:
        act1, act2 = ctx.data["action1"], ctx.data["action2"]
        self._trigger_anim_sync("clash_exchange", {"c1": act1.actor, "c2": act2.actor, "sk1": act1.skill, "sk2": act2.skill})

    def _on_evt_clash_tie(self, ctx: Any) -> None:
        self._trigger_anim_sync("clash_tie", {"c1": ctx.data["action1"].actor, "c2": ctx.data["action2"].actor})

    def _on_evt_clash_win(self, ctx: Any) -> None:
        self._clashing_pair = None
        self._trigger_skill_attack_anim(ctx.data["winner_action"], ctx.data["loser_action"].actor)

    def _on_evt_unopposed_start(self, ctx: Any) -> None:
        act: Action = ctx.data["action"]
        self.post_event("combat_phase", None)
        self._pending_offensive_action_id = id(act)
        targets = self.engine._get_aoe_targets(act) if (act.skill and act.skill.is_aoe and self.engine) else [t for t in act.targets if t.alive]
        self._focus_actors_sync([act.actor, *targets])
        if not self._resolve_skill_anim_plan(act.actor, act.skill)["skip_approach"]:
            if targets and targets[0] is not act.actor and not (act.skill and act.skill.is_aoe):
                self._trigger_anim_sync("unopposed_approach", {"actor": act.actor, "target": targets[0]})
            elif act.skill and act.skill.is_aoe:
                self._trigger_anim_sync("aoe_approach", {"actor": act.actor})

    def _on_evt_aoe_start(self, ctx: Any) -> None:
        act: Action = ctx.data["action"]
        targets: List[Character] = list(ctx.data.get("targets") or [])
        self.post_event("combat_phase", None)
        self._pending_offensive_action_id = id(act)
        self._focus_actors_sync([act.actor, *targets])
        if not self._resolve_skill_anim_plan(act.actor, act.skill)["skip_approach"]:
            self._trigger_anim_sync("aoe_approach", {"actor": act.actor})
        if act.extra.get("aoe_contest_roll") is not None:
            self._pending_offensive_action_id = None
            self._trigger_skill_attack_anim(act, targets[0] if targets else None)

    def _on_evt_after_skill_roll(self, ctx: Any) -> None:
        act: Optional[Action] = ctx.data.get("action")
        if act is None or act.extra.get("_anim_windup_done") or id(act) != self._pending_offensive_action_id:
            return
        self._pending_offensive_action_id = None
        targets = [t for t in act.targets if t.alive]
        if not targets and self.engine and act.skill and act.skill.is_aoe:
            targets = self.engine.get_enemies(act.actor)
        primary_tgt = targets[0] if targets else None
        if primary_tgt is not act.actor or (act.skill and act.skill.target_type == "self"):
            self._trigger_skill_attack_anim(act, primary_tgt)

    def _on_evt_after_take_damage(self, ctx: Any) -> None:
        dmg_ctx = ctx.data["damage_context"]
        act: Optional[Action] = ctx.data.get("action")
        dmg_val, src_type = int(dmg_ctx.damage), str(dmg_ctx.source_type or "")
        is_primary = src_type in ("skill", "aoe", "unbreakable", "pursuit")
        if is_primary:
            self.post_event("unfade_actor", {"char": dmg_ctx.target})
        if is_primary and act is not None and act.extra.get("_is_kuaidao_anim") and not act.extra.get("_kuaidao_finish_done"):
            act.extra["_kuaidao_finish_done"] = True
            self._trigger_anim_sync("kuaidao_finish", {"attacker": dmg_ctx.attacker, "target": dmg_ctx.target, "damage": dmg_val})
        elif is_primary:
            kb = float(act.extra.get("_anim_hit_knockback", 36.0)) if act else 36.0
            self._trigger_anim_sync("hit_impact", {"attacker": dmg_ctx.attacker, "target": dmg_ctx.target, "damage": dmg_val, "source_type": src_type, "knockback": kb})
        else:
            self.post_event("float_damage", {"target": dmg_ctx.target, "damage": dmg_val, "source_type": src_type})

    def _on_evt_char_death(self, ctx: Any) -> None:
        if ctx.data.get("character") is not None:
            self.post_event("char_retire", {"char": ctx.data["character"]})

    def _on_evt_reset_in_place(self, ctx: Any) -> None:
        self._clashing_pair = None
        self.post_event("pose_reset_in_place", None)

    def _on_evt_turn_end(self, ctx: Any) -> None:
        self._clashing_pair = None
        self.post_event("snap_home", None)

    def _on_evt_speech(self, ctx: Any) -> None:
        speaker, text = ctx.data.get("speaker"), str(ctx.data.get("text", "")).strip()
        if speaker is not None and text:
            self._last_explicit_speech = (id(speaker), text, time.monotonic())
            self.post_event("speech", {"char": speaker, "text": text})

    # ---- 2D 舞台状态、帧更新与绘制 ----
    def _init_arena_actors(self, roster: List[Character]) -> None:
        self._arena_actors.clear()
        self._arena_hitboxes = []
        for c in roster:
            self._arena_actors[id(c)] = {
                "char": c, "home_x": 200.0, "home_y": 300.0, "cur_x": 200.0, "cur_y": 300.0,
                "ground_y": 300.0, "pose": "idle" if c.alive else "retire", "frame_idx": 0, "opacity": 1.0,
                "face_right": (not getattr(c, "is_neutral", False) and c.team == "P1"),
                "z_order": 0, "shake_amp": 0.0, "speech_text": "", "speech_until": 0.0,
            }
        self._recompute_arena_layout(snap=True)
        if hasattr(self, "arena_canvas") and self.arena_canvas.winfo_exists():
            self.arena_canvas.bind("<Button-1>", self._on_arena_left_click)
            self.arena_canvas.bind("<Button-3>", self._on_arena_right_click)
            if sys.platform == "darwin":
                self.arena_canvas.bind("<Button-2>", self._on_arena_right_click)

    def _on_arena_resize(self) -> None:
        self._recompute_arena_layout(snap=(self._active_anim is None))
        self._draw_arena()

    def _recompute_arena_layout(self, snap: bool = False) -> None:
        if not hasattr(self, "arena_canvas") or not self.arena_canvas.winfo_exists():
            return
        cw, ch = max(640, self.arena_canvas.winfo_width()), max(320, self.arena_canvas.winfo_height())
        ground_y = ch * 0.72
        p1_list = [s for s in self._arena_actors.values() if not getattr(s["char"], "is_neutral", False) and s["char"].team == "P1"]
        p2_list = [s for s in self._arena_actors.values() if not getattr(s["char"], "is_neutral", False) and s["char"].team != "P1"]
        neu_list = [s for s in self._arena_actors.values() if getattr(s["char"], "is_neutral", False)]

        def _place_side(states: List[Dict[str, Any]], is_left: bool) -> None:
            n = len(states)
            for i, st in enumerate(states):
                if n == 1:
                    hx, hy = cw * (0.22 if is_left else 0.78), ground_y
                else:
                    col, row = i % 2, i // 2
                    xf = 0.26 - col * 0.11 - row * 0.03
                    hx = cw * max(0.09, min(0.91, xf if is_left else 1.0 - xf))
                    hy = max(ch * 0.50, min(ch * 0.77, ground_y + (i - (n - 1) / 2.0) * min(38.0, ch * 0.09)))
                was_home = abs(st["cur_x"] - st["home_x"]) < 2.0 and abs(st["cur_y"] - st["home_y"]) < 2.0
                st["home_x"], st["home_y"] = hx, hy
                if snap or was_home:
                    st["cur_x"], st["cur_y"], st["ground_y"] = hx, hy, hy
                    st["face_right"] = is_left

        _place_side(p1_list, True)
        _place_side(p2_list, False)

        if neu_list:
            nn = len(neu_list)
            for i, st in enumerate(neu_list):
                if not p1_list and not p2_list:
                    xf = 0.24 if (nn == 2 and i == 0) else (0.76 if (nn == 2 and i == 1) else (0.18 + 0.64 * (i / max(1, nn - 1))))
                    hx = cw * xf
                    hy = ground_y if nn <= 2 else max(ch * 0.52, min(ch * 0.76, ground_y + (i - (nn - 1) / 2.0) * 26.0))
                else:
                    hx = cw * (0.50 if nn == 1 else (0.43 + 0.14 * (i / max(1, nn - 1))))
                    hy = max(ch * 0.48, ground_y - ch * 0.12 + (i % 2) * 28.0)
                was_home = abs(st["cur_x"] - st["home_x"]) < 2.0 and abs(st["cur_y"] - st["home_y"]) < 2.0
                st["home_x"], st["home_y"] = hx, hy
                if snap or was_home:
                    st["cur_x"], st["cur_y"], st["ground_y"] = hx, hy, hy
                    st["face_right"] = (hx <= cw * 0.5)

    def _start_arena_ticker(self) -> None:
        if self._arena_tick_scheduled:
            return
        self._arena_tick_scheduled = True
        self._arena_last_tick = time.monotonic()
        self.root.after(16, self._tick_arena)

    def _tick_arena(self) -> None:
        if not hasattr(self, "arena_canvas") or not self.arena_canvas.winfo_exists():
            self._arena_tick_scheduled = False
            return
        now = time.monotonic()
        dt = min(0.06, max(0.001, now - self._arena_last_tick))
        self._arena_last_tick = now
        if not self._paused:
            self._step_active_anim(dt)
            self._arena_fx = [fx for fx in self._arena_fx if not fx.__setitem__("elapsed", fx["elapsed"] + dt) and fx["elapsed"] < fx["duration"]]
            self._arena_shake_amp = 0.0 if self._arena_shake_amp < 0.4 else self._arena_shake_amp * 0.82
            for st in self._arena_actors.values():
                if st["shake_amp"] > 0:
                    st["shake_amp"] = 0.0 if st["shake_amp"] < 0.4 else st["shake_amp"] * 0.84
                if st["speech_text"] and now > st["speech_until"]:
                    st["speech_text"] = ""
        self._draw_arena()
        self.root.after(16, self._tick_arena)

    def _begin_arena_anim(self, data: Dict[str, Any]) -> None:
        kind = data["kind"]
        cw, ch = max(640, self.arena_canvas.winfo_width()), max(320, self.arena_canvas.winfo_height())

        if kind == "focus_fade":
            focus_ids = set(data.get("focus_ids") or ())
            self._focus_actor_ids = focus_ids
            faders = [(st, float(st.get("opacity", 1.0)), 1.0 if (not focus_ids or cid in focus_ids) else 0.30)
                      for cid, st in self._arena_actors.items() if abs(st.get("opacity", 1.0) - (1.0 if (not focus_ids or cid in focus_ids) else 0.30)) > 0.02]
            if not faders:
                self._anim_event.set()
                return
            self._active_anim = {"kind": "focus_fade", "elapsed": 0.0, "duration": 0.14, "faders": faders}

        elif kind == "clash_approach":
            s1, s2 = self._arena_actors.get(id(data["c1"])), self._arena_actors.get(id(data["c2"]))
            if not s1 or not s2:
                self._anim_event.set()
                return
            mid_x, mid_y, gap = (s1["home_x"] + s2["home_x"]) / 2.0, (s1["home_y"] + s2["home_y"]) / 2.0, min(155.0, max(95.0, cw * 0.13))
            lf = s1["home_x"] <= s2["home_x"]
            tx1, tx2 = mid_x - (gap / 2.0 if lf else -gap / 2.0), mid_x + (gap / 2.0 if lf else -gap / 2.0)
            s1["face_right"], s2["face_right"], s1["pose"], s2["pose"], s1["frame_idx"], s2["frame_idx"] = (tx1 <= tx2), (tx2 < tx1), "move", "move", 0, 0
            self._active_anim = {"kind": "clash_approach", "elapsed": 0.0, "duration": 0.38,
                                 "movers": [(s1, s1["cur_x"], s1["cur_y"], tx1, mid_y), (s2, s2["cur_x"], s2["cur_y"], tx2, mid_y)]}

        elif kind == "unopposed_approach":
            sa, st = self._arena_actors.get(id(data["actor"])), self._arena_actors.get(id(data["target"]))
            if not sa or not st:
                self._anim_event.set()
                return
            sa["face_right"] = sa["home_x"] <= st["cur_x"]
            tx = st["cur_x"] - (1.0 if sa["face_right"] else -1.0) * min(125.0, cw * 0.11)
            sa["pose"], sa["frame_idx"], sa["z_order"] = "move", 0, 10
            self._active_anim = {"kind": "unopposed_approach", "elapsed": 0.0, "duration": 0.34, "movers": [(sa, sa["cur_x"], sa["cur_y"], tx, st["cur_y"])]}

        elif kind == "aoe_approach":
            sa = self._arena_actors.get(id(data["actor"]))
            if not sa:
                self._anim_event.set()
                return
            tx = sa["home_x"] + (1.0 if sa["face_right"] else -1.0) * min(130.0, cw * 0.11)
            sa["pose"], sa["frame_idx"], sa["z_order"] = "move", 0, 10
            self._active_anim = {"kind": "aoe_approach", "elapsed": 0.0, "duration": 0.32, "movers": [(sa, sa["cur_x"], sa["cur_y"], tx, ch * 0.72)]}

        elif kind == "clash_exchange":
            s1, s2 = self._arena_actors.get(id(data["c1"])), self._arena_actors.get(id(data["c2"]))
            if not s1 or not s2:
                self._anim_event.set()
                return
            st1, st2 = self._get_clash_action_steps(s1["char"], data.get("sk1")), self._get_clash_action_steps(s2["char"], data.get("sk2"))
            self._active_anim = {"kind": "clash_exchange", "elapsed": 0.0, "duration": max(0.15, sum(d for _, _, d in st1), sum(d for _, _, d in st2)),
                                 "s1": s1, "s2": s2, "steps1": st1, "steps2": st2}

        elif kind == "clash_tie":
            s1, s2 = self._arena_actors.get(id(data["c1"])), self._arena_actors.get(id(data["c2"]))
            if not s1 or not s2:
                self._anim_event.set()
                return
            self._arena_fx.append({"kind": "clash_spark", "x": (s1["cur_x"] + s2["cur_x"]) / 2.0, "y": (s1["cur_y"] + s2["cur_y"]) / 2.0 - 75.0, "elapsed": 0.0, "duration": 0.28, "color": ACCENT_GOLD})
            self._active_anim = {"kind": "clash_tie", "elapsed": 0.0, "duration": 0.22, "s1": s1, "s2": s2, "x1": s1["cur_x"], "x2": s2["cur_x"]}

        elif kind == "skill_anim_seq":
            sa, st = self._arena_actors.get(id(data["attacker"])), self._arena_actors.get(id(data["target"])) if data.get("target") else None
            steps = list(data.get("steps") or [])
            if not sa or not steps:
                self._anim_event.set()
                return
            if st is not None and st is not sa:
                sa["face_right"], st["z_order"] = sa["cur_x"] <= st["cur_x"], 5
            sa["z_order"] = 22
            tl, acc = [], 0.0
            for s in steps:
                d = max(0.04, float(s.get("dur", 0.18)))
                tl.append((acc, acc + d, s))
                acc += d
            self._active_anim = {
                "kind": "skill_anim_seq", "elapsed": 0.0, "duration": max(0.05, acc), "sa": sa, "st": st,
                "timeline": tl, "active_idx": -1, "sa_base_x": sa["cur_x"], "sa_base_y": sa["cur_y"],
                "sa_base_ground": float(sa.get("ground_y", sa["cur_y"])),
                "lunge_sx": sa["cur_x"], "lunge_tx": sa["cur_x"], "step_s": 0.0, "step_e": 0.1,
                "kb_sx": st["cur_x"] if st else 0.0, "kb_tx": st["cur_x"] if st else 0.0, "kb_active": False, "kb_s": 0.0, "kb_e": 0.1,
            }

        elif kind == "hit_impact":
            st = self._arena_actors.get(id(data["target"]))
            sa = self._arena_actors.get(id(data["attacker"])) if data.get("attacker") else None
            dmg, kb = int(data.get("damage", 0)), float(data.get("knockback", 36.0))
            if st is None:
                self._anim_event.set()
                return
            st["pose"], st["frame_idx"], st["shake_amp"] = ("dmg" if st["char"].alive else "retire"), 0, (18.0 if kb >= 80 else 14.0)
            self._arena_shake_amp = 10.0 if kb >= 80 else 6.0
            sign = 1.0 if (sa and st["cur_x"] >= sa["cur_x"]) or not st["face_right"] else -1.0
            kb_x = max(65.0, min(cw - 65.0, st["cur_x"] + sign * kb))
            self._spawn_damage_popup(st, dmg, data.get("source_type", "skill"))
            self._arena_fx.append({"kind": ("kuaidao_burst" if kb >= 80 else "slash_hit"), "x": st["cur_x"], "y": st["cur_y"] - 70, "elapsed": 0.0, "duration": 0.30, "color": ACCENT_RED})
            self._active_anim = {"kind": "hit_impact", "elapsed": 0.0, "duration": (0.36 if kb >= 80 else 0.28), "st": st, "sx": st["cur_x"], "tx": kb_x}

        elif kind == "kuaidao_windup":
            sa, st = self._arena_actors.get(id(data["attacker"])), self._arena_actors.get(id(data["target"]))
            if not sa or not st:
                self._anim_event.set()
                return
            sa["face_right"], sa["z_order"], st["z_order"] = sa["cur_x"] <= st["cur_x"], 25, 5
            sign = 1.0 if sa["face_right"] else -1.0
            far_x1 = max(85.0, min(cw - 85.0, max(cw * 0.81, st["cur_x"] + cw * 0.16) if sign > 0 else min(cw * 0.19, st["cur_x"] - cw * 0.16)))
            st["pose"], st["frame_idx"], st["shake_amp"], self._arena_shake_amp = "dmg", 0, 16.0, 8.0
            self._arena_fx.append({"kind": "clash_spark", "x": (sa["cur_x"] + st["cur_x"]) / 2.0, "y": st["cur_y"] - 70, "elapsed": 0.0, "duration": 0.30, "color": ACCENT_GOLD})
            self._active_anim = {"kind": "kuaidao_windup", "elapsed": 0.0, "duration": 1.12, "phase": 1, "sa": sa, "st": st, "sign": sign,
                                 "sa_start_x": sa["cur_x"], "sa_start_y": sa["cur_y"],
                                 "ground_y": float(st.get("ground_y", st["cur_y"])),
                                 "st_start_x": st["cur_x"], "far_x1": far_x1}

        elif kind == "kuaidao_finish":
            sa = self._arena_actors.get(id(data["attacker"])) if data.get("attacker") else None
            st, dmg = self._arena_actors.get(id(data["target"])), int(data.get("damage", 0))
            if st is None:
                self._anim_event.set()
                return
            sign = 1.0 if (sa and st["cur_x"] >= sa["cur_x"]) or not st["face_right"] else -1.0
            far_x2 = max(65.0, min(cw - 65.0, st["cur_x"] + sign * cw * 0.12))
            st["pose"], st["frame_idx"], st["shake_amp"], self._arena_shake_amp = ("dmg" if st["char"].alive else "retire"), 0, 22.0, 13.0
            self._spawn_damage_popup(st, dmg, "kuaidao")
            self._arena_fx.append({"kind": "kuaidao_burst", "x": st["cur_x"], "y": st["cur_y"] - 75, "elapsed": 0.0, "duration": 0.38, "color": ACCENT_GOLD})
            self._active_anim = {"kind": "kuaidao_finish", "elapsed": 0.0, "duration": 0.44, "st": st, "sx": st["cur_x"], "tx": far_x2}
        else:
            self._anim_event.set()

    def _step_active_anim(self, dt: float) -> None:
        anim = self._active_anim
        if anim is None:
            return
        anim["elapsed"] += dt
        t, dur, kind = anim["elapsed"], max(0.01, anim["duration"]), anim["kind"]

        if kind == "focus_fade":
            p = min(1.0, t / dur)
            for st, s_op, t_op in anim["faders"]:
                cur = s_op + (t_op - s_op) * p
                st["opacity"] = t_op if (abs(cur - t_op) < 0.08 or t >= dur) else (0.30 if cur < 0.50 else (0.65 if cur < 0.85 else 1.0))
            if t >= dur:
                for st, _, t_op in anim["faders"]:
                    st["opacity"] = t_op
                self._active_anim = None
                self._anim_event.set()

        elif kind in ("clash_approach", "unopposed_approach", "aoe_approach"):
            k = _ease_out_cubic(t / dur)
            for st, sx, sy, tx, ty in anim["movers"]:
                st["cur_x"], st["cur_y"] = sx + (tx - sx) * k, sy + (ty - sy) * k
                st["ground_y"] = st["cur_y"]
            if t >= dur:
                for st, _, _, tx, ty in anim["movers"]:
                    st["cur_x"], st["cur_y"], st["ground_y"], st["frame_idx"] = tx, ty, ty, 0
                    st["pose"] = "retire" if not st["char"].alive else ("clash" if kind == "clash_approach" else "idle")
                if kind == "clash_approach" and len(anim["movers"]) == 2:
                    self._clashing_pair = (anim["movers"][0][0], anim["movers"][1][0])
                self._active_anim = None
                self._anim_event.set()

        elif kind == "clash_exchange":
            def _pick(steps: List[Tuple[str, int, float]], cur_t: float) -> Tuple[str, int]:
                acc = 0.0
                for pn, fi, sd in steps:
                    acc += sd
                    if cur_t <= acc:
                        return pn, fi
                return steps[-1][0], steps[-1][1]
            s1, s2 = anim["s1"], anim["s2"]
            s1["pose"], s1["frame_idx"] = _pick(anim["steps1"], t)
            s2["pose"], s2["frame_idx"] = _pick(anim["steps2"], t)
            if t >= dur:
                s1["pose"], s2["pose"] = ("clash" if s1["char"].alive else "retire"), ("clash" if s2["char"].alive else "retire")
                s1["frame_idx"], s2["frame_idx"] = 0, 0
                self._active_anim = None
                self._anim_event.set()

        elif kind == "clash_tie":
            rec = math.sin(min(1.0, t / dur) * math.pi) * 24.0
            s1, s2, d1 = anim["s1"], anim["s2"], (-1.0 if anim["x1"] <= anim["x2"] else 1.0)
            s1["cur_x"], s2["cur_x"] = anim["x1"] + d1 * rec, anim["x2"] - d1 * rec
            if t >= dur:
                s1["cur_x"], s2["cur_x"] = anim["x1"], anim["x2"]
                self._active_anim = None
                self._anim_event.set()

        elif kind == "skill_anim_seq":
            sa, st = anim["sa"], anim["st"]
            cw, ch = max(640, self.arena_canvas.winfo_width()), max(320, self.arena_canvas.winfo_height())
            sign = 1.0 if sa["face_right"] else -1.0
            cur_idx, (s_start, s_end, s_info) = len(anim["timeline"]) - 1, anim["timeline"][-1]
            for idx, (a, b, info) in enumerate(anim["timeline"]):
                if t <= b:
                    cur_idx, s_start, s_end, s_info = idx, a, b, info
                    break
            if cur_idx > anim["active_idx"]:
                anim["active_idx"] = cur_idx
                sa["pose"], sa["frame_idx"] = s_info["pose"], s_info["frame_idx"]
                pos, y_off = s_info.get("pos", "self"), float(s_info.get("y_offset", 0.0))
                tgt_x, tgt_y, ground_plane = anim["sa_base_x"], anim["sa_base_y"], anim["sa_base_ground"]
                if pos == "home":
                    tgt_x, tgt_y, ground_plane = sa["home_x"], sa["home_y"], sa["home_y"]
                elif pos in ("mid", "mid_top") and st is not None:
                    tgt_x = (anim["sa_base_x"] + st["cur_x"]) / 2.0
                    ground_plane = min(anim["sa_base_ground"], float(st.get("ground_y", st["cur_y"])))
                    tgt_y = (max(95.0, ground_plane - ch * 0.23) + y_off) if pos == "mid_top" else (ground_plane + y_off)
                elif pos in ("enemy", "target") and st is not None and st is not sa:
                    tgt_x = max(75.0, min(cw - 75.0, st["cur_x"] - sign * 28.0))
                    ground_plane = float(st.get("ground_y", st["cur_y"]))
                    tgt_y = st["cur_y"] + y_off
                else:
                    tgt_y = ground_plane + y_off

                if pos in ("mid", "mid_top", "enemy", "target"):
                    self._arena_fx.append({"kind": "dash_line", "x0": sa["cur_x"], "y0": sa["cur_y"] - 50, "x1": tgt_x, "y1": tgt_y - 50, "elapsed": 0.0, "duration": 0.26, "color": ACCENT_GOLD})
                sa["cur_x"], sa["cur_y"], sa["ground_y"] = tgt_x, tgt_y, ground_plane
                anim["lunge_sx"], anim["lunge_tx"] = tgt_x, tgt_x + sign * float(s_info.get("lunge", 0.0))
                anim["step_s"], anim["step_e"] = s_start, s_end
                kb_dist = float(s_info.get("knockback", 0.0))
                if kb_dist > 0 and st is not None and st is not sa:
                    st["pose"], st["frame_idx"], st["shake_amp"], self._arena_shake_amp = "dmg", 0, 15.0, 7.0
                    anim["kb_sx"], anim["kb_tx"] = st["cur_x"], max(75.0, min(cw - 75.0, st["cur_x"] + sign * kb_dist))
                    anim["kb_s"], anim["kb_e"], anim["kb_active"] = s_start, s_end, True
                else:
                    anim["kb_active"] = False
                if s_info.get("fx"):
                    fxt = st if (st is not None and st is not sa) else sa
                    fxk = "kuaidao_burst" if s_info["fx"] == "burst" else ("clash_spark" if s_info["fx"] == "spark" else "slash_hit")
                    self._arena_fx.append({"kind": fxk, "x": fxt["cur_x"], "y": fxt["cur_y"] - 72, "elapsed": 0.0, "duration": 0.28, "color": ACCENT_GOLD})

            sub_p = _ease_out_cubic((t - anim["step_s"]) / max(0.01, anim["step_e"] - anim["step_s"]))
            sa["cur_x"] = anim["lunge_sx"] + (anim["lunge_tx"] - anim["lunge_sx"]) * sub_p
            if anim["kb_active"] and st is not None:
                kb_p = _ease_out_cubic((t - anim["kb_s"]) / max(0.01, anim["kb_e"] - anim["kb_s"]))
                st["cur_x"] = anim["kb_sx"] + (anim["kb_tx"] - anim["kb_sx"]) * kb_p
            if t >= dur:
                if anim["kb_active"] and st is not None:
                    st["cur_x"] = anim["kb_tx"]
                self._active_anim = None
                self._anim_event.set()

        elif kind in ("hit_impact", "kuaidao_finish"):
            k, st = _ease_out_cubic(t / dur), anim["st"]
            st["cur_x"] = anim["sx"] + (anim["tx"] - anim["sx"]) * k
            if t >= dur:
                st["cur_x"] = anim["tx"]
                if not st["char"].alive:
                    st["pose"] = "retire"
                self._active_anim = None
                self._anim_event.set()

        elif kind == "kuaidao_windup":
            sa, st, sign = anim["sa"], anim["st"], anim["sign"]
            cw, ch = max(640, self.arena_canvas.winfo_width()), max(320, self.arena_canvas.winfo_height())
            if t < 0.34:
                st["cur_x"] = anim["st_start_x"] + (anim["far_x1"] - anim["st_start_x"]) * _ease_out_cubic(t / 0.34)
            elif t < 0.74:
                st["cur_x"] = anim["far_x1"]
                if anim["phase"] < 2:
                    anim["phase"] = 2
                    sa["pose"], sa["frame_idx"] = "skill5_mid", 0
                    mx, gy = (anim["sa_start_x"] + anim["far_x1"]) / 2.0, anim["ground_y"]
                    uy = max(95.0, min(anim["sa_start_y"], st["cur_y"]) - ch * 0.23)
                    self._arena_fx.append({"kind": "dash_line", "x0": sa["cur_x"], "y0": sa["cur_y"] - 60, "x1": mx, "y1": uy - 35, "elapsed": 0.0, "duration": 0.32, "color": ACCENT_GOLD})
                    sa["cur_x"], sa["cur_y"], sa["ground_y"] = mx, uy, gy
            else:
                if anim["phase"] < 3:
                    anim["phase"] = 3
                    sa["pose"], sa["frame_idx"] = "skill5_finisher", 0
                    tx, ty = max(75.0, min(cw - 75.0, st["cur_x"] - sign * 28.0)), st["cur_y"]
                    self._arena_fx.append({"kind": "dash_line", "x0": sa["cur_x"], "y0": sa["cur_y"] - 40, "x1": tx, "y1": ty - 55, "elapsed": 0.0, "duration": 0.30, "color": ACCENT_RED})
                    self._arena_fx.append({"kind": "kuaidao_burst", "x": st["cur_x"], "y": st["cur_y"] - 70, "elapsed": 0.0, "duration": 0.34, "color": ACCENT_RED})
                    sa["cur_x"], sa["cur_y"], sa["ground_y"] = tx, ty, ty
            if t >= dur:
                self._active_anim = None
                self._anim_event.set()

    def _spawn_damage_popup(self, st: Dict[str, Any], dmg: int, source_type: str) -> None:
        col = ACCENT_GOLD if source_type == "kuaidao" else (ACCENT_PURPLE if source_type.startswith("dot") else ACCENT_RED)
        self._arena_fx.append({
            "kind": "float_text", "text": f"{'暴击重创 ' if source_type == 'kuaidao' else ''}-{dmg}",
            "x": st["cur_x"] + (14 if not st["face_right"] else -14), "y": st["cur_y"] - 140,
            "elapsed": 0.0, "duration": 0.95, "color": col, "big": source_type == "kuaidao",
        })

    def _draw_arena(self) -> None:
        if not hasattr(self, "arena_canvas") or not self.arena_canvas.winfo_exists():
            return
        cv = self.arena_canvas
        cw, ch = max(640, cv.winfo_width()), max(320, cv.winfo_height())
        cv.delete("all")
        self._arena_hitboxes = []

        ox = (math.sin(time.monotonic() * 68.0) * self._arena_shake_amp) if (self._arena_shake_amp > 0.4 and not self._paused) else 0.0
        oy = (math.cos(time.monotonic() * 52.0) * self._arena_shake_amp * 0.45) if (self._arena_shake_amp > 0.4 and not self._paused) else 0.0
        ground_y = ch * 0.72 + oy
        cv.create_rectangle(0, 0, cw, ground_y, fill="#0D1019", outline="")
        cv.create_rectangle(0, 0, cw, ch * 0.34, fill="#090B12", outline="")
        cv.create_rectangle(0, ground_y, cw, ch, fill="#121622", outline="")
        cv.create_line(0, ground_y, cw, ground_y, fill="#2E3650", width=2)
        cx_mid = cw * 0.5 + ox
        for i in range(-5, 6):
            cv.create_line(cx_mid + i * (cw * 0.08), ground_y, cx_mid + i * (cw * 0.16), ch, fill="#1C2233", width=1)

        base_h = max(130, min(205, int(ch * 0.40)))
        active_char = self._pending_action_ctx["char"] if self._pending_action_ctx else None
        is_tgt_pick = self._pending_action_ctx is not None and self._dock_substep == "targets"
        cur_sels = list(getattr(self.engine, "current_turn_selections", ())) if (self.engine and self._selection_phase_active) else []

        ordered = sorted(self._arena_actors.values(), key=lambda s: (s["z_order"], 1 if s.get("opacity", 1.0) >= 0.85 else 0, s["home_y"]))
        now = time.monotonic()
        pulse = 0.5 + 0.5 * math.sin(now * 6.0)

        for st in ordered:
            c: Character = st["char"]
            pose = st["pose"] if c.alive else "retire"
            alpha = float(st.get("opacity", 1.0))
            is_faded = alpha < 0.85
            sx = (math.sin(now * 85.0) * st["shake_amp"]) if (st["shake_amp"] > 0.4 and not self._paused) else 0.0
            dx, dy = st["cur_x"] + ox + sx, st["cur_y"] + oy
            team_col = _char_team_color(c)
            is_pick = (active_char is c and self._dock_substep == "await_char_click")
            is_tcand = (is_tgt_pick and c in self._current_target_candidates)

            ground_shadow_y = max(dy, float(st.get("ground_y", dy)) + oy)
            altitude = max(0.0, ground_shadow_y - dy)
            shadow_scale = 1.0 - 0.62 * min(1.0, altitude / max(90.0, ch * 0.30))
            srx, sry = 52.0 * shadow_scale, 12.0 * shadow_scale
            if not is_faded:
                cv.create_oval(dx - srx, ground_shadow_y - sry, dx + srx, ground_shadow_y + sry,
                               fill="#080A11" if altitude > 4.0 else "#07080D", outline="")
            if is_pick:
                rw = 58 + pulse * 8
                cv.create_oval(dx - rw, dy - 16, dx + rw, dy + 16, outline=ACCENT_GOLD, width=3)
            elif is_tcand:
                rw = 56 + pulse * 6
                cv.create_oval(dx - rw, dy - 15, dx + rw, dy + 15, outline=ACCENT_RED, width=3)

            res = self.sprite_mgr.get_pose_photo(
                c, pose, face_right=bool(st["face_right"]), base_height=base_h,
                dimmed=(not c.alive), frame_idx=int(st.get("frame_idx", 0)), alpha_scale=alpha,
            )
            if res is not None:
                photo, pw, ph = res
                cv.create_image(dx, dy, image=photo, anchor=(tk.CENTER if pose == "skill5_mid" else tk.S))
                setattr(cv, f"_spr_{id(c)}", photo)
                head_y = dy - (ph * 0.5 if pose == "skill5_mid" else ph)
                bx0, bx1 = dx - pw * 0.5, dx + pw * 0.5
            else:
                pw, ph = 90, int(base_h * 0.72)
                cv.create_rectangle(dx - pw / 2, dy - ph, dx + pw / 2, dy,
                                    fill="#131621" if is_faded else (BG_CARD if c.alive else BG_CARD_DEAD),
                                    outline="#242938" if is_faded else (team_col if c.alive else BORDER_COLOR), width=2)
                cv.create_text(dx, dy - ph / 2, text=c.name, fill="#555C70" if is_faded else FG_TEXT, font=(FONT_NAME, 10, "bold"))
                head_y, bx0, bx1 = dy - ph, dx - pw / 2, dx + pw / 2

            if is_pick:
                cv.create_rectangle(dx - 54, head_y - 30, dx + 54, head_y - 8, fill="#2A2312", outline=ACCENT_GOLD, width=1)
                cv.create_text(dx, head_y - 19, text="▼ 点击选技", fill=ACCENT_GOLD, font=(FONT_NAME, 9, "bold"))
            elif is_tcand:
                cv.create_rectangle(dx - 52, head_y - 30, dx + 52, head_y - 8, fill="#30151A", outline=ACCENT_RED, width=1)
                cv.create_text(dx, head_y - 19, text="🎯 点击指定", fill=ACCENT_RED, font=(FONT_NAME, 9, "bold"))

            if st["speech_text"] and now <= st["speech_until"]:
                self._draw_speech_text(cv, dx, head_y - (36 if (is_pick or is_tcand) else 12), st["speech_text"], cw)

            hx, hy = st["home_x"] + ox, st["home_y"] + oy + 14
            spd = self.engine.get_speed(c) if (self.engine and c.alive) else "-"
            slot_txt = f" 槽:{c.action_slots}" if (c.alive and getattr(c, "action_slots", 1) > 1) else ""
            cv.create_text(hx - 74, hy, text=c.name if c.alive else f"{c.name}[阵亡]",
                           fill="#474E63" if is_faded else (team_col if c.alive else FG_MUTED), font=(FONT_NAME, 10, "bold"), anchor="w")
            if c.alive:
                cv.create_rectangle(hx + 24, hy - 9, hx + 74, hy + 9, fill="#171A24" if is_faded else "#2C2716", outline="#2C3244" if is_faded else ACCENT_GOLD, width=1)
                cv.create_text(hx + 49, hy, text=f"速:{spd}{slot_txt}", fill="#555C70" if is_faded else ACCENT_GOLD, font=(FONT_NAME, 8, "bold"))

            by = hy + 14
            hp_r = max(0.0, min(1.0, c.hp / max(1, c.max_hp)))
            cv.create_rectangle(hx - 74, by, hx + 74, by + 12, fill="#12141C", outline="#242938" if is_faded else BORDER_COLOR, width=1)
            if hp_r > 0:
                bcol = "#2A453B" if is_faded else (ACCENT_GREEN if hp_r > 0.45 else (ACCENT_GOLD if hp_r > 0.2 else ACCENT_RED))
                cv.create_rectangle(hx - 73, by + 1, hx - 73 + 146 * hp_r, by + 11, fill=bcol, outline="")
            cv.create_text(hx, by + 6, text=f"{c.hp}/{c.max_hp}", fill="#6B7285" if is_faded else "#FFF", font=("Consolas", 8, "bold"))

            st_items = list(c.statuses.items())[:4]
            if st_items:
                cv.create_text(hx, by + 22, text=" ".join(f"{k}:{v.stacks}" for k, v in st_items), fill="#6A6245" if is_faded else ACCENT_GOLD, font=(FONT_NAME, 8, "bold"))
            c_acts = [a for a in cur_sels if a.actor is c and a.skill is not None]
            for a_i, act in enumerate(c_acts[:2]):
                s_idx = act.extra.get("_slot_idx", 0)
                s_tag = f"[{s_idx + 1}]" if (getattr(c, "action_slots", 1) > 1 or s_idx > 0) else ""
                cv.create_text(hx, by + (36 if st_items else 22) + a_i * 13,
                               text=f"已选{s_tag}: {act.skill.name} → {','.join(t.name for t in act.targets) or '-'}",
                               fill="#3F557D" if is_faded else ACCENT_BLUE, font=(FONT_NAME, 8, "bold"))
            self._arena_hitboxes.append((c, min(bx0, hx - 76), max(0.0, head_y - 25), max(bx1, hx + 76), by + 48))

        for fx in self._arena_fx:
            p = min(1.0, fx["elapsed"] / max(0.01, fx["duration"]))
            fk = fx["kind"]
            if fk == "float_text":
                fy, fs = fx["y"] - 42.0 * p, (18 if fx.get("big") else 14)
                cv.create_text(fx["x"] + 1, fy + 1, text=fx["text"], fill="#000", font=(FONT_NAME, fs, "bold"))
                cv.create_text(fx["x"], fy, text=fx["text"], fill=fx["color"], font=(FONT_NAME, fs, "bold"))
            elif fk in ("slash_hit", "clash_spark", "kuaidao_burst"):
                r, x0, y0, wl = ((18.0 + 48.0 * p) if fk != "kuaidao_burst" else (24.0 + 78.0 * p)), fx["x"], fx["y"], max(1, int(4 * (1 - p)))
                cv.create_oval(x0 - r, y0 - r * 0.55, x0 + r, y0 + r * 0.55, outline=fx["color"], width=wl)
                cv.create_line(x0 - r * 1.1, y0 - r * 0.6, x0 + r * 1.1, y0 + r * 0.6, fill=fx["color"], width=max(1, int(5 * (1 - p))))
                if fk == "kuaidao_burst":
                    cv.create_line(x0 - r * 1.1, y0 + r * 0.6, x0 + r * 1.1, y0 - r * 0.6, fill="#FFF", width=wl)
            elif fk == "dash_line":
                cv.create_line(fx["x0"], fx["y0"], fx["x1"], fx["y1"], fill=fx["color"], width=max(1, int(4 * (1 - p))), dash=(6, 4))

    def _draw_speech_text(self, cv: tk.Canvas, cx: float, bottom_y: float, text: str, cw: float) -> None:
        lines, line = [], ""
        for ch in text:
            line += ch
            if len(line) >= 18:
                lines.append(line)
                line = ""
        if line:
            lines.append(line)
        lines = lines[:3]
        disp = "\n".join(lines)
        est_w, est_h = max(80.0, min(280.0, max(len(l) for l in lines) * 13.0)), len(lines) * 18.0
        bx, by = max(est_w / 2 + 12, min(cw - est_w / 2 - 12, cx)), max(est_h / 2 + 10, bottom_y - est_h / 2)
        for dx_o, dy_o in ((-1, 0), (1, 0), (0, -1), (0, 1), (1, 1)):
            cv.create_text(bx + dx_o, by + dy_o, text=disp, fill="#000000", font=(FONT_NAME, 10, "bold"), justify=tk.CENTER)
        cv.create_text(bx, by, text=disp, fill="#FFF4D2", font=(FONT_NAME, 10, "bold"), justify=tk.CENTER)

    def _hit_test_arena(self, x: float, y: float) -> Optional[Character]:
        for char, x0, y0, x1, y1 in reversed(self._arena_hitboxes):
            if x0 <= x <= x1 and y0 <= y <= y1:
                return char
        return None

    def _on_arena_left_click(self, event: tk.Event) -> None:
        char = self._hit_test_arena(event.x, event.y)
        ctx = self._pending_action_ctx
        if char is None or ctx is None:
            return
        if self._dock_substep == "targets" and char in self._current_target_candidates and self._current_chosen_skill is not None:
            self._on_target_chosen(ctx["char"], self._current_chosen_skill, char, self._current_target_candidates)
        elif char is ctx["char"] and self._dock_substep in ("await_char_click", "targets", "interception", "clash_slot"):
            self._show_skill_cards()

    def _on_arena_right_click(self, event: tk.Event) -> str:
        char = self._hit_test_arena(event.x, event.y)
        if char is None:
            self._on_dock_right_click()
            return "break"
        undo_act = None
        if self.engine and self._can_undo_now:
            undo_act = next((a for a in reversed(getattr(self.engine, "current_turn_selections", ()))
                             if a.actor is char and a.extra.get("_is_manual") and a.skill is not None), None)
        self._open_character_inspect_menu(char, undo_act)
        return "break"

    def _infer_speaker_from_stack(self) -> Optional[Character]:
        if not self.engine:
            return None
        frame = None
        try:
            frame = sys._getframe(1)
            for _ in range(18):
                if frame is None:
                    break
                loc = frame.f_locals
                self_obj = loc.get("self")
                if isinstance(self_obj, (Passive, StatusEffect)) and isinstance(self_obj.owner, Character):
                    return self_obj.owner
                listener = loc.get("listener")
                l_owner = getattr(listener, "owner", None) if listener is not None else None
                if isinstance(l_owner, (Passive, StatusEffect)) and isinstance(l_owner.owner, Character):
                    return l_owner.owner
                if isinstance(l_owner, Character):
                    return l_owner
                for key in ("speaker", "self_action", "action", "actor", "char"):
                    val = loc.get(key)
                    if isinstance(val, Character):
                        return val
                    if isinstance(val, Action) and isinstance(val.actor, Character):
                        return val.actor
                dmg_ctx = loc.get("dmg_ctx") or loc.get("damage_context")
                if isinstance(dmg_ctx, DamageContext) and isinstance(dmg_ctx.attacker, Character):
                    return dmg_ctx.attacker
                if isinstance(self_obj, Character):
                    return self_obj
                frame = frame.f_back
        except Exception:
            pass
        finally:
            del frame
        return None

    def _emit_worker_log(self, msg: Any) -> None:
        self.post_event("log", {"msg": str(msg), "speaker_hint": self._infer_speaker_from_stack()})

    def _detect_speech_from_log(self, msg: str, speaker_hint: Optional[Character] = None) -> None:
        if not self.engine:
            return
        s = msg.strip()
        if not s or any(s.startswith(p) for p in _SYSTEM_LOG_PREFIXES) or "当前触发被动" in s or "硬币 " in s:
            return

        def _extract(nm: str) -> str:
            if not nm:
                return ""
            m = re.match(rf"^(?:\[[^\]]*\]\s*)?\[?{re.escape(nm)}\]?\s*[:：]\s*(.+)$", s)
            if m:
                return m.group(1).strip()
            if s.startswith(f"[{nm}]"):
                return s[len(nm) + 2:].strip()
            if nm in s:
                qm = re.search(r"[“「『\"]([^”」』\"]+)[”」』\"]", s)
                if qm:
                    return qm.group(1).strip()
            return ""

        now = time.monotonic()

        def _commit(ch: Character, speech: str) -> None:
            lid, ltxt, lts = self._last_explicit_speech
            if lid == id(ch) and ltxt == speech and (now - lts) < 0.6:
                return
            self._set_actor_speech(ch, speech)

        for c in self.engine.characters:
            sp = _extract(c.name)
            if sp:
                _commit(c, sp)
                return

        matches: List[Tuple[Character, str]] = []
        for c in self.engine.characters:
            oname = str(c.custom_state.get("_orig_name") or c.name) if isinstance(c.custom_state, dict) else c.name
            if oname and oname != c.name:
                sp = _extract(oname)
                if sp:
                    matches.append((c, sp))
        if not matches:
            return
        if speaker_hint is not None:
            for c, sp in matches:
                if c is speaker_hint:
                    _commit(c, sp)
                    return
        _commit(matches[0][0], matches[0][1])

    def _set_actor_speech(self, char: Character, text: str) -> None:
        st = self._arena_actors.get(id(char))
        if st is not None:
            st["speech_text"] = text.strip()
            st["speech_until"] = time.monotonic() + 3.2

    # ---- 线程同步、队列轮询与操控模式 ----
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

    def _apply_engine_mode(self, engine: CombatEngine, mode: str) -> None:
        if mode == "1":
            engine.manual_selector = self._gui_manual_selector
        elif mode == "2":
            engine.manual_selector = lambda eng, ch, slot, prev: (
                self._gui_manual_selector(eng, ch, slot, prev)
                if (not getattr(ch, "is_neutral", False) and ch.team == "P1")
                else eng._default_ai_select(ch, slot, prev)
            )
        else:
            engine.manual_selector = None

    def _update_mode_buttons(self) -> None:
        cur = self.mode_var.get()
        if hasattr(self, "battle_mode_lbl") and self.battle_mode_lbl.winfo_exists():
            fg = ACCENT_BLUE if cur == "2" else (ACCENT_GOLD if cur == "1" else ACCENT_PURPLE)
            self.battle_mode_lbl.config(text=f"操控模式: {MODE_LABELS.get(cur, cur)}", fg=FG_MUTED if self._battle_finished else fg)
        if hasattr(self, "settings_btn") and self.settings_btn.winfo_exists():
            self.settings_btn.config(state=tk.DISABLED if self._battle_finished else tk.NORMAL, fg=FG_MUTED if self._battle_finished else FG_TEXT)
        if hasattr(self, "takeover_btn") and self.takeover_btn.winfo_exists():
            if self._battle_finished:
                self.takeover_btn.config(state=tk.DISABLED, bg=BG_INPUT, fg=FG_MUTED, text="▶ 接管P1手动")
            elif cur == "3" or self._paused:
                self.takeover_btn.config(state=tk.NORMAL, bg=ACCENT_GREEN, fg="#111", text="▶ 接管P1手动" if cur == "3" else "▶ 继续并手动操作")
            else:
                self.takeover_btn.config(state=tk.DISABLED, bg=BG_INPUT, fg=FG_MUTED, text="▶ 接管P1手动")

    def _switch_runtime_mode(self, new_mode: str, auto_unpause: bool = False) -> None:
        if not self.engine or self._battle_finished:
            return
        old_mode = self.mode_var.get()
        self.mode_var.set(new_mode)
        self._apply_engine_mode(self.engine, new_mode)
        self._update_mode_buttons()
        if self._pending_action_ctx is not None:
            ch: Character = self._pending_action_ctx["char"]
            if (new_mode == "3") or (new_mode == "2" and (getattr(ch, "is_neutral", False) or ch.team != "P1")):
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
            self._append_log(f"[系统] 操控模式切换：{MODE_LABELS.get(new_mode, new_mode)}")
        if auto_unpause and self._paused:
            self._set_paused(False)
        if self._settings_dialog is None:
            self.root.focus_set()

    def _on_takeover_manual(self) -> None:
        if self.engine and not self._battle_finished:
            cur = self.mode_var.get()
            self._switch_runtime_mode("2" if cur == "3" else cur, auto_unpause=True)

    def _gui_manual_selector(self, engine: CombatEngine, char: Character, slot_idx: int, previous_selections: List[Action]) -> Action:
        self.check_abort()
        self.wait_if_paused()
        usable = [sk for sk in char.get_usable_skills(engine) if sk.is_aoe or sk.clash_aoe or engine.get_selectable_targets(char, sk, for_ai=False)]
        if not usable:
            self.post_event("log", f"[选技] {char.name} 无可用技能（本回合该槽位只能挨打）")
            return Action(actor=char, skill=None, targets=[], consume_from_hand=False)
        self._action_result, self._undo_requested, self._delegate_to_ai_requested, self._undo_target_action = None, False, False, None
        self._action_event.clear()
        self.post_event("request_action", {"char": char, "slot_idx": slot_idx, "usable": usable, "prev_actions": list(previous_selections)})
        self._action_event.wait()
        self.check_abort()
        if self._delegate_to_ai_requested:
            self._delegate_to_ai_requested = False
            return engine._default_ai_select(char, slot_idx, previous_selections)
        if self._undo_requested:
            t_act = self._undo_target_action
            self._undo_requested, self._undo_target_action = False, None
            raise UndoSelectionRequest(t_act)
        assert self._action_result is not None
        self._action_result.extra["_is_manual"] = True
        return self._action_result

    def _gui_confirm_selections(self, engine: CombatEngine, selections: List[Action]) -> None:
        self.check_abort()
        self.wait_if_paused()
        self._undo_requested, self._undo_target_action = False, None
        self._clash_start_event.clear()
        self.post_event("confirm_selections", {"selections": list(selections)})
        self._clash_start_event.wait()
        self.check_abort()
        if self._undo_requested:
            t_act = self._undo_target_action
            self._undo_requested, self._undo_target_action = False, None
            raise UndoSelectionRequest(t_act)

    def wait_for_coin(self, info: Dict[str, Any]) -> None:
        self.check_abort()
        self.wait_if_paused()
        self._coin_event.clear()
        self.post_event("wait_coin", info)
        self._coin_event.wait()
        self.check_abort()

    def _gui_input_bridge(self, prompt: str = "") -> str:
        self.check_abort()
        self._input_result = "0"
        self._input_event.clear()
        self.post_event("request_input", {"prompt": prompt, "recent": list(self._recent_stdout_lines[-12:])})
        self._input_event.wait()
        self.check_abort()
        return self._input_result

    def _poll_ui_queue(self) -> None:
        try:
            processed, need_refresh = 0, False
            while processed < 80:
                try:
                    kind, payload = self.ui_queue.get_nowait()
                except queue.Empty:
                    break
                processed += 1
                if kind == "log":
                    msg_str = str(payload.get("msg", "")) if isinstance(payload, dict) else str(payload)
                    hint = payload.get("speaker_hint") if isinstance(payload, dict) else None
                    self._append_log(msg_str)
                    self._detect_speech_from_log(msg_str, speaker_hint=hint)
                elif kind == "refresh":
                    need_refresh = True
                elif kind == "combat_phase":
                    self._selection_phase_active = self._can_undo_now = False
                    need_refresh = True
                elif kind == "arena_anim":
                    self._begin_arena_anim(payload)
                elif kind == "float_damage":
                    st = self._arena_actors.get(id(payload["target"]))
                    if st:
                        self._spawn_damage_popup(st, int(payload["damage"]), str(payload["source_type"]))
                elif kind == "char_retire":
                    st = self._arena_actors.get(id(payload["char"]))
                    if st:
                        st["pose"], st["frame_idx"] = "retire", 0
                elif kind == "unfade_actor":
                    st = self._arena_actors.get(id(payload["char"]))
                    if st:
                        st["opacity"] = 1.0
                elif kind == "pose_reset_in_place":
                    self._clashing_pair = self._focus_actor_ids = None
                    for st in self._arena_actors.values():
                        st["z_order"], st["frame_idx"], st["opacity"] = 0, 0, 1.0
                        st["pose"] = "idle" if st["char"].alive else "retire"
                elif kind == "snap_home":
                    self._clashing_pair = self._focus_actor_ids = self._active_anim = None
                    cw = max(640, self.arena_canvas.winfo_width()) if hasattr(self, "arena_canvas") else 1000
                    for st in self._arena_actors.values():
                        ch = st["char"]
                        st["z_order"], st["frame_idx"], st["opacity"] = 0, 0, 1.0
                        st["cur_x"], st["cur_y"], st["ground_y"] = st["home_x"], st["home_y"], st["home_y"]
                        st["face_right"] = (st["home_x"] <= cw * 0.5) if getattr(ch, "is_neutral", False) else (ch.team == "P1")
                        st["pose"] = "idle" if ch.alive else "retire"
                    self._anim_event.set()
                elif kind == "speech":
                    self._set_actor_speech(payload["char"], payload["text"])
                elif kind == "roll_begin":
                    self._selection_phase_active = self._can_undo_now = False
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
            print(traceback.format_exc(), file=sys.__stderr__)
            try:
                self._append_log(f"[UI异常] {exc}")
            except Exception:
                pass
        finally:
            self.root.after(20, self._poll_ui_queue)

    def _append_log(self, msg: str) -> None:
        if not hasattr(self, "log_text"):
            return
        tag = None
        if "================" in msg or "--- 第" in msg or "=== 战斗" in msg:
            tag = "round"
        elif "[系统]" in msg or "[撤回选技]" in msg or "[强制结束回合]" in msg:
            tag = "system"
        elif "[★" in msg or "[空间斩" in msg:
            tag = "special"
        elif "[当前BGM]" in msg or "[领域" in msg:
            tag = "domain"
        elif any(k in msg for k in ("[伤害]", "[阵亡]", "[烧伤]", "[流血]", "[破裂]", "[腐蚀]")):
            tag = "damage"
        elif "回复" in msg:
            tag = "heal"
        elif any(k in msg for k in ("[拼点", "[拦截拼点", "[群攻", "[追击]")):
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
        self.round_lbl.config(text="战斗初始化中..." if eng.round_num <= 0 else f"第 {eng.round_num} 轮 · 第 {max(1, eng.turn_in_round)} 回合")
        tr = getattr(eng.bgm, "current_track", None)
        self.bgm_lbl.config(text=f"♪ BGM: 《{tr.title}》 ({tr.owner.name if tr.owner else '场地'})" if tr else "♪ BGM: 无")
        self._update_auto_btn(eng.auto_roll)
        self._update_pause_btn(self._paused)
        self._update_mode_buttons()

    # ---- 投掷条、快捷键与选技操作台 ----
    def _render_roll_begin(self, data: Dict[str, Any]) -> None:
        self._waiting_coin = False
        if not self._paused:
            self.phase_lbl.config(text="[状态: 拼点/掷骰中]", fg=ACCENT_GOLD)
        self.reveal_btn.config(state=tk.DISABLED, bg=BG_INPUT, fg=FG_MUTED, text="揭晓硬币 [Space]")
        self.roll_actor_lbl.config(text=f"{data['actor']} [{data['skill']}] ({data['formula']})")
        self.roll_score_lbl.config(text=f"基础: {data['base_power']}")
        for w in self.coins_wrap.winfo_children():
            w.destroy()
        self._coin_labels.clear()
        if data["total_coins"] == 0:
            tk.Label(self.coins_wrap, text="无变动值", bg="#141824", fg=FG_MUTED, font=(FONT_NAME, 9)).pack(side=tk.LEFT)
            return
        coins_meta = data.get("coins_meta", [])
        for i in range(data["total_coins"]):
            unb = coins_meta[i]["unbreakable"] if i < len(coins_meta) else False
            lbl = tk.Label(self.coins_wrap, text=" ? ", bg="#151822", fg=FG_MUTED, width=4, pady=3, font=("Consolas", 10, "bold"),
                           highlightbackground=ACCENT_RED if unb else BORDER_COLOR, highlightthickness=2 if unb else 1)
            lbl.pack(side=tk.LEFT, padx=2)
            self._coin_labels.append(lbl)

    def _render_wait_coin(self, data: Dict[str, Any]) -> None:
        self._waiting_coin = True
        if not self._paused:
            self.phase_lbl.config(text="[状态: 等待揭晓硬币]", fg=ACCENT_GOLD)
        idx = data["coin_idx"] - 1
        if 0 <= idx < len(self._coin_labels):
            self._coin_labels[idx].config(bg="#313650", fg=ACCENT_GOLD, text=" ? ")
        self.reveal_btn.config(state=tk.NORMAL, bg=ACCENT_GOLD, fg="#111",
                               text=f"揭晓第 {data['coin_idx']}/{data['total_coins']} 枚 ({data['value']:+d}, {int(data['probability']*100)}%) [Space]")

    def _render_coin_reveal(self, data: Dict[str, Any]) -> None:
        self._waiting_coin = False
        self.reveal_btn.config(state=tk.DISABLED, bg=BG_INPUT, fg=FG_MUTED, text="揭晓硬币 [Space]")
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
        if hasattr(self, "auto_btn"):
            self.auto_btn.config(text=f"自动投掷: {'开启' if enabled else '关闭'} [A]", bg=ACCENT_GREEN if enabled else BG_INPUT, fg="#111" if enabled else FG_TEXT)

    def _set_paused(self, paused: bool) -> None:
        if self._paused == paused:
            return
        self._paused = paused
        if paused:
            self._pause_event.clear()
            self._update_pause_btn(True)
            if hasattr(self, "phase_lbl"):
                self._saved_phase_before_pause = (self.phase_lbl.cget("text"), self.phase_lbl.cget("fg"))
                self.phase_lbl.config(text="[状态: 已暂停 · 按 Space 继续]", fg=ACCENT_GOLD)
            self._append_log("[系统] 战斗已暂停（按 Space 继续）")
        else:
            self._pause_event.set()
            self._update_pause_btn(False)
            if hasattr(self, "phase_lbl") and self._saved_phase_before_pause:
                self.phase_lbl.config(text=self._saved_phase_before_pause[0], fg=self._saved_phase_before_pause[1])
                self._saved_phase_before_pause = None
            self._append_log("[系统] 战斗已继续！")
        self._update_mode_buttons()

    def _on_toggle_pause(self) -> None:
        if self.engine and not self._battle_finished:
            self._set_paused(not self._paused)
            self.root.focus_set()

    def _update_pause_btn(self, paused: bool) -> None:
        if not hasattr(self, "pause_btn"):
            return
        if self._battle_finished:
            self.pause_btn.config(text="暂停 [Space]", state=tk.DISABLED, bg=BG_INPUT, fg=FG_MUTED)
        else:
            self.pause_btn.config(text="继续 [Space]" if paused else "暂停 [Space]", state=tk.NORMAL,
                                  bg=ACCENT_GOLD if paused else BG_INPUT, fg="#111" if paused else FG_TEXT)

    def _modal_or_entry_open(self, event: tk.Event) -> bool:
        return bool(self._active_dialog or self._inspect_dialog or self._settings_dialog or isinstance(event.widget, tk.Entry))

    def _on_esc_key(self, event: tk.Event) -> Optional[str]:
        if self._inspect_dialog is not None and self._inspect_dialog.winfo_exists():
            self._close_inspect_dialog()
            return "break"
        if self._active_dialog is not None and self._active_dialog.winfo_exists():
            return None
        self._toggle_settings_dialog()
        return "break"

    def _on_space_key(self, event: tk.Event) -> Optional[str]:
        if self._modal_or_entry_open(event) or not self.engine or self._battle_finished:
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
        if not self._modal_or_entry_open(event) and self.engine and not self._battle_finished and self._waiting_coin:
            self._on_reveal_clicked()
            return "break"
        return None

    def _on_a_key(self, event: tk.Event) -> None:
        if not self._modal_or_entry_open(event) and self.engine and not self._battle_finished:
            self._on_toggle_auto()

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
        tk.Label(self.selected_chips_frame, text="本回合已选 (右键己方标签可撤回):", bg=BG_PANEL, fg=FG_MUTED, font=(FONT_NAME, 8, "bold")).pack(side=tk.LEFT, padx=(0, 6))
        for act in actions:
            is_m = bool(act.extra.get("_is_manual") and act.skill is not None)
            s_idx = act.extra.get("_slot_idx", 0)
            s_tag = f"[槽{s_idx + 1}]" if (getattr(act.actor, "action_slots", 1) > 1 or s_idx > 0) else ""
            chip = tk.Label(
                self.selected_chips_frame,
                text=f"[{_char_team_tag(act.actor)}]{act.actor.name}{s_tag}: {act.skill.name if act.skill else '无技能'}→{','.join(t.name for t in act.targets) or '-'}" + (" (右键撤回)" if is_m else ""),
                bg="#232B3E" if is_m else BG_CARD, fg=ACCENT_GOLD if is_m else FG_MUTED, padx=7, pady=2,
                font=(FONT_NAME, 8, "bold" if is_m else "normal"), highlightbackground=ACCENT_GOLD if is_m else BORDER_COLOR,
                highlightthickness=1, cursor="hand2" if is_m else "",
            )
            chip.pack(side=tk.LEFT, padx=3, pady=2)
            if is_m:
                self._bind_right_click(chip, lambda a=act: self._request_undo_action(a))

    def _request_undo_action(self, target_action: Optional[Action]) -> None:
        if not self._can_undo_now or (self._pending_action_ctx is None and not self._waiting_clash_start):
            return
        self._can_undo_now, self._undo_requested, self._undo_target_action, self._pending_action_ctx = False, True, target_action, None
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
        pool = self._confirm_selections if self._waiting_clash_start else (self._pending_action_ctx.get("prev_actions", []) if self._pending_action_ctx else [])
        last_m = next((a for a in reversed(pool) if a.extra.get("_is_manual") and a.skill is not None), None)
        if last_m is None:
            if self._pending_action_ctx is not None:
                self.action_info_lbl.config(text="当前已是本回合第一位手动选技角色，暂无更早选技可撤回。", fg=ACCENT_GOLD)
            return
        self._request_undo_action(last_m)

    def _on_dock_right_click(self) -> None:
        if self._waiting_clash_start:
            self._request_undo_last_manual()
        elif self._pending_action_ctx is not None:
            if self._dock_substep in ("targets", "interception", "clash_slot") and self._dock_back_fn is not None:
                self._dock_back_fn()
            else:
                self._request_undo_last_manual()

    def _render_action_dock(self, data: Dict[str, Any]) -> None:
        self._waiting_clash_start, self._selection_phase_active, self._can_undo_now = False, True, True
        self._pending_action_ctx, self._current_chosen_skill, self._current_target_candidates = data, None, []
        char: Character = data["char"]
        slot_idx, prev_actions = data["slot_idx"], data.get("prev_actions", [])
        eng = self.engine
        spd = eng.get_speed(char) if (eng and hasattr(eng, "get_speed")) else "?"
        pct = eng.format_hp_percent(char) if (eng and hasattr(eng, "format_hp_percent")) else ""
        t_col = _char_team_color(char)
        tot_slots = max(1, getattr(char, "action_slots", 1))
        self.phase_lbl.config(text=f"[状态: 请点击 {char.name} 选技]", fg=t_col)
        self.action_title_lbl.config(text=f"轮到 [{_char_team_tag(char)}] {char.name} (速度:{spd} | {pct}) 行动 (槽位 {slot_idx + 1}/{tot_slots})", fg=t_col)
        self.action_info_lbl.config(text=f"请在上方 2D 舞台左键点击高亮角色【{char.name}】以选择技能（右键任意角色可查看详情/撤回）。", fg=ACCENT_GOLD)
        self._render_selected_chips(prev_actions)
        self._show_await_char_click(char, slot_idx, tot_slots)

    def _show_await_char_click(self, char: Character, slot_idx: int = 0, tot_slots: int = 1) -> None:
        self._clear_dock()
        self._dock_substep, self._dock_back_fn, self._current_chosen_skill, self._current_target_candidates = "await_char_click", None, None, []
        box = tk.Frame(self.dock_inner, bg=BG_CARD, padx=16, pady=14, highlightbackground=ACCENT_GOLD, highlightthickness=1)
        box.pack(fill=tk.X, padx=6, pady=6)
        s_txt = f" (槽位 {slot_idx + 1}/{tot_slots})" if tot_slots > 1 else ""
        tk.Label(box, text=f"👆 请直接点击 2D 舞台上的【{char.name}】{s_txt} 选择本回合技能（待机动作等待中）", bg=BG_CARD, fg=ACCENT_GOLD, font=(FONT_NAME, 11, "bold")).pack(side=tk.LEFT)
        tk.Button(box, text=f"展开 {char.name} 技能栏", command=self._show_skill_cards, bg=BG_INPUT, fg=FG_TEXT,
                  relief=tk.FLAT, padx=12, pady=5, font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0).pack(side=tk.RIGHT)

    def _show_skill_cards(self) -> None:
        self._clear_dock()
        self._dock_substep, self._dock_back_fn, self._current_chosen_skill, self._current_target_candidates = "skills", None, None, []
        ctx = self._pending_action_ctx
        if not ctx:
            return
        self.action_info_lbl.config(text=f"已选中【{ctx['char'].name}】，请点击下方技能卡片出招（右键可撤回上一步）：", fg=FG_TEXT)
        for c in range(3):
            self.dock_inner.columnconfigure(c, weight=1)
        for idx, sk in enumerate(ctx["usable"]):
            r, c = divmod(idx, 3)
            flags = (["拼点群攻"] if sk.clash_aoe else (["群攻"] if sk.is_aoe else [])) + ([] if sk.clashable else ["不可拼点"]) + (["不可摧毁"] if sk.has_unbreakable() else [])
            btn = tk.Button(
                self.dock_inner, text=f"{idx}: {sk.name}  [阶:{sk.tier}]\n公式: {sk.format_formula()}{f' [{chr(183).join(flags)}]' if flags else ''}",
                command=lambda s=sk: self._on_skill_clicked(s), bg=BG_CARD_ALT, fg=FG_TEXT, activebackground=ACCENT_GOLD,
                activeforeground="#111", relief=tk.FLAT, padx=12, pady=10, font=(FONT_NAME, 10, "bold"), justify=tk.LEFT, anchor="w", cursor="hand2", takefocus=0,
            )
            btn.grid(row=r, column=c, sticky="nsew", padx=5, pady=5)
            self._bind_right_click(btn, self._on_dock_right_click)

    def _on_skill_clicked(self, skill: Skill) -> None:
        ctx, eng = self._pending_action_ctx, self.engine
        if not ctx or not eng:
            return
        char: Character = ctx["char"]
        cands = eng.get_selectable_targets(char, skill, for_ai=False)
        if skill.clash_aoe or (not skill.is_aoe and skill.target_type != "self"):
            if len(cands) <= 1:
                self._on_target_chosen(char, skill, cands[0], cands) if cands else self._commit_action(Action(actor=char, skill=skill, targets=[]))
                return
            self.action_info_lbl.config(text=f"已选【{skill.name}({skill.format_formula()})】，请点击 2D 舞台上的目标或下方按钮（右键返回）：", fg=ACCENT_GOLD)
            self._show_target_cards(char, skill, cands)
        elif skill.is_aoe:
            self._commit_action(Action(actor=char, skill=skill, targets=list(cands)))
        else:
            self._commit_action(Action(actor=char, skill=skill, targets=[char]))

    def _show_target_cards(self, actor: Character, skill: Skill, candidates: List[Character]) -> None:
        self._clear_dock()
        self._dock_substep, self._dock_back_fn, self._current_chosen_skill, self._current_target_candidates = "targets", self._show_skill_cards, skill, list(candidates)
        tk.Button(self.dock_inner, text="← 重新选择技能 [右键]", command=self._show_skill_cards, bg=BG_INPUT, fg=ACCENT_GOLD,
                  relief=tk.FLAT, padx=12, pady=6, font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0).grid(row=0, column=0, columnspan=3, sticky="w", padx=5, pady=(2, 8))
        for c in range(3):
            self.dock_inner.columnconfigure(c, weight=1)
        eng = self.engine
        for idx, tgt in enumerate(candidates):
            r, c = divmod(idx, 3)
            if tgt is actor:
                side, fg = "自身", ACCENT_GOLD
            elif getattr(tgt, "is_neutral", False):
                side, fg = "中立/敌方", ACCENT_CYAN
            elif eng and eng.is_ally(actor, tgt, include_self=False):
                side, fg = "友方/队友", ACCENT_GREEN
            else:
                side, fg = "敌方", ACCENT_RED
            spd = eng.get_speed(tgt) if (eng and hasattr(eng, "get_speed")) else "?"
            pct = eng.format_hp_percent(tgt) if (eng and hasattr(eng, "format_hp_percent")) else ""
            sl = f" | 槽:{tgt.action_slots}" if getattr(tgt, "action_slots", 1) > 1 else ""
            btn = tk.Button(self.dock_inner, text=f"[{side}] {tgt.name} (速度:{spd}{sl} | {pct})\nHP: {tgt.hp}/{tgt.max_hp}",
                            command=lambda t=tgt: self._on_target_chosen(actor, skill, t, candidates), bg=BG_CARD_ALT, fg=fg,
                            activebackground=ACCENT_BLUE, activeforeground="#FFF", relief=tk.FLAT, padx=12, pady=10,
                            font=(FONT_NAME, 10, "bold"), justify=tk.LEFT, anchor="w", cursor="hand2", takefocus=0)
            btn.grid(row=r + 1, column=c, sticky="nsew", padx=5, pady=5)
            self._bind_right_click(btn, self._on_dock_right_click)

    def _on_target_chosen(self, actor: Character, skill: Skill, target: Character, candidates: List[Character]) -> None:
        ctx, eng = self._pending_action_ctx, self.engine
        if not ctx or not eng:
            return
        prev = ctx.get("prev_actions", [])
        inter = eng.get_interceptable_actions(actor, skill, target, prev) if hasattr(eng, "get_interceptable_actions") else []
        if inter:
            self._show_interception_cards(actor, skill, target, candidates, inter)
            return
        clash_cands = eng.get_clashable_target_actions(actor, skill, target, prev) if hasattr(eng, "get_clashable_target_actions") else []
        if len(clash_cands) >= 2:
            self._show_clash_target_cards(actor, skill, target, candidates, clash_cands)
            return
        self._commit_action(Action(actor=actor, skill=skill, targets=[target]))

    def _show_interception_cards(self, actor: Character, skill: Skill, target: Character, candidates: List[Character], interceptables: List[Action]) -> None:
        self._clear_dock()
        eng = self.engine
        assert eng is not None
        self._current_chosen_skill, self._current_target_candidates = skill, []
        self.action_info_lbl.config(text=f"[速度压制] {actor.name}(速度:{eng.get_speed(actor)}) 快于 {target.name}(速度:{eng.get_speed(target)})！请选择攻击方式（右键返回）：", fg=ACCENT_GOLD)
        back_cmd = (lambda: self._show_target_cards(actor, skill, candidates)) if len(candidates) > 1 else self._show_skill_cards
        self._dock_substep, self._dock_back_fn = "interception", back_cmd
        tk.Button(self.dock_inner, text="← 返回重选 [右键]", command=back_cmd, bg=BG_INPUT, fg=ACCENT_GOLD, relief=tk.FLAT, padx=12, pady=6, font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0).grid(row=0, column=0, columnspan=3, sticky="w", padx=5, pady=(2, 8))
        for c in range(3):
            self.dock_inner.columnconfigure(c, weight=1)

        def _pick(i_act: Optional[Action]) -> None:
            act = Action(actor=actor, skill=skill, targets=[target])
            eng.configure_interception(act, i_act, interceptables)
            self._commit_action(act)

        b0 = tk.Button(self.dock_inner, text=f"0: 单方面攻击（不换攻击对象）\n直接单方面攻击 {target.name}", command=lambda: _pick(None),
                       bg=BG_CARD_ALT, fg=ACCENT_BLUE, activebackground=ACCENT_BLUE, activeforeground="#FFF", relief=tk.FLAT, padx=12, pady=10,
                       font=(FONT_NAME, 10, "bold"), justify=tk.LEFT, anchor="w", cursor="hand2", takefocus=0)
        b0.grid(row=1, column=0, sticky="nsew", padx=5, pady=5)
        self._bind_right_click(b0, self._on_dock_right_click)
        for idx, s_act in enumerate(interceptables, start=1):
            r, c = divmod(idx, 3)
            s_idx = s_act.extra.get("_slot_idx", 0)
            s_tag = f"[槽位{s_idx + 1}]" if (getattr(s_act.actor, "action_slots", 1) > 1 or s_idx > 0) else ""
            assert s_act.skill is not None
            bi = tk.Button(self.dock_inner, text=f"{idx}: 拦截拼点 -> {s_tag}【{s_act.skill.name}({s_act.skill.format_formula()})】\n原目标: {','.join(t.name for t in s_act.targets) or '-'}",
                           command=lambda sa=s_act: _pick(sa), bg=BG_CARD_ALT, fg=ACCENT_GOLD, activebackground=ACCENT_GOLD, activeforeground="#111",
                           relief=tk.FLAT, padx=12, pady=10, font=(FONT_NAME, 10, "bold"), justify=tk.LEFT, anchor="w", cursor="hand2", takefocus=0)
            bi.grid(row=r + 1, column=c, sticky="nsew", padx=5, pady=5)
            self._bind_right_click(bi, self._on_dock_right_click)

    def _show_clash_target_cards(self, actor: Character, skill: Skill, target: Character, candidates: List[Character], clash_cands: List[Action]) -> None:
        self._clear_dock()
        eng = self.engine
        assert eng is not None
        self._current_chosen_skill, self._current_target_candidates = skill, []
        self.action_info_lbl.config(text=f"[多行动槽拼点] {target.name} 有多个可拼点行动槽，请选择与之拼点的槽位（右键返回）：", fg=ACCENT_GOLD)
        back_cmd = (lambda: self._show_target_cards(actor, skill, candidates)) if len(candidates) > 1 else self._show_skill_cards
        self._dock_substep, self._dock_back_fn = "clash_slot", back_cmd
        tk.Button(self.dock_inner, text="← 返回重选 [右键]", command=back_cmd, bg=BG_INPUT, fg=ACCENT_GOLD, relief=tk.FLAT, padx=12, pady=6, font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0).grid(row=0, column=0, columnspan=3, sticky="w", padx=5, pady=(2, 8))
        for c in range(3):
            self.dock_inner.columnconfigure(c, weight=1)

        def _pick(c_act: Action) -> None:
            act = Action(actor=actor, skill=skill, targets=[target])
            eng.configure_clash_target(act, c_act)
            self._commit_action(act)

        for idx, c_act in enumerate(clash_cands):
            r, c = divmod(idx, 3)
            c_idx = c_act.extra.get("_slot_idx", 0)
            assert c_act.skill is not None
            bc = tk.Button(self.dock_inner, text=f"{idx + 1}: 与 [槽位{c_idx + 1}] 【{c_act.skill.name}({c_act.skill.format_formula()})】\n目标: {','.join(t.name for t in c_act.targets) or '-'} 拼点",
                           command=lambda ca=c_act: _pick(ca), bg=BG_CARD_ALT, fg=ACCENT_GOLD, activebackground=ACCENT_GOLD, activeforeground="#111",
                           relief=tk.FLAT, padx=12, pady=10, font=(FONT_NAME, 10, "bold"), justify=tk.LEFT, anchor="w", cursor="hand2", takefocus=0)
            bc.grid(row=r + 1, column=c, sticky="nsew", padx=5, pady=5)
            self._bind_right_click(bc, self._on_dock_right_click)

    def _commit_action(self, action: Action) -> None:
        self._pending_action_ctx, self._current_chosen_skill, self._current_target_candidates, self._can_undo_now = None, None, [], False
        self._render_selected_chips([])
        self._clear_dock()
        self.phase_lbl.config(text="[状态: 选技处理中]", fg=FG_MUTED)
        self.action_title_lbl.config(text="等待其他角色选技...", fg=FG_MUTED)
        self.action_info_lbl.config(text="等待下一位角色选技...", fg=FG_MUTED)
        self._action_result = action
        self._action_event.set()
        self.root.focus_set()

    def _render_confirm_selections(self, data: Dict[str, Any]) -> None:
        sels: List[Action] = data.get("selections", [])
        self._confirm_selections, self._pending_action_ctx = sels, None
        self._waiting_clash_start = self._selection_phase_active = self._can_undo_now = True
        self.phase_lbl.config(text="[状态: 选技完成 · 按 Space 开始拼点]", fg=ACCENT_GOLD)
        self.action_title_lbl.config(text="本回合全员选技已完成！", fg=ACCENT_GOLD)
        self.action_info_lbl.config(text="请直接按 [Space] 空格键开始拼点（双方将相互靠近后拼点；右键任意己方角色可撤回重选）。", fg=ACCENT_GOLD)
        self._render_selected_chips(sels)
        self._clear_dock()
        for c in range(3):
            self.dock_inner.columnconfigure(c, weight=1)
        banner = tk.Frame(self.dock_inner, bg="#252014", padx=14, pady=8, highlightbackground=ACCENT_GOLD, highlightthickness=1)
        banner.grid(row=0, column=0, columnspan=3, sticky="ew", padx=4, pady=(2, 8))
        tk.Label(banner, text="⌨ 请按 [Space] 空格键开始拼点（战斗中按 [Space] 可随时暂停 / 继续）", bg="#252014", fg=ACCENT_GOLD, font=(FONT_NAME, 11, "bold")).pack(side=tk.LEFT)
        tk.Button(banner, text="↶ 撤回上一位己方选技 [右键]", command=self._request_undo_last_manual, bg=BG_INPUT, fg=ACCENT_BLUE,
                  relief=tk.FLAT, padx=14, pady=4, font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0).pack(side=tk.RIGHT)

        eng = self.engine
        for idx, act in enumerate(sels):
            r, c = divmod(idx, 3)
            is_m = bool(act.extra.get("_is_manual") and act.skill is not None)
            t_fg = _char_team_color(act.actor)
            spd = eng.get_speed(act.actor) if (eng and hasattr(eng, "get_speed")) else "?"
            s_idx = act.extra.get("_slot_idx", 0)
            s_tag = f"[槽{s_idx + 1}]" if (getattr(act.actor, "action_slots", 1) > 1 or s_idx > 0) else ""
            i_act, c_act = act.extra.get("intercept_target_action"), act.extra.get("clash_target_action")
            mode_line = f"\n[拦截拼点 -> {i_act.actor.name}]" if i_act else (f"\n[指定拼点 -> {c_act.actor.name}]" if c_act else "")
            body_s = (f"{act.skill.name} ({act.skill.format_formula()}) → {','.join(t.name for t in act.targets) or '-'}{mode_line}") if act.skill else "无可用技能（只能挨打）"
            card = tk.Frame(self.dock_inner, bg=BG_CARD_ALT if is_m else BG_CARD, bd=1, relief=tk.SOLID,
                            highlightbackground=ACCENT_GOLD if is_m else BORDER_COLOR, highlightthickness=1, padx=10, pady=6, cursor="hand2" if is_m else "")
            card.grid(row=r + 1, column=c, sticky="nsew", padx=5, pady=4)
            tk.Label(card, text=f"[{_char_team_tag(act.actor)}] {act.actor.name}{s_tag} (速度:{spd})" + ("  [右键撤回]" if is_m else ""),
                     bg=card.cget("bg"), fg=t_fg, font=(FONT_NAME, 9, "bold"), anchor="w").pack(fill=tk.X)
            tk.Label(card, text=body_s, bg=card.cget("bg"), fg=FG_TEXT if act.skill else FG_MUTED, font=(FONT_NAME, 9), anchor="w", justify=tk.LEFT).pack(fill=tk.X, pady=(2, 0))
            self._bind_right_click(card, (lambda a=act: self._request_undo_action(a)) if is_m else self._on_dock_right_click)
        self.root.focus_set()

    def _on_start_clash_clicked(self) -> None:
        if self._paused:
            self._set_paused(False)
        if not self._waiting_clash_start:
            return
        self._waiting_clash_start = self._selection_phase_active = self._can_undo_now = False
        self._confirm_selections = []
        self._render_selected_chips([])
        self._clear_dock()
        self.phase_lbl.config(text="[状态: 拼点交锋中]", fg=ACCENT_GOLD)
        self.action_title_lbl.config(text="2D 战斗演出中...", fg=FG_MUTED)
        self.action_info_lbl.config(text="按 [Space] 可随时暂停 / 继续战斗（按 [A] 切换自动投掷）。", fg=FG_MUTED)
        self._refresh_board()
        self._clash_start_event.set()
        self.root.focus_set()

    # ---- 角色详情弹窗与结束清理 ----
    def _close_inspect_dialog(self) -> None:
        if self._inspect_dialog is not None:
            try:
                self._inspect_dialog.destroy()
            except Exception:
                pass
            self._inspect_dialog = None

    def _center_toplevel(self, dlg: tk.Toplevel) -> None:
        dlg.update_idletasks()
        rw, rh = max(self.root.winfo_width(), 600), max(self.root.winfo_height(), 450)
        dw, dh = (dlg.winfo_reqwidth() if dlg.winfo_width() <= 1 else dlg.winfo_width()), (dlg.winfo_reqheight() if dlg.winfo_height() <= 1 else dlg.winfo_height())
        dlg.geometry(f"+{max(0, self.root.winfo_x() + (rw - dw) // 2)}+{max(0, self.root.winfo_y() + (rh - dh) // 2)}")

    @staticmethod
    def _format_skill_target_type(skill: Skill) -> str:
        mapping = {"single_enemy": "单体目标", "all_enemies": "全体敌方", "self": "自身", "single_ally": "单体友方",
                   "other_ally": "其他友方", "single_any": "任意单体", "all_allies": "全体友方", "all_other_allies": "其他友方全体", "aoe": "范围群攻"}
        if skill.clash_aoe:
            return "无差别拼点群攻" if skill.indiscriminate else "拼点群攻（全体敌人）"
        return "无差别群攻" if (skill.indiscriminate or skill.target_type == "all_others") else mapping.get(skill.target_type, skill.target_type)

    @staticmethod
    def _get_skill_desc(skill: Skill) -> str:
        if hasattr(skill, "get_description"):
            return skill.get_description()
        return (getattr(skill, "description", "") or "").strip() or (inspect.getdoc(type(skill)) or "暂无技能介绍。").strip()

    @staticmethod
    def _get_passive_desc(passive: Any) -> str:
        if hasattr(passive, "get_description"):
            return passive.get_description()
        return (getattr(passive, "description", "") or "").strip() or (inspect.getdoc(type(passive)) or "暂无被动介绍。").strip()

    @staticmethod
    def _get_char_skill_catalog(char: Character) -> List[Dict[str, Any]]:
        if hasattr(char, "get_skill_catalog"):
            return char.get_skill_catalog()
        return [{"skill": p, "source": "template", "template_count": cnt, "hand_count": 0} for p, cnt in getattr(char, "skill_template", [])]

    def _open_character_inspect_menu(self, char: Character, undo_action: Optional[Action] = None) -> None:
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

    def _render_inspect_choice_view(self, dlg: tk.Toplevel, char: Character, undo_action: Optional[Action]) -> None:
        for w in dlg.winfo_children():
            w.destroy()
        dlg.resizable(False, False)
        dlg.minsize(340, 200)
        dlg.geometry("")
        t_fg, catalog, passives = _char_team_color(char), self._get_char_skill_catalog(char), list(getattr(char, "passives", []))
        hdr = tk.Frame(dlg, bg=BG_CARD, padx=16, pady=12)
        hdr.pack(fill=tk.X)
        tk.Label(hdr, text=f"[{_char_team_tag(char)}] {char.name}" + (" [阵亡]" if not char.alive else ""), bg=BG_CARD, fg=t_fg, font=(FONT_NAME, 12, "bold"), anchor="w").pack(fill=tk.X)
        sl = f"  |  行动槽: {char.action_slots}" if getattr(char, "action_slots", 1) > 1 else ""
        tk.Label(hdr, text=f"HP: {char.hp}/{char.max_hp}  |  余牌: {len(char.available_skills)}{sl}", bg=BG_CARD, fg=FG_MUTED, font=(FONT_NAME, 9), anchor="w").pack(fill=tk.X, pady=(3, 0))
        body = tk.Frame(dlg, bg=BG_PANEL, padx=18, pady=14)
        body.pack(fill=tk.BOTH, expand=True)
        for txt, tab in ((f"⚔ 查看技能介绍 ({len(catalog)} 个技能)", "skills"), (f"✦ 查看被动介绍 ({len(passives)} 个被动)", "passives")):
            tk.Button(body, text=txt, command=lambda tb=tab: self._render_inspect_detail_view(dlg, char, tb, undo_action),
                      bg=BG_CARD_ALT, fg=FG_TEXT, activebackground=ACCENT_GOLD, activeforeground="#111", relief=tk.FLAT,
                      padx=16, pady=10, font=(FONT_NAME, 10, "bold"), anchor="w", cursor="hand2").pack(fill=tk.X, pady=4)
        if undo_action is not None and self._can_undo_now:
            tk.Button(body, text="↶ 撤回该角色本回合已选技能", command=lambda: (self._close_inspect_dialog(), self._request_undo_action(undo_action)),
                      bg="#2C2618", fg=ACCENT_GOLD, activebackground=ACCENT_GOLD, activeforeground="#111", relief=tk.FLAT,
                      padx=16, pady=9, font=(FONT_NAME, 10, "bold"), anchor="w", cursor="hand2").pack(fill=tk.X, pady=(8, 4))
        tk.Button(body, text="关闭 [Esc]", command=self._close_inspect_dialog, bg=BG_INPUT, fg=FG_MUTED, relief=tk.FLAT, padx=14, pady=6, font=(FONT_NAME, 9), cursor="hand2").pack(fill=tk.X, pady=(10, 0))
        self._center_toplevel(dlg)
        dlg.focus_set()

    def _render_inspect_detail_view(self, dlg: tk.Toplevel, char: Character, tab: str, undo_action: Optional[Action]) -> None:
        for w in dlg.winfo_children():
            w.destroy()
        dlg.resizable(True, True)
        dlg.minsize(560, 420)
        dlg.geometry("680x560")
        top = tk.Frame(dlg, bg=BG_CARD, padx=14, pady=10)
        top.pack(fill=tk.X)
        tk.Label(top, text=f"[{_char_team_tag(char)}] {char.name}", bg=BG_CARD, fg=_char_team_color(char), font=(FONT_NAME, 12, "bold")).pack(side=tk.LEFT)
        tk.Button(top, text="关闭", command=self._close_inspect_dialog, bg=BG_INPUT, fg=FG_TEXT, relief=tk.FLAT, padx=10, pady=4, font=(FONT_NAME, 9), cursor="hand2").pack(side=tk.RIGHT)
        tk.Button(top, text="← 返回", command=lambda: self._render_inspect_choice_view(dlg, char, undo_action), bg=BG_INPUT, fg=FG_MUTED, relief=tk.FLAT, padx=10, pady=4, font=(FONT_NAME, 9), cursor="hand2").pack(side=tk.RIGHT, padx=(0, 6))
        for tb, label in (("passives", "✦ 被动"), ("skills", "⚔ 技能")):
            tk.Button(top, text=label, command=lambda x=tb: self._render_inspect_detail_view(dlg, char, x, undo_action),
                      bg=ACCENT_GOLD if tab == tb else BG_INPUT, fg="#111" if tab == tb else FG_TEXT, relief=tk.FLAT, padx=12, pady=4, font=(FONT_NAME, 9, "bold"), cursor="hand2").pack(side=tk.RIGHT, padx=(0, 6))

        wrap = tk.Frame(dlg, bg=BG_PANEL, padx=10, pady=10)
        wrap.pack(fill=tk.BOTH, expand=True)
        canvas = tk.Canvas(wrap, bg=BG_PANEL, highlightthickness=0)
        scroll = tk.Scrollbar(wrap, orient=tk.VERTICAL, command=canvas.yview)
        inner = tk.Frame(canvas, bg=BG_PANEL)
        inner.bind("<Configure>", lambda _e: self._sync_canvas_scrollregion(canvas))
        win_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.bind("<Configure>", lambda e: (canvas.itemconfigure(win_id, width=e.width), self._sync_canvas_scrollregion(canvas)))
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self._bind_mousewheel(canvas)

        if tab == "skills":
            for item in self._get_char_skill_catalog(char):
                sk: Skill = item["skill"]
                card = tk.Frame(inner, bg=BG_CARD, bd=1, relief=tk.SOLID, highlightbackground=BORDER_COLOR, highlightthickness=1, padx=12, pady=10)
                card.pack(fill=tk.X, padx=4, pady=5)
                tk.Label(card, text=f"{sk.name}  [阶: {sk.tier}]  |  {sk.format_formula()}", bg=BG_CARD, fg=ACCENT_GOLD, font=(FONT_NAME, 11, "bold"), anchor="w").pack(fill=tk.X)
                tk.Label(card, text=f"目标: {self._format_skill_target_type(sk)}  |  {'可拼点' if sk.clashable else '不可拼点'}", bg=BG_CARD, fg=ACCENT_GREEN, font=(FONT_NAME, 9, "bold"), anchor="w").pack(fill=tk.X, pady=(3, 4))
                tk.Label(card, text=self._get_skill_desc(sk), bg=BG_CARD_ALT, fg=FG_TEXT, padx=10, pady=8, font=(FONT_NAME, 9), anchor="w", wraplength=540, justify=tk.LEFT).pack(fill=tk.X)
        else:
            for p in getattr(char, "passives", []):
                trig = bool(self.engine and hasattr(p, "is_triggered") and p.is_triggered(self.engine, char))
                card = tk.Frame(inner, bg=BG_CARD, bd=1, relief=tk.SOLID, highlightbackground=ACCENT_GREEN if trig else BORDER_COLOR, highlightthickness=1, padx=12, pady=10)
                card.pack(fill=tk.X, padx=4, pady=5)
                tk.Label(card, text=f"✦ {p.name}  {'【当前已触发】' if trig else '【常驻 / 未触发】'}", bg=BG_CARD, fg=ACCENT_GOLD, font=(FONT_NAME, 11, "bold"), anchor="w").pack(fill=tk.X)
                tk.Label(card, text=self._get_passive_desc(p), bg=BG_CARD_ALT, fg=FG_TEXT, padx=10, pady=8, font=(FONT_NAME, 9), anchor="w", wraplength=540, justify=tk.LEFT).pack(fill=tk.X, pady=(5, 0))
        self._center_toplevel(dlg)
        dlg.focus_set()

    def _open_prompt_dialog(self, payload: Dict[str, Any]) -> None:
        prompt, recent = payload["prompt"], payload["recent"]
        opts, headers = [], []
        for line in recent[-6:]:
            m = re.match(r"^\s*(\d+)\s*[:：]\s*(.+)$", line)
            opts.append((m.group(1), m.group(2).strip())) if m else headers.append(line.strip())
        dlg = tk.Toplevel(self.root)
        dlg.title("战斗选择")
        dlg.configure(bg=BG_PANEL)
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.resizable(False, False)
        self._active_dialog = dlg
        tk.Label(dlg, text=headers[-1] if headers else (prompt.strip() or "请选择"), bg=BG_PANEL, fg=ACCENT_GOLD,
                 font=(FONT_NAME, 11, "bold"), wraplength=420, justify=tk.LEFT, padx=18, pady=14).pack(fill=tk.X)

        def _submit(val: str) -> None:
            self._input_result, self._active_dialog = val, None
            dlg.destroy()
            self._input_event.set()
            self.root.focus_set()

        if opts:
            box = tk.Frame(dlg, bg=BG_PANEL, padx=18, pady=6)
            box.pack(fill=tk.X)
            for k, lbl in opts:
                tk.Button(box, text=f"{k}: {lbl}", command=lambda x=k: _submit(x), bg=BG_CARD_ALT, fg=FG_TEXT,
                          activebackground=ACCENT_GOLD, activeforeground="#111", relief=tk.FLAT, padx=14, pady=9, font=(FONT_NAME, 10, "bold"), anchor="w", cursor="hand2").pack(fill=tk.X, pady=4)
        else:
            var = tk.StringVar()
            ent = tk.Entry(dlg, textvariable=var, bg=BG_INPUT, fg=FG_TEXT, font=(FONT_NAME, 11), relief=tk.FLAT)
            ent.pack(fill=tk.X, padx=18, pady=8)
            ent.focus_set()
            ent.bind("<Return>", lambda _e: _submit(var.get()))
            tk.Button(dlg, text="确认", command=lambda: _submit(var.get()), bg=ACCENT_GOLD, fg="#111", relief=tk.FLAT, padx=16, pady=6, font=(FONT_NAME, 10, "bold")).pack(pady=(4, 14))
        dlg.protocol("WM_DELETE_WINDOW", lambda: _submit(opts[0][0] if opts else "0"))
        self._center_toplevel(dlg)

    def _on_game_end(self, winner: Optional[str]) -> None:
        self._battle_finished, self._paused = True, False
        self._pause_event.set()
        self._waiting_coin = self._waiting_clash_start = self._selection_phase_active = self._can_undo_now = False
        self._clashing_pair = self._focus_actor_ids = None
        for st in self._arena_actors.values():
            st["opacity"] = 1.0
        self._update_pause_btn(False)
        self._update_mode_buttons()
        self._render_selected_chips([])
        self._clear_dock()
        self.reveal_btn.config(state=tk.DISABLED, bg=BG_INPUT, fg=FG_MUTED)
        win_txt = "平局 (DRAW)" if winner == "DRAW" else f"胜者：{winner}！"
        self.phase_lbl.config(text="[状态: 战斗结束]", fg=ACCENT_GOLD)
        self.action_title_lbl.config(text=f"战斗结束 · {win_txt}", fg=ACCENT_GOLD)
        self.action_info_lbl.config(text="可以返回重新配置阵容，或展开上方战斗日志回顾细节。", fg=FG_MUTED)
        tk.Button(self.dock_inner, text="返回阵容配置", command=self._abort_and_return_setup, bg=ACCENT_GOLD, fg="#111",
                  relief=tk.FLAT, padx=24, pady=10, font=(FONT_NAME, 11, "bold"), cursor="hand2", takefocus=0).grid(row=0, column=0, sticky="w", padx=6, pady=6)
        if self.engine and self.engine.bgm.current_track is not None:
            tk.Button(self.dock_inner, text="♪ 停止胜者 BGM", command=self._stop_victory_bgm, bg=BG_INPUT, fg=ACCENT_PURPLE,
                      relief=tk.FLAT, padx=18, pady=10, font=(FONT_NAME, 10, "bold"), cursor="hand2", takefocus=0).grid(row=0, column=1, sticky="w", padx=6, pady=6)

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
        self._paused = self._waiting_coin = self._waiting_clash_start = self._selection_phase_active = self._can_undo_now = self._undo_requested = self._delegate_to_ai_requested = False
        for ev in (self._pause_event, self._anim_event, self._action_event, self._coin_event, self._clash_start_event, self._input_event):
            ev.set()
        self._close_inspect_dialog()
        self._close_settings_dialog()
        if self._active_dialog is not None:
            try:
                self._active_dialog.destroy()
            except Exception:
                pass
            self._active_dialog = None

    def _abort_and_return_setup(self) -> None:
        self._release_waits()
        if self.engine:
            try:
                self.engine.bgm.stop_all()
            except Exception:
                pass
        if self.battle_thread and self.battle_thread.is_alive():
            self.battle_thread.join(timeout=0.5)
        self.engine = None
        self.build_setup_page()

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
