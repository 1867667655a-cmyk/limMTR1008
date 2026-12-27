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
from collections import deque
from pathlib import Path
from tkinter import filedialog, ttk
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
    from PIL import Image, ImageDraw, ImageFont, ImageTk

    _HAS_PIL = True
except ImportError:
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageFont = None  # type: ignore[assignment]
    ImageTk = None  # type: ignore[assignment]
    _HAS_PIL = False


class BattleAborted(Exception):
    """用户中止战斗或关闭窗口"""


BG_DARK = "#101218"
BG_PANEL = "#161923"
BG_CARD = "#212533"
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

# 拼点双方移动时开始同时掷硬币的触发距离（占舞台宽度的比例，中等距离；仅代码内部控制，不在游戏内显示）
CLASH_ROLL_TRIGGER_DIST_RATIO = 0.34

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


def _ease_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - t) ** 3


def _char_team_color(c: Character) -> str:
    if getattr(c, "is_neutral", False):
        return ACCENT_CYAN
    return ACCENT_BLUE if c.team == "P1" else ACCENT_RED


def _char_team_tag(c: Character) -> str:
    return "中立" if getattr(c, "is_neutral", False) else c.team


def _hex_to_rgb(hex_col: str, fallback: Tuple[int, int, int] = (232, 186, 90)) -> Tuple[int, int, int]:
    s = hex_col.strip().lstrip("#")
    if len(s) == 6:
        try:
            return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
        except ValueError:
            pass
    return fallback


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
    """GUI 交互式硬币投掷处理器（支持拼点双人捕获与单方面攻击头顶抛币）"""

    def __init__(self, app: "GameWindow", auto_delay: float = 0.16):
        self.app = app
        self.auto_delay = auto_delay

    def on_roll_begin(self, engine: CombatEngine, actor: Character, skill: Skill, base_power: int, total_coins: int) -> None:
        self.app.check_abort()
        self.app.wait_if_paused()

        act_id = self.app._clash_last_captured_action_id
        captured_meta = self.app._clash_captured_coins_meta.pop(act_id, None) if act_id is not None else None
        if captured_meta is not None and len(captured_meta) == total_coins:
            coins_meta = captured_meta
        else:
            coins_meta = [
                {"value": int(c.value), "probability": float(c.probability), "unbreakable": bool(c.unbreakable or skill.unbreakable)}
                for c in getattr(skill, "coins", [])
            ]

        if self.app._clash_capture_active:
            self.app._clash_active_capture = {
                "actor": actor, "skill": skill, "base_power": int(base_power),
                "total_coins": int(total_coins), "coins_meta": coins_meta,
                "results": [], "final_total": int(base_power),
            }
            return

        self.app.post_event("solo_hud_begin", {
            "actor": actor, "skill": skill, "base_power": int(base_power),
            "total_coins": int(total_coins), "coins_meta": coins_meta,
        })
        mode_str = "开启" if engine.auto_roll else "关闭"
        if total_coins == 0:
            engine.log(f"  [投掷] {actor.name} [{skill.name}] (基础值: {base_power}, 无变动值)")
        else:
            engine.log(f"  [投掷] {actor.name} [{skill.name}] (基础值: {base_power}, 共 {total_coins} 枚变动值 | 自动投掷: {mode_str})")

    def before_coin_reveal(self, engine: CombatEngine, actor: Character, skill: Skill, coin_idx: int, total_coins: int, coin: Coin) -> None:
        self.app.check_abort()
        self.app.wait_if_paused()
        if self.app._clash_capture_active:
            return
        if engine.auto_roll:
            try:
                delay = max(0.06, float(self.app.delay_var.get()))
            except Exception:
                delay = max(0.06, self.auto_delay)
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
        if self.app._clash_capture_active and self.app._clash_active_capture is not None:
            self.app._clash_active_capture["results"].append({
                "coin_idx": int(coin_idx), "triggered": bool(triggered),
                "added_val": int(added_val), "running_total": int(running_total),
            })
            return

        self.app.post_event("solo_hud_step", {
            "actor": actor, "coin_idx": int(coin_idx), "triggered": bool(triggered),
            "added_val": int(added_val), "running_total": int(running_total),
        })
        face = f"正面 ({added_val:+d})" if triggered else "反面 (+0)"
        engine.log(f"    硬币 {coin_idx}/{total_coins}: [{face}] -> 当前点数: {running_total}")

    def on_roll_end(self, engine: CombatEngine, actor: Character, skill: Skill, final_total: int) -> None:
        self.app.check_abort()
        self.app.wait_if_paused()
        if self.app._clash_capture_active and self.app._clash_active_capture is not None:
            self.app._clash_active_capture["final_total"] = int(final_total)
            self.app._clash_captured_rolls.append(self.app._clash_active_capture)
            self.app._clash_active_capture = None
            return

        if getattr(skill, "coins", None) and (self.app._solo_hud_actor_id == id(actor) or not engine.auto_roll):
            end_t = time.monotonic() + 0.42
            while time.monotonic() < end_t:
                self.app.check_abort()
                self.app.wait_if_paused()
                time.sleep(0.025)

        self.app.post_event("solo_hud_finalize", {"actor": actor, "final_total": int(final_total)})
        engine.log(f"  [投掷结果] {actor.name} [{skill.name}] 最终点数: {final_total}")
        if engine.auto_roll:
            end_t = time.monotonic() + 0.06
            while time.monotonic() < end_t:
                self.app.check_abort()
                self.app.wait_if_paused()
                time.sleep(0.02)


class GameWindow:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("limMTR 回合制拼点对战引擎 · 2D 全屏运镜版")
        self.root.geometry("1360x880")
        self.root.minsize(1024, 700)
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
        try:
            self._sprite_has_fast = "fast" in inspect.signature(self.sprite_mgr.get_pose_photo).parameters
        except Exception:
            self._sprite_has_fast = False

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
        self.show_attack_lines_var = tk.BooleanVar(value=True)
        self.battle_fullscreen_var = tk.BooleanVar(value=True)
        self.enable_camera_var = tk.BooleanVar(value=True)
        self.delay_var = tk.DoubleVar(value=0.16)

        self.engine: Optional[CombatEngine] = None
        self.battle_thread: Optional[threading.Thread] = None
        self._worker_ident: Optional[int] = None
        self.ui_queue: queue.Queue[Tuple[str, Any]] = queue.Queue()
        self._abort_flag = False
        self._battle_finished = False
        self._in_battle_page = False

        self._paused = False
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._inspect_pause_event = threading.Event()
        self._inspect_pause_event.set()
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
        self._auto_open_skills_on_next_request = False
        self._delegate_to_ai_requested = False
        self._dock_substep = "skills"
        self._dock_back_fn: Optional[Callable[[], None]] = None
        self._current_chosen_skill: Optional[Skill] = None
        self._current_target_candidates: List[Character] = []

        self._coin_event = threading.Event()
        self._waiting_coin = False
        self._waiting_clash_coin = False
        self._input_event = threading.Event()
        self._input_result = "0"
        self._recent_stdout_lines: List[str] = []

        # 拼点双方/单方面头顶技能 HUD 与硬币抛掷动画状态
        self._clash_capture_active: bool = False
        self._clash_last_captured_action_id: Optional[int] = None
        self._clash_captured_coins_meta: Dict[int, List[Dict[str, Any]]] = {}
        self._clash_active_capture: Optional[Dict[str, Any]] = None
        self._clash_captured_rolls: List[Dict[str, Any]] = []
        self._clash_range_event = threading.Event()
        self._clash_range_event.set()
        self._clash_approach_done_event = threading.Event()
        self._clash_approach_done_event.set()
        self._clash_hud_states: Dict[int, Dict[str, Any]] = {}
        self._clash_icon_cache: Dict[Tuple[Any, ...], Any] = {}
        self._clash_banner_cache: Dict[Tuple[Any, ...], Any] = {}
        self._clash_coin_spin_cache: Dict[Tuple[int, bool, int], Any] = {}
        self._clash_coin_state_cache: Dict[Tuple[int, bool, bool], Any] = {}
        self._clash_coin_toss_cache: Dict[Tuple[int, bool, int, bool, bool], Any] = {}
        self._solo_hud_actor_id: Optional[int] = None
        self._turn_clash_time: float = 0.0
        self._clash_in_progress: bool = False

        self._anim_event = threading.Event()
        self._anim_event.set()
        self._active_anim: Optional[Dict[str, Any]] = None
        self._arena_actors: Dict[int, Dict[str, Any]] = {}
        self._arena_hitboxes: List[Tuple[Character, float, float, float, float]] = []
        self._arena_slot_hitboxes: List[Tuple[Character, int, float, float, float, float]] = []
        self._arena_combat_status_hitboxes: List[Tuple[Character, StatusEffect, float, float, float, float]] = []
        self._arena_choice_slots: Dict[Tuple[int, int], Callable[[], None]] = {}
        self._arena_mouse_pos: Optional[Tuple[float, float]] = None
        self._last_arena_cursor: str = ""
        self._arena_fx: List[Dict[str, Any]] = []
        self._arena_last_tick: float = time.monotonic()
        self._arena_tick_scheduled: bool = False
        self._arena_shake_amp: float = 0.0
        self._clashing_pair: Optional[Tuple[Dict[str, Any], Dict[str, Any]]] = None
        self._focus_actor_ids: Optional[set[int]] = None
        self._pending_offensive_action_id: Optional[int] = None
        self._last_explicit_speech: Tuple[int, str, float] = (0, "", 0.0)
        self._log_visible: bool = False

        # 动态运镜与回合过渡状态
        self._cam_x: float = 680.0
        self._cam_y: float = 440.0
        self._cam_zoom: float = 1.0
        self._last_drawn_cam_zoom: float = 1.0
        self._cam_mode: str = "idle"
        self._cam_targets: List[int] = []
        self._cam_desired_zoom: float = 1.38
        self._in_turn_end_phase: bool = False
        self._turn_end_dot_hits: int = 0
        self._post_turn_end_pursuit_pending: bool = False
        self._turn_blackout_state: Optional[Dict[str, Any]] = None
        self._turn_blackout_hold: bool = False

        self._status_icon_path_cache: Dict[str, Optional[Path]] = {}
        self._status_icon_rgba_cache: Dict[Tuple[str, str, int, bool, Optional[str]], Any] = {}
        self._status_icon_photo_cache: Dict[Tuple[str, str, int, bool, Optional[str]], Any] = {}

        self._inspect_state: Optional[Dict[str, Any]] = None
        self._inspect_saved_cam: Optional[Dict[str, Any]] = None
        self._inspect_returning_cam: Optional[Tuple[float, float, float]] = None
        self._inspect_had_roll_pill: bool = False
        self._inspect_ui_rects: Dict[str, Any] = {}
        self._inspect_status_hitboxes: List[Tuple[str, float, float, float, float]] = []
        self._inspect_panel_cache: Dict[Tuple[Any, ...], Tuple[Any, Dict[str, Any]]] = {}
        self._inspect_detail_cache: Dict[Tuple[Any, ...], Tuple[Any, Dict[str, Any]]] = {}
        self._inspect_bg_cache: Dict[Tuple[Any, ...], Any] = {}
        self._inspect_scrollbar_drag: Optional[Dict[str, float]] = None
        self._pil_font_cache: Dict[Tuple[int, bool], Any] = {}

        self._stage_bg_rgb_cache: Optional[Tuple[Path, float, int, int, Any, Any]] = None
        self._stage_bg_zoom_cache: Dict[Tuple[int, int, int, int, float], Any] = {}
        self._turn_banner_state: Optional[Dict[str, Any]] = None
        self._turn_banner_base_cache: Optional[Tuple[Path, float, Any, Tuple[int, int, int, int], Tuple[int, int, int, int]]] = None
        self._turn_banner_composed_rgba: Optional[Any] = None
        self._turn_banner_frames: Dict[int, Any] = {}
        self._slot_base_cache: Optional[Tuple[Path, float, Any]] = None
        self._slot_photo_cache: Dict[Tuple[Any, ...], Any] = {}

        self._coin_labels: List[tk.Label] = []
        self._ingame_modal: Optional[tk.Frame] = None
        self._ingame_modal_kind: Optional[str] = None
        self._ingame_modal_on_close: Optional[Callable[[], None]] = None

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
        self.root.bind("<F11>", self._on_f11_key)
        self.root.bind("<KeyPress-a>", self._on_a_key)
        self.root.bind("<KeyPress-A>", self._on_a_key)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(20, self._poll_ui_queue)

    def _clear_container(self) -> None:
        self._close_ingame_modal(run_cancel=False)
        for w in self.container.winfo_children():
            w.destroy()

    @staticmethod
    def _safe_resolve(path: Path) -> Path:
        try:
            return path.resolve()
        except Exception:
            return path

    def _set_fullscreen_mode(self, enabled: bool) -> None:
        try:
            self.root.attributes("-fullscreen", bool(enabled))
        except Exception:
            try:
                self.root.state("zoomed" if enabled else "normal")
            except Exception:
                pass
        if hasattr(self, "fs_btn") and self.fs_btn.winfo_exists():
            self.fs_btn.config(text="⛶ 窗口 [F11]" if enabled else "⛶ 全屏 [F11]")

    def _on_f11_key(self, _event: tk.Event) -> str:
        cur = bool(self.root.attributes("-fullscreen"))
        new_val = not cur
        if self._in_battle_page:
            self.battle_fullscreen_var.set(new_val)
        self._set_fullscreen_mode(new_val)
        return "break"

    def _toggle_fullscreen_btn(self) -> None:
        cur = bool(self.root.attributes("-fullscreen"))
        new_val = not cur
        if self._in_battle_page:
            self.battle_fullscreen_var.set(new_val)
        self._set_fullscreen_mode(new_val)
        self.root.focus_set()

    # ---- 游戏内浮层弹窗管理器 ----
    def _open_ingame_modal(
        self, kind: str, width: int = 500, height: Optional[int] = None,
        border_color: str = ACCENT_GOLD, on_close: Optional[Callable[[], None]] = None,
    ) -> tk.Frame:
        self._close_ingame_modal(run_cancel=False)
        frame = tk.Frame(self.root, bg=BG_PANEL, bd=0, highlightbackground=border_color, highlightthickness=2)
        kw: Dict[str, Any] = {"relx": 0.5, "rely": 0.5, "anchor": "center", "width": width}
        if height is not None:
            kw["height"] = height
        frame.place(**kw)
        frame.lift()
        self._ingame_modal = frame
        self._ingame_modal_kind = kind
        self._ingame_modal_on_close = on_close
        return frame

    def _close_ingame_modal(self, run_cancel: bool = True) -> None:
        cb = self._ingame_modal_on_close if run_cancel else None
        self._ingame_modal_on_close = None
        self._ingame_modal_kind = None
        if self._ingame_modal is not None:
            try:
                self._ingame_modal.destroy()
            except Exception:
                pass
            self._ingame_modal = None
        if cb is not None:
            cb()
        if self.root.winfo_exists():
            self.root.focus_set()

    def _show_alert_modal(self, title: str, message: str, color: str = ACCENT_RED) -> None:
        dlg = self._open_ingame_modal("alert", width=460, border_color=color)
        hdr = tk.Frame(dlg, bg=BG_CARD, padx=16, pady=10)
        hdr.pack(fill=tk.X)
        tk.Label(hdr, text=title, bg=BG_CARD, fg=color, font=(FONT_NAME, 12, "bold"), anchor="w").pack(side=tk.LEFT)
        tk.Label(hdr, text="[Esc 关闭]", bg=BG_CARD, fg=FG_MUTED, font=(FONT_NAME, 9)).pack(side=tk.RIGHT)
        body = tk.Frame(dlg, bg=BG_PANEL, padx=18, pady=14)
        body.pack(fill=tk.BOTH, expand=True)
        tk.Label(body, text=message, bg=BG_PANEL, fg=FG_TEXT, font=(FONT_NAME, 10), wraplength=410, justify=tk.LEFT, anchor="w").pack(fill=tk.X, pady=(0, 14))
        tk.Button(body, text="确定 [Esc]", command=self._close_ingame_modal, bg=color, fg="#111", relief=tk.FLAT,
                  padx=18, pady=7, font=(FONT_NAME, 10, "bold"), cursor="hand2").pack(fill=tk.X)

    # ---- PIL 字体与文本排版辅助 ----
    def _get_pil_font(self, size: int, bold: bool = False) -> Any:
        if not _HAS_PIL or ImageFont is None:
            return None
        key = (max(8, int(size)), bool(bold))
        if key in self._pil_font_cache:
            return self._pil_font_cache[key]

        candidates = (
            ("msyhbd.ttc", "simhei.ttf", "arialbd.ttf", "NotoSansCJK-Bold.ttc", "NotoSansSC-Bold.otf", "wqy-zenhei.ttc", "PingFang.ttc", "DejaVuSans-Bold.ttf")
            if bold
            else ("msyh.ttc", "simsun.ttc", "arial.ttf", "NotoSansCJK-Regular.ttc", "NotoSansSC-Regular.otf", "wqy-microhei.ttc", "PingFang.ttc", "DejaVuSans.ttf")
        )
        prefixes = ("", "C:/Windows/Fonts/", "/usr/share/fonts/opentype/noto/", "/usr/share/fonts/truetype/wqy/", "/System/Library/Fonts/")
        font_obj = None
        for fname in candidates:
            for pref in prefixes:
                try:
                    font_obj = ImageFont.truetype(f"{pref}{fname}", key[0])
                    break
                except Exception:
                    continue
            if font_obj is not None:
                break
        if font_obj is None:
            font_obj = ImageFont.load_default()
        self._pil_font_cache[key] = font_obj
        return font_obj

    @staticmethod
    def _pil_text_size(draw: Any, text: str, font: Any) -> Tuple[int, int]:
        if not text:
            return 0, 0
        if hasattr(draw, "textbbox"):
            x0, y0, x1, y1 = draw.textbbox((0, 0), text, font=font)
            return max(0, int(x1 - x0)), max(0, int(y1 - y0))
        w, h = draw.textsize(text, font=font)
        return int(w), int(h)

    def _wrap_pil_text(self, draw: Any, text: str, font: Any, max_width: int) -> List[str]:
        if not text:
            return []
        max_w = max(40, int(max_width))
        out: List[str] = []
        for para in str(text).replace("\r\n", "\n").split("\n"):
            if not para:
                out.append("")
                continue
            cur = ""
            for ch in para:
                trial = cur + ch
                tw, _ = self._pil_text_size(draw, trial, font)
                if tw <= max_w or not cur:
                    cur = trial
                else:
                    out.append(cur)
                    cur = ch
            if cur:
                out.append(cur)
        return out

    @staticmethod
    def _pil_draw_text_shadow(draw: Any, xy: Tuple[float, float], text: str, font: Any, fill: Tuple[int, int, int, int],
                              anchor: str = "la", shadow: Tuple[int, int, int, int] = (0, 0, 0, 225)) -> None:
        x, y = xy
        try:
            draw.text((x + 1, y + 1), text, font=font, fill=shadow, anchor=anchor)
            draw.text((x, y), text, font=font, fill=fill, anchor=anchor)
        except Exception:
            draw.text((x + 1, y + 1), text, font=font, fill=shadow)
            draw.text((x, y), text, font=font, fill=fill)

    # ---- 无边框状态/效果图片加载与绘制 ----
    def _find_status_icon_path_by_name(
        self,
        name: str,
        explicit_icon: Optional[str] = None,
    ) -> Optional[Path]:
        cache_key = f"{name}|{explicit_icon or ''}"
        if cache_key in self._status_icon_path_cache:
            return self._status_icon_path_cache[cache_key]

        search_dirs = [
            self.root_dir / "sprites" / "statuses",
            self.root_dir / "sprites" / "effects",
            self.root_dir / "sprites" / "status",
            self.root_dir / "sprites",
            self.root_dir / "assets" / "sprites" / "statuses",
            self.root_dir / "assets" / "sprites" / "effects",
            self.root_dir / "assets" / "sprites",
            self.root_dir / "statuses",
            self.root_dir / "assets" / "statuses",
            self.root_dir / "icons",
            self.root_dir / "assets" / "icons",
            self.root_dir / "ui" / "statuses",
            self.portrait_dir / "statuses",
        ]
        cands: List[Path] = []
        if explicit_icon:
            ep = Path(str(explicit_icon))
            cands.append(ep)
            for d in search_dirs:
                cands.append(d / ep)
        for d in search_dirs:
            if d.exists() and d.is_dir():
                for ext in PIL_EXTS:
                    cands.append(d / f"{name}{ext}")
        found: Optional[Path] = None
        for p in cands:
            if p.exists() and p.is_file() and p.suffix.lower() in PIL_EXTS:
                found = self._safe_resolve(p)
                break
        self._status_icon_path_cache[cache_key] = found
        return found

    def _find_status_icon_path(self, status: StatusEffect) -> Optional[Path]:
        explicit = (
            getattr(status, "icon", None)
            or getattr(status, "icon_path", None)
            or (status.data.get("icon") if isinstance(getattr(status, "data", None), dict) else None)
        )
        return self._find_status_icon_path_by_name(status.name, str(explicit) if explicit else None)

    def _render_status_icon_rgba_by_name(
        self,
        name: str,
        category: str,
        box_size: int,
        dimmed: bool = False,
        explicit_icon: Optional[str] = None,
    ) -> Optional[Any]:
        if not _HAS_PIL or Image is None or ImageDraw is None:
            return None
        box_size = max(18, int(box_size))
        key = (name, category, box_size, bool(dimmed), explicit_icon)
        if key in self._status_icon_rgba_cache:
            return self._status_icon_rgba_cache[key]

        icon_path = self._find_status_icon_path_by_name(name, explicit_icon)
        img = Image.new("RGBA", (box_size, box_size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)

        loaded_ext = False
        if icon_path is not None:
            try:
                with Image.open(icon_path) as im:
                    src = im.convert("RGBA")
                bbox = src.getchannel("A").getbbox()
                if bbox is not None:
                    src = src.crop(bbox)
                sc = min(box_size / max(1, src.width), box_size / max(1, src.height))
                nw, nh = max(1, int(round(src.width * sc))), max(1, int(round(src.height * sc)))
                res_attr = getattr(Image, "Resampling", Image)
                resized = src.resize((nw, nh), getattr(res_attr, "LANCZOS", Image.BICUBIC))
                ox = (box_size - nw) // 2
                oy = (box_size - nh) // 2
                img.paste(resized, (ox, oy), resized)
                loaded_ext = True
            except Exception:
                loaded_ext = False

        if not loaded_ext:
            cx, cy = box_size * 0.5, box_size * 0.5
            r = box_size * 0.42
            is_debuff = (category == "debuff")

            if name == "烧伤":
                draw.polygon([
                    (cx, cy - r * 1.05), (cx + r * 0.72, cy - r * 0.08), (cx + r * 0.85, cy + r * 0.52),
                    (cx + r * 0.35, cy + r * 0.98), (cx - r * 0.35, cy + r * 0.98),
                    (cx - r * 0.85, cy + r * 0.52), (cx - r * 0.65, cy - r * 0.22),
                ], fill=(255, 94, 42, 255), outline=(255, 200, 110, 255))
                draw.polygon([
                    (cx, cy - r * 0.42), (cx + r * 0.38, cy + r * 0.32),
                    (cx, cy + r * 0.78), (cx - r * 0.38, cy + r * 0.32),
                ], fill=(255, 224, 102, 255))
            elif name == "流血":
                draw.polygon([
                    (cx, cy - r * 1.02), (cx + r * 0.76, cy + r * 0.20),
                    (cx + r * 0.54, cy + r * 0.86), (cx, cy + r * 1.00),
                    (cx - r * 0.54, cy + r * 0.86), (cx - r * 0.76, cy + r * 0.20),
                ], fill=(224, 44, 58, 255), outline=(255, 160, 168, 255))
                draw.ellipse((cx - r * 0.34, cy + r * 0.14, cx + r * 0.08, cy + r * 0.56), fill=(255, 195, 200, 225))
            elif name == "震颤":
                for mul, col in ((0.96, (255, 178, 56, 255)), (0.60, (255, 226, 128, 255))):
                    rr = r * mul
                    draw.ellipse((cx - rr, cy - rr, cx + rr, cy + rr), outline=col, width=max(2, int(box_size * 0.10)))
                draw.ellipse((cx - r * 0.24, cy - r * 0.24, cx + r * 0.24, cy + r * 0.24), fill=(255, 240, 180, 255))
            elif name == "破裂":
                pts = [
                    (cx - r * 0.88, cy - r * 0.68), (cx - r * 0.15, cy - r * 0.15), (cx + r * 0.44, cy - r * 0.92),
                    (cx + r * 0.15, cy + r * 0.05), (cx + r * 0.92, cy + r * 0.64), (cx - r * 0.1, cy + r * 0.3),
                    (cx - r * 0.64, cy + r * 0.92), (cx - r * 0.4, cy + r * 0.05),
                ]
                draw.polygon(pts, fill=(44, 212, 218, 255), outline=(188, 255, 252, 255))
            elif name == "腐蚀":
                draw.ellipse((cx - r * 0.78, cy - r * 0.68, cx + r * 0.44, cy + r * 0.54), fill=(166, 72, 216, 255), outline=(212, 255, 118, 255))
                draw.ellipse((cx + r * 0.08, cy + r * 0.04, cx + r * 0.90, cy + r * 0.86), fill=(154, 232, 68, 255), outline=(232, 255, 178, 255))
                draw.ellipse((cx - r * 0.62, cy + r * 0.30, cx - r * 0.12, cy + r * 0.82), fill=(184, 96, 235, 255))
            elif name == "呼吸":
                draw.arc((cx - r * 0.92, cy - r * 0.92, cx + r * 0.92, cy + r * 0.92), start=20, end=290, fill=(104, 232, 238, 255), width=max(2, int(box_size * 0.12)))
                draw.arc((cx - r * 0.52, cy - r * 0.52, cx + r * 0.52, cy + r * 0.52), start=180, end=90, fill=(214, 252, 255, 255), width=max(2, int(box_size * 0.10)))
            elif name == "充能":
                draw.polygon([
                    (cx + r * 0.25, cy - r * 1.02), (cx - r * 0.56, cy + r * 0.08),
                    (cx - r * 0.04, cy + r * 0.08), (cx - r * 0.28, cy + r * 1.04),
                    (cx + r * 0.60, cy - r * 0.12), (cx + r * 0.06, cy - r * 0.12),
                ], fill=(78, 206, 255, 255), outline=(255, 248, 168, 255))
            elif name == "守护":
                draw.polygon([
                    (cx - r * 0.80, cy - r * 0.80), (cx + r * 0.80, cy - r * 0.80),
                    (cx + r * 0.80, cy + r * 0.10), (cx, cy + r * 0.98), (cx - r * 0.80, cy + r * 0.10),
                ], fill=(72, 164, 248, 255), outline=(206, 236, 255, 255))
                draw.line((cx, cy - r * 0.62, cx, cy + r * 0.78), fill=(224, 244, 255, 235), width=max(1, int(box_size * 0.08)))
            elif name in ("强壮", "伤害提升", "硬币威力强化"):
                draw.polygon([
                    (cx, cy - r * 0.98), (cx + r * 0.84, cy - r * 0.05), (cx + r * 0.34, cy - r * 0.05),
                    (cx + r * 0.34, cy + r * 0.90), (cx - r * 0.34, cy + r * 0.90),
                    (cx - r * 0.34, cy - r * 0.05), (cx - r * 0.84, cy - r * 0.05),
                ], fill=(242, 164, 62, 255) if name != "强壮" else (246, 112, 74, 255), outline=(255, 242, 182, 255))
            elif name in ("虚弱", "伤害下降", "硬币威力弱化"):
                draw.polygon([
                    (cx, cy + r * 0.98), (cx + r * 0.84, cy + r * 0.05), (cx + r * 0.34, cy + r * 0.05),
                    (cx + r * 0.34, cy - r * 0.90), (cx - r * 0.34, cy - r * 0.90),
                    (cx - r * 0.34, cy + r * 0.05), (cx - r * 0.84, cy + r * 0.05),
                ], fill=(144, 116, 206, 255), outline=(218, 204, 246, 255))
            elif name == "易损":
                draw.polygon([(cx, cy - r * 0.95), (cx + r * 0.95, cy), (cx, cy + r * 0.95), (cx - r * 0.95, cy)], fill=(232, 72, 86, 255), outline=(255, 198, 204, 255))
                draw.line((cx - r * 0.42, cy - r * 0.42, cx + r * 0.42, cy + r * 0.42), fill=(40, 12, 16, 255), width=max(2, int(box_size * 0.09)))
            elif name == "麻痹":
                pts = []
                for k in range(8):
                    ang = k * math.pi / 4.0
                    rr = r * (0.98 if k % 2 == 0 else 0.42)
                    pts.append((cx + math.cos(ang) * rr, cy + math.sin(ang) * rr))
                draw.polygon(pts, fill=(252, 224, 72, 255), outline=(216, 152, 255, 255))
            else:
                in_c = (232, 92, 106, 245) if is_debuff else ((76, 192, 130, 245) if category == "buff" else (232, 186, 90, 245))
                draw.polygon([(cx, cy - r * 0.95), (cx + r * 0.95, cy), (cx, cy + r * 0.95), (cx - r * 0.95, cy)], fill=in_c, outline=(255, 244, 224, 245))
                fnt = self._get_pil_font(max(9, int(box_size * 0.36)), bold=True)
                em = name[:2] if len(name) >= 2 and box_size >= 30 else name[:1]
                self._pil_draw_text_shadow(draw, (cx, cy), em, fnt, (255, 250, 240, 255), anchor="mm")

        if dimmed:
            r_c, g_c, b_c, a_c = img.split()
            r_c = r_c.point(lambda v: int(v * 0.45))
            g_c = g_c.point(lambda v: int(v * 0.45))
            b_c = b_c.point(lambda v: int(v * 0.45))
            a_c = a_c.point(lambda v: int(v * 0.65))
            img = Image.merge("RGBA", (r_c, g_c, b_c, a_c))

        while len(self._status_icon_rgba_cache) >= 400:
            self._status_icon_rgba_cache.pop(next(iter(self._status_icon_rgba_cache)))
        self._status_icon_rgba_cache[key] = img
        return img

    def _get_status_icon_photo_by_name(
        self,
        name: str,
        category: str,
        box_size: int,
        dimmed: bool = False,
        explicit_icon: Optional[str] = None,
    ) -> Optional[Any]:
        if not _HAS_PIL or ImageTk is None:
            return None
        box_size = max(18, int(box_size))
        key = (name, category, box_size, bool(dimmed), explicit_icon)
        if key in self._status_icon_photo_cache:
            return self._status_icon_photo_cache[key]
        rgba = self._render_status_icon_rgba_by_name(name, category, box_size, dimmed=dimmed, explicit_icon=explicit_icon)
        if rgba is None:
            return None
        photo = ImageTk.PhotoImage(rgba)
        while len(self._status_icon_photo_cache) >= 400:
            self._status_icon_photo_cache.pop(next(iter(self._status_icon_photo_cache)))
        self._status_icon_photo_cache[key] = photo
        return photo

    def _get_status_icon_photo(self, status: StatusEffect, box_size: int, dimmed: bool = False) -> Optional[Any]:
        explicit = (
            getattr(status, "icon", None)
            or getattr(status, "icon_path", None)
            or (status.data.get("icon") if isinstance(getattr(status, "data", None), dict) else None)
        )
        return self._get_status_icon_photo_by_name(
            status.name,
            status.category,
            box_size,
            dimmed=dimmed,
            explicit_icon=str(explicit) if explicit else None,
        )

    def _resolve_damage_status_info(
        self,
        source_type: str,
        target: Optional[Character] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Optional[str], str, str]:
        if isinstance(extra, dict) and extra.get("status_name"):
            sname = str(extra["status_name"])
            return sname, str(extra.get("status_category", "debuff")), "#E8BA5A"

        builtin_map = {
            "dot_burn": ("烧伤", "debuff", "#FF7838"),
            "dot_burn_trigger": ("烧伤", "debuff", "#FF7838"),
            "dot_corrosion_end": ("腐蚀", "debuff", "#A4E854"),
            "dot_corrosion_hit": ("腐蚀", "debuff", "#B37FEB"),
            "dot_corrosion": ("腐蚀", "debuff", "#A4E854"),
            "dot_bleed": ("流血", "debuff", "#E0465A"),
            "dot_rupture": ("破裂", "debuff", "#38D3D3"),
            "dot_tremor_burst": ("震颤", "debuff", "#E8BA5A"),
            "dot_tremor": ("震颤", "debuff", "#E8BA5A"),
        }
        st_l = (source_type or "").strip()
        if st_l in builtin_map:
            return builtin_map[st_l]

        if st_l.startswith(("dot_", "status_")):
            cand = st_l
            for pref in ("dot_", "status_"):
                if cand.startswith(pref):
                    cand = cand[len(pref):]
                    break
            for suf in ("_end", "_hit", "_burst", "_trigger"):
                if cand.endswith(suf) and len(cand) > len(suf):
                    cand = cand[:-len(suf)]
                    break
            en_map = {
                "burn": ("烧伤", "#FF7838"),
                "corrosion": ("腐蚀", "#A4E854"),
                "bleed": ("流血", "#E0465A"),
                "rupture": ("破裂", "#38D3D3"),
                "tremor": ("震颤", "#E8BA5A"),
            }
            if cand in en_map:
                return en_map[cand][0], "debuff", en_map[cand][1]
            if cand:
                cat = "debuff"
                if target is not None:
                    st_obj = target.get_status(cand)
                    if st_obj is not None:
                        cat = st_obj.category
                return cand, cat, "#E8BA5A"

        if st_l and st_l not in ("skill", "aoe", "unbreakable", "pursuit", "bonus", "additional", "extra", "追加伤害"):
            if (target is not None and target.get_status(st_l) is not None) or self._find_status_icon_path_by_name(st_l) is not None:
                st_obj = target.get_status(st_l) if target is not None else None
                return st_l, (st_obj.category if st_obj is not None else "debuff"), "#E8BA5A"

        return None, "neutral", ACCENT_RED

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

    # ---- 游戏内设置界面 ----
    def _close_settings_dialog(self) -> None:
        if self._ingame_modal_kind == "settings":
            self._close_ingame_modal()

    def _toggle_settings_dialog(self) -> None:
        if self._ingame_modal_kind == "settings":
            self._close_ingame_modal()
        else:
            self._open_settings_dialog()

    def _on_toggle_attack_lines(self) -> None:
        self._update_setup_settings_summary()
        if hasattr(self, "arena_canvas") and self.arena_canvas.winfo_exists():
            self._draw_arena()

    def _open_settings_dialog(self) -> None:
        if self._ingame_modal_kind == "settings":
            return
        dlg = self._open_ingame_modal("settings", width=500, border_color=ACCENT_GOLD)
        in_active = self.engine is not None and not self._battle_finished
        on_setup = hasattr(self, "setup_settings_lbl") and self.setup_settings_lbl.winfo_exists()

        hdr = tk.Frame(dlg, bg=BG_CARD, padx=18, pady=12)
        hdr.pack(fill=tk.X)
        tk.Label(hdr, text="⚙ 战斗与操控设置", bg=BG_CARD, fg=ACCENT_GOLD, font=(FONT_NAME, 13, "bold"), anchor="w").pack(side=tk.LEFT)
        tk.Label(hdr, text="[Esc 关闭]", bg=BG_CARD, fg=FG_MUTED, font=(FONT_NAME, 9)).pack(side=tk.RIGHT)

        body = tk.Frame(dlg, bg=BG_PANEL, padx=20, pady=14)
        body.pack(fill=tk.BOTH, expand=True)

        mode_box = tk.Frame(body, bg=BG_CARD, padx=14, pady=12, highlightbackground=BORDER_COLOR, highlightthickness=1)
        mode_box.pack(fill=tk.X, pady=(0, 12))
        tk.Label(mode_box, text="操控模式" + ("（战中切换立即生效）" if in_active else ""),
                 bg=BG_CARD, fg=ACCENT_GOLD, font=(FONT_NAME, 10, "bold"), anchor="w").pack(fill=tk.X, pady=(0, 6))

        def _on_mode_picked() -> None:
            self._switch_runtime_mode(self.mode_var.get()) if in_active else self._update_setup_settings_summary()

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
        tk.Label(misc_box, text="运镜、线条、投掷与音效", bg=BG_CARD, fg=ACCENT_BLUE, font=(FONT_NAME, 10, "bold"), anchor="w").pack(fill=tk.X, pady=(0, 6))

        if in_active and self.engine is not None:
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

        tk.Checkbutton(misc_box, text="开启战斗动态运镜（跟随与距离缩放）", variable=self.enable_camera_var,
                       command=self._update_setup_settings_summary, bg=BG_CARD, fg=ACCENT_GOLD, selectcolor=BG_DARK,
                       activebackground=BG_CARD, activeforeground=ACCENT_GOLD, font=(FONT_NAME, 10), anchor="w", cursor="hand2").pack(fill=tk.X, pady=3)

        tk.Checkbutton(misc_box, text="显示攻击指示线条（弧线连线与指向箭头）", variable=self.show_attack_lines_var,
                       command=self._on_toggle_attack_lines, bg=BG_CARD, fg=ACCENT_CYAN, selectcolor=BG_DARK,
                       activebackground=BG_CARD, activeforeground=ACCENT_CYAN, font=(FONT_NAME, 10), anchor="w", cursor="hand2").pack(fill=tk.X, pady=3)

        def _toggle_fs_setting() -> None:
            self._update_setup_settings_summary()
            if self._in_battle_page:
                self._set_fullscreen_mode(bool(self.battle_fullscreen_var.get()))

        tk.Checkbutton(misc_box, text="战斗场景全屏显示 [快捷键 F11]", variable=self.battle_fullscreen_var,
                       command=_toggle_fs_setting, bg=BG_CARD, fg=FG_TEXT, selectcolor=BG_DARK,
                       activebackground=BG_CARD, activeforeground=ACCENT_GOLD, font=(FONT_NAME, 10), anchor="w", cursor="hand2").pack(fill=tk.X, pady=3)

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

        tk.Button(body, text="完成 / 关闭 [Esc]", command=self._close_ingame_modal, bg=ACCENT_GOLD, fg="#111",
                  relief=tk.FLAT, padx=20, pady=8, font=(FONT_NAME, 10, "bold"), cursor="hand2").pack(fill=tk.X)

    def _update_setup_settings_summary(self) -> None:
        if hasattr(self, "setup_settings_lbl") and self.setup_settings_lbl.winfo_exists():
            m_txt = MODE_LABELS.get(self.mode_var.get(), self.mode_var.get())
            self.setup_settings_lbl.config(
                text=f"操控: {m_txt} | 自动: {'开' if self.auto_roll_var.get() else '关'} | 运镜: {'开' if self.enable_camera_var.get() else '关'} | 线条: {'开' if self.show_attack_lines_var.get() else '关'}"
            )

    # ---- 页面 1：战前阵容配置 ----
    def build_setup_page(self) -> None:
        self._in_battle_page = False
        self._set_fullscreen_mode(False)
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
            self._show_alert_modal("无法加入", f"该文件不是有效的角色卡：\n{path.name}", ACCENT_GOLD)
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
            self._show_alert_modal("加载失败", f"所选文件不是有效的角色卡：\n{p}", ACCENT_RED)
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
        if len(self.p1_paths) + len(self.p2_paths) + len(self.neutral_paths) < 2:
            self._show_alert_modal("阵容不完整", "至少需要 2 名单位才能开战（例如 P1 vs P2，或包含中立单位）！", ACCENT_GOLD)
            return
        roster: List[Character] = []
        name_counts: Dict[str, int] = {}
        try:
            for team, paths, is_neu in (("P1", self.p1_paths, False), ("P2", self.p2_paths, False), ("中立", self.neutral_paths, True)):
                for idx, path in enumerate(paths, start=1):
                    char = load_character_from_file(path, team=team, search_dir=self.char_dir, **({"is_neutral": True} if is_neu else {}))
                    tag = _char_team_tag(char)
                    char.char_id = f"{char.char_id}_{tag}_{idx}"
                    char.custom_state["_source_path"] = str(self._safe_resolve(path))
                    char.custom_state["_orig_name"] = char.name
                    name_counts[char.name] = name_counts.get(char.name, 0) + 1
                    roster.append(char)

            factions = {f"NEUTRAL:{id(c)}" if getattr(c, "is_neutral", False) else c.team for c in roster if c.alive}
            if len(factions) < 2:
                self._show_alert_modal("无法开战", "所有角色属于同一阵营！请至少配置 2 个敌对阵营或加入中立单位。", ACCENT_GOLD)
                return

            seen_cnt: Dict[str, int] = {}
            for c in roster:
                if name_counts[c.name] > 1:
                    seen_cnt[c.name] = seen_cnt.get(c.name, 0) + 1
                    c.name = f"{c.name}#{seen_cnt[c.name]}({_char_team_tag(c)})"
            self._start_battle(roster)
        except Exception as exc:
            self._show_alert_modal("启动战斗失败", f"{exc}\n\n{traceback.format_exc()}", ACCENT_RED)

    # ---- 页面 2：全屏 2D 打斗舞台 + 浮空叠层 UI ----
    def build_battle_page(self) -> None:
        self._in_battle_page = True
        self._clear_container()
        self._set_fullscreen_mode(bool(self.battle_fullscreen_var.get()))

        self.arena_canvas = tk.Canvas(self.container, bg="#141824", highlightthickness=0, bd=0)
        self.arena_canvas.place(relx=0.0, rely=0.0, relwidth=1.0, relheight=1.0)
        self.arena_canvas.bind("<Configure>", lambda _e: self._on_arena_resize())
        self._last_arena_cursor = ""

        hud_left = tk.Frame(self.container, bg="#131722", padx=12, pady=6, highlightbackground=BORDER_COLOR, highlightthickness=1)
        hud_left.place(x=14, y=10, anchor="nw")
        self.round_lbl = tk.Label(hud_left, text="正在初始化...", bg="#131722", fg=ACCENT_GOLD, font=(FONT_NAME, 11, "bold"))
        self.round_lbl.pack(side=tk.LEFT)
        self.phase_lbl = tk.Label(hud_left, text="[准备中]", bg=BG_CARD, fg=ACCENT_BLUE, padx=8, pady=1, font=(FONT_NAME, 9, "bold"))
        self.phase_lbl.pack(side=tk.LEFT, padx=10)
        self.bgm_lbl = tk.Label(hud_left, text="♪ 无", bg="#131722", fg=ACCENT_PURPLE, font=(FONT_NAME, 9, "bold"))
        self.bgm_lbl.pack(side=tk.LEFT, padx=(0, 8))
        self.battle_mode_lbl = tk.Label(hud_left, text="", bg="#131722", fg=ACCENT_BLUE, font=(FONT_NAME, 8, "bold"))
        self.battle_mode_lbl.pack(side=tk.LEFT)

        hud_right = tk.Frame(self.container, bg="#131722", padx=8, pady=5, highlightbackground=BORDER_COLOR, highlightthickness=1)
        hud_right.place(relx=1.0, x=-14, y=10, anchor="ne")
        self.pause_btn = tk.Button(hud_right, text="暂停 [Space]", command=self._on_toggle_pause, bg=BG_INPUT, fg=FG_TEXT, relief=tk.FLAT, padx=9, pady=3, font=(FONT_NAME, 8, "bold"), cursor="hand2", takefocus=0)
        self.pause_btn.pack(side=tk.LEFT, padx=2)
        self.auto_btn = tk.Button(hud_right, text="自动: 关 [A]", command=self._on_toggle_auto, bg=BG_INPUT, fg=FG_TEXT, relief=tk.FLAT, padx=9, pady=3, font=(FONT_NAME, 8, "bold"), cursor="hand2", takefocus=0)
        self.auto_btn.pack(side=tk.LEFT, padx=2)
        self.log_toggle_btn = tk.Button(hud_right, text="📜 日志", command=self._toggle_log_drawer, bg=BG_INPUT, fg=FG_MUTED, relief=tk.FLAT, padx=9, pady=3, font=(FONT_NAME, 8, "bold"), cursor="hand2", takefocus=0)
        self.log_toggle_btn.pack(side=tk.LEFT, padx=2)
        self.settings_btn = tk.Button(hud_right, text="⚙ 设置 [Esc]", command=self._open_settings_dialog, bg=BG_INPUT, fg=FG_TEXT, relief=tk.FLAT, padx=9, pady=3, font=(FONT_NAME, 8, "bold"), cursor="hand2", takefocus=0)
        self.settings_btn.pack(side=tk.LEFT, padx=2)
        self.fs_btn = tk.Button(hud_right, text="⛶ 窗口 [F11]" if self.battle_fullscreen_var.get() else "⛶ 全屏 [F11]",
                                command=self._toggle_fullscreen_btn, bg=BG_INPUT, fg=FG_TEXT, relief=tk.FLAT, padx=9, pady=3, font=(FONT_NAME, 8, "bold"), cursor="hand2", takefocus=0)
        self.fs_btn.pack(side=tk.LEFT, padx=2)
        self.takeover_btn = tk.Button(hud_right, text="▶ 接管P1", command=self._on_takeover_manual, bg=BG_INPUT, fg=FG_MUTED, relief=tk.FLAT, padx=9, pady=3, font=(FONT_NAME, 8, "bold"), cursor="hand2", takefocus=0)
        self.takeover_btn.pack(side=tk.LEFT, padx=2)
        tk.Button(hud_right, text="返回", command=self._abort_and_return_setup, bg=BG_INPUT, fg=ACCENT_RED, relief=tk.FLAT, padx=9, pady=3, font=(FONT_NAME, 8, "bold"), cursor="hand2", takefocus=0).pack(side=tk.LEFT, padx=(4, 0))

        self.roll_pill = tk.Frame(self.container, bg="#141824", padx=14, pady=6, highlightbackground=ACCENT_GOLD, highlightthickness=1)
        self.roll_actor_lbl = tk.Label(self.roll_pill, text="", bg="#141824", fg=ACCENT_GOLD, font=(FONT_NAME, 10, "bold"))
        self.roll_actor_lbl.pack(side=tk.LEFT)
        self.coins_wrap = tk.Frame(self.roll_pill, bg="#141824")
        self.coins_wrap.pack(side=tk.LEFT, padx=12)
        self.roll_score_lbl = tk.Label(self.roll_pill, text="点数: -", bg="#141824", fg=FG_TEXT, font=(FONT_NAME, 11, "bold"))
        self.roll_score_lbl.pack(side=tk.LEFT, padx=8)
        self.reveal_btn = tk.Button(self.roll_pill, text="揭晓硬币 [Space]", command=self._on_reveal_clicked, state=tk.DISABLED,
                                    bg=BG_INPUT, fg=FG_MUTED, relief=tk.FLAT, padx=12, pady=3, font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0)
        self.reveal_btn.pack(side=tk.LEFT, padx=(6, 0))

        self.dock_frame = tk.Frame(self.container, bg="#141824", padx=14, pady=8, highlightbackground=BORDER_COLOR, highlightthickness=1)
        dock_hdr = tk.Frame(self.dock_frame, bg="#141824")
        dock_hdr.pack(fill=tk.X)
        self.action_title_lbl = tk.Label(dock_hdr, text="等待角色行动...", bg="#141824", fg=ACCENT_GOLD, font=(FONT_NAME, 10, "bold"))
        self.action_title_lbl.pack(side=tk.LEFT)
        self.action_info_lbl = tk.Label(dock_hdr, text="", bg="#141824", fg=FG_MUTED, font=(FONT_NAME, 9), anchor="w")
        self.action_info_lbl.pack(side=tk.LEFT, padx=12, fill=tk.X, expand=True)
        self.selected_chips_frame = tk.Frame(self.dock_frame, bg="#141824")

        dock_wrap = tk.Frame(self.dock_frame, bg="#141824")
        dock_wrap.pack(fill=tk.BOTH, expand=True, pady=(4, 0))
        self.dock_canvas_wrap = dock_wrap
        self.dock_canvas = tk.Canvas(dock_wrap, bg="#141824", highlightthickness=0, height=130)
        dock_scroll = tk.Scrollbar(dock_wrap, orient=tk.VERTICAL, command=self.dock_canvas.yview)
        self.dock_inner = tk.Frame(self.dock_canvas, bg="#141824")
        self.dock_inner.bind("<Configure>", lambda _e: self._sync_canvas_scrollregion(self.dock_canvas))
        self._dock_win_id = self.dock_canvas.create_window((0, 0), window=self.dock_inner, anchor="nw")
        self.dock_canvas.bind("<Configure>", lambda e: (self.dock_canvas.itemconfigure(self._dock_win_id, width=e.width), self._sync_canvas_scrollregion(self.dock_canvas)))
        self.dock_canvas.configure(yscrollcommand=dock_scroll.set)
        self.dock_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        dock_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self._bind_mousewheel(self.dock_canvas)
        for w in (self.dock_frame, dock_hdr, self.action_title_lbl, self.action_info_lbl, self.dock_canvas, self.dock_inner):
            self._bind_right_click(w, self._on_dock_right_click)

        self.log_frame = tk.Frame(self.container, bg=BG_PANEL, padx=10, pady=8, highlightbackground=ACCENT_BLUE, highlightthickness=1)
        log_hdr = tk.Frame(self.log_frame, bg=BG_PANEL)
        log_hdr.pack(fill=tk.X)
        tk.Label(log_hdr, text="📜 战斗详细记录", bg=BG_PANEL, fg=ACCENT_GOLD, font=(FONT_NAME, 10, "bold")).pack(side=tk.LEFT)
        tk.Button(log_hdr, text="✕ 收起", command=self._toggle_log_drawer, bg=BG_INPUT, fg=FG_MUTED, relief=tk.FLAT, padx=8, pady=2, font=(FONT_NAME, 8, "bold"), cursor="hand2", takefocus=0).pack(side=tk.RIGHT)
        log_box = tk.Frame(self.log_frame, bg="#0D0E13")
        log_box.pack(fill=tk.BOTH, expand=True, pady=(6, 0))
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

    def _show_dock_overlay(self, relwidth: float = 0.74, height: int = 195) -> None:
        if not hasattr(self, "dock_frame") or not self.dock_frame.winfo_exists():
            return
        self.dock_canvas.config(height=max(46, height - 48))
        self.dock_frame.place(relx=0.5, rely=0.985, anchor="s", relwidth=relwidth, height=height)
        self.dock_frame.lift()
        if self._ingame_modal is not None and self._ingame_modal.winfo_exists():
            self._ingame_modal.lift()

    def _hide_dock_overlay(self) -> None:
        if hasattr(self, "dock_frame") and self.dock_frame.winfo_exists():
            self.dock_frame.place_forget()

    def _show_roll_pill(self) -> None:
        if hasattr(self, "roll_pill") and self.roll_pill.winfo_exists():
            self.roll_pill.place(relx=0.5, y=54, anchor="n")
            self.roll_pill.lift()

    def _hide_roll_pill(self) -> None:
        if hasattr(self, "roll_pill") and self.roll_pill.winfo_exists():
            self.roll_pill.place_forget()

    def _toggle_log_drawer(self) -> None:
        if not hasattr(self, "log_frame"):
            return
        if self._log_visible:
            self.log_frame.place_forget()
            self._log_visible = False
            self.log_toggle_btn.config(bg=BG_INPUT, fg=FG_MUTED)
        else:
            self.log_frame.place(relx=0.99, y=52, anchor="ne", relwidth=0.38, relheight=0.56)
            self.log_frame.lift()
            self._log_visible = True
            self.log_toggle_btn.config(bg=ACCENT_BLUE, fg="#FFF")
        self.root.focus_set()

    # ---- 启动战斗与事件同步 ----
    def _start_battle(self, roster: List[Character]) -> None:
        self._close_ingame_modal(run_cancel=False)
        self._abort_flag = self._battle_finished = self._paused = False
        self._pause_event.set()
        self._inspect_pause_event.set()
        self._saved_phase_before_pause = None
        self._waiting_coin = self._waiting_clash_coin = self._waiting_clash_start = self._selection_phase_active = self._can_undo_now = False
        self._undo_requested = self._auto_open_skills_on_next_request = self._delegate_to_ai_requested = False
        self._undo_target_action = self._pending_action_ctx = self._current_chosen_skill = None
        self._confirm_selections, self._current_target_candidates = [], []

        self._clash_capture_active = False
        self._clash_last_captured_action_id = None
        self._clash_captured_coins_meta.clear()
        self._clash_active_capture = None
        self._clash_captured_rolls.clear()
        self._clash_range_event.set()
        self._clash_approach_done_event.set()
        self._clash_hud_states.clear()
        self._clash_icon_cache.clear()
        self._clash_banner_cache.clear()
        self._clash_coin_spin_cache.clear()
        self._clash_coin_state_cache.clear()
        self._clash_coin_toss_cache.clear()
        self._solo_hud_actor_id = None
        self._turn_clash_time = 0.0
        self._clash_in_progress = False

        self._inspect_state = None
        self._inspect_saved_cam = None
        self._inspect_returning_cam = None
        self._inspect_had_roll_pill = False
        self._inspect_ui_rects = {}
        self._inspect_status_hitboxes = []
        self._arena_combat_status_hitboxes = []
        self._inspect_panel_cache.clear()
        self._inspect_detail_cache.clear()
        self._inspect_bg_cache.clear()
        self._inspect_scrollbar_drag = None
        self._status_icon_path_cache.clear()
        self._status_icon_rgba_cache.clear()
        self._status_icon_photo_cache.clear()

        self._in_turn_end_phase = False
        self._turn_end_dot_hits = 0
        self._post_turn_end_pursuit_pending = False
        self._turn_blackout_state = None
        self._turn_blackout_hold = False

        self._anim_event.set()
        self._active_anim = self._clashing_pair = self._focus_actor_ids = self._pending_offensive_action_id = self._arena_mouse_pos = None
        self._arena_actors.clear()
        self._arena_hitboxes, self._arena_slot_hitboxes = [], []
        self._arena_choice_slots.clear()
        self._arena_fx.clear()
        self._arena_shake_amp = 0.0
        self._cam_mode, self._cam_targets, self._cam_zoom, self._cam_desired_zoom = "idle", [], 1.0, 1.38
        self._last_drawn_cam_zoom = 1.0
        self._turn_banner_state = self._turn_banner_composed_rgba = None
        self._turn_banner_frames.clear()
        self._slot_photo_cache.clear()
        self._stage_bg_rgb_cache = None
        self._stage_bg_zoom_cache.clear()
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

        engine.events.subscribe(EventType.TURN_START, self._on_evt_turn_start_banner, priority=-90000)
        engine.events.subscribe(EventType.BEFORE_SELECT_ACTION, self._on_evt_selection_phase, priority=-90000)
        engine.events.subscribe(EventType.RESOLVE_MATCHUPS, self._on_evt_combat_phase, priority=-99998)
        engine.events.subscribe(EventType.AOE_CONTEST_START, self._on_evt_aoe_contest_start, priority=-99998)
        engine.events.subscribe(EventType.BEFORE_SKILL_ROLL, self._on_evt_capture_before_roll, priority=9999)
        engine.events.subscribe(EventType.CLASH_START, self._on_evt_clash_start, priority=50)
        engine.events.subscribe(EventType.CLASH_ROLL, self._on_evt_clash_roll, priority=50)
        engine.events.subscribe(EventType.CLASH_TIE, self._on_evt_clash_tie, priority=50)
        engine.events.subscribe(EventType.CLASH_CANCEL_99, self._on_evt_reset_in_place, priority=50)
        engine.events.subscribe(EventType.CLASH_LOSE, self._on_evt_clash_lose, priority=50)
        engine.events.subscribe(EventType.CLASH_WIN, self._on_evt_clash_win, priority=900)
        engine.events.subscribe(EventType.UNOPPOSED_ATTACK_START, self._on_evt_unopposed_start, priority=50)
        engine.events.subscribe(EventType.UNBREAKABLE_ATTACK_START, self._on_evt_unopposed_start, priority=50)
        engine.events.subscribe(EventType.AOE_START, self._on_evt_aoe_start, priority=50)
        engine.events.subscribe(EventType.AFTER_SKILL_ROLL, self._on_evt_after_skill_roll, priority=900)
        engine.events.subscribe(EventType.AFTER_TAKE_DAMAGE, self._on_evt_after_take_damage, priority=50)
        engine.events.subscribe(EventType.CHARACTER_DEATH, self._on_evt_char_death, priority=900)
        if hasattr(EventType, "ATTACK_END"):
            engine.events.subscribe(EventType.ATTACK_END, self._on_evt_reset_in_place, priority=900)
            engine.events.subscribe(EventType.ATTACK_END, self._on_evt_post_pursuit_check, priority=9500)
        engine.events.subscribe(EventType.AOE_END, self._on_evt_reset_in_place, priority=900)
        engine.events.subscribe(EventType.AOE_END, self._on_evt_post_pursuit_check, priority=9500)
        engine.events.subscribe(EventType.TURN_END, self._on_evt_turn_end_center, priority=-90000)
        engine.events.subscribe(EventType.TURN_END, self._on_evt_turn_end_outro, priority=9998)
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

    # ---- 2D 动画调度与运镜控制 ----
    def _trigger_anim_sync(self, kind: str, payload: Dict[str, Any]) -> None:
        self.check_abort()
        self.wait_if_paused()
        self._anim_event.clear()
        self.post_event("arena_anim", {"kind": kind, **payload})
        while not self._anim_event.wait(timeout=0.04):
            self.check_abort()

    def _focus_actors_sync(self, active_chars: List[Optional[Character]]) -> None:
        self._trigger_anim_sync("focus_fade", {"focus_ids": {id(c) for c in active_chars if c is not None}})

    def _focus_camera_actor_sync(self, actor: Optional[Character], zoom: float = 1.38) -> None:
        if actor is None or not self.enable_camera_var.get():
            return
        self._trigger_anim_sync("camera_focus", {"actor": actor, "zoom": zoom, "duration": 0.28})

    def _get_clash_speed_mult(self) -> float:
        return max(1.0, min(3.5, 1.0 + self._turn_clash_time * 0.22))

    def _get_clash_action_steps(self, char: Character, skill: Optional[Skill]) -> List[Tuple[str, int, float]]:
        n = self.sprite_mgr.get_pose_frame_count(char, "clash_action")
        if n > 0:
            return [*[("clash_action", i, 0.11) for i in range(n)], ("clash", 0, 0.08)]
        if self.sprite_mgr.has_pose(char, "clash"):
            return [("clash", 0, 0.10), ("windup", 0, 0.14), ("clash", 0, 0.10)]
        return [("idle", 0, 0.22)]

    def _resolve_skill_anim_plan(self, actor: Character, skill: Optional[Skill]) -> Dict[str, Any]:
        extra = dict(getattr(skill, "extra_data", None) or {}) if skill else {}
        cfg = self.sprite_mgr.get_skill_config(actor, skill)
        skip_approach = bool(extra.get("skip_approach", cfg.get("skip_approach", False)))
        hit_knockback = float(extra.get("hit_knockback", cfg.get("hit_knockback", 36.0)))
        nearby_knockback = float(extra.get("nearby_knockback", cfg.get("nearby_knockback", 0.0)))
        nearby_radius = float(extra.get("nearby_radius", cfg.get("nearby_radius", 420.0)))
        hit_cam_mode = str(extra.get("hit_cam_mode", cfg.get("hit_cam_mode", ""))).lower()
        hit_cam_zoom = float(extra.get("hit_cam_zoom", cfg.get("hit_cam_zoom", 0.88)))
        heavy_hit = bool(extra.get("heavy_hit", cfg.get("heavy_hit", hit_knockback >= 80.0)))
        custom_dir = extra.get("anim_dir") or extra.get("anim_frames") or cfg.get("frames")

        skill_pose, skill_files = self.sprite_mgr.resolve_skill_frames(actor, skill, custom_name=custom_dir)
        raw_steps = extra.get("anim_steps") or cfg.get("steps")
        default_dur = float(extra.get("anim_step_dur", 0.18))

        if isinstance(raw_steps, list) and raw_steps:
            norm_steps: List[Dict[str, Any]] = []
            for idx, item in enumerate(raw_steps):
                if not isinstance(item, dict):
                    continue
                is_hidden = bool(item.get("hidden", False))
                if item.get("pose"):
                    req_p = str(item["pose"])
                    fb_p = str(item.get("fallback_pose", "windup"))
                    if hasattr(self.sprite_mgr, "resolve_skill_pose_or_fallback") and "frame" not in item:
                        p_name, f_idx = self.sprite_mgr.resolve_skill_pose_or_fallback(
                            actor, skill, req_p, fallback=fb_p, custom_name=custom_dir
                        )
                    else:
                        p_name = req_p if (self.sprite_mgr.has_pose(actor, req_p) or not self.sprite_mgr.has_pose(actor, fb_p)) else fb_p
                        f_idx = self.sprite_mgr.find_frame_index(actor, p_name, item.get("frame", 0))
                elif skill_pose is not None and not is_hidden:
                    p_name = skill_pose
                    f_idx = self.sprite_mgr.find_frame_index(actor, p_name, item.get("frame", idx))
                else:
                    p_name = "windup" if idx == 0 else "attack"
                    if not self.sprite_mgr.has_pose(actor, p_name):
                        p_name = "attack" if self.sprite_mgr.has_pose(actor, "attack") else "idle"
                    f_idx = 0
                norm_steps.append({
                    "pose": p_name, "frame_idx": f_idx, "pos": str(item.get("pos", "self")).lower(),
                    "y_offset": float(item.get("y_offset", 0.0)), "hidden": is_hidden,
                    "smooth": bool(item.get("smooth", item.get("pos") == "self_air")),
                    "dur": max(0.04, float(item.get("dur", default_dur))), "knockback": float(item.get("knockback", 0.0)),
                    "fx": str(item.get("fx", "")).lower(), "lunge": float(item.get("lunge", 0.0)),
                    "cam": str(item.get("cam", "")).lower(),
                    "cam_zoom": (float(item["cam_zoom"]) if item.get("cam_zoom") is not None else None),
                })
            if norm_steps:
                return {
                    "steps": norm_steps, "hit_knockback": hit_knockback, "nearby_knockback": nearby_knockback,
                    "nearby_radius": nearby_radius, "hit_cam_mode": hit_cam_mode, "hit_cam_zoom": hit_cam_zoom,
                    "heavy_hit": heavy_hit, "skip_approach": skip_approach,
                }

        if skill_pose is not None and skill_files:
            n = len(skill_files)
            auto_steps = [{
                "pose": skill_pose, "frame_idx": i, "pos": "self", "y_offset": 0.0, "hidden": False, "smooth": False,
                "dur": default_dur, "knockback": 0.0, "fx": ("slash" if i == n - 1 else ""), "lunge": (24.0 if i == n - 1 else 0.0),
                "cam": "", "cam_zoom": None,
            } for i in range(n)]
            return {
                "steps": auto_steps, "hit_knockback": hit_knockback, "nearby_knockback": nearby_knockback,
                "nearby_radius": nearby_radius, "hit_cam_mode": hit_cam_mode, "hit_cam_zoom": hit_cam_zoom,
                "heavy_hit": heavy_hit, "skip_approach": skip_approach,
            }

        opt_a: List[Dict[str, Any]] = []
        if self.sprite_mgr.has_pose(actor, "windup"):
            opt_a.append({"pose": "windup", "frame_idx": 0, "pos": "self", "y_offset": 0.0, "hidden": False, "smooth": False, "dur": 0.26, "knockback": 0.0, "fx": "", "lunge": 0.0, "cam": "", "cam_zoom": None})
        atk_cnt = self.sprite_mgr.get_pose_frame_count(actor, "attack")
        if atk_cnt > 0:
            per_dur = max(0.12, 0.24 / atk_cnt)
            for i in range(atk_cnt):
                opt_a.append({"pose": "attack", "frame_idx": i, "pos": "self", "y_offset": 0.0, "hidden": False, "smooth": False, "dur": per_dur,
                              "knockback": 0.0, "fx": ("slash" if i == 0 else ""), "lunge": 30.0, "cam": "", "cam_zoom": None})
        if not opt_a:
            opt_a.append({"pose": "idle", "frame_idx": 0, "pos": "self", "y_offset": 0.0, "hidden": False, "smooth": False, "dur": 0.22, "knockback": 0.0, "fx": "slash", "lunge": 24.0, "cam": "", "cam_zoom": None})
        return {
            "steps": opt_a, "hit_knockback": hit_knockback, "nearby_knockback": nearby_knockback,
            "nearby_radius": nearby_radius, "hit_cam_mode": hit_cam_mode, "hit_cam_zoom": hit_cam_zoom,
            "heavy_hit": heavy_hit, "skip_approach": skip_approach,
        }

    def _trigger_skill_attack_anim(self, act: Action, target: Optional[Character]) -> None:
        plan = self._resolve_skill_anim_plan(act.actor, act.skill)
        act.extra["_anim_windup_done"] = True
        act.extra["_anim_hit_knockback"] = plan["hit_knockback"]
        act.extra["_anim_nearby_knockback"] = plan["nearby_knockback"]
        act.extra["_anim_nearby_radius"] = plan["nearby_radius"]
        act.extra["_anim_hit_cam_mode"] = plan["hit_cam_mode"]
        act.extra["_anim_hit_cam_zoom"] = plan["hit_cam_zoom"]
        act.extra["_anim_heavy_hit"] = plan["heavy_hit"]
        self._trigger_anim_sync("skill_anim_seq", {"attacker": act.actor, "target": target, "steps": plan["steps"]})

    def _on_evt_selection_phase(self, ctx: Any) -> None:
        self.post_event("selection_phase", None)

    def _on_evt_combat_phase(self, ctx: Any) -> None:
        self.post_event("combat_phase", None)

    def _on_evt_aoe_contest_start(self, ctx: Any) -> None:
        self.post_event("combat_phase", None)
        actions: List[Action] = list(ctx.data.get("actions") or [])
        if actions:
            self._focus_camera_actor_sync(actions[0].actor, zoom=1.36)

    def _on_evt_capture_before_roll(self, ctx: Any) -> None:
        if not self._clash_capture_active:
            return
        rs = ctx.data.get("roll_state") or {}
        act: Optional[Action] = rs.get("action")
        if act is not None:
            self._clash_last_captured_action_id = id(act)
            self._clash_captured_coins_meta[id(act)] = [
                {
                    "value": int(c.value),
                    "probability": float(c.probability),
                    "unbreakable": bool(c.unbreakable or (act.skill.unbreakable if act.skill else False)),
                }
                for c in (rs.get("coins") or ())
            ]

    def _on_evt_clash_start(self, ctx: Any) -> None:
        act1, act2 = ctx.data["action1"], ctx.data["action2"]
        self.post_event("combat_phase", None)
        if ctx.cancelled or not act1.actor.alive or not act2.actor.alive:
            return
        self._focus_actors_sync([act1.actor, act2.actor])

        self._clash_in_progress = True
        self._clash_capture_active = True
        self._clash_captured_rolls.clear()
        self._clash_captured_coins_meta.clear()
        self._clash_active_capture = None
        self._clash_range_event.clear()
        self._clash_approach_done_event.clear()

        self.post_event("arena_anim", {
            "kind": "clash_approach_async",
            "c1": act1.actor,
            "c2": act2.actor,
        })

    def _on_evt_clash_roll(self, ctx: Any) -> None:
        act1: Action = ctx.data["action1"]
        act2: Action = ctx.data["action2"]
        eng: CombatEngine = ctx.engine

        rec1: Optional[Dict[str, Any]] = None
        rec2: Optional[Dict[str, Any]] = None
        for rec in self._clash_captured_rolls:
            if rec1 is None and rec["actor"] is act1.actor and rec["skill"] is act1.skill:
                rec1 = rec
            elif rec2 is None and rec["actor"] is act2.actor and rec["skill"] is act2.skill:
                rec2 = rec
        if rec1 is None and len(self._clash_captured_rolls) >= 1:
            rec1 = self._clash_captured_rolls[0]
        if rec2 is None and len(self._clash_captured_rolls) >= 2:
            rec2 = self._clash_captured_rolls[1]
        self._clash_captured_rolls.clear()

        if rec1 is None:
            sk1 = act1.skill
            r1_val = int(ctx.data.get("roll1", 0))
            rec1 = {
                "actor": act1.actor, "skill": sk1, "base_power": int(sk1.base_power if sk1 else r1_val),
                "total_coins": len(sk1.coins) if sk1 else 0,
                "coins_meta": [{"value": int(c.value), "probability": float(c.probability), "unbreakable": bool(c.unbreakable or (sk1.unbreakable if sk1 else False))} for c in (sk1.coins if sk1 else ())],
                "results": [], "final_total": r1_val,
            }
        if rec2 is None:
            sk2 = act2.skill
            r2_val = int(ctx.data.get("roll2", 0))
            rec2 = {
                "actor": act2.actor, "skill": sk2, "base_power": int(sk2.base_power if sk2 else r2_val),
                "total_coins": len(sk2.coins) if sk2 else 0,
                "coins_meta": [{"value": int(c.value), "probability": float(c.probability), "unbreakable": bool(c.unbreakable or (sk2.unbreakable if sk2 else False))} for c in (sk2.coins if sk2 else ())],
                "results": [], "final_total": r2_val,
            }

        self.post_event("clash_hud_init", {
            "c1": act1.actor, "sk1": act1.skill, "base1": rec1["base_power"], "coins1": rec1["coins_meta"],
            "c2": act2.actor, "sk2": act2.skill, "base2": rec2["base_power"], "coins2": rec2["coins_meta"],
        })

        mode_str = "开启" if eng.auto_roll else "关闭"
        for rec in (rec1, rec2):
            sk = rec["skill"]
            if sk is None:
                continue
            if rec["total_coins"] == 0:
                eng.log(f"  [投掷] {rec['actor'].name} [{sk.name}] (基础值: {rec['base_power']}, 无变动值)")
            else:
                eng.log(f"  [投掷] {rec['actor'].name} [{sk.name}] (基础值: {rec['base_power']}, 共 {rec['total_coins']} 枚变动值 | 自动投掷: {mode_str})")

        while not self._clash_range_event.wait(timeout=0.03):
            self.check_abort()
            self.wait_if_paused()

        max_coins = max(len(rec1["results"]), len(rec2["results"]))
        for step_idx in range(max_coins):
            self.check_abort()
            self.wait_if_paused()
            spd = self._get_clash_speed_mult()
            if eng.auto_roll:
                try:
                    base_delay = max(0.06, float(self.delay_var.get()))
                except Exception:
                    base_delay = 0.16
                delay = max(0.03, base_delay / spd)
                end_t = time.monotonic() + delay
                while time.monotonic() < end_t:
                    self.check_abort()
                    self.wait_if_paused()
                    if not eng.auto_roll:
                        break
                    time.sleep(0.02)
            if not eng.auto_roll:
                self.wait_for_clash_coin({
                    "step_idx": step_idx + 1,
                    "max_coins": max_coins,
                    "c1_name": rec1["actor"].name,
                    "c2_name": rec2["actor"].name,
                })

            spd = self._get_clash_speed_mult()
            flip_dur = max(0.14, 0.40 / spd)
            res1 = rec1["results"][step_idx] if step_idx < len(rec1["results"]) else None
            res2 = rec2["results"][step_idx] if step_idx < len(rec2["results"]) else None

            self.post_event("clash_hud_step", {
                "step_idx": step_idx,
                "flip_dur": flip_dur,
                "c1": act1.actor, "res1": res1,
                "c2": act2.actor, "res2": res2,
            })

            for rec, res in ((rec1, res1), (rec2, res2)):
                if res is not None and rec["skill"] is not None:
                    face = f"正面 ({res['added_val']:+d})" if res["triggered"] else "反面 (+0)"
                    eng.log(
                        f"    [{rec['actor'].name}] 硬币 {res['coin_idx']}/{rec['total_coins']}: "
                        f"[{face}] -> 当前点数: {res['running_total']}"
                    )

        if max_coins > 0:
            end_t = time.monotonic() + max(0.14, 0.42 / self._get_clash_speed_mult())
            while time.monotonic() < end_t:
                self.check_abort()
                self.wait_if_paused()
                time.sleep(0.02)

        self.post_event("clash_hud_finalize", {
            "c1": act1.actor, "final1": rec1["final_total"],
            "c2": act2.actor, "final2": rec2["final_total"],
        })
        for rec in (rec1, rec2):
            if rec["skill"] is not None:
                eng.log(f"  [投掷结果] {rec['actor'].name} [{rec['skill'].name}] 最终点数: {rec['final_total']}")

        while not self._clash_approach_done_event.wait(timeout=0.03):
            self.check_abort()
            self.wait_if_paused()

        self._trigger_anim_sync("clash_exchange", {"c1": act1.actor, "c2": act2.actor, "sk1": act1.skill, "sk2": act2.skill})

    def _on_evt_clash_tie(self, ctx: Any) -> None:
        self._trigger_anim_sync("clash_tie", {"c1": ctx.data["action1"].actor, "c2": ctx.data["action2"].actor})

    def _on_evt_clash_lose(self, ctx: Any) -> None:
        loser_act: Action = ctx.data["loser_action"]
        self.post_event("clash_hud_remove", {"char": loser_act.actor})

    def _on_evt_clash_win(self, ctx: Any) -> None:
        self._clash_in_progress = False
        self._clash_capture_active = False
        self._clash_captured_rolls.clear()
        self._clashing_pair = None
        self._trigger_skill_attack_anim(ctx.data["winner_action"], ctx.data["loser_action"].actor)

    def _on_evt_unopposed_start(self, ctx: Any) -> None:
        self._clash_in_progress = False
        self._clash_capture_active = False
        act: Action = ctx.data["action"]
        self.post_event("combat_phase", None)
        self._pending_offensive_action_id = id(act)
        self._solo_hud_actor_id = id(act.actor)
        if act.skill is not None:
            self.post_event("solo_hud_init", {"actor": act.actor, "skill": act.skill})
        targets = self.engine._get_aoe_targets(act) if (act.skill and act.skill.is_aoe and self.engine) else [t for t in act.targets if t.alive]
        self._focus_actors_sync([act.actor, *targets])
        self._focus_camera_actor_sync(act.actor, zoom=1.38)
        if not self._resolve_skill_anim_plan(act.actor, act.skill)["skip_approach"]:
            if targets and targets[0] is not act.actor and not (act.skill and act.skill.is_aoe):
                self._trigger_anim_sync("unopposed_approach", {"actor": act.actor, "target": targets[0]})
            elif act.skill and act.skill.is_aoe:
                self._trigger_anim_sync("aoe_approach", {"actor": act.actor})

    def _on_evt_aoe_start(self, ctx: Any) -> None:
        self._clash_in_progress = False
        self._clash_capture_active = False
        act: Action = ctx.data["action"]
        targets: List[Character] = list(ctx.data.get("targets") or [])
        self.post_event("combat_phase", None)
        self._pending_offensive_action_id = id(act)
        self._solo_hud_actor_id = id(act.actor)
        if act.skill is not None:
            self.post_event("solo_hud_init", {
                "actor": act.actor, "skill": act.skill,
                "pre_roll": act.extra.get("aoe_contest_roll"),
            })
        self._focus_actors_sync([act.actor, *targets])
        self._focus_camera_actor_sync(act.actor, zoom=1.38)
        if not self._resolve_skill_anim_plan(act.actor, act.skill)["skip_approach"]:
            self._trigger_anim_sync("aoe_approach", {"actor": act.actor})
        if act.extra.get("aoe_contest_roll") is not None:
            self._pending_offensive_action_id = None
            self._solo_hud_actor_id = None
            self._trigger_skill_attack_anim(act, targets[0] if targets else None)

    def _on_evt_after_skill_roll(self, ctx: Any) -> None:
        act: Optional[Action] = ctx.data.get("action")
        if act is None or act.extra.get("_anim_windup_done") or id(act) != self._pending_offensive_action_id:
            return
        self._pending_offensive_action_id = None
        self._solo_hud_actor_id = None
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
            pushed_set = act.extra.setdefault("_shockwave_pushed_ids", set()) if act else set()
            already_pushed = id(dmg_ctx.target) in pushed_set
            kb = 22.0 if already_pushed else (float(act.extra.get("_anim_hit_knockback", 36.0)) if act else 36.0)
            nearby_kb = float(act.extra.get("_anim_nearby_knockback", 0.0)) if act else 0.0
            nearby_rad = float(act.extra.get("_anim_nearby_radius", 420.0)) if act else 420.0
            cam_mode = str(act.extra.get("_anim_hit_cam_mode", "")) if act else ""
            cam_zoom = float(act.extra.get("_anim_hit_cam_zoom", 0.88)) if act else 0.88
            heavy = bool(act.extra.get("_anim_heavy_hit", kb >= 80.0)) if act else (kb >= 80.0)
            self._trigger_anim_sync("hit_impact", {
                "attacker": dmg_ctx.attacker, "target": dmg_ctx.target,
                "damage": dmg_val, "source_type": src_type, "knockback": kb,
                "nearby_knockback": nearby_kb, "nearby_radius": nearby_rad,
                "pushed_ids": pushed_set, "hit_cam_mode": cam_mode, "hit_cam_zoom": cam_zoom,
                "heavy": heavy,
            })
        else:
            if self._in_turn_end_phase:
                self._turn_end_dot_hits += 1
            self.post_event("float_damage", {
                "target": dmg_ctx.target,
                "damage": dmg_val,
                "source_type": src_type,
                "extra": dict(getattr(dmg_ctx, "extra", None) or {}),
                "in_turn_end": self._in_turn_end_phase,
            })

    def _on_evt_char_death(self, ctx: Any) -> None:
        if ctx.data.get("character") is not None:
            self.post_event("char_retire", {"char": ctx.data["character"]})

    def _on_evt_reset_in_place(self, ctx: Any) -> None:
        self._clash_in_progress = False
        self._clash_capture_active = False
        self._clash_captured_rolls.clear()
        self._clashing_pair = None
        self.post_event("pose_reset_in_place", None)

    def _on_evt_turn_end_center(self, ctx: Any) -> None:
        self._clash_in_progress = False
        self._clash_capture_active = False
        self._clash_captured_rolls.clear()
        self._clashing_pair = None
        self._post_turn_end_pursuit_pending = False
        self._in_turn_end_phase = True
        self._turn_end_dot_hits = 0
        self._trigger_anim_sync("turn_end_center", {})

    def _on_evt_turn_end_outro(self, ctx: Any) -> None:
        self._in_turn_end_phase = False
        if self._turn_end_dot_hits > 0:
            self._turn_end_dot_hits = 0
            self._trigger_anim_sync("turn_end_dot_hold", {"duration": 0.85})
        eng = ctx.engine
        if eng.check_victory():
            return
        if eng.round_num >= eng.max_rounds and eng.turn_in_round >= eng.turns_per_round:
            return
        if len(eng.action_queue) > 0 and not getattr(eng, "_turn_force_ended", False):
            self._post_turn_end_pursuit_pending = True
            return
        self._trigger_anim_sync("turn_end_blackout", {})

    def _on_evt_post_pursuit_check(self, ctx: Any) -> None:
        if not self._post_turn_end_pursuit_pending:
            return
        eng = ctx.engine
        if len(eng.action_queue) > 0 and not getattr(eng, "_turn_force_ended", False):
            return
        self._post_turn_end_pursuit_pending = False
        self._trigger_anim_sync("turn_end_center", {})
        if eng.check_victory():
            return
        if eng.round_num >= eng.max_rounds and eng.turn_in_round >= eng.turns_per_round:
            return
        self._trigger_anim_sync("turn_end_blackout", {})

    def _on_evt_turn_start_banner(self, ctx: Any) -> None:
        self._clash_in_progress = False
        self._clash_capture_active = False
        self._clash_captured_rolls.clear()
        self._post_turn_end_pursuit_pending = False
        turn_num = int(ctx.data.get("global_turn") or getattr(self.engine, "global_turn", 1) or 1)
        self.post_event("refresh", None)
        self._trigger_anim_sync("turn_start_intro", {"turn_num": turn_num})

    def _on_evt_speech(self, ctx: Any) -> None:
        speaker, text = ctx.data.get("speaker"), str(ctx.data.get("text", "")).strip()
        if speaker is not None and text:
            self._last_explicit_speech = (id(speaker), text, time.monotonic())
            self.post_event("speech", {"char": speaker, "text": text})

    # ---- 全屏舞台背景、零上传 Canvas 虹膜黑屏、TURN 横幅与八角凹槽资源处理 ----
    def _find_stage_bg_path(self) -> Optional[Path]:
        dirs = [self.root_dir, self.root_dir / "assets", self.root_dir / "assets" / "ui",
                self.root_dir / "ui", self.root_dir / "sprites"]
        for d in dirs:
            if d.exists() and d.is_dir():
                for nm in ("bg", "stage", "arena", "background", "arena_bg"):
                    for ext in (".png", ".webp", ".jpg", ".jpeg", ".bmp"):
                        p = d / f"{nm}{ext}"
                        if p.exists() and p.is_file():
                            return self._safe_resolve(p)
        return None

    def _get_stage_bg_photo(self, cw: int, ch: int, z: float = 1.0, cam_x: float = 0.0, cam_y: float = 0.0) -> Optional[Any]:
        if not _HAS_PIL or Image is None or ImageTk is None:
            return None
        path = self._find_stage_bg_path()
        if path is None:
            return None
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return None

        if (
            self._stage_bg_rgb_cache is None
            or self._stage_bg_rgb_cache[0] != path
            or self._stage_bg_rgb_cache[1] != mtime
            or self._stage_bg_rgb_cache[2] != cw
            or self._stage_bg_rgb_cache[3] != ch
        ):
            try:
                with Image.open(path) as im:
                    rgb = im.convert("RGB")
                iw, ih = rgb.size
                if iw <= 0 or ih <= 0:
                    return None
                base_w, base_h = int(cw * 1.8), int(ch * 1.8)
                scale = max(base_w / iw, base_h / ih)
                nw, nh = max(1, int(round(iw * scale))), max(1, int(round(ih * scale)))
                res_attr = getattr(Image, "Resampling", Image)
                resized = rgb.resize((nw, nh), getattr(res_attr, "LANCZOS", Image.BICUBIC))
                x0, y0 = max(0, (nw - base_w) // 2), max(0, (nh - base_h) // 2)
                base_180 = resized.crop((x0, y0, x0 + base_w, y0 + base_h))
                cx0, cy0 = (base_w - cw) // 2, (base_h - ch) // 2
                default_1x = ImageTk.PhotoImage(base_180.crop((cx0, cy0, cx0 + cw, cy0 + ch)))
                self._stage_bg_rgb_cache = (path, mtime, cw, ch, base_180, default_1x)
                self._stage_bg_zoom_cache.clear()
            except Exception:
                return None

        _, _, _, _, base_180, default_1x = self._stage_bg_rgb_cache
        if abs(z - 1.0) <= 0.01 and abs(cam_x - cw * 0.5) <= 4.0 and abs(cam_y - ch * 0.5) <= 4.0:
            return default_1x

        z_eff = max(0.80, min(2.40, float(z)))
        z_q = round(z_eff * 24.0) / 24.0
        bg_cx = cw * 0.5 + (cam_x - cw * 0.5) * 0.65
        bg_cy = ch * 0.5 + (cam_y - ch * 0.5) * 0.65
        vw = cw / z_q
        vh = ch / z_q
        bx0 = 0.4 * cw + bg_cx - vw * 0.5
        by0 = 0.4 * ch + bg_cy - vh * 0.5
        bx0 = max(0.0, min(float(base_180.width - vw), bx0))
        by0 = max(0.0, min(float(base_180.height - vh), by0))

        zkey = (cw, ch, int(round(bx0 / 4.0)), int(round(by0 / 4.0)), z_q)
        if zkey in self._stage_bg_zoom_cache:
            return self._stage_bg_zoom_cache[zkey]

        crop_im = base_180.crop((int(round(bx0)), int(round(by0)), int(round(bx0 + vw)), int(round(by0 + vh))))
        res_attr = getattr(Image, "Resampling", Image)
        photo = ImageTk.PhotoImage(crop_im.resize((cw, ch), getattr(res_attr, "BILINEAR", Image.BILINEAR)))
        while len(self._stage_bg_zoom_cache) >= 48:
            self._stage_bg_zoom_cache.pop(next(iter(self._stage_bg_zoom_cache)))
        self._stage_bg_zoom_cache[zkey] = photo
        return photo

    @staticmethod
    def _draw_turn_transition_curtain(cv: tk.Canvas, cw: int, ch: int, open_ratio: float) -> None:
        r = max(0.0, float(open_ratio))
        if r <= 0.015:
            cv.create_rectangle(0, 0, cw, ch, fill="#000000", outline="")
            return
        if r >= 1.46:
            return

        cx, cy = cw * 0.5, ch * 0.5
        rx, ry = cw * 0.5 * r, ch * 0.5 * r
        hx0, hy0, hx1, hy1 = cx - rx, cy - ry, cx + rx, cy + ry

        if hy0 > 0:
            cv.create_rectangle(0, 0, cw, hy0 + 1, fill="#000000", outline="")
        if hy1 < ch:
            cv.create_rectangle(0, hy1 - 1, cw, ch, fill="#000000", outline="")
        if hx0 > 0:
            cv.create_rectangle(0, max(0.0, hy0), hx0 + 1, min(float(ch), hy1), fill="#000000", outline="")
        if hx1 < cw:
            cv.create_rectangle(hx1 - 1, max(0.0, hy0), cw, min(float(ch), hy1), fill="#000000", outline="")

        n_seg = 12
        pts_tr: List[float] = [cx, hy0, hx1, hy0, hx1, cy]
        for i in range(n_seg + 1):
            a = (math.pi * 0.5) * (i / n_seg)
            pts_tr.extend((cx + rx * math.cos(a), cy - ry * math.sin(a)))
        cv.create_polygon(*pts_tr, fill="#000000", outline="")

        pts_tl: List[float] = [hx0, cy, hx0, hy0, cx, hy0]
        for i in range(n_seg + 1):
            a = math.pi * 0.5 + (math.pi * 0.5) * (i / n_seg)
            pts_tl.extend((cx + rx * math.cos(a), cy - ry * math.sin(a)))
        cv.create_polygon(*pts_tl, fill="#000000", outline="")

        pts_bl: List[float] = [cx, hy1, hx0, hy1, hx0, cy]
        for i in range(n_seg + 1):
            a = math.pi + (math.pi * 0.5) * (i / n_seg)
            pts_bl.extend((cx + rx * math.cos(a), cy - ry * math.sin(a)))
        cv.create_polygon(*pts_bl, fill="#000000", outline="")

        pts_br: List[float] = [hx1, cy, hx1, hy1, cx, hy1]
        for i in range(n_seg + 1):
            a = math.pi * 1.5 + (math.pi * 0.5) * (i / n_seg)
            pts_br.extend((cx + rx * math.cos(a), cy - ry * math.sin(a)))
        cv.create_polygon(*pts_br, fill="#000000", outline="")

        if sys.platform != "darwin":
            rw1 = max(6, int(min(cw, ch) * 0.04))
            cv.create_oval(hx0, hy0, hx1, hy1, outline="#000000", width=rw1, stipple="gray50")

    def _find_turn_banner_path(self) -> Optional[Path]:
        dirs = [self.root_dir, self.root_dir / "assets", self.root_dir / "assets" / "ui",
                self.root_dir / "ui", self.root_dir / "sprites", self.portrait_dir]
        for d in dirs:
            if d.exists() and d.is_dir():
                for nm in ("turn", "turn_banner", "turn_start", "TURN"):
                    for ext in (".png", ".webp", ".jpg", ".jpeg", ".bmp"):
                        p = d / f"{nm}{ext}"
                        if p.exists() and p.is_file():
                            return self._safe_resolve(p)
        return None

    def _get_turn_banner_base(self) -> Optional[Tuple[Any, Tuple[int, int, int, int], Tuple[int, int, int, int]]]:
        if not _HAS_PIL or Image is None:
            return None
        path = self._find_turn_banner_path()
        if path is None:
            return None
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return None
        if self._turn_banner_base_cache is not None and self._turn_banner_base_cache[0] == path and self._turn_banner_base_cache[1] == mtime:
            return self._turn_banner_base_cache[2], self._turn_banner_base_cache[3], self._turn_banner_base_cache[4]
        try:
            with Image.open(path) as im:
                rgba = im.convert("RGBA")
            iw, ih = rgba.size
            bx0, by0, bx1, by1 = int(iw * 0.30), int(ih * 0.33), int(iw * 0.70), int(ih * 0.67)
            band = rgba.crop((bx0, by0, bx1, by1))
            tbox = band.convert("L").point(lambda v: 255 if v >= 195 else 0).getbbox()
            if tbox is not None and (tbox[3] - tbox[1]) >= 6:
                turn_box = (bx0 + tbox[0], by0 + tbox[1], bx0 + tbox[2], by0 + tbox[3])
                patch = band.crop(tbox)
                rs, gs, bs, cnt = 0, 0, 0, 0
                pw, ph = patch.size
                px = patch.load()
                for py in range(0, ph, max(1, ph // 16)):
                    for pxx in range(0, pw, max(1, pw // 32)):
                        r, g, b, a = px[pxx, py]
                        if r >= 200 and g >= 160 and a >= 180:
                            rs += r; gs += g; bs += b; cnt += 1
                text_col = (rs // cnt, gs // cnt, bs // cnt, 255) if cnt else (252, 214, 168, 255)
            else:
                turn_box = (int(iw * 0.44), int(ih * 0.35), int(iw * 0.56), int(ih * 0.65))
                text_col = (252, 214, 168, 255)

            amin, _ = rgba.getchannel("A").getextrema()
            if amin >= 240:
                rgba.putalpha(rgba.convert("L").point(lambda v: min(255, 205 + v)))

            self._turn_banner_base_cache = (path, mtime, rgba, turn_box, text_col)
            return rgba, turn_box, text_col
        except Exception:
            return None

    def _compose_turn_banner_rgba(self, turn_num: int, cw: int, ch: int) -> Optional[Any]:
        base_info = self._get_turn_banner_base()
        if base_info is None or Image is None or ImageDraw is None or ImageFont is None:
            return None
        base_rgba, (tx0, ty0, tx1, ty1), text_col = base_info
        canvas_img = base_rgba.copy()
        letter_h = max(14, ty1 - ty0)
        num_str = str(turn_num)

        font_obj, font_name = None, ""
        probe_size = max(24, int(letter_h * 1.45))
        for fname in ("arialnb.ttf", "bahnschrift.ttf", "impact.ttf", "arialbd.ttf", "msyhbd.ttc", "DejaVuSans-Bold.ttf"):
            for cand in (fname, f"C:/Windows/Fonts/{fname}"):
                try:
                    font_obj = ImageFont.truetype(cand, probe_size)
                    font_name = fname.lower()
                    break
                except Exception:
                    continue
            if font_obj is not None:
                break
        if font_obj is None:
            font_obj = ImageFont.load_default()

        tmp = Image.new("RGBA", (probe_size * len(num_str) * 2 + 40, probe_size * 2 + 40), (0, 0, 0, 0))
        tdraw = ImageDraw.Draw(tmp)
        tb = tdraw.textbbox((10, 10), num_str, font=font_obj)
        tdraw.text((10, 10), num_str, font=font_obj, fill=text_col)
        gb = tmp.crop(tb)
        gbox = gb.getchannel("A").getbbox()
        if gbox is not None:
            gb = gb.crop(gbox)
        gw, gh = gb.size
        if gw > 0 and gh > 0:
            narrow = 0.94 if font_name in ("arialnb.ttf", "impact.ttf", "bahnschrift.ttf") else 0.78
            target_gw = max(2, int(round(gw * (letter_h / gh) * narrow)))
            res_attr = getattr(Image, "Resampling", Image)
            gb_resized = gb.resize((target_gw, letter_h), getattr(res_attr, "LANCZOS", Image.BICUBIC))
            paste_x = min(canvas_img.width - target_gw - 4, tx1 + max(6, int(letter_h * 0.28)))
            canvas_img.paste(gb_resized, (paste_x, ty0), gb_resized)

        iw, ih = canvas_img.size
        scale = min(cw / max(1, iw), (ch * 0.24) / max(1, ih))
        inner_w, inner_h = max(64, int(round(iw * scale))), max(24, int(round(ih * scale)))
        res_attr = getattr(Image, "Resampling", Image)
        resized = canvas_img.resize((inner_w, inner_h), getattr(res_attr, "LANCZOS", Image.BICUBIC))

        if inner_w >= cw:
            return resized
        edge_px = resized.getpixel((0, inner_h // 2))
        if edge_px[3] >= 180:
            full_img = Image.new("RGBA", (cw, inner_h), (edge_px[0], edge_px[1], edge_px[2], edge_px[3]))
            full_img.paste(resized, ((cw - inner_w) // 2, 0))
            return full_img
        band_bg = Image.new("RGBA", (cw, inner_h), (5, 6, 10, 205))
        fg_layer = Image.new("RGBA", (cw, inner_h), (0, 0, 0, 0))
        fg_layer.paste(resized, ((cw - inner_w) // 2, 0))
        return Image.alpha_composite(band_bg, fg_layer)

    def _get_turn_banner_photo(self, opacity: float) -> Optional[Any]:
        if self._turn_banner_composed_rgba is None or not _HAS_PIL or Image is None or ImageTk is None:
            return None
        step_key = max(1, min(14, int(round(opacity * 14))))
        if step_key in self._turn_banner_frames:
            return self._turn_banner_frames[step_key]
        op = step_key / 14.0
        img = self._turn_banner_composed_rgba
        if op < 0.99:
            r, g, b, a = img.split()
            a = a.point(lambda v: int(v * op))
            img = Image.merge("RGBA", (r, g, b, a))
        photo = ImageTk.PhotoImage(img)
        self._turn_banner_frames[step_key] = photo
        return photo

    def _find_slot_icon_path(self) -> Optional[Path]:
        dirs = [self.root_dir, self.root_dir / "assets", self.root_dir / "assets" / "ui",
                self.root_dir / "ui", self.root_dir / "sprites", self.portrait_dir]
        for d in dirs:
            if d.exists() and d.is_dir():
                for nm in ("slot", "skill_slot", "action_slot", "凹槽"):
                    for ext in (".png", ".webp", ".jpg", ".jpeg", ".bmp"):
                        p = d / f"{nm}{ext}"
                        if p.exists() and p.is_file():
                            return self._safe_resolve(p)
        return None

    def _get_slot_base_rgba(self) -> Optional[Any]:
        if not _HAS_PIL or Image is None:
            return None
        path = self._find_slot_icon_path()
        if path is None:
            return None
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return None
        if self._slot_base_cache is not None and self._slot_base_cache[0] == path and self._slot_base_cache[1] == mtime:
            return self._slot_base_cache[2]
        try:
            with Image.open(path) as im:
                rgba = im.convert("RGBA")
            amin, _ = rgba.getchannel("A").getextrema()
            if amin >= 240:
                sw, sh = 128, 128
                gray = rgba.resize((sw, sh), getattr(getattr(Image, "Resampling", Image), "BILINEAR", Image.BILINEAR)).convert("L")
                gpx = gray.load()
                fg = {(x, y) for y in range(sh) for x in range(sw) if gpx[x, y] > 14}
                visited, best_comp = set(), set()
                for seed in fg:
                    if seed in visited:
                        continue
                    q, comp = deque([seed]), set()
                    visited.add(seed)
                    while q:
                        cx, cy = q.popleft()
                        comp.add((cx, cy))
                        for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
                            if (nx, ny) in fg and (nx, ny) not in visited:
                                visited.add((nx, ny)); q.append((nx, ny))
                    if len(comp) > len(best_comp):
                        best_comp = comp
                ext_bg, bq = set(), deque()
                for x in range(sw):
                    for y in (0, sh - 1):
                        if (x, y) not in best_comp and (x, y) not in ext_bg:
                            ext_bg.add((x, y)); bq.append((x, y))
                for y in range(sh):
                    for x in (0, sw - 1):
                        if (x, y) not in best_comp and (x, y) not in ext_bg:
                            ext_bg.add((x, y)); bq.append((x, y))
                while bq:
                    cx, cy = bq.popleft()
                    for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
                        if 0 <= nx < sw and 0 <= ny < sh and (nx, ny) not in best_comp and (nx, ny) not in ext_bg:
                            ext_bg.add((nx, ny)); bq.append((nx, ny))
                mask_s = Image.new("L", (sw, sh), 255)
                mpx = mask_s.load()
                for x, y in ext_bg:
                    mpx[x, y] = 0
                rgba.putalpha(mask_s.resize(rgba.size, getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)))
            bbox = rgba.getchannel("A").getbbox()
            if bbox is not None:
                rgba = rgba.crop(bbox)
            self._slot_base_cache = (path, mtime, rgba)
            return rgba
        except Exception:
            return None

    @staticmethod
    def _format_slot_skill_badge(skill: Optional[Skill]) -> Tuple[str, Tuple[int, int, int], str]:
        if skill is None:
            return "×", (34, 34, 42), "#666C7E"
        t_str = str(getattr(skill, "tier", 1)).strip()
        if t_str.isdigit():
            n = int(t_str)
            if n == 1:
                return "1", (82, 50, 28), "#D89048"
            if n == 2:
                return "2", (86, 62, 22), "#E8BA5A"
            if n == 3:
                return "3", (88, 28, 36), "#E05A67"
            return t_str[:2], (66, 36, 92), "#B37FEB"
        if "强力" in t_str or "超" in t_str:
            return "超", (96, 26, 46), "#FF5E7E"
        if "特" in t_str:
            return "特", (66, 36, 92), "#B37FEB"
        if t_str and len(t_str) <= 2:
            return t_str, (52, 58, 92), "#5998F7"
        return ((t_str[0] if t_str else (skill.name or "?")[0])), (66, 36, 92), "#B37FEB"

    @staticmethod
    def _format_coins_meta_bonus(coins_meta: List[Dict[str, Any]]) -> str:
        if not coins_meta:
            return "+0"
        vals = [int(c["value"]) for c in coins_meta]
        uniq = list(dict.fromkeys(vals))
        if len(uniq) == 1:
            return f"{uniq[0]:+d}"
        if len(uniq) <= 2:
            return "/".join(f"{v:+d}" for v in uniq)
        return f"{min(vals):+d}~{max(vals):+d}"

    def _render_slot_rgba(
        self,
        slot_size: int,
        skill: Optional[Skill],
        has_action: bool,
        is_active: bool,
        glow_col: Optional[str] = None,
    ) -> Optional[Any]:
        if not _HAS_PIL or Image is None:
            return None
        base = self._get_slot_base_rgba()
        badge_txt, fill_rgb, border_hex = self._format_slot_skill_badge(skill) if has_action else ("", (0, 0, 0), "")
        res_attr = getattr(Image, "Resampling", Image)
        if base is not None:
            img = base.resize((slot_size, slot_size), getattr(res_attr, "LANCZOS", Image.BICUBIC)).copy()
        else:
            img = Image.new("RGBA", (slot_size, slot_size), (0, 0, 0, 0))
            if ImageDraw is not None:
                d0 = ImageDraw.Draw(img)
                cx, cy, r_out = slot_size / 2.0, slot_size / 2.0, slot_size * 0.45
                outer_pts = [
                    (cx - r_out * 0.55, cy - r_out), (cx + r_out * 0.55, cy - r_out),
                    (cx + r_out, cy - r_out * 0.48), (cx + r_out, cy + r_out * 0.48),
                    (cx + r_out * 0.55, cy + r_out), (cx - r_out * 0.55, cy + r_out),
                    (cx - r_out, cy + r_out * 0.48), (cx - r_out, cy - r_out * 0.48),
                ]
                d0.polygon(outer_pts, fill=(32, 24, 18, 240), outline=(182, 134, 72, 255))

        if has_action and ImageDraw is not None and ImageFont is not None:
            draw = ImageDraw.Draw(img)
            cx, cy, r_in = slot_size / 2.0, slot_size / 2.0, slot_size * (0.27 if base is not None else 0.31)
            pts = [
                (cx - r_in * 0.55, cy - r_in), (cx + r_in * 0.55, cy - r_in),
                (cx + r_in, cy - r_in * 0.48), (cx + r_in, cy + r_in * 0.48),
                (cx + r_in * 0.55, cy + r_in), (cx - r_in * 0.55, cy + r_in),
                (cx - r_in, cy + r_in * 0.48), (cx - r_in, cy - r_in * 0.48),
            ]
            draw.polygon(pts, fill=(*fill_rgb, 245), outline=glow_col or border_hex)
            fsize = max(12, int(slot_size * (0.46 if len(badge_txt) == 1 else 0.34)))
            fnt = self._get_pil_font(fsize, bold=True) or ImageFont.load_default()
            bx0, by0, bx1, by1 = draw.textbbox((0, 0), badge_txt, font=fnt)
            tx, ty = cx - (bx0 + bx1) / 2.0, cy - (by0 + by1) / 2.0
            draw.text((tx + 1, ty + 1), badge_txt, font=fnt, fill=(0, 0, 0, 220))
            draw.text((tx, ty), badge_txt, font=fnt, fill=(255, 244, 214, 255))
        if (is_active or glow_col) and ImageDraw is not None:
            draw = ImageDraw.Draw(img)
            cx, cy, r_g = slot_size / 2.0, slot_size / 2.0, slot_size * 0.46
            g_pts = [
                (cx - r_g * 0.55, cy - r_g), (cx + r_g * 0.55, cy - r_g),
                (cx + r_g, cy - r_g * 0.48), (cx + r_g, cy + r_g * 0.48),
                (cx + r_g * 0.55, cy + r_g), (cx - r_g * 0.55, cy + r_g),
                (cx - r_g, cy + r_g * 0.48), (cx - r_g, cy - r_g * 0.48),
            ]
            draw.line([*g_pts, g_pts[0]], fill=glow_col or "#FFD56B", width=3 if glow_col else 2)
        return img

    def _get_slot_photo(self, slot_size: int, skill: Optional[Skill], has_action: bool, is_active: bool) -> Optional[Any]:
        if not _HAS_PIL or Image is None or ImageTk is None:
            return None
        if self._get_slot_base_rgba() is None:
            return None
        badge_txt, _, border_hex = self._format_slot_skill_badge(skill) if has_action else ("", (0, 0, 0), "")
        key = (slot_size, has_action, badge_txt, border_hex, is_active)
        if key in self._slot_photo_cache:
            return self._slot_photo_cache[key]

        img = self._render_slot_rgba(slot_size, skill, has_action, is_active)
        if img is None:
            return None
        photo = ImageTk.PhotoImage(img)
        if len(self._slot_photo_cache) > 120:
            self._slot_photo_cache.clear()
        self._slot_photo_cache[key] = photo
        return photo

    # ---- 头顶拼点/单攻技能 HUD（图标+加值+实时数值+左右旋转与抛掷硬币） ----
    def _get_clash_coin_spin_photo(self, r: int, unbreakable: bool, spin_step: int) -> Optional[Any]:
        if not _HAS_PIL or Image is None or ImageDraw is None or ImageTk is None:
            return None
        r = max(7, int(r))
        spin_step = int(spin_step) % 10
        key = (r, bool(unbreakable), spin_step)
        if key in self._clash_coin_spin_cache:
            return self._clash_coin_spin_cache[key]

        sz = r * 2 + 8
        img = Image.new("RGBA", (sz, sz), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        cx, cy = sz * 0.5, sz * 0.5

        ang = (spin_step / 10.0) * math.pi
        cos_w = max(0.18, abs(math.cos(ang)))
        rx = max(2.0, r * cos_w)
        ry = float(r)

        if unbreakable:
            fill_c = (196, 48, 60, 245)
            rim_c = (255, 160, 168, 255)
            in_c = (118, 20, 32, 255)
        else:
            fill_c = (218, 170, 74, 245)
            rim_c = (255, 236, 168, 255)
            in_c = (132, 92, 28, 255)

        draw.ellipse((cx - rx, cy - ry, cx + rx, cy + ry), fill=fill_c, outline=rim_c, width=max(1, r // 5))
        if rx > 4.0:
            draw.ellipse((cx - rx * 0.56, cy - ry * 0.56, cx + rx * 0.56, cy + ry * 0.56), outline=in_c, width=1)
            sx = math.sin(ang * 2.0) * rx * 0.35
            draw.line((cx + sx, cy - ry * 0.65, cx - sx, cy + ry * 0.65), fill=(255, 250, 224, 175), width=max(1, r // 5))

        photo = ImageTk.PhotoImage(img)
        self._clash_coin_spin_cache[key] = photo
        return photo

    def _get_tossing_coin_photo(
        self, r: int, unbreakable: bool, cos_val: float, show_heads: bool, landed: bool
    ) -> Optional[Any]:
        """融合硬币.py的金银配色与'正/反'字样，取消垂直压扁，保留左右水平旋转"""
        if not _HAS_PIL or Image is None or ImageDraw is None or ImageTk is None:
            return None
        r = max(8, int(r))
        cos_q = 10 if landed else max(2, min(10, int(round(abs(cos_val) * 10.0))))
        key = (r, bool(unbreakable), cos_q, bool(show_heads), bool(landed))
        if key in self._clash_coin_toss_cache:
            return self._clash_coin_toss_cache[key]

        pad = 8 if (landed and show_heads) else 3
        sz = r * 2 + pad * 2
        img = Image.new("RGBA", (sz, sz), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        cx, cy = sz * 0.5, sz * 0.5

        cos_w = cos_q / 10.0
        rx = max(2.0, r * cos_w)
        ry = float(r)

        if show_heads:
            if unbreakable:
                glow_col = (255, 86, 104)
                main_c = (232, 58, 76, 255)
                rim_c = (255, 215, 96, 255)
                txt_c = (255, 245, 210, 255)
            else:
                glow_col = (255, 215, 0)
                main_c = (255, 215, 0, 255)     # 硬币.py GOLD_LIGHT
                rim_c = (218, 165, 32, 255)      # 硬币.py GOLD_DARK
                txt_c = (156, 104, 10, 255)
            label = "正"
        else:
            if unbreakable:
                main_c = (160, 112, 120, 240) if not landed else (130, 88, 96, 220)
                rim_c = (196, 142, 150, 245)
                txt_c = (86, 42, 50, 240)
            else:
                main_c = (230, 235, 240, 250) if not landed else (196, 202, 212, 235)  # 硬币.py SILVER_LIGHT
                rim_c = (160, 170, 180, 255)                                           # 硬币.py SILVER_DARK
                txt_c = (118, 126, 138, 255)
            glow_col = None
            label = "反"

        if landed and show_heads and glow_col is not None:
            for step in range(4, 0, -1):
                gr = r + step * 1.6
                al = int(26 * (5 - step))
                draw.ellipse((cx - gr, cy - gr, cx + gr, cy + gr), fill=(*glow_col, al))

        draw.ellipse((cx - rx, cy - ry, cx + rx, cy + ry), fill=main_c, outline=rim_c, width=max(2, r // 5))
        if rx > 4.0:
            draw.ellipse((cx - rx * 0.70, cy - ry * 0.70, cx + rx * 0.70, cy + ry * 0.70), outline=rim_c, width=1)

        if cos_w >= 0.35:
            f_sz = max(9, int(r * 1.25))
            fnt = self._get_pil_font(f_sz, bold=True)
            t_tmp = Image.new("RGBA", (f_sz * 2 + 8, f_sz * 2 + 8), (0, 0, 0, 0))
            td = ImageDraw.Draw(t_tmp)
            try:
                td.text((t_tmp.width * 0.5, t_tmp.height * 0.5), label, font=fnt, fill=txt_c, anchor="mm")
            except Exception:
                td.text((4, 2), label, font=fnt, fill=txt_c)
            tb = t_tmp.getchannel("A").getbbox()
            if tb is not None:
                glyph = t_tmp.crop(tb)
                gw = max(1, int(round(glyph.width * cos_w)))
                gh = max(1, glyph.height)
                res_a = getattr(Image, "Resampling", Image)
                g_scaled = glyph.resize((gw, gh), getattr(res_a, "BILINEAR", Image.BILINEAR))
                img.paste(g_scaled, (int(round(cx - gw * 0.5)), int(round(cy - gh * 0.5))), g_scaled)

        photo = ImageTk.PhotoImage(img)
        if len(self._clash_coin_toss_cache) > 160:
            self._clash_coin_toss_cache.clear()
        self._clash_coin_toss_cache[key] = photo
        return photo

    def _get_clash_icon_photo(self, skill: Skill, slot_sz: int, current_val: int, bonus_txt: str) -> Optional[Any]:
        if not _HAS_PIL or Image is None or ImageDraw is None or ImageTk is None:
            return None
        slot_sz = max(44, int(slot_sz))
        key = (skill.skill_id, skill.name, str(skill.tier), slot_sz, int(current_val), bonus_txt)
        if key in self._clash_icon_cache:
            return self._clash_icon_cache[key]

        _, fill_rgb, bd_hex = self._format_slot_skill_badge(skill)
        bd_rgb = _hex_to_rgb(bd_hex)
        badge_h = max(20, int(slot_sz * 0.34))
        w = slot_sz + 24
        h = slot_sz + badge_h + 10
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)

        icx = w * 0.5
        icy = badge_h + 4 + slot_sz * 0.5
        r_out = slot_sz * 0.48
        pts_out = [
            (icx - r_out * 0.55, icy - r_out), (icx + r_out * 0.55, icy - r_out),
            (icx + r_out, icy - r_out * 0.48), (icx + r_out, icy + r_out * 0.48),
            (icx + r_out * 0.55, icy + r_out), (icx - r_out * 0.55, icy + r_out),
            (icx - r_out, icy + r_out * 0.48), (icx - r_out, icy - r_out * 0.48),
        ]

        base = self._get_slot_base_rgba()
        if base is not None:
            res_attr = getattr(Image, "Resampling", Image)
            b_img = base.resize((slot_sz, slot_sz), getattr(res_attr, "LANCZOS", Image.BICUBIC))
            img.paste(b_img, (int(round(icx - slot_sz * 0.5)), int(round(icy - slot_sz * 0.5))), b_img)
            r_in = slot_sz * 0.35
            pts_in = [
                (icx - r_in * 0.55, icy - r_in), (icx + r_in * 0.55, icy - r_in),
                (icx + r_in, icy - r_in * 0.48), (icx + r_in, icy + r_in * 0.48),
                (icx + r_in * 0.55, icy + r_in), (icx - r_in * 0.55, icy + r_in),
                (icx - r_in, icy + r_in * 0.48), (icx - r_in, icy - r_in * 0.48),
            ]
            draw.polygon(pts_in, fill=(max(14, fill_rgb[0] // 2), max(14, fill_rgb[1] // 2), max(18, fill_rgb[2] // 2), 215), outline=(*bd_rgb, 245))
        else:
            draw.polygon(pts_out, fill=(28, 22, 24, 238), outline=(*bd_rgb, 255))

        draw.line([*pts_out, pts_out[0]], fill=(*bd_rgb, 250), width=max(2, slot_sz // 24))

        f_bonus = self._get_pil_font(max(13, int(slot_sz * 0.30)), bold=True)
        bw = max(36, self._pil_text_size(draw, bonus_txt, f_bonus)[0] + 14)
        bx0, by0, bx1, by1 = icx - bw * 0.5, 2.0, icx + bw * 0.5, float(badge_h + 2)
        draw.rounded_rectangle((bx0, by0, bx1, by1), radius=5, fill=(24, 18, 20, 235), outline=(*bd_rgb, 240), width=1)
        self._pil_draw_text_shadow(draw, (icx, (by0 + by1) * 0.5), bonus_txt, f_bonus, (255, 234, 174, 255), anchor="mm")

        f_val = self._get_pil_font(max(22, int(slot_sz * 0.52)), bold=True)
        val_str = str(int(current_val))
        for ox_s, oy_s in ((-2, 0), (2, 0), (0, -2), (0, 2), (-1, -1), (1, 1)):
            try:
                draw.text((icx + ox_s, icy + oy_s), val_str, font=f_val, fill=(8, 8, 12, 245), anchor="mm")
            except Exception:
                pass
        self._pil_draw_text_shadow(draw, (icx, icy), val_str, f_val, (255, 248, 224, 255), anchor="mm")

        photo = ImageTk.PhotoImage(img)
        while len(self._clash_icon_cache) >= 80:
            self._clash_icon_cache.pop(next(iter(self._clash_icon_cache)))
        self._clash_icon_cache[key] = (photo, icx, icy, w, h)
        return self._clash_icon_cache[key]

    def _get_clash_banner_photo(self, skill_name: str, bd_hex: str, ban_h: int, is_left_side: bool, scale_q: float) -> Optional[Any]:
        if not _HAS_PIL or Image is None or ImageDraw is None or ImageTk is None:
            return None
        key = (skill_name, bd_hex, ban_h, bool(is_left_side), scale_q)
        if key in self._clash_banner_cache:
            return self._clash_banner_cache[key]

        f_name = self._get_pil_font(max(12, int(15 * scale_q)), bold=True)
        probe = Image.new("RGBA", (10, 10), (0, 0, 0, 0))
        tw, _ = self._pil_text_size(ImageDraw.Draw(probe), skill_name, f_name)
        ban_w = max(int(120 * scale_q), tw + int(42 * scale_q))
        img = Image.new("RGBA", (ban_w, ban_h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)

        bd_rgb = _hex_to_rgb(bd_hex)
        slant = max(10, int(ban_h * 0.45))
        if is_left_side:
            pts = [(slant, 1), (ban_w - 1, 1), (ban_w - 1, ban_h - 2), (1, ban_h - 2)]
            draw.polygon(pts, fill=(18, 20, 28, 222), outline=(*bd_rgb, 235))
            draw.line((slant, 2, ban_w - 2, 2), fill=(*bd_rgb, 245), width=2)
            self._pil_draw_text_shadow(draw, (ban_w - int(18 * scale_q), ban_h * 0.5), skill_name, f_name, (255, 244, 214, 255), anchor="rm")
        else:
            pts = [(1, 1), (ban_w - slant, 1), (ban_w - 1, ban_h - 2), (1, ban_h - 2)]
            draw.polygon(pts, fill=(18, 20, 28, 222), outline=(*bd_rgb, 235))
            draw.line((1, 2, ban_w - slant, 2), fill=(*bd_rgb, 245), width=2)
            self._pil_draw_text_shadow(draw, (int(18 * scale_q), ban_h * 0.5), skill_name, f_name, (255, 244, 214, 255), anchor="lm")

        photo = ImageTk.PhotoImage(img)
        while len(self._clash_banner_cache) >= 48:
            self._clash_banner_cache.pop(next(iter(self._clash_banner_cache)))
        self._clash_banner_cache[key] = (photo, ban_w, ban_h)
        return self._clash_banner_cache[key]

    def _draw_clash_skill_hud(self, cv: tk.Canvas, cw: int, ch: int, z: float, now: float) -> None:
        if not self._clash_hud_states:
            return

        hud_items = list(self._clash_hud_states.values())
        scale_q = round(max(0.85, min(1.22, z * 0.94)) * 12.0) / 12.0
        slot_sz = max(48, int(round(64 * scale_q)))
        ban_h = max(24, int(round(28 * scale_q)))
        coin_r = max(8, int(round(10 * scale_q)))
        spin_step = int((now * 11.0) % 10)

        pair_x: Dict[int, float] = {}
        for item in hud_items:
            st = self._arena_actors.get(id(item["char"]))
            if st is not None:
                pair_x[id(item["char"])] = float(st.get("_last_dx", cw * 0.5))

        for item in hud_items:
            ch_obj: Character = item["char"]
            sk: Optional[Skill] = item.get("skill")
            if sk is None:
                continue
            st = self._arena_actors.get(id(ch_obj))
            if st is None or st.get("hidden", False):
                continue

            dx = float(st.get("_last_dx", cw * 0.5))
            head_y = float(st.get("_last_head_y", ch * 0.35))

            if len(hud_items) == 2 and len(pair_x) == 2:
                other_dx = next(v for k, v in pair_x.items() if k != id(ch_obj))
                is_left_side = (dx <= other_dx)
            else:
                is_left_side = bool(st.get("face_right", True))

            icon_cx = max(92.0, min(cw - 92.0, dx + (-18.0 * scale_q if is_left_side else 18.0 * scale_q)))
            icon_cy = max(92.0, head_y - slot_sz * 0.54 - 16.0)

            _, _, bd_hex = self._format_slot_skill_badge(sk)
            bonus_txt = str(item.get("bonus_txt", "+0"))
            current_val = int(item.get("current_val", sk.base_power))
            coins_info: List[Dict[str, Any]] = list(item.get("coins", ()))

            # 1) 技能名字横幅
            ban_res = self._get_clash_banner_photo(sk.name, bd_hex, ban_h, is_left_side, scale_q)
            if ban_res is not None:
                ban_photo, _, _ = ban_res
                if is_left_side:
                    cv.create_image(icon_cx - slot_sz * 0.25, icon_cy, image=ban_photo, anchor=tk.E)
                else:
                    cv.create_image(icon_cx + slot_sz * 0.25, icon_cy, image=ban_photo, anchor=tk.W)
                setattr(cv, f"_chud_ban_{id(ch_obj)}", ban_photo)
            else:
                ban_w = max(120, len(sk.name) * 16 + 32)
                bx0 = (icon_cx - slot_sz * 0.25 - ban_w) if is_left_side else (icon_cx + slot_sz * 0.25)
                cv.create_rectangle(bx0, icon_cy - ban_h * 0.5, bx0 + ban_w, icon_cy + ban_h * 0.5, fill="#161822", outline=bd_hex, width=2)
                cv.create_text(bx0 + ban_w * 0.5, icon_cy, text=sk.name, fill="#FFF4D6", font=(FONT_NAME, 10, "bold"))

            # 2) 硬币列（未扔出：左右旋转；扔出：抛物线抛起落回 + 左右旋转 + 金银正反面，无抛物线阴影）
            if coins_info:
                coin_cy = icon_cy - ban_h * 0.5 - coin_r - 5.0
                coin_step = coin_r * 2.45
                peak_h = coin_r * 3.2
                for ci, cinfo in enumerate(coins_info):
                    c_state = cinfo["state"]
                    unb = bool(cinfo["unbreakable"])
                    if is_left_side:
                        cx_c = icon_cx - slot_sz * 0.52 - coin_r - ci * coin_step
                    else:
                        cx_c = icon_cx + slot_sz * 0.52 + coin_r + ci * coin_step

                    draw_cy = coin_cy
                    if c_state == "unrevealed":
                        c_photo = self._get_clash_coin_spin_photo(coin_r, unb, (spin_step + ci * 2) % 10)
                    elif c_state == "flipping":
                        u = min(1.0, float(cinfo.get("flip_elapsed", 0.0)) / max(0.05, float(cinfo.get("flip_dur", 0.40))))
                        draw_cy = coin_cy - 4.0 * peak_h * u * (1.0 - u)
                        ang_rad = ci * 0.7 + u * 4.0 * math.pi
                        cos_v = math.cos(ang_rad)
                        show_h = bool(cinfo.get("result_heads")) if u >= 0.85 else (cos_v >= 0.0)
                        c_photo = self._get_tossing_coin_photo(coin_r, unb, cos_v, show_h, landed=False)
                    else:
                        c_photo = self._get_tossing_coin_photo(coin_r, unb, 1.0, (c_state == "heads"), landed=True)

                    if c_photo is not None:
                        cv.create_image(cx_c, draw_cy, image=c_photo, anchor=tk.CENTER)
                        setattr(cv, f"_chud_coin_{id(ch_obj)}_{ci}", c_photo)
                    else:
                        if c_state == "unrevealed":
                            cw_f = coin_r * max(0.22, abs(math.cos(now * 11.0 + ci)))
                            cv.create_oval(cx_c - cw_f, draw_cy - coin_r, cx_c + cw_f, draw_cy + coin_r, fill=("#C8323E" if unb else "#DAA848"), outline="#FFF")
                        elif c_state == "flipping":
                            u = min(1.0, float(cinfo.get("flip_elapsed", 0.0)) / max(0.05, float(cinfo.get("flip_dur", 0.40))))
                            draw_cy = coin_cy - 4.0 * peak_h * u * (1.0 - u)
                            cv.create_oval(cx_c - coin_r, draw_cy - coin_r, cx_c + coin_r, draw_cy + coin_r, fill="#FFD700", outline="#DAA520")
                        else:
                            col_f = "#FFD700" if c_state == "heads" else "#E6EBF0"
                            cv.create_oval(cx_c - coin_r, draw_cy - coin_r, cx_c + coin_r, draw_cy + coin_r, fill=col_f, outline="#888")

            # 3) 技能图标 + 内部数值 + 顶部加值徽章
            ico_res = self._get_clash_icon_photo(sk, slot_sz, current_val, bonus_txt)
            if ico_res is not None:
                ico_photo, icx_off, icy_off, _, _ = ico_res
                cv.create_image(icon_cx - icx_off, icon_cy - icy_off, image=ico_photo, anchor=tk.NW)
                setattr(cv, f"_chud_ico_{id(ch_obj)}", ico_photo)
            else:
                r = slot_sz * 0.46
                cv.create_oval(icon_cx - r, icon_cy - r, icon_cx + r, icon_cy + r, fill="#222432", outline=bd_hex, width=2)
                cv.create_text(icon_cx, icon_cy - r - 10, text=bonus_txt, fill=ACCENT_GOLD, font=(FONT_NAME, 11, "bold"))
                cv.create_text(icon_cx, icon_cy, text=str(current_val), fill="#FFF", font=("Impact", 18))

    def _draw_char_slots_hud(self, cv: tk.Canvas, c: Character, dx: float, top_y: float, slot_size: int,
                             cur_sels: List[Action], active_char: Optional[Character], active_slot_idx: int,
                             is_tcand: bool, pulse: float) -> Tuple[float, bool]:
        n_slots = max(1, getattr(c, "action_slots", 1))
        gap = max(5, int(slot_size * 0.20))
        slots_w = n_slots * slot_size + (n_slots - 1) * gap
        start_x, cy = dx - slots_w * 0.5, top_y - slot_size * 0.5 - 8.0

        cv.create_line(start_x - 32, cy, start_x + slots_w + 14, cy, fill="#6A5132", width=2)
        cv.create_line(start_x - 24, cy, start_x + slots_w + 8, cy, fill="#BA8F55", width=1)

        spd = str(self.engine.get_speed(c)) if self.engine else "?"
        spd_x, spd_f = start_x - max(14, int(slot_size * 0.42)), ("Impact", max(14, int(slot_size * 0.54)))
        for ox_s, oy_s in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            cv.create_text(spd_x + ox_s, cy + oy_s, text=spd, fill="#3B2408", font=spd_f)
        cv.create_text(spd_x, cy, text=spd, fill="#FFE082", font=spd_f)

        slot_map: Dict[int, Action] = {act.extra.get("_slot_idx", 0): act for act in cur_sels if act.actor is c and not act.cancelled}
        top_edge = cy - slot_size * 0.5
        mp = self._arena_mouse_pos if self._inspect_state is None else None
        hover_interactive = False

        for s_idx in range(n_slots):
            sx = start_x + s_idx * (slot_size + gap) + slot_size * 0.5
            x0, y0, x1, y1 = sx - slot_size * 0.55, cy - slot_size * 0.55, sx + slot_size * 0.55, cy + slot_size * 0.55
            act = slot_map.get(s_idx)
            has_act = act is not None
            is_act_pick = (self._inspect_state is None and active_char is c and s_idx == active_slot_idx and self._dock_substep == "await_char_click")
            is_choice_slot = (self._inspect_state is None and (id(c), s_idx) in self._arena_choice_slots)
            is_manual_filled = bool(self._inspect_state is None and has_act and act is not None and act.extra.get("_is_manual") and act.skill is not None and self._can_undo_now)
            is_hovered = bool(mp is not None and x0 <= mp[0] <= x1 and y0 <= mp[1] <= y1)
            if is_hovered and (is_act_pick or is_choice_slot or is_manual_filled or is_tcand):
                hover_interactive = True

            photo = self._get_slot_photo(slot_size, act.skill if act else None, has_act, is_act_pick or is_choice_slot or (is_hovered and is_manual_filled))
            if photo is not None:
                cv.create_image(sx, cy, image=photo, anchor=tk.CENTER)
                setattr(cv, f"_slot_{id(c)}_{s_idx}", photo)
            else:
                r = slot_size * 0.46
                txt, f_rgb, bd_hex = self._format_slot_skill_badge(act.skill if act else None) if has_act else ("—", (40, 26, 16), "#B57840")
                cv.create_polygon(sx - r * 0.55, cy - r, sx + r * 0.55, cy - r, sx + r, cy - r * 0.48, sx + r, cy + r * 0.48,
                                  sx + r * 0.55, cy + r, sx - r * 0.55, cy + r, sx - r, cy + r * 0.48, sx - r, cy - r * 0.48,
                                  fill=f"#{f_rgb[0]:02x}{f_rgb[1]:02x}{f_rgb[2]:02x}", outline=ACCENT_GOLD if (is_act_pick or is_choice_slot or (is_hovered and is_manual_filled)) else bd_hex, width=2)
                cv.create_text(sx, cy, text=txt, fill="#FFF4D2" if has_act else "#C8874A", font=(FONT_NAME, max(10, int(slot_size * 0.36)), "bold"))

            if is_hovered and is_manual_filled:
                hr = slot_size * 0.54
                cv.create_oval(sx - hr, cy - hr, sx + hr, cy + hr, outline=ACCENT_RED, width=2)
                cv.create_rectangle(sx - 40, cy - slot_size * 0.5 - 22, sx + 40, cy - slot_size * 0.5 - 4, fill="#2B1418", outline=ACCENT_RED, width=1)
                cv.create_text(sx, cy - slot_size * 0.5 - 13, text="右键取消重选", fill="#FFB4BC", font=(FONT_NAME, 8, "bold"))
                top_edge = min(top_edge, cy - slot_size * 0.5 - 24)
            elif is_act_pick:
                hr = slot_size * 0.52 + pulse * 4.0
                cv.create_oval(sx - hr, cy - hr, sx + hr, cy + hr, outline=ACCENT_GOLD, width=2)
                cv.create_text(sx, cy - slot_size * 0.5 - 12, text="▼ 点击选技", fill=ACCENT_GOLD, font=(FONT_NAME, 8, "bold"))
                top_edge = min(top_edge, cy - slot_size * 0.5 - 20)
            elif is_choice_slot:
                hr = slot_size * 0.52 + pulse * 4.0
                cv.create_oval(sx - hr, cy - hr, sx + hr, cy + hr, outline=ACCENT_RED, width=2)
                cv.create_text(sx, cy - slot_size * 0.5 - 12, text="⚔ 拼点", fill=ACCENT_RED, font=(FONT_NAME, 8, "bold"))
                top_edge = min(top_edge, cy - slot_size * 0.5 - 20)
            elif is_tcand and s_idx == 0:
                cv.create_text(dx, cy - slot_size * 0.5 - 12, text="🎯 点击指定", fill=ACCENT_RED, font=(FONT_NAME, 8, "bold"))
                top_edge = min(top_edge, cy - slot_size * 0.5 - 20)

            self._arena_slot_hitboxes.append((c, s_idx, x0, y0, x1, y1))
        return top_edge, hover_interactive

    # ---- 带弧度的曲线攻击 / 拼点指示线条 ----
    def _compute_preview_links(self, cur_sels: List[Action]) -> Tuple[List[Tuple[Action, Action]], List[Action]]:
        planned = [a for a in cur_sels if not a.cancelled and a.skill is not None]
        used_ids: set[int] = set()
        clashes: List[Tuple[Action, Action]] = []
        id_map = {id(a): a for a in planned}
        eng = self.engine

        def _can_clash(act: Action) -> bool:
            return bool(act.skill and act.clashable and act.skill.clashable and (not act.skill.is_aoe or act.skill.clash_aoe))

        def _skip(a1: Action, a2: Action) -> bool:
            return id(a2) in a1.extra.get("unopposed_skip_actions", ()) or id(a1) in a2.extra.get("unopposed_skip_actions", ())

        def _ally_block(a1: Action, a2: Action) -> bool:
            return bool(eng and not eng.allow_ally_clash and eng.is_ally(a1.actor, a2.actor, include_self=False))

        for a1 in reversed(planned):
            if id(a1) in used_ids or not _can_clash(a1):
                continue
            s_act = a1.extra.get("intercept_target_action")
            if s_act is None or id(s_act) not in id_map or id(s_act) in used_ids or s_act is a1:
                continue
            if not _can_clash(s_act) or a1.actor is s_act.actor or _ally_block(a1, s_act):
                continue
            used_ids.add(id(a1)); used_ids.add(id(s_act))
            clashes.append((a1, s_act))

        for a1 in planned:
            if id(a1) in used_ids or not _can_clash(a1):
                continue
            c_act = a1.extra.get("clash_target_action")
            if c_act is None or id(c_act) not in id_map or id(c_act) in used_ids or c_act is a1:
                continue
            if not _can_clash(c_act) or a1.actor is c_act.actor or _ally_block(a1, c_act) or _skip(a1, c_act):
                continue
            valid = (a1.skill and a1.skill.clash_aoe and c_act.actor in a1.targets) or (c_act.actor in a1.targets and a1.actor in c_act.targets)
            if valid:
                used_ids.add(id(a1)); used_ids.add(id(c_act))
                clashes.append((a1, c_act))

        for a1 in sorted(planned, key=lambda x: 0 if (x.skill and x.skill.clash_aoe) else 1):
            if id(a1) in used_ids or not _can_clash(a1):
                continue
            for a2 in planned:
                if a2 is a1 or id(a2) in used_ids or not _can_clash(a2) or a1.actor is a2.actor or _ally_block(a1, a2) or _skip(a1, a2):
                    continue
                if a2.actor in a1.targets and a1.actor in a2.targets:
                    used_ids.add(id(a1)); used_ids.add(id(a2))
                    clashes.append((a1, a2))
                    break

        for a1 in planned:
            if id(a1) in used_ids or not _can_clash(a1) or not (a1.skill and a1.skill.clash_aoe):
                continue
            for a2 in planned:
                if a2 is a1 or id(a2) in used_ids or not _can_clash(a2) or a1.actor is a2.actor or _ally_block(a1, a2) or _skip(a1, a2):
                    continue
                if a2.actor in a1.targets:
                    used_ids.add(id(a1)); used_ids.add(id(a2))
                    clashes.append((a1, a2))
                    break

        return clashes, [a for a in planned if id(a) not in used_ids]

    @staticmethod
    def _sample_curved_arrow(
        p1: Tuple[float, float], p2: Tuple[float, float],
        arch_bias: float = 0.0, trim_start: float = 16.0, trim_end: float = 16.0, min_y: float = 54.0,
    ) -> List[Tuple[float, float]]:
        x0, y0 = p1
        x2, y2 = p2
        dx, dy = x2 - x0, y2 - y0
        dist = math.hypot(dx, dy)
        if dist < 4.0:
            return [p1, p2]
        arch = min(155.0, max(28.0, dist * 0.22)) + arch_bias
        mx, my = (x0 + x2) * 0.5, (y0 + y2) * 0.5
        if abs(dx) < 38.0:
            cx, cy = mx + 44.0 + arch_bias, my
        else:
            cx, cy = mx, max(min_y, my - arch)

        n = 24
        raw = [
            ((1.0 - i / n) ** 2 * x0 + 2.0 * (1.0 - i / n) * (i / n) * cx + (i / n) ** 2 * x2,
             (1.0 - i / n) ** 2 * y0 + 2.0 * (1.0 - i / n) * (i / n) * cy + (i / n) ** 2 * y2)
            for i in range(n + 1)
        ]
        trimmed = [pt for pt in raw if math.hypot(pt[0] - x0, pt[1] - y0) >= trim_start and math.hypot(pt[0] - x2, pt[1] - y2) >= trim_end]
        return trimmed if len(trimmed) >= 2 else [p1, (cx, cy), p2]

    @staticmethod
    def _draw_arrow_head(cv: tk.Canvas, x0: float, y0: float, x1: float, y1: float,
                         fill_col: str, outline_col: str = "#111", size: float = 13.0) -> None:
        dx, dy = x1 - x0, y1 - y0
        dist = math.hypot(dx, dy)
        if dist < 2.0:
            return
        ux, uy = dx / dist, dy / dist
        px, py = -uy, ux
        bx, by = x1 - ux * size, y1 - uy * size
        nx, ny = x1 - ux * (size * 0.68), y1 - uy * (size * 0.68)
        w = size * 0.46
        cv.create_polygon(x1, y1, bx + px * w, by + py * w, nx, ny, bx - px * w, by - py * w,
                          fill=fill_col, outline=outline_col, width=1)

    def _draw_attack_lines(self, cv: tk.Canvas, cur_sels: List[Action]) -> None:
        slot_centers: Dict[Tuple[int, int], Tuple[float, float]] = {
            (id(ch), s_idx): ((x0 + x1) * 0.5, (y0 + y1) * 0.5)
            for ch, s_idx, x0, y0, x1, y1 in self._arena_slot_hitboxes
        }

        def _get_pt(ch: Character, s_idx: int) -> Tuple[float, float]:
            if (id(ch), s_idx) in slot_centers:
                return slot_centers[(id(ch), s_idx)]
            if (id(ch), 0) in slot_centers:
                return slot_centers[(id(ch), 0)]
            st = self._arena_actors.get(id(ch))
            return (st["cur_x"], st["cur_y"] - 80.0) if st else (0.0, 0.0)

        clashes, unopposed = self._compute_preview_links(cur_sels)

        for idx, (a1, a2) in enumerate(clashes):
            p1 = _get_pt(a1.actor, a1.extra.get("_slot_idx", 0))
            p2 = _get_pt(a2.actor, a2.extra.get("_slot_idx", 0))
            pts = self._sample_curved_arrow(p1, p2, arch_bias=(idx % 3) * 14.0, trim_start=16.0, trim_end=16.0)
            flat = [v for pt in pts for v in pt]
            cv.create_line(*flat, fill="#5C4408", width=6, capstyle=tk.ROUND, joinstyle=tk.ROUND)
            cv.create_line(*flat, fill="#FFE055", width=3, capstyle=tk.ROUND, joinstyle=tk.ROUND)
            self._draw_arrow_head(cv, pts[-2][0], pts[-2][1], pts[-1][0], pts[-1][1], "#FFE055", "#3A2800", size=13.5)
            self._draw_arrow_head(cv, pts[1][0], pts[1][1], pts[0][0], pts[0][1], "#FFE055", "#3A2800", size=13.5)

        for u_idx, act in enumerate(unopposed):
            assert act.skill is not None
            if getattr(act.actor, "is_neutral", False):
                l_col, g_col = ACCENT_CYAN, "#13474D"
            elif act.actor.team == "P1":
                l_col, g_col = "#5CA8FF", "#16386B"
            else:
                l_col, g_col = "#FF4D5E", "#631822"
            tgts = self.engine._get_aoe_targets(act) if (act.skill.is_aoe and self.engine) else act.targets
            p1 = _get_pt(act.actor, act.extra.get("_slot_idx", 0))
            for t_i, tgt in enumerate(tgts):
                if not tgt.alive or tgt is act.actor:
                    continue
                t_sidx = min(max(0, getattr(tgt, "action_slots", 1) - 1), int(act.extra.get("_target_slot_idx", 0)))
                p2 = _get_pt(tgt, t_sidx)
                pts = self._sample_curved_arrow(p1, p2, arch_bias=((u_idx + t_i) % 3) * 16.0 - 8.0, trim_start=16.0, trim_end=16.0)
                flat = [v for pt in pts for v in pt]
                cv.create_line(*flat, fill=g_col, width=5, capstyle=tk.ROUND, joinstyle=tk.ROUND)
                cv.create_line(*flat, fill=l_col, width=2.5, capstyle=tk.ROUND, joinstyle=tk.ROUND)
                self._draw_arrow_head(cv, pts[-2][0], pts[-2][1], pts[-1][0], pts[-1][1], l_col, "#111", size=12.5)

        ctx = self._pending_action_ctx
        if self._inspect_state is None and self._dock_substep == "targets" and ctx is not None and self._arena_mouse_pos is not None and self._current_chosen_skill is not None:
            actor: Character = ctx["char"]
            p1 = _get_pt(actor, ctx["slot_idx"])
            mx, my = self._arena_mouse_pos
            hover_slot = self._hit_test_slot(mx, my)
            hover_char = hover_slot[0] if hover_slot else self._hit_test_arena(mx, my)

            dash_col = "#6CE0FF" if (not getattr(actor, "is_neutral", False) and actor.team == "P1") else "#FF7382"
            tx, ty = mx, my
            will_clash_hint = False

            if hover_char in self._current_target_candidates and self.engine is not None:
                prev = ctx.get("prev_actions", [])
                inter = self.engine.get_interceptable_actions(actor, self._current_chosen_skill, hover_char, prev) if hasattr(self.engine, "get_interceptable_actions") else []
                c_cands = self.engine.get_clashable_target_actions(actor, self._current_chosen_skill, hover_char, prev) if hasattr(self.engine, "get_clashable_target_actions") else []
                if hover_slot is not None:
                    hs_idx = hover_slot[1]
                    tx, ty = _get_pt(hover_char, hs_idx)
                    if any(a.extra.get("_slot_idx", 0) == hs_idx for a in inter) or any(a.extra.get("_slot_idx", 0) == hs_idx for a in c_cands):
                        dash_col, will_clash_hint = "#FFE055", True
                elif inter or c_cands:
                    dash_col, will_clash_hint = "#FFE055", True

            pts = self._sample_curved_arrow(p1, (tx, ty), arch_bias=8.0, trim_start=15.0, trim_end=(15.0 if hover_slot is not None else 2.0))
            flat = [v for pt in pts for v in pt]
            cv.create_line(*flat, fill=dash_col, width=3.5, dash=(10, 7), capstyle=tk.ROUND, joinstyle=tk.ROUND)
            self._draw_arrow_head(cv, pts[-2][0], pts[-2][1], pts[-1][0], pts[-1][1], dash_col, "#111", size=14.0)
            if will_clash_hint:
                cv.create_text(tx, ty - 26, text="⚔ 拼点", fill="#FFE055", font=(FONT_NAME, 9, "bold"))

    # ---- 动态运镜计算与投影 ----
    def _cam_transform(self, wx: float, wy: float, cw: int, ch: int, ox: float = 0.0, oy: float = 0.0) -> Tuple[float, float]:
        z = self._cam_zoom
        return (wx - self._cam_x) * z + cw * 0.5 + ox, (wy - self._cam_y) * z + ch * 0.5 + oy

    def _compute_desired_camera(self, cw: int, ch: int) -> Tuple[float, float, float]:
        if self._inspect_state is not None:
            char: Character = self._inspect_state["char"]
            st = self._arena_actors.get(id(char))
            if st is not None:
                tz = 1.44
                char_side = self._inspect_state.get("char_side", "right")
                target_sx = cw * (0.735 if char_side == "right" else 0.265)
                target_sy = ch * 0.54
                tx = float(st["cur_x"]) - (target_sx - cw * 0.5) / tz
                ty = float(st["cur_y"]) - (target_sy - ch * 0.5) / tz
                return tx, ty, tz

        if self._inspect_returning_cam is not None:
            return self._inspect_returning_cam

        if (
            not self.enable_camera_var.get()
            or self._cam_mode == "idle"
            or self._selection_phase_active
            or self._turn_banner_state is not None
        ):
            return cw * 0.5, ch * 0.5, 1.0

        if self._cam_mode == "hold":
            return self._cam_x, self._cam_y, self._cam_zoom

        if self._cam_mode == "wide":
            z_wide = max(0.75, min(1.05, float(self._cam_desired_zoom or 0.88)))
            if self._cam_targets:
                states = [self._arena_actors[cid] for cid in self._cam_targets if cid in self._arena_actors]
                if states:
                    xs = [float(s["cur_x"]) for s in states]
                    ys = [float(s["cur_y"]) for s in states]
                    tx = max(cw * 0.30, min(cw * 0.70, (min(xs) + max(xs)) * 0.5))
                    ty = max(ch * 0.34, min(ch * 0.60, (min(ys) + max(ys)) * 0.5 - ch * 0.12))
                    return tx, ty, z_wide
            return cw * 0.5, ch * 0.5, z_wide

        if self._cam_mode == "follow" and self._cam_targets:
            st = self._arena_actors.get(self._cam_targets[0])
            if st is None:
                return cw * 0.5, ch * 0.5, 1.0
            tx = max(cw * 0.14, min(cw * 0.86, float(st["cur_x"])))
            ty = max(ch * 0.22, min(ch * 0.65, float(st["cur_y"]) - ch * 0.14))
            return tx, ty, max(1.0, min(1.58, float(self._cam_desired_zoom or 1.38)))

        if self._cam_mode in ("pair", "group") and self._cam_targets:
            states = [self._arena_actors[cid] for cid in self._cam_targets if cid in self._arena_actors]
            if not states:
                return cw * 0.5, ch * 0.5, 1.0
            if len(states) == 1:
                st = states[0]
                return max(cw * 0.14, min(cw * 0.86, float(st["cur_x"]))), max(ch * 0.26, min(ch * 0.65, float(st["cur_y"]) - ch * 0.14)), 1.38
            xs = [float(s["cur_x"]) for s in states]
            ys = [float(s["cur_y"]) for s in states]
            min_x, max_x = min(xs), max(xs)
            min_y, max_y = min(ys), max(ys)
            dist_x = max_x - min_x
            dist_y = max_y - min_y
            tx = (min_x + max_x) * 0.5
            ty = max(ch * 0.28, min(ch * 0.62, (min_y + max_y) * 0.5 - ch * 0.13))
            zx = (cw * 0.86) / max(120.0, dist_x + cw * 0.28)
            zy = (ch * 0.80) / max(140.0, dist_y + ch * 0.44)
            max_z = 1.46 if len(states) == 2 else 1.34
            tz = max(0.84, min(max_z, min(zx, zy)))
            return tx, ty, tz

        return cw * 0.5, ch * 0.5, 1.0

    def _step_camera(self, dt: float, cw: int, ch: int) -> None:
        if self._inspect_state is None and self._active_anim is not None and self._active_anim.get("drives_camera"):
            return
        tx, ty, tz = self._compute_desired_camera(cw, ch)
        speed = 11.5 if (self._inspect_state is not None or self._inspect_returning_cam is not None) else 9.0
        k = 1.0 - math.exp(-dt * speed)
        self._cam_x += (tx - self._cam_x) * k
        self._cam_y += (ty - self._cam_y) * k
        self._cam_zoom += (tz - self._cam_zoom) * k
        if self._inspect_returning_cam is not None:
            if abs(self._cam_x - tx) < 0.6 and abs(self._cam_y - ty) < 0.6 and abs(self._cam_zoom - tz) < 0.004:
                self._cam_x, self._cam_y, self._cam_zoom = tx, ty, tz
                self._inspect_returning_cam = None

    # ---- 2D 舞台状态、帧更新与绘制 ----
    def _init_arena_actors(self, roster: List[Character]) -> None:
        self._arena_actors.clear()
        self._arena_hitboxes, self._arena_slot_hitboxes = [], []
        self._arena_combat_status_hitboxes = []
        for c in roster:
            self._arena_actors[id(c)] = {
                "char": c, "home_x": 200.0, "home_y": 300.0, "cur_x": 200.0, "cur_y": 300.0,
                "ground_y": 300.0, "pose": "idle" if c.alive else "retire", "frame_idx": 0, "opacity": 1.0,
                "hidden": False,
                "face_right": (not getattr(c, "is_neutral", False) and c.team == "P1"),
                "z_order": 0, "shake_amp": 0.0, "speech_text": "", "speech_until": 0.0,
                "dot_stack_ts": 0.0, "dot_stack_count": 0,
            }
        self._recompute_arena_layout(snap=True)
        if hasattr(self, "arena_canvas") and self.arena_canvas.winfo_exists():
            cw, ch = max(640, self.arena_canvas.winfo_width()), max(360, self.arena_canvas.winfo_height())
            self._cam_x, self._cam_y, self._cam_zoom = cw * 0.5, ch * 0.5, 1.0
            self.arena_canvas.bind("<Button-1>", self._on_arena_left_click)
            self.arena_canvas.bind("<B1-Motion>", self._on_arena_left_drag)
            self.arena_canvas.bind("<ButtonRelease-1>", self._on_arena_left_release)
            self.arena_canvas.bind("<Button-3>", self._on_arena_right_click)
            self.arena_canvas.bind("<Motion>", self._on_arena_mouse_move)
            self.arena_canvas.bind("<Leave>", self._on_arena_mouse_leave)
            self.arena_canvas.bind("<MouseWheel>", self._on_arena_mouse_wheel)
            self.arena_canvas.bind("<Button-4>", self._on_arena_mouse_wheel)
            self.arena_canvas.bind("<Button-5>", self._on_arena_mouse_wheel)
            if sys.platform == "darwin":
                self.arena_canvas.bind("<Button-2>", self._on_arena_right_click)

    def _on_arena_mouse_move(self, event: tk.Event) -> None:
        self._arena_mouse_pos = (float(event.x), float(event.y))
        if self._inspect_state is not None:
            self._update_inspect_hover(float(event.x), float(event.y))

    def _on_arena_mouse_leave(self, _event: tk.Event) -> None:
        self._arena_mouse_pos = None
        if self._inspect_state is not None:
            self._inspect_state["hovered_skill_idx"] = None
            self._inspect_state["hovered_status_name"] = None

    def _on_arena_resize(self) -> None:
        self._recompute_arena_layout(snap=(self._active_anim is None))
        if hasattr(self, "arena_canvas") and self.arena_canvas.winfo_exists() and self._cam_mode == "idle" and self._inspect_state is None:
            cw, ch = max(640, self.arena_canvas.winfo_width()), max(360, self.arena_canvas.winfo_height())
            self._cam_x, self._cam_y, self._cam_zoom = cw * 0.5, ch * 0.5, 1.0
        self._draw_arena()

    def _recompute_arena_layout(self, snap: bool = False) -> None:
        if not hasattr(self, "arena_canvas") or not self.arena_canvas.winfo_exists():
            return
        cw, ch = max(640, self.arena_canvas.winfo_width()), max(360, self.arena_canvas.winfo_height())
        ground_y = ch * 0.62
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
                    hy = max(ch * 0.48, min(ch * 0.72, ground_y + (i - (n - 1) / 2.0) * min(42.0, ch * 0.08)))
                was_home = abs(st["cur_x"] - st["home_x"]) < 2.0 and abs(st["cur_y"] - st["home_y"]) < 2.0
                st["home_x"], st["home_y"] = hx, hy
                if snap or was_home:
                    st["cur_x"], st["cur_y"], st["ground_y"], st["face_right"] = hx, hy, hy, is_left

        _place_side(p1_list, True)
        _place_side(p2_list, False)

        if neu_list:
            nn = len(neu_list)
            for i, st in enumerate(neu_list):
                if not p1_list and not p2_list:
                    xf = 0.24 if (nn == 2 and i == 0) else (0.76 if (nn == 2 and i == 1) else (0.18 + 0.64 * (i / max(1, nn - 1))))
                    hx = cw * xf
                    hy = ground_y if nn <= 2 else max(ch * 0.48, min(ch * 0.70, ground_y + (i - (nn - 1) / 2.0) * 28.0))
                else:
                    hx = cw * (0.50 if nn == 1 else (0.43 + 0.14 * (i / max(1, nn - 1))))
                    hy = max(ch * 0.46, ground_y - ch * 0.10 + (i % 2) * 28.0)
                was_home = abs(st["cur_x"] - st["home_x"]) < 2.0 and abs(st["cur_y"] - st["home_y"]) < 2.0
                st["home_x"], st["home_y"] = hx, hy
                if snap or was_home:
                    st["cur_x"], st["cur_y"], st["ground_y"], st["face_right"] = hx, hy, hy, (hx <= cw * 0.5)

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
        frame_start = time.monotonic()
        dt = min(0.06, max(0.001, frame_start - self._arena_last_tick))
        self._arena_last_tick = frame_start
        cw, ch = max(640, self.arena_canvas.winfo_width()), max(360, self.arena_canvas.winfo_height())
        if not self._paused:
            if (
                self._inspect_state is None
                and not self._waiting_clash_coin
                and not self._waiting_coin
                and (
                    self._clash_in_progress
                    or (self._active_anim is not None and self._active_anim["kind"] in ("clash_approach", "clash_approach_async", "clash_exchange", "clash_tie"))
                )
            ):
                self._turn_clash_time += dt
            self._step_hud_coins(dt)
            self._step_active_anim(dt)
            self._step_camera(dt, cw, ch)
            self._arena_fx = [fx for fx in self._arena_fx if not fx.__setitem__("elapsed", fx["elapsed"] + dt) and fx["elapsed"] < fx["duration"]]
            self._arena_shake_amp = 0.0 if self._arena_shake_amp < 0.4 else self._arena_shake_amp * 0.82
            for st in self._arena_actors.values():
                if st["shake_amp"] > 0:
                    st["shake_amp"] = 0.0 if st["shake_amp"] < 0.4 else st["shake_amp"] * 0.84
                if st["speech_text"] and frame_start > st["speech_until"]:
                    st["speech_text"] = ""
        elif self._inspect_state is not None or self._inspect_returning_cam is not None:
            self._step_camera(dt, cw, ch)
        self._draw_arena()
        work_ms = int((time.monotonic() - frame_start) * 1000)
        self.root.after(max(1, 16 - work_ms), self._tick_arena)

    def _begin_arena_anim(self, data: Dict[str, Any]) -> None:
        kind = data["kind"]
        cw, ch = max(640, self.arena_canvas.winfo_width()), max(360, self.arena_canvas.winfo_height())

        if kind in ("camera_focus", "focus_fade", "clash_approach", "clash_approach_async", "unopposed_approach", "aoe_approach", "clash_exchange", "skill_anim_seq", "hit_impact"):
            self._turn_blackout_hold = False
            self._turn_blackout_state = None

        if kind == "turn_end_center":
            self._turn_clash_time = 0.0
            self._clash_in_progress = False
            self._clashing_pair = self._focus_actor_ids = None
            self._clash_hud_states.clear()
            self._hide_roll_pill()
            self._hide_dock_overlay()
            self._cam_mode, self._cam_targets, self._cam_desired_zoom = "idle", [], 1.0
            faders = []
            fallers = []
            for st in self._arena_actors.values():
                st["frame_idx"] = 0
                st["z_order"] = 0
                st["hidden"] = False
                st["pose"] = "idle" if st["char"].alive else "retire"
                sop = float(st.get("opacity", 1.0))
                if sop < 0.99:
                    faders.append((st, sop))
                cy = float(st["cur_y"])
                gy = float(st.get("ground_y", st["home_y"]))
                if abs(cy - gy) > 1.5:
                    fallers.append((st, cy, gy))
            cam_dist = math.hypot(self._cam_x - cw * 0.5, self._cam_y - ch * 0.5)
            zoom_diff = abs(self._cam_zoom - 1.0)
            dur = 0.08 if (not faders and not fallers and cam_dist < 4.0 and zoom_diff < 0.02) else 0.40
            self._active_anim = {
                "kind": "turn_end_center",
                "elapsed": 0.0,
                "duration": dur,
                "drives_camera": True,
                "cam_sx": float(self._cam_x),
                "cam_sy": float(self._cam_y),
                "cam_sz": float(self._cam_zoom),
                "cam_tx": cw * 0.5,
                "cam_ty": ch * 0.5,
                "faders": faders,
                "fallers": fallers,
            }

        elif kind == "turn_end_dot_hold":
            dur = max(0.25, float(data.get("duration", 0.85)))
            self._active_anim = {"kind": "turn_end_dot_hold", "elapsed": 0.0, "duration": dur}

        elif kind == "turn_end_blackout":
            self._turn_blackout_hold = False
            self._turn_blackout_state = {"open_ratio": 1.45}
            self._active_anim = {"kind": "turn_end_blackout", "elapsed": 0.0, "duration": 0.54}

        elif kind == "turn_start_intro":
            t_num = int(data.get("turn_num", 1))
            self._turn_clash_time = 0.0
            self._clash_in_progress = False
            self._clashing_pair = self._focus_actor_ids = None
            self._clash_hud_states.clear()
            self._hide_dock_overlay()
            self._hide_roll_pill()
            for st in self._arena_actors.values():
                ch_obj = st["char"]
                st["z_order"], st["frame_idx"], st["opacity"], st["hidden"] = 0, 0, 1.0, False
                st["cur_x"], st["cur_y"], st["ground_y"] = st["home_x"], st["home_y"], st["home_y"]
                st["face_right"] = (st["home_x"] <= cw * 0.5) if getattr(ch_obj, "is_neutral", False) else (ch_obj.team == "P1")
                st["pose"] = "idle" if ch_obj.alive else "retire"

            self._turn_banner_frames.clear()
            self._turn_banner_composed_rgba = self._compose_turn_banner_rgba(t_num, cw, ch)
            self._cam_mode, self._cam_targets, self._cam_desired_zoom = "idle", [], 1.0

            if self._turn_blackout_hold:
                self._turn_blackout_hold = False
                self._turn_blackout_state = {"open_ratio": 0.0}
                self._cam_x, self._cam_y, self._cam_zoom = cw * 0.5, ch * 0.5, 2.15
                self._turn_banner_state = {"turn_num": t_num, "opacity": 0.0}
                self._active_anim = {
                    "kind": "turn_start_intro",
                    "from_blackout": True,
                    "drives_camera": True,
                    "elapsed": 0.0,
                    "reveal_dur": 0.20,
                    "zoom_start": 2.15,
                    "zoom_dur": 0.42,
                    "banner_delay": 0.05,
                    "hold": 0.35,
                    "fade": 0.75,
                    "duration": 1.15,
                }
            else:
                self._turn_blackout_state = None
                self._cam_x, self._cam_y, self._cam_zoom = cw * 0.5, ch * 0.5, 1.0
                self._turn_banner_state = {"turn_num": t_num, "opacity": 1.0}
                self._active_anim = {
                    "kind": "turn_start_intro",
                    "from_blackout": False,
                    "drives_camera": False,
                    "elapsed": 0.0,
                    "hold": 0.35,
                    "fade": 0.80,
                    "duration": 1.15,
                }

        elif kind == "camera_focus":
            act_ch = data.get("actor")
            if act_ch is None or id(act_ch) not in self._arena_actors:
                self._anim_event.set()
                return
            self._cam_mode = "follow"
            self._cam_targets = [id(act_ch)]
            self._cam_desired_zoom = float(data.get("zoom", 1.38))
            self._active_anim = {"kind": "camera_focus", "elapsed": 0.0, "duration": float(data.get("duration", 0.28))}

        elif kind == "focus_fade":
            focus_ids = set(data.get("focus_ids") or ())
            self._focus_actor_ids = focus_ids
            faders = [(st, float(st.get("opacity", 1.0)), 1.0 if (not focus_ids or cid in focus_ids) else 0.30)
                      for cid, st in self._arena_actors.items() if abs(st.get("opacity", 1.0) - (1.0 if (not focus_ids or cid in focus_ids) else 0.30)) > 0.02]
            if not faders:
                self._anim_event.set()
                return
            self._active_anim = {"kind": "focus_fade", "elapsed": 0.0, "duration": 0.14, "faders": faders}

        elif kind in ("clash_approach", "clash_approach_async"):
            s1, s2 = self._arena_actors.get(id(data["c1"])), self._arena_actors.get(id(data["c2"]))
            is_async = (kind == "clash_approach_async")
            if not s1 or not s2:
                self._clash_range_event.set()
                self._clash_approach_done_event.set()
                if not is_async:
                    self._anim_event.set()
                return
            self._cam_mode = "pair"
            self._cam_targets = [id(data["c1"]), id(data["c2"])]
            mid_x, mid_y, gap = (s1["home_x"] + s2["home_x"]) / 2.0, (s1["home_y"] + s2["home_y"]) / 2.0, min(175.0, max(100.0, cw * 0.13))
            lf = s1["home_x"] <= s2["home_x"]
            tx1, tx2 = mid_x - (gap / 2.0 if lf else -gap / 2.0), mid_x + (gap / 2.0 if lf else -gap / 2.0)
            s1["face_right"], s2["face_right"], s1["pose"], s2["pose"], s1["frame_idx"], s2["frame_idx"] = (tx1 <= tx2), (tx2 < tx1), "move", "move", 0, 0

            trigger_dist = max(240.0, cw * CLASH_ROLL_TRIGGER_DIST_RATIO)
            if abs(s1["cur_x"] - s2["cur_x"]) <= trigger_dist:
                self._clash_range_event.set()

            spd = self._get_clash_speed_mult()
            self._active_anim = {
                "kind": kind,
                "elapsed": 0.0,
                "duration": max(0.14, (0.62 if is_async else 0.42) / spd),
                "is_async": is_async,
                "movers": [(s1, s1["cur_x"], s1["cur_y"], tx1, mid_y), (s2, s2["cur_x"], s2["cur_y"], tx2, mid_y)],
            }

        elif kind == "unopposed_approach":
            sa, st = self._arena_actors.get(id(data["actor"])), self._arena_actors.get(id(data["target"]))
            if not sa or not st:
                self._anim_event.set()
                return
            self._cam_mode = "pair"
            self._cam_targets = [id(data["actor"]), id(data["target"])]
            sa["face_right"] = sa["home_x"] <= st["cur_x"]
            tx = st["cur_x"] - (1.0 if sa["face_right"] else -1.0) * min(135.0, cw * 0.11)
            sa["pose"], sa["frame_idx"], sa["z_order"] = "move", 0, 10
            self._active_anim = {"kind": "unopposed_approach", "elapsed": 0.0, "duration": 0.36, "movers": [(sa, sa["cur_x"], sa["cur_y"], tx, st["cur_y"])]}

        elif kind == "aoe_approach":
            sa = self._arena_actors.get(id(data["actor"]))
            if not sa:
                self._anim_event.set()
                return
            self._cam_mode = "follow"
            self._cam_targets = [id(data["actor"])]
            self._cam_desired_zoom = 1.36
            tx = sa["home_x"] + (1.0 if sa["face_right"] else -1.0) * min(140.0, cw * 0.11)
            sa["pose"], sa["frame_idx"], sa["z_order"] = "move", 0, 10
            self._active_anim = {"kind": "aoe_approach", "elapsed": 0.0, "duration": 0.34, "movers": [(sa, sa["cur_x"], sa["cur_y"], tx, sa["ground_y"])]}

        elif kind == "clash_exchange":
            s1, s2 = self._arena_actors.get(id(data["c1"])), self._arena_actors.get(id(data["c2"]))
            if not s1 or not s2:
                self._anim_event.set()
                return
            self._cam_mode = "pair"
            self._cam_targets = [id(data["c1"]), id(data["c2"])]
            spd = self._get_clash_speed_mult()
            st1 = [(pn, fi, max(0.025, sd / spd)) for pn, fi, sd in self._get_clash_action_steps(s1["char"], data.get("sk1"))]
            st2 = [(pn, fi, max(0.025, sd / spd)) for pn, fi, sd in self._get_clash_action_steps(s2["char"], data.get("sk2"))]
            self._active_anim = {
                "kind": "clash_exchange", "elapsed": 0.0,
                "duration": max(0.06, sum(d for _, _, d in st1), sum(d for _, _, d in st2)),
                "s1": s1, "s2": s2, "steps1": st1, "steps2": st2,
            }

        elif kind == "clash_tie":
            s1, s2 = self._arena_actors.get(id(data["c1"])), self._arena_actors.get(id(data["c2"]))
            if not s1 or not s2:
                self._anim_event.set()
                return
            self._cam_mode = "pair"
            self._cam_targets = [id(data["c1"]), id(data["c2"])]
            self._arena_fx.append({"kind": "clash_spark", "x": (s1["cur_x"] + s2["cur_x"]) / 2.0, "y": (s1["cur_y"] + s2["cur_y"]) / 2.0 - 75.0, "elapsed": 0.0, "duration": 0.28, "color": ACCENT_GOLD})
            self._active_anim = {
                "kind": "clash_tie", "elapsed": 0.0,
                "duration": max(0.06, 0.22 / self._get_clash_speed_mult()),
                "s1": s1, "s2": s2, "x1": s1["cur_x"], "x2": s2["cur_x"],
            }

        elif kind == "skill_anim_seq":
            sa, st = self._arena_actors.get(id(data["attacker"])), self._arena_actors.get(id(data["target"])) if data.get("target") else None
            steps = list(data.get("steps") or [])
            if not sa or not steps:
                self._anim_event.set()
                return
            self._cam_mode = "follow"
            self._cam_targets = [id(data["attacker"])]
            self._cam_desired_zoom = 1.42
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
                "move_sx": sa["cur_x"], "move_sy": sa["cur_y"], "move_tx": sa["cur_x"], "move_ty": sa["cur_y"],
                "smooth_move": False, "lunge_sx": sa["cur_x"], "lunge_tx": sa["cur_x"], "step_s": 0.0, "step_e": 0.1,
                "kb_sx": st["cur_x"] if st else 0.0, "kb_tx": st["cur_x"] if st else 0.0, "kb_active": False, "kb_s": 0.0, "kb_e": 0.1,
            }

        elif kind == "hit_impact":
            st = self._arena_actors.get(id(data["target"]))
            sa = self._arena_actors.get(id(data["attacker"])) if data.get("attacker") else None
            dmg, kb = int(data.get("damage", 0)), float(data.get("knockback", 36.0))
            nearby_kb = float(data.get("nearby_knockback", 0.0))
            nearby_rad = max(320.0, cw * 0.34, float(data.get("nearby_radius", 420.0)))
            pushed_ids = data.get("pushed_ids")
            heavy = bool(data.get("heavy", kb >= 80.0))
            if st is None:
                self._anim_event.set()
                return

            hit_cam_mode = str(data.get("hit_cam_mode", "")).lower()
            if hit_cam_mode == "wide":
                self._cam_mode = "wide"
                self._cam_targets = [id(sa["char"]), id(st["char"])] if (sa is not None and sa is not st) else [id(st["char"])]
                self._cam_desired_zoom = float(data.get("hit_cam_zoom", 0.88))
            elif sa is not None and sa is not st:
                self._cam_mode = "pair"
                self._cam_targets = [id(sa["char"]), id(st["char"])]
            else:
                self._cam_mode = "follow"
                self._cam_targets = [id(st["char"])]
                self._cam_desired_zoom = 1.40

            st["pose"], st["frame_idx"], st["shake_amp"] = ("dmg" if st["char"].alive else "retire"), 0, (20.0 if heavy else 14.0)
            self._arena_shake_amp = 12.0 if heavy else 6.0
            sign = 1.0 if (sa and st["cur_x"] >= sa["cur_x"]) or not st["face_right"] else -1.0
            impact_x, impact_y = float(st["cur_x"]), float(st["cur_y"])
            kb_x = max(65.0, min(cw - 65.0, impact_x + sign * kb))
            if isinstance(pushed_ids, set):
                pushed_ids.add(id(st["char"]))

            nearby_movers: List[Tuple[Dict[str, Any], float, float]] = []
            if nearby_kb > 0.0:
                self._arena_fx.append({
                    "kind": "shockwave_ring", "x": impact_x, "y": impact_y - 50,
                    "elapsed": 0.0, "duration": 0.42, "color": ACCENT_GOLD if heavy else ACCENT_RED,
                })
                for cid, nst in self._arena_actors.items():
                    if nst is st or nst is sa or not nst["char"].alive or nst.get("hidden"):
                        continue
                    if isinstance(pushed_ids, set) and cid in pushed_ids:
                        continue
                    dist = math.hypot(float(nst["cur_x"]) - impact_x, float(nst["cur_y"]) - impact_y)
                    if dist <= nearby_rad:
                        n_dir = (1.0 if float(nst["cur_x"]) >= impact_x else -1.0) if abs(float(nst["cur_x"]) - impact_x) > 25.0 else sign
                        falloff = max(0.55, 1.0 - (dist / nearby_rad) * 0.45)
                        n_tx = max(65.0, min(cw - 65.0, float(nst["cur_x"]) + n_dir * nearby_kb * falloff))
                        nst["pose"], nst["frame_idx"], nst["shake_amp"] = "dmg", 0, 12.0
                        nearby_movers.append((nst, float(nst["cur_x"]), n_tx))
                        if isinstance(pushed_ids, set):
                            pushed_ids.add(cid)

            self._spawn_damage_popup(st, dmg, data.get("source_type", "skill"), heavy=heavy)
            self._arena_fx.append({"kind": ("heavy_burst" if heavy else "slash_hit"), "x": impact_x, "y": impact_y - 72, "elapsed": 0.0, "duration": (0.36 if heavy else 0.28), "color": (ACCENT_GOLD if heavy else ACCENT_RED)})
            self._active_anim = {
                "kind": "hit_impact", "elapsed": 0.0, "duration": (0.44 if (heavy or nearby_movers) else 0.28),
                "st": st, "sx": impact_x, "tx": kb_x, "nearby_movers": nearby_movers,
            }
        else:
            self._anim_event.set()

    def _step_active_anim(self, dt: float) -> None:
        anim = self._active_anim
        if anim is None:
            return
        anim["elapsed"] += dt
        t, dur, kind = anim["elapsed"], max(0.01, anim["duration"]), anim["kind"]
        cw, ch = max(640, self.arena_canvas.winfo_width()), max(360, self.arena_canvas.winfo_height())

        if kind == "turn_end_center":
            k = _ease_out_cubic(t / dur)
            for st, sop in anim["faders"]:
                st["opacity"] = sop + (1.0 - sop) * k
            for st, sy, gy in anim["fallers"]:
                st["cur_y"] = sy + (gy - sy) * k
            self._cam_x = anim["cam_sx"] + (anim["cam_tx"] - anim["cam_sx"]) * k
            self._cam_y = anim["cam_sy"] + (anim["cam_ty"] - anim["cam_sy"]) * k
            self._cam_zoom = anim["cam_sz"] + (1.0 - anim["cam_sz"]) * k
            if t >= dur:
                self._cam_x, self._cam_y, self._cam_zoom = anim["cam_tx"], anim["cam_ty"], 1.0
                for st, _ in anim["faders"]:
                    st["opacity"] = 1.0
                for st, _, gy in anim["fallers"]:
                    st["cur_y"] = gy
                self._active_anim = None
                self._anim_event.set()

        elif kind == "turn_end_dot_hold":
            if t >= dur:
                for st in self._arena_actors.values():
                    st["pose"] = "idle" if st["char"].alive else "retire"
                self._active_anim = None
                self._anim_event.set()

        elif kind == "turn_end_blackout":
            p = min(1.0, t / dur)
            ease = 1.0 - (1.0 - p) ** 3.2
            open_ratio = max(0.0, 1.45 * (1.0 - ease))
            self._turn_blackout_state = {"open_ratio": open_ratio}
            if t >= dur:
                self._turn_blackout_state = None
                self._turn_blackout_hold = True
                self._active_anim = None
                self._anim_event.set()

        elif kind == "turn_start_intro":
            if anim.get("from_blackout"):
                rev_dur = anim["reveal_dur"]
                z_dur = anim["zoom_dur"]
                b_delay = anim["banner_delay"]
                hold = anim["hold"]
                fade = anim["fade"]

                if t < rev_dur:
                    rp = _ease_out_cubic(t / rev_dur)
                    self._turn_blackout_state = {"open_ratio": 1.48 * rp}
                else:
                    self._turn_blackout_state = None

                zp = _ease_out_cubic(min(1.0, t / max(0.01, z_dur)))
                self._cam_x = cw * 0.5
                self._cam_y = ch * 0.5
                self._cam_zoom = anim["zoom_start"] + (1.0 - anim["zoom_start"]) * zp

                if self._turn_banner_state is not None:
                    bt = t - b_delay
                    if bt <= 0:
                        op = 0.0
                    elif bt <= 0.10:
                        op = bt / 0.10
                    elif bt <= 0.10 + hold:
                        op = 1.0
                    else:
                        op = max(0.0, 1.0 - (bt - 0.10 - hold) / max(0.01, fade))
                    self._turn_banner_state["opacity"] = op
            else:
                hold, fade = anim["hold"], anim["fade"]
                op = 1.0 if t <= hold else max(0.0, 1.0 - (t - hold) / max(0.01, fade))
                if self._turn_banner_state is not None:
                    self._turn_banner_state["opacity"] = op

            if t >= dur:
                self._cam_x, self._cam_y, self._cam_zoom = cw * 0.5, ch * 0.5, 1.0
                self._turn_blackout_state = None
                self._turn_blackout_hold = False
                self._turn_banner_state = self._turn_banner_composed_rgba = None
                self._turn_banner_frames.clear()
                self._active_anim = None
                self._anim_event.set()

        elif kind == "camera_focus":
            if t >= dur:
                self._active_anim = None
                self._anim_event.set()

        elif kind == "focus_fade":
            p = min(1.0, t / dur)
            for st, s_op, t_op in anim["faders"]:
                cur = s_op + (t_op - s_op) * p
                st["opacity"] = t_op if (abs(cur - t_op) < 0.08 or t >= dur) else (0.30 if cur < 0.50 else (0.65 if cur < 0.85 else 1.0))
            if t >= dur:
                for st, _, t_op in anim["faders"]:
                    st["opacity"] = t_op
                self._active_anim = None
                self._anim_event.set()

        elif kind in ("clash_approach", "clash_approach_async", "unopposed_approach", "aoe_approach"):
            p = min(1.0, t / dur)
            k = (0.35 * p + 0.65 * _ease_out_cubic(p)) if kind == "clash_approach_async" else _ease_out_cubic(p)
            for st, sx, sy, tx, ty in anim["movers"]:
                st["cur_x"], st["cur_y"] = sx + (tx - sx) * k, sy + (ty - sy) * k
                st["ground_y"] = st["cur_y"]

            if kind == "clash_approach_async" and len(anim["movers"]) == 2:
                s1_m, s2_m = anim["movers"][0][0], anim["movers"][1][0]
                trigger_dist = max(240.0, cw * CLASH_ROLL_TRIGGER_DIST_RATIO)
                if abs(s1_m["cur_x"] - s2_m["cur_x"]) <= trigger_dist:
                    self._clash_range_event.set()

            if t >= dur:
                for st, _, _, tx, ty in anim["movers"]:
                    st["cur_x"], st["cur_y"], st["ground_y"], st["frame_idx"] = tx, ty, ty, 0
                    st["pose"] = "retire" if not st["char"].alive else ("clash" if kind in ("clash_approach", "clash_approach_async") else "idle")
                if kind in ("clash_approach", "clash_approach_async") and len(anim["movers"]) == 2:
                    self._clashing_pair = (anim["movers"][0][0], anim["movers"][1][0])
                self._active_anim = None
                if kind == "clash_approach_async":
                    self._clash_range_event.set()
                    self._clash_approach_done_event.set()
                else:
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
            sign = 1.0 if sa["face_right"] else -1.0
            cur_idx, (s_start, s_end, s_info) = len(anim["timeline"]) - 1, anim["timeline"][-1]
            for idx, (a, b, info) in enumerate(anim["timeline"]):
                if t <= b:
                    cur_idx, s_start, s_end, s_info = idx, a, b, info
                    break
            if cur_idx > anim["active_idx"]:
                if anim["kb_active"] and st is not None:
                    st["cur_x"] = anim["kb_tx"]
                if anim.get("smooth_move"):
                    sa["cur_x"], sa["cur_y"] = anim["move_tx"], anim["move_ty"]
                anim["active_idx"] = cur_idx
                sa["hidden"] = bool(s_info.get("hidden", False))
                sa["pose"], sa["frame_idx"] = s_info["pose"], s_info["frame_idx"]

                cam_req = s_info.get("cam", "")
                if cam_req == "hold":
                    self._cam_mode = "hold"
                elif cam_req == "target" and st is not None:
                    self._cam_mode = "follow"
                    self._cam_targets = [id(st["char"])]
                    if s_info.get("cam_zoom") is not None:
                        self._cam_desired_zoom = float(s_info["cam_zoom"])
                elif cam_req == "actor":
                    self._cam_mode = "follow"
                    self._cam_targets = [id(sa["char"])]
                    if s_info.get("cam_zoom") is not None:
                        self._cam_desired_zoom = float(s_info["cam_zoom"])
                elif cam_req == "pair" and st is not None:
                    self._cam_mode = "pair"
                    self._cam_targets = [id(sa["char"]), id(st["char"])]
                elif cam_req == "wide":
                    self._cam_mode = "wide"
                    self._cam_targets = [id(sa["char"]), id(st["char"])] if st is not None else [id(sa["char"])]
                    if s_info.get("cam_zoom") is not None:
                        self._cam_desired_zoom = float(s_info["cam_zoom"])

                pos, y_off = s_info.get("pos", "self"), float(s_info.get("y_offset", 0.0))
                prev_x, prev_y = float(sa["cur_x"]), float(sa["cur_y"])
                tgt_x, tgt_y, ground_plane = anim["sa_base_x"], anim["sa_base_y"], anim["sa_base_ground"]
                if pos == "home":
                    tgt_x, tgt_y, ground_plane = sa["home_x"], sa["home_y"], sa["home_y"]
                elif pos == "self_air":
                    tgt_x = anim["sa_base_x"]
                    ground_plane = anim["sa_base_ground"]
                    tgt_y = max(ch * 0.14, ground_plane + (y_off if y_off != 0.0 else -125.0))
                elif pos in ("mid", "mid_top") and st is not None:
                    tgt_x = (anim["sa_base_x"] + st["cur_x"]) / 2.0
                    ground_plane = min(anim["sa_base_ground"], float(st.get("ground_y", st["cur_y"])))
                    tgt_y = (max(ch * 0.25, ground_plane - ch * 0.17) + y_off) if pos == "mid_top" else (ground_plane + y_off)
                elif pos in ("enemy", "target") and st is not None and st is not sa:
                    tgt_x = max(75.0, min(cw - 75.0, st["cur_x"] - sign * 28.0))
                    ground_plane = float(st.get("ground_y", st["cur_y"]))
                    tgt_y = st["cur_y"] + y_off
                else:
                    tgt_y = ground_plane + y_off

                is_smooth = bool(s_info.get("smooth", pos == "self_air")) and not sa["hidden"]
                anim["smooth_move"] = is_smooth
                anim["move_sx"], anim["move_sy"] = prev_x, prev_y
                anim["move_tx"], anim["move_ty"] = tgt_x, tgt_y
                sa["ground_y"] = ground_plane
                if not is_smooth:
                    if not sa["hidden"] and pos in ("mid", "mid_top", "enemy", "target"):
                        d_col = ACCENT_RED if s_info.get("fx") == "burst" else ACCENT_GOLD
                        self._arena_fx.append({"kind": "dash_line", "x0": prev_x, "y0": prev_y - 50, "x1": tgt_x, "y1": tgt_y - 50, "elapsed": 0.0, "duration": 0.28, "color": d_col})
                    sa["cur_x"], sa["cur_y"] = tgt_x, tgt_y

                anim["lunge_sx"], anim["lunge_tx"] = tgt_x, tgt_x + sign * float(s_info.get("lunge", 0.0))
                anim["step_s"], anim["step_e"] = s_start, s_end
                kb_dist = float(s_info.get("knockback", 0.0))
                if kb_dist > 0 and st is not None and st is not sa:
                    st["pose"], st["frame_idx"], st["shake_amp"], self._arena_shake_amp = "dmg", 0, 16.0, 8.0
                    anim["kb_sx"], anim["kb_tx"] = st["cur_x"], max(75.0, min(cw - 75.0, st["cur_x"] + sign * kb_dist))
                    anim["kb_s"], anim["kb_e"], anim["kb_active"] = s_start, s_end, True
                else:
                    anim["kb_active"] = False

                fx_name = s_info.get("fx")
                if fx_name:
                    if fx_name in ("charge", "charge_strong"):
                        self._arena_fx.append({
                            "kind": fx_name, "x": tgt_x, "y": tgt_y - 72,
                            "elapsed": 0.0, "duration": max(0.25, s_end - s_start),
                            "color": ACCENT_RED if fx_name == "charge_strong" else ACCENT_GOLD,
                        })
                    else:
                        fxt = st if (st is not None and st is not sa) else sa
                        if fx_name == "spark" and st is not None:
                            fx_x, fx_y, fxk, fxc = (sa["cur_x"] + st["cur_x"]) / 2.0, st["cur_y"] - 70, "clash_spark", ACCENT_GOLD
                        elif fx_name == "burst":
                            fx_x, fx_y, fxk, fxc = fxt["cur_x"], fxt["cur_y"] - 72, "heavy_burst", ACCENT_RED
                        else:
                            fx_x, fx_y, fxk, fxc = fxt["cur_x"], fxt["cur_y"] - 72, "slash_hit", ACCENT_GOLD
                        self._arena_fx.append({"kind": fxk, "x": fx_x, "y": fx_y, "elapsed": 0.0, "duration": 0.30, "color": fxc})

            sub_p = _ease_out_cubic((t - anim["step_s"]) / max(0.01, anim["step_e"] - anim["step_s"]))
            if anim.get("smooth_move"):
                sa["cur_x"] = anim["move_sx"] + (anim["move_tx"] - anim["move_sx"]) * sub_p
                sa["cur_y"] = anim["move_sy"] + (anim["move_ty"] - anim["move_sy"]) * sub_p
            elif abs(anim["lunge_tx"] - anim["lunge_sx"]) > 0.1:
                sa["cur_x"] = anim["lunge_sx"] + (anim["lunge_tx"] - anim["lunge_sx"]) * sub_p
            if anim["kb_active"] and st is not None:
                kb_p = _ease_out_cubic((t - anim["kb_s"]) / max(0.01, anim["kb_e"] - anim["kb_s"]))
                st["cur_x"] = anim["kb_sx"] + (anim["kb_tx"] - anim["kb_sx"]) * kb_p
            if t >= dur:
                sa["hidden"] = False
                if anim.get("smooth_move"):
                    sa["cur_x"], sa["cur_y"] = anim["move_tx"], anim["move_ty"]
                if anim["kb_active"] and st is not None:
                    st["cur_x"] = anim["kb_tx"]
                self._active_anim = None
                self._anim_event.set()

        elif kind == "hit_impact":
            k, st = _ease_out_cubic(t / dur), anim["st"]
            st["cur_x"] = anim["sx"] + (anim["tx"] - anim["sx"]) * k
            for nst, nsx, ntx in anim.get("nearby_movers", ()):
                nst["cur_x"] = nsx + (ntx - nsx) * k
            if t >= dur:
                st["cur_x"] = anim["tx"]
                if not st["char"].alive:
                    st["pose"] = "retire"
                for nst, _, ntx in anim.get("nearby_movers", ()):
                    nst["cur_x"] = ntx
                    nst["pose"] = "idle" if nst["char"].alive else "retire"
                self._active_anim = None
                self._anim_event.set()

    def _spawn_damage_popup(
        self,
        st: Dict[str, Any],
        dmg: int,
        source_type: str,
        heavy: bool = False,
        extra: Optional[Dict[str, Any]] = None,
        in_turn_end: bool = False,
    ) -> None:
        now = time.monotonic()
        status_name, status_cat, st_col = self._resolve_damage_status_info(source_type, target=st["char"], extra=extra)
        if status_name is not None:
            if now - float(st.get("dot_stack_ts", 0.0)) < 0.75:
                st["dot_stack_count"] = int(st.get("dot_stack_count", 0)) + 1
            else:
                st["dot_stack_count"] = 0
            st["dot_stack_ts"] = now
            stack_idx = st["dot_stack_count"]
            y_off = 138 + stack_idx * 30
            self._arena_fx.append({
                "kind": "float_text",
                "text": f"-{dmg}",
                "status_name": status_name,
                "status_category": status_cat,
                "x": st["cur_x"],
                "y": st["cur_y"] - y_off,
                "elapsed": 0.0,
                "duration": 1.25 if in_turn_end else 1.0,
                "color": st_col,
                "big": in_turn_end,
            })
            if in_turn_end:
                st["shake_amp"] = 11.0
                st["pose"] = "dmg" if st["char"].alive else "retire"
                self._arena_fx.append({
                    "kind": "clash_spark",
                    "x": st["cur_x"],
                    "y": st["cur_y"] - 74,
                    "elapsed": 0.0,
                    "duration": 0.42,
                    "color": st_col,
                })
        else:
            col = ACCENT_GOLD if heavy else ACCENT_RED
            self._arena_fx.append({
                "kind": "float_text",
                "text": f"{'暴击重创 ' if heavy else ''}-{dmg}",
                "x": st["cur_x"] + (14 if not st["face_right"] else -14),
                "y": st["cur_y"] - 140,
                "elapsed": 0.0,
                "duration": 0.95,
                "color": col,
                "big": heavy,
            })

    def _draw_full_stage_backdrop(self, cv: tk.Canvas, cw: int, ch: int, ox: float, oy: float) -> None:
        bg_photo = self._get_stage_bg_photo(cw, ch, z=self._cam_zoom, cam_x=self._cam_x, cam_y=self._cam_y)
        if bg_photo is not None:
            cv.create_image(cw * 0.5 + ox * 0.4, ch * 0.5 + oy * 0.4, image=bg_photo, anchor=tk.CENTER)
            setattr(cv, "_stage_bg_ref", bg_photo)
            return

        horizon_wy = ch * 0.42
        _, hy = self._cam_transform(cw * 0.5, horizon_wy, cw, ch, ox, oy)
        hy_draw = max(0.0, min(float(ch), hy))

        if hy_draw > 0:
            cv.create_rectangle(0, 0, cw, hy_draw, fill="#161B28", outline="")
            _, top_band_y = self._cam_transform(cw * 0.5, ch * 0.14, cw, ch, ox, oy)
            if top_band_y > 0:
                cv.create_rectangle(0, 0, cw, min(hy_draw, top_band_y), fill="#121622", outline="")
            _, glow_top = self._cam_transform(cw * 0.5, horizon_wy - ch * 0.08, cw, ch, ox, oy)
            if glow_top < hy_draw:
                cv.create_rectangle(0, max(0.0, glow_top), cw, hy_draw, fill="#22212E", outline="")

            bay_w = max(160.0, cw / 6.0)
            wx_start = -cw * 1.2
            wx_end = cw * 2.2
            x = wx_start
            while x < wx_end:
                sx0, sy0 = self._cam_transform(x + 28, ch * 0.09, cw, ch, ox, oy)
                sx1, sy1 = self._cam_transform(x + bay_w - 28, horizon_wy - 20, cw, ch, ox, oy)
                if sx1 >= -40 and sx0 <= cw + 40:
                    cv.create_rectangle(sx0, sy0, sx1, sy1, fill="#1A1F2D", outline="#2E354B", width=1)
                    ix0, iy0 = self._cam_transform(x + 36, ch * 0.12, cw, ch, ox, oy)
                    ix1, iy1 = self._cam_transform(x + bay_w - 36, horizon_wy - 28, cw, ch, ox, oy)
                    cv.create_rectangle(ix0, iy0, ix1, iy1, fill="#1E2334", outline="#483D32", width=1)
                    px0, _ = self._cam_transform(x - 10, 0.0, cw, ch, ox, oy)
                    px1, _ = self._cam_transform(x + 14, horizon_wy, cw, ch, ox, oy)
                    cv.create_rectangle(px0, 0, px1, hy_draw, fill="#11141F", outline="#282E42", width=1)
                    lx, _ = self._cam_transform(x + 2, 0.0, cw, ch, ox, oy)
                    cv.create_line(lx, 0, lx, hy_draw, fill="#4E4234", width=1)
                x += bay_w

            _, rail_top = self._cam_transform(cw * 0.5, horizon_wy - 16, cw, ch, ox, oy)
            cv.create_rectangle(0, max(0.0, rail_top), cw, hy_draw, fill="#171A26", outline="")
            if 0 <= rail_top <= ch:
                cv.create_line(0, rail_top, cw, rail_top, fill="#6E5A3E", width=2)
            if 0 <= hy <= ch:
                cv.create_line(0, hy, cw, hy, fill="#3D4663", width=2)

        if hy_draw < ch:
            cv.create_rectangle(0, hy_draw, cw, ch, fill="#1B1F2E", outline="")
            _, fg_y = self._cam_transform(cw * 0.5, ch * 0.72, cw, ch, ox, oy)
            if fg_y < ch:
                cv.create_rectangle(0, max(hy_draw, fg_y), cw, ch, fill="#141825", outline="")
            vp_wx, vp_wy = cw * 0.5, ch * 0.12
            for i in range(-14, 15):
                x_top_w = cw * 0.5 + i * (cw * 0.075)
                x_bot_w = cw * 0.5 + (x_top_w - vp_wx) * ((ch * 1.6 - vp_wy) / max(1.0, horizon_wy - vp_wy))
                sx_t, sy_t = self._cam_transform(x_top_w, horizon_wy, cw, ch, ox, oy)
                sx_b, sy_b = self._cam_transform(x_bot_w, ch * 1.6, cw, ch, ox, oy)
                if max(sx_t, sx_b) >= -20 and min(sx_t, sx_b) <= cw + 20:
                    cv.create_line(sx_t, sy_t, sx_b, sy_b, fill="#262C40", width=1)
            for fy in (0.48, 0.56, 0.66, 0.78, 0.91, 1.06):
                _, psy = self._cam_transform(cw * 0.5, ch * fy, cw, ch, ox, oy)
                if hy_draw <= psy <= ch:
                    cv.create_line(0, psy, cw, psy, fill="#23293B", width=1)
            ex0, ey0 = self._cam_transform(cw * 0.26, ch * 0.51, cw, ch, ox, oy)
            ex1, ey1 = self._cam_transform(cw * 0.74, ch * 0.73, cw, ch, ox, oy)
            cv.create_oval(ex0, ey0, ex1, ey1, outline="#2D334A", width=2)

    def _draw_combat_status_icons(
        self,
        cv: tk.Canvas,
        c: Character,
        hx: float,
        start_y: float,
        z: float,
        is_faded: bool,
        mp: Optional[Tuple[float, float]],
    ) -> Optional[Tuple[StatusEffect, float, float]]:
        statuses = list(c.statuses.values())
        if not statuses:
            return None
        badge_sz = max(20, min(30, int(round(26 * max(0.85, min(1.20, z)) / 2.0) * 2)))
        gap = 6
        visible = statuses[:10]
        per_row = min(5, len(visible))
        hovered_tip: Optional[Tuple[StatusEffect, float, float]] = None

        for idx, st_obj in enumerate(visible):
            row_i, col_i = divmod(idx, per_row)
            row_count = min(per_row, len(visible) - row_i * per_row)
            row_w = row_count * badge_sz + max(0, row_count - 1) * gap
            bx0 = hx - row_w * 0.5 + col_i * (badge_sz + gap)
            by0 = start_y + row_i * (badge_sz + 5)
            bx1 = bx0 + badge_sz
            by1 = by0 + badge_sz

            cx = (bx0 + bx1) * 0.5
            cy = (by0 + by1) * 0.5

            is_hov = bool(mp is not None and bx0 <= mp[0] <= bx1 and by0 <= mp[1] <= by1)
            photo = self._get_status_icon_photo(st_obj, badge_sz, dimmed=is_faded)
            if photo is not None:
                cv.create_image(cx, cy, image=photo, anchor=tk.CENTER)
                setattr(cv, f"_cst_{id(c)}_{idx}", photo)
            else:
                t_col = "#E05A67" if st_obj.is_debuff else ("#4CC082" if st_obj.is_buff else "#E8BA5A")
                cv.create_text(cx, cy, text=st_obj.name[:1], fill=t_col, font=(FONT_NAME, 10, "bold"))

            if is_hov and not is_faded:
                hovered_tip = (st_obj, cx, by0 - 6)

            stk_txt = str(st_obj.stacks)
            f_sz = max(8, int(badge_sz * 0.40))
            txt_col = "#7E8494" if is_faded else "#FFFFFF"
            for ox_s, oy_s in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                cv.create_text(bx1 + ox_s, by1 + oy_s, text=stk_txt, fill="#000", font=("Impact", f_sz), anchor=tk.SE)
            cv.create_text(bx1, by1, text=stk_txt, fill=txt_col, font=("Impact", f_sz), anchor=tk.SE)

            self._arena_combat_status_hitboxes.append((c, st_obj, bx0, by0, bx1, by1))

        return hovered_tip

    def _draw_arena(self) -> None:
        if not hasattr(self, "arena_canvas") or not self.arena_canvas.winfo_exists():
            return
        cv = self.arena_canvas
        cw, ch = max(640, cv.winfo_width()), max(360, cv.winfo_height())
        cv.delete("all")
        self._arena_hitboxes, self._arena_slot_hitboxes = [], []
        self._arena_combat_status_hitboxes = []

        ox = (math.sin(time.monotonic() * 68.0) * self._arena_shake_amp) if (self._arena_shake_amp > 0.4 and not self._paused) else 0.0
        oy = (math.cos(time.monotonic() * 52.0) * self._arena_shake_amp * 0.45) if (self._arena_shake_amp > 0.4 and not self._paused) else 0.0
        self._draw_full_stage_backdrop(cv, cw, ch, ox, oy)

        z = self._cam_zoom
        is_fast_zoom = (
            abs(z - self._last_drawn_cam_zoom) > 0.004
            or (self._active_anim is not None and bool(self._active_anim.get("drives_camera")))
        )
        self._last_drawn_cam_zoom = z

        base_h = max(145, min(245, int(ch * 0.31)))
        step_q = (8.0 if self._sprite_has_fast else 16.0) if is_fast_zoom else 4.0
        eff_base_h = max(72, int(round((base_h * z) / step_q) * step_q))

        active_char = self._pending_action_ctx["char"] if self._pending_action_ctx else None
        active_slot_idx = self._pending_action_ctx["slot_idx"] if self._pending_action_ctx else -1
        is_tgt_pick = self._pending_action_ctx is not None and self._dock_substep == "targets"
        cur_sels = list(getattr(self.engine, "current_turn_selections", ())) if (self.engine and self._selection_phase_active) else []

        ordered = sorted(self._arena_actors.values(), key=lambda s: (s["z_order"], 1 if s.get("opacity", 1.0) >= 0.85 else 0, s["home_y"]))
        now = time.monotonic()
        pulse = 0.5 + 0.5 * math.sin(now * 6.0)
        any_slot_hover = False
        inspect_char = self._inspect_state["char"] if self._inspect_state is not None else None
        inspected_anchor: Optional[Tuple[float, float]] = None
        combat_status_tooltip: Optional[Tuple[StatusEffect, float, float]] = None
        mp_combat = self._arena_mouse_pos if (self._inspect_state is None and self._turn_blackout_state is None) else None

        for st in ordered:
            c: Character = st["char"]
            if st.get("hidden", False):
                continue
            pose = st["pose"] if c.alive else "retire"
            alpha = float(st.get("opacity", 1.0))
            is_faded = alpha < 0.85
            sx = (math.sin(now * 85.0) * st["shake_amp"]) if (st["shake_amp"] > 0.4 and not self._paused) else 0.0

            dx_base, dy = self._cam_transform(st["cur_x"], st["cur_y"], cw, ch, ox, oy)
            dx = dx_base + sx * z
            team_col = _char_team_color(c)
            is_pick = (inspect_char is None and active_char is c and self._dock_substep == "await_char_click")
            is_tcand = (inspect_char is None and is_tgt_pick and c in self._current_target_candidates)

            ground_wy = max(float(st["cur_y"]), float(st.get("ground_y", st["cur_y"])))
            _, ground_shadow_y = self._cam_transform(st["cur_x"], ground_wy, cw, ch, ox, oy)
            altitude_w = max(0.0, float(st.get("ground_y", st["cur_y"])) - float(st["cur_y"]))
            shadow_scale = 1.0 - 0.62 * min(1.0, altitude_w / max(90.0, ch * 0.28))
            srx, sry = 56.0 * shadow_scale * z, 13.0 * shadow_scale * z
            if not is_faded:
                cv.create_oval(dx - srx, ground_shadow_y - sry, dx + srx, ground_shadow_y + sry,
                               fill="#080A11" if altitude_w > 4.0 else "#07080D", outline="")
            if is_pick:
                rw = (60 + pulse * 8) * z
                cv.create_oval(dx - rw, dy - 16 * z, dx + rw, dy + 16 * z, outline=ACCENT_GOLD, width=2)
            elif is_tcand:
                rw = (58 + pulse * 6) * z
                cv.create_oval(dx - rw, dy - 15 * z, dx + rw, dy + 15 * z, outline=ACCENT_RED, width=3)

            if self._sprite_has_fast:
                res = self.sprite_mgr.get_pose_photo(
                    c, pose, face_right=bool(st["face_right"]), base_height=eff_base_h,
                    dimmed=(not c.alive), frame_idx=int(st.get("frame_idx", 0)), alpha_scale=alpha,
                    fast=is_fast_zoom,
                )
            else:
                res = self.sprite_mgr.get_pose_photo(
                    c, pose, face_right=bool(st["face_right"]), base_height=eff_base_h,
                    dimmed=(not c.alive), frame_idx=int(st.get("frame_idx", 0)), alpha_scale=alpha,
                )
            if res is not None:
                photo, pw, ph = res
                cv.create_image(dx, dy, image=photo, anchor=tk.S)
                setattr(cv, f"_spr_{id(c)}", photo)
                head_y, bx0, bx1 = dy - ph, dx - pw * 0.5, dx + pw * 0.5
            else:
                pw, ph = 94 * z, int(eff_base_h * 0.72)
                cv.create_rectangle(dx - pw / 2, dy - ph, dx + pw / 2, dy,
                                    fill="#131621" if is_faded else (BG_CARD if c.alive else BG_CARD_DEAD),
                                    outline="#242938" if is_faded else (team_col if c.alive else BORDER_COLOR), width=2)
                cv.create_text(dx, dy - ph / 2, text=c.name, fill="#555C70" if is_faded else FG_TEXT, font=(FONT_NAME, max(8, int(10 * z)), "bold"))
                head_y, bx0, bx1 = dy - ph, dx - pw / 2, dx + pw / 2

            st["_last_dx"] = dx_base
            st["_last_head_y"] = head_y

            hud_top_y = head_y
            show_slots = c.alive and self._selection_phase_active and (self._turn_banner_state is None) and (self._turn_blackout_state is None) and (not self._turn_blackout_hold)
            if show_slots:
                slot_sz = max(32, min(46, int(base_h * 0.24)))
                hud_top_y, s_hover = self._draw_char_slots_hud(cv, c, dx, head_y, slot_sz, cur_sels, active_char, active_slot_idx, is_tcand, pulse)
                any_slot_hover = any_slot_hover or s_hover
            elif is_tcand:
                cv.create_rectangle(dx - 52, head_y - 30, dx + 52, head_y - 8, fill="#30151A", outline=ACCENT_RED, width=1)
                cv.create_text(dx, head_y - 19, text="🎯 点击指定", fill=ACCENT_RED, font=(FONT_NAME, 9, "bold"))
                hud_top_y = head_y - 34

            if st["speech_text"] and now <= st["speech_until"]:
                self._draw_speech_text(cv, dx, hud_top_y - 10, st["speech_text"], cw)

            hx, hy = dx_base, ground_shadow_y + 14 * z

            cv.create_text(hx, hy, text=c.name if c.alive else f"{c.name}[阵亡]",
                           fill="#474E63" if is_faded else (team_col if c.alive else FG_MUTED), font=(FONT_NAME, 10, "bold"))

            by = hy + 14
            bar_hw = 74.0 * max(0.85, min(1.15, z))
            hp_r = max(0.0, min(1.0, c.hp / max(1, c.max_hp)))
            cv.create_rectangle(hx - bar_hw, by, hx + bar_hw, by + 12, fill="#12141C", outline="#242938" if is_faded else BORDER_COLOR, width=1)
            if hp_r > 0:
                bcol = "#2A453B" if is_faded else (ACCENT_GREEN if hp_r > 0.45 else (ACCENT_GOLD if hp_r > 0.2 else ACCENT_RED))
                cv.create_rectangle(hx - bar_hw + 1, by + 1, hx - bar_hw + 1 + (bar_hw * 2 - 2) * hp_r, by + 11, fill=bcol, outline="")
            cv.create_text(hx, by + 6, text=f"{c.hp}/{c.max_hp}", fill="#6B7285" if is_faded else "#FFF", font=("Consolas", 8, "bold"))

            if inspect_char is c:
                inspected_anchor = (hx, by + 22)
            else:
                tip = self._draw_combat_status_icons(cv, c, hx, by + 18, z, is_faded, mp_combat)
                if tip is not None:
                    combat_status_tooltip = tip

            self._arena_hitboxes.append((c, min(bx0, hx - bar_hw - 2), max(0.0, head_y - 25), max(bx1, hx + bar_hw + 2), by + 44))

        if combat_status_tooltip is not None:
            tst, tx, ty = combat_status_tooltip
            tip_txt = f"{tst.name} · {tst.stacks}层"
            tw = max(72, len(tip_txt) * 10 + 18)
            cv.create_rectangle(tx - tw * 0.5, ty - 20, tx + tw * 0.5, ty, fill="#191614", outline=ACCENT_GOLD, width=1)
            cv.create_text(tx, ty - 10, text=tip_txt, fill="#FFE6AE", font=(FONT_NAME, 8, "bold"))

        if self.show_attack_lines_var.get() and self._selection_phase_active and self._turn_banner_state is None and self._turn_blackout_state is None and not self._turn_blackout_hold:
            self._draw_attack_lines(cv, cur_sels)

        if self._inspect_state is None and self._turn_blackout_state is None and not self._turn_blackout_hold:
            self._draw_clash_skill_hud(cv, cw, ch, z, now)

        for fx_idx, fx in enumerate(self._arena_fx):
            p = min(1.0, fx["elapsed"] / max(0.01, fx["duration"]))
            fk = fx["kind"]
            if fk == "float_text":
                fx_x, fx_y = self._cam_transform(fx["x"], fx["y"], cw, ch, ox, oy)
                fy, fs = fx_y - 46.0 * p * z, max(12, int((18 if fx.get("big") else 14) * max(0.95, z)))
                s_name = fx.get("status_name")
                if s_name:
                    ico_sz = max(20, min(36, int(round((28 if fx.get("big") else 24) * max(0.95, z) / 2.0) * 2)))
                    ico_photo = self._get_status_icon_photo_by_name(s_name, fx.get("status_category", "debuff"), ico_sz, dimmed=False)
                    if ico_photo is not None:
                        txt_w = max(22.0, len(fx["text"]) * fs * 0.65)
                        total_w = ico_sz + 4.0 + txt_w
                        ico_x = fx_x - total_w * 0.5 + ico_sz * 0.5
                        txt_x = fx_x - total_w * 0.5 + ico_sz + 4.0
                        cv.create_image(ico_x, fy, image=ico_photo, anchor=tk.CENTER)
                        setattr(cv, f"_fxico_{fx_idx}", ico_photo)
                        cv.create_text(txt_x + 1, fy + 1, text=fx["text"], fill="#000", font=(FONT_NAME, fs, "bold"), anchor=tk.W)
                        cv.create_text(txt_x, fy, text=fx["text"], fill=fx["color"], font=(FONT_NAME, fs, "bold"), anchor=tk.W)
                        continue
                    disp_txt = f"{s_name} {fx['text']}"
                else:
                    disp_txt = fx["text"]
                cv.create_text(fx_x + 1, fy + 1, text=disp_txt, fill="#000", font=(FONT_NAME, fs, "bold"))
                cv.create_text(fx_x, fy, text=disp_txt, fill=fx["color"], font=(FONT_NAME, fs, "bold"))
            elif fk in ("slash_hit", "clash_spark", "heavy_burst"):
                x0, y0 = self._cam_transform(fx["x"], fx["y"], cw, ch, ox, oy)
                r = (((18.0 + 48.0 * p) if fk != "heavy_burst" else (24.0 + 78.0 * p))) * z
                wl = max(1, int(4 * (1 - p)))
                cv.create_oval(x0 - r, y0 - r * 0.55, x0 + r, y0 + r * 0.55, outline=fx["color"], width=wl)
                cv.create_line(x0 - r * 1.1, y0 - r * 0.6, x0 + r * 1.1, y0 + r * 0.6, fill=fx["color"], width=max(1, int(5 * (1 - p))))
                if fk == "heavy_burst":
                    cv.create_line(x0 - r * 1.1, y0 + r * 0.6, x0 + r * 1.1, y0 - r * 0.6, fill="#FFF", width=wl)
            elif fk == "dash_line":
                sx0, sy0 = self._cam_transform(fx["x0"], fx["y0"], cw, ch, ox, oy)
                sx1, sy1 = self._cam_transform(fx["x1"], fx["y1"], cw, ch, ox, oy)
                cv.create_line(sx0, sy0, sx1, sy1, fill=fx["color"], width=max(1, int(4 * (1 - p))), dash=(6, 4))
            elif fk in ("charge", "charge_strong"):
                x0, y0 = self._cam_transform(fx["x"], fx["y"], cw, ch, ox, oy)
                r = (76.0 * (1.0 - 0.65 * p) + 18.0) * z
                wl = max(2, int((5 if fk == "charge_strong" else 3) * (0.4 + 0.6 * p)))
                cv.create_oval(x0 - r, y0 - r * 0.45, x0 + r, y0 + r * 0.45, outline=fx["color"], width=wl)
                if fk == "charge_strong":
                    r2 = (44.0 + 38.0 * p) * z
                    cv.create_oval(x0 - r2, y0 - r2 * 0.45, x0 + r2, y0 + r2 * 0.45, outline="#FFE082", width=max(1, int(3 * (1 - p))))
            elif fk == "shockwave_ring":
                x0, y0 = self._cam_transform(fx["x"], fx["y"], cw, ch, ox, oy)
                r = (35.0 + 260.0 * p) * z
                wl = max(1, int(6 * (1.0 - p)))
                cv.create_oval(x0 - r, y0 - r * 0.38, x0 + r, y0 + r * 0.38, outline=fx["color"], width=wl)

        if self._inspect_state is not None:
            inspect_hover = self._draw_inspect_overlay(cv, cw, ch, inspected_anchor)
            want_cursor = "hand2" if inspect_hover else ""
        else:
            self._inspect_ui_rects = {}
            self._inspect_status_hitboxes = []
            want_cursor = "hand2" if any_slot_hover else ""

        if want_cursor != self._last_arena_cursor:
            self._last_arena_cursor = want_cursor
            cv.config(cursor=want_cursor)

        if self._turn_blackout_hold:
            cv.create_rectangle(0, 0, cw, ch, fill="#000000", outline="")
        elif self._turn_blackout_state is not None:
            self._draw_turn_transition_curtain(cv, cw, ch, float(self._turn_blackout_state.get("open_ratio", 0.0)))

        if self._turn_banner_state is not None:
            op = float(self._turn_banner_state.get("opacity", 1.0))
            if op > 0.02:
                photo = self._get_turn_banner_photo(op)
                cy = ch * 0.45
                if photo is not None:
                    cv.create_image(cw * 0.5, cy, image=photo, anchor=tk.CENTER)
                    setattr(cv, "_turn_banner_ref", photo)
                else:
                    t_num = int(self._turn_banner_state.get("turn_num", 1))
                    mix = lambda a, b: int(a + (b - a) * op)
                    bg_h = f"#{mix(22, 5):02x}{mix(27, 6):02x}{mix(40, 9):02x}"
                    gold_h = f"#{mix(22, 240):02x}{mix(27, 185):02x}{mix(40, 110):02x}"
                    txt_h = f"#{mix(22, 252):02x}{mix(27, 218):02x}{mix(40, 170):02x}"
                    bh = max(72, int(ch * 0.17))
                    cv.create_rectangle(0, cy - bh / 2, cw, cy + bh / 2, fill=bg_h, outline="")
                    cv.create_line(cw * 0.34, cy - bh * 0.36, cw * 0.66, cy - bh * 0.36, fill=gold_h, width=3)
                    cv.create_line(cw * 0.34, cy + bh * 0.36, cw * 0.66, cy + bh * 0.36, fill=gold_h, width=3)
                    cv.create_text(cw * 0.5, cy, text=f"TURN  {t_num}", fill=txt_h, font=(FONT_NAME, 26, "bold"))

    # ---- 右击角色：技能/被动半透明面板、镜头缩放与状态弹窗 ----
    def _get_inspect_skills(self, char: Character) -> List[Dict[str, Any]]:
        entries = list(self._get_char_skill_catalog(char))
        seen = {(e["skill"].skill_id or e["skill"].name, e["skill"].name) for e in entries}

        cstate = getattr(char, "custom_state", None)
        if isinstance(cstate, dict):
            for k in ("derived_skills", "special_skills", "alt_skills", "all_skills"):
                pool = cstate.get(k)
                if isinstance(pool, Skill):
                    pool = [pool]
                if isinstance(pool, (list, tuple)):
                    for sk in pool:
                        if not isinstance(sk, Skill):
                            continue
                        skey = (sk.skill_id or sk.name, sk.name)
                        if skey not in seen:
                            seen.add(skey)
                            entries.append({"skill": sk, "source": "extra", "template_count": 0, "hand_count": 0})

        indexed = list(enumerate(entries))

        def _sort_key(pair: Tuple[int, Dict[str, Any]]) -> Tuple[int, int, int]:
            idx, item = pair
            sk: Skill = item["skill"]
            src_rank = 0 if item.get("source") == "template" else (1 if item.get("source") == "hand" else 2)
            t_str = str(getattr(sk, "tier", 1)).strip()
            tier_num = int(t_str) if t_str.isdigit() else 99
            return (src_rank, tier_num, idx)

        indexed.sort(key=_sort_key)
        return [item for _, item in indexed]

    @staticmethod
    def _format_skill_coin_bonus(skill: Skill) -> str:
        coins = getattr(skill, "coins", ()) or ()
        if not coins:
            return "+0"
        vals = [int(c.value) for c in coins]
        uniq = list(dict.fromkeys(vals))
        if len(uniq) == 1:
            return f"{uniq[0]:+d}"
        if len(uniq) <= 2:
            return "/".join(f"{v:+d}" for v in uniq)
        return f"{min(vals):+d}~{max(vals):+d}"

    @staticmethod
    def _get_status_desc(status: StatusEffect) -> str:
        desc = (getattr(status, "description", "") or "").strip()
        if desc:
            return desc
        if hasattr(status, "get_description") and callable(status.get_description):
            d2 = str(status.get_description() or "").strip()
            if d2:
                return d2
        if isinstance(getattr(status, "data", None), dict):
            d3 = str(status.data.get("description") or "").strip()
            if d3:
                return d3
        if type(status) is not StatusEffect:
            doc = inspect.getdoc(type(status))
            if doc:
                return doc.strip()
        builtin_fallback = {
            "烧伤": "烧伤 [减益]：每回合结束时造成等量伤害，回合结束层数减半",
            "震颤": "震颤 [减益]：引爆时造成等量伤害；回合结束层数-1；引爆后层数减半",
            "流血": "流血 [减益]：拼点时造成等量伤害，回合结束层数减半",
            "腐蚀": "腐蚀 [减益]：每回合结束时或受到伤害时造成等量伤害，回合结束层数减半",
            "破裂": "破裂 [减益]：受到伤害时层数减半并造成等量伤害",
            "伤害下降": "伤害下降 [减益]：造成的伤害每层减少 10%（向下取整，DoT 不生效），每回合清零",
            "易损": "易损 [减益]：受到的伤害每层增加 10%（向下取整，DoT 与追加伤害不生效），每回合清零",
            "虚弱": "虚弱 [减益]：技能威力每层减 1，每回合清零",
            "硬币威力弱化": "硬币威力弱化 [减益]：变动值威力每层减 1，每回合清零",
            "麻痹": "麻痹 [减益]：本回合内使对应数量硬币（变动值）的威力固定为 0，每影响 1 枚消耗 1 层，回合结束清零",
            "充能": "充能 [增益]：使用特定技能消耗",
            "呼吸": "呼吸 [增益]：造成伤害时消耗一半（1层时消耗1层），造成 (1 + 消耗层数%) 伤害",
            "守护": "守护 [增益]：受到的伤害每层减 10%（向下取整，DoT 与追加伤害不生效），每回合清零",
            "强壮": "强壮 [增益]：技能威力每层加 1，每回合清零",
            "伤害提升": "伤害提升 [增益]：造成的伤害每层增加 10%（向下取整，DoT 不生效），每回合清零",
            "硬币威力强化": "硬币威力强化 [增益]：变动值威力每层加 1，每回合清零",
        }
        return builtin_fallback.get(status.name, "暂无该状态效果说明。")

    def _open_character_inspect(self, char: Character, undo_action: Optional[Action] = None) -> None:
        if not hasattr(self, "arena_canvas") or not self.arena_canvas.winfo_exists():
            return
        if self._turn_blackout_hold or self._turn_blackout_state is not None:
            return
        cw = max(640, self.arena_canvas.winfo_width())
        ch = max(360, self.arena_canvas.winfo_height())
        st = self._arena_actors.get(id(char))

        if self._inspect_state is None:
            self._inspect_saved_cam = {
                "mode": self._cam_mode,
                "targets": list(self._cam_targets),
                "desired_zoom": self._cam_desired_zoom,
                "x": self._cam_x,
                "y": self._cam_y,
                "zoom": self._cam_zoom,
            }
            self._inspect_returning_cam = None
            if not self._selection_phase_active and not self._paused and not self._battle_finished:
                self._inspect_pause_event.clear()

            if hasattr(self, "dock_frame") and self.dock_frame.winfo_ismapped():
                self._hide_dock_overlay()
            self._inspect_had_roll_pill = bool(hasattr(self, "roll_pill") and self.roll_pill.winfo_ismapped())
            if self._inspect_had_roll_pill:
                self._hide_roll_pill()

        if st is not None:
            sx, _ = self._cam_transform(st["cur_x"], st["cur_y"], cw, ch)
            char_side = "right" if sx >= cw * 0.5 else "left"
        else:
            char_side = "left" if (not getattr(char, "is_neutral", False) and char.team == "P1") else "right"
        panel_side = "left" if char_side == "right" else "right"

        self._inspect_state = {
            "char": char,
            "undo_action": undo_action,
            "tab": "skills",
            "panel_side": panel_side,
            "char_side": char_side,
            "scroll_y": 0.0,
            "max_scroll": 0.0,
            "detail_scroll_y": 0.0,
            "detail_max_scroll": 0.0,
            "hovered_skill_idx": None,
            "pinned_skill_idx": None,
            "hovered_status_name": None,
        }
        self._inspect_scrollbar_drag = None
        self._inspect_panel_cache.clear()
        self._inspect_detail_cache.clear()
        if self._arena_mouse_pos is not None:
            self._update_inspect_hover(*self._arena_mouse_pos)
        self.root.focus_set()

    def _close_character_inspect(self) -> None:
        if self._inspect_state is None:
            return
        if self._ingame_modal_kind in ("inspect", "status_inspect"):
            self._close_ingame_modal(run_cancel=False)

        self._inspect_state = None
        self._inspect_ui_rects = {}
        self._inspect_status_hitboxes = []
        self._inspect_scrollbar_drag = None
        self._inspect_panel_cache.clear()
        self._inspect_detail_cache.clear()

        saved = self._inspect_saved_cam
        self._inspect_saved_cam = None
        if saved is not None:
            self._cam_mode = saved["mode"]
            self._cam_targets = list(saved["targets"])
            self._cam_desired_zoom = saved["desired_zoom"]
            self._inspect_returning_cam = (float(saved["x"]), float(saved["y"]), float(saved["zoom"]))

        self._inspect_pause_event.set()

        if self._inspect_had_roll_pill:
            self._inspect_had_roll_pill = False
            self._show_roll_pill()

        if self._pending_action_ctx is not None:
            step = self._dock_substep
            if step == "await_char_click":
                self._show_dock_overlay(relwidth=0.68, height=62)
            elif step == "skills":
                rows = max(1, math.ceil(len(self._pending_action_ctx.get("usable", [])) / 3))
                self._show_dock_overlay(relwidth=0.74, height=min(235, 76 + rows * 68))
            elif step == "targets":
                self._show_dock_overlay(relwidth=0.76, height=94)
            else:
                self._show_dock_overlay(relwidth=0.76, height=96)
        elif self._waiting_clash_start:
            self._show_dock_overlay(relwidth=0.72, height=106)
        elif self._battle_finished:
            self._show_dock_overlay(relwidth=0.52, height=96)

        self.root.focus_set()

    def _get_inspect_bg_photo(self, panel_w: int, panel_h: int, panel_side: str) -> Optional[Any]:
        if not _HAS_PIL or Image is None or ImageDraw is None or ImageTk is None:
            return None
        key = (panel_w, panel_h, panel_side)
        if key in self._inspect_bg_cache:
            return self._inspect_bg_cache[key]

        img = Image.new("RGBA", (panel_w, panel_h), (0, 0, 0, 0))
        fade_w = min(36, max(16, panel_w // 12))
        alpha_row = Image.new("L", (panel_w, 1))
        apx = alpha_row.load()
        for x in range(panel_w):
            dist = ((panel_w - 1) - x) if panel_side == "left" else x
            apx[x, 0] = int(125 + 95 * (dist / max(1, fade_w))) if dist < fade_w else 220
        alpha_mask = alpha_row.resize((panel_w, panel_h))
        base = Image.new("RGBA", (panel_w, panel_h), (16, 17, 23, 255))
        base.putalpha(alpha_mask)
        img = Image.alpha_composite(img, base)

        draw = ImageDraw.Draw(img)
        draw.rectangle((1, 1, panel_w - 2, panel_h - 2), outline=(146, 112, 66, 200), width=1)
        draw.line((2, 3, panel_w - 3, 3), fill=(208, 162, 92, 220), width=2)
        draw.line((2, panel_h - 3, panel_w - 3, panel_h - 3), fill=(154, 118, 70, 180), width=1)

        photo = ImageTk.PhotoImage(img)
        if len(self._inspect_bg_cache) > 12:
            self._inspect_bg_cache.clear()
        self._inspect_bg_cache[key] = photo
        return photo

    @staticmethod
    def _draw_coin_circle_pil(draw: Any, cx: float, cy: float, r: float, unbreakable: bool) -> None:
        if unbreakable:
            fill_c = (196, 42, 54, 255)
            rim_c = (255, 134, 142, 255)
            in_c = (112, 18, 28, 255)
        else:
            fill_c = (218, 166, 72, 255)
            rim_c = (255, 234, 160, 255)
            in_c = (118, 84, 22, 255)
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=fill_c, outline=rim_c, width=1)
        ri = max(2.0, r * 0.52)
        draw.ellipse((cx - ri, cy - ri, cx + ri, cy + ri), outline=in_c, width=1)

    def _render_inspect_viewport_pil(
        self,
        char: Character,
        tab: str,
        view_w: int,
        view_h: int,
        scroll_y: float,
        hovered_idx: Optional[int],
        pinned_idx: Optional[int],
    ) -> Tuple[Any, Dict[str, Any]]:
        assert Image is not None and ImageDraw is not None and ImageTk is not None
        view_w, view_h = max(120, int(view_w)), max(120, int(view_h))
        skills_list = self._get_inspect_skills(char) if tab == "skills" else []
        passives_list = list(getattr(char, "passives", [])) if tab == "passives" else []

        st_sig = tuple((k, v.stacks) for k, v in char.statuses.items())
        trig_sig = tuple(bool(self.engine and hasattr(p, "is_triggered") and p.is_triggered(self.engine, char)) for p in passives_list) if tab == "passives" else ()
        sk_sig = tuple((e["skill"].skill_id, e["skill"].name, e["skill"].base_power, len(e["skill"].coins)) for e in skills_list) if tab == "skills" else ()

        cache_key = (id(char), tab, view_w, view_h, int(round(scroll_y)), hovered_idx, pinned_idx, st_sig, trig_sig, sk_sig)
        if cache_key in self._inspect_panel_cache:
            return self._inspect_panel_cache[cache_key]

        img = Image.new("RGBA", (view_w, view_h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        sb_w = 10
        inner_w = view_w - sb_w - 6

        hit_items: List[Dict[str, Any]] = []
        content_h = 0

        f_coin = self._get_pil_font(12, bold=True)
        f_base = self._get_pil_font(19, bold=True)
        f_name = self._get_pil_font(11, bold=True)
        f_pas_title = self._get_pil_font(14, bold=True)
        f_pas_badge = self._get_pil_font(11, bold=True)
        f_pas_body = self._get_pil_font(12, bold=False)

        if tab == "skills":
            cols = 4 if inner_w >= 460 else 3
            gap_x, gap_y = 8, 10
            tile_w = max(92, (inner_w - gap_x * (cols + 1)) // cols)
            tile_h = 136
            rows = max(1, math.ceil(len(skills_list) / cols)) if skills_list else 1
            content_h = rows * tile_h + (rows + 1) * gap_y
            max_scroll = float(max(0, content_h - view_h))
            eff_scroll = max(0.0, min(max_scroll, float(scroll_y)))

            if not skills_list:
                self._pil_draw_text_shadow(draw, (inner_w / 2.0, 48.0), "该角色暂无可用技能", f_pas_title, (165, 170, 185, 255), anchor="mm")
            else:
                slot_sz = 54
                for idx, entry in enumerate(skills_list):
                    sk: Skill = entry["skill"]
                    r, c = divmod(idx, cols)
                    tx0 = gap_x + c * (tile_w + gap_x)
                    ty0 = gap_y + r * (tile_h + gap_y) - eff_scroll
                    tx1, ty1 = tx0 + tile_w, ty0 + tile_h

                    if ty1 < 0 or ty0 > view_h:
                        continue

                    hit_items.append({
                        "kind": "skill",
                        "idx": idx,
                        "entry": entry,
                        "rect": (tx0, max(0.0, ty0), tx1, min(float(view_h), ty1)),
                        "raw_y": ty0,
                    })

                    is_pinned = (idx == pinned_idx)
                    is_hovered = (idx == hovered_idx)
                    is_lit = is_pinned or is_hovered

                    if is_pinned:
                        bg_fill, bd_col, glow_col = (58, 42, 24, 210), (255, 214, 102, 255), "#FFD666"
                    elif is_hovered:
                        bg_fill, bd_col, glow_col = (44, 38, 62, 200), (212, 168, 255, 255), "#D4A8FF"
                    else:
                        bg_fill, bd_col, glow_col = (24, 24, 33, 155), (74, 70, 82, 160), None

                    if is_lit:
                        draw.rounded_rectangle((tx0 - 2, ty0 - 2, tx1 + 2, ty1 + 2), radius=8, outline=(bd_col[0], bd_col[1], bd_col[2], 125), width=3)
                    draw.rounded_rectangle((tx0, ty0, tx1, ty1), radius=7, fill=bg_fill, outline=bd_col, width=2 if is_lit else 1)

                    if is_pinned:
                        draw.rounded_rectangle((tx0 + 4, ty0 + 4, tx0 + 36, ty0 + 20), radius=3, fill=(232, 186, 90, 240))
                        self._pil_draw_text_shadow(draw, (tx0 + 20, ty0 + 12), "固定", f_name, (20, 14, 8, 255), anchor="mm", shadow=(0, 0, 0, 0))

                    cx, cy = tx0 + tile_w * 0.54, ty0 + 54.0

                    bonus_txt = self._format_skill_coin_bonus(sk)
                    _, badge_fill, badge_bd = self._format_slot_skill_badge(sk)
                    bw = max(34, self._pil_text_size(draw, bonus_txt, f_coin)[0] + 14)
                    bx0, by0, bx1, by1 = cx - bw / 2.0, ty0 + 6.0, cx + bw / 2.0, ty0 + 24.0
                    draw.rounded_rectangle((bx0, by0, bx1, by1), radius=4, fill=(*badge_fill, 245), outline=_hex_to_rgb(badge_bd) + (255,), width=1)
                    self._pil_draw_text_shadow(draw, (cx, (by0 + by1) / 2.0), bonus_txt, f_coin, (255, 246, 224, 255), anchor="mm")

                    self._pil_draw_text_shadow(draw, (cx - slot_sz * 0.5 - 6.0, cy), str(int(sk.base_power)), f_base, (245, 236, 214, 255), anchor="rm")

                    slot_img = self._render_slot_rgba(slot_sz, sk, True, is_lit, glow_col=glow_col)
                    if slot_img is not None:
                        img.paste(slot_img, (int(round(cx - slot_sz / 2.0)), int(round(cy - slot_sz / 2.0))), slot_img)

                    if sk.is_aoe or sk.has_unbreakable():
                        tag_c = (224, 90, 103, 245) if sk.has_unbreakable() else (179, 127, 235, 245)
                        tag_s = "群" if sk.is_aoe else "固"
                        tx_m, ty_m = cx + slot_sz * 0.44, cy - slot_sz * 0.42
                        draw.polygon([(tx_m, ty_m - 8), (tx_m + 8, ty_m + 6), (tx_m - 8, ty_m + 6)], fill=tag_c, outline=(255, 235, 190, 255))
                        self._pil_draw_text_shadow(draw, (tx_m, ty_m + 1), tag_s, self._get_pil_font(8, bold=True), (255, 255, 255, 255), anchor="mm", shadow=(0, 0, 0, 200))

                    coins = getattr(sk, "coins", []) or []
                    n_coins = len(coins)
                    coin_y = cy + slot_sz * 0.5 + 12.0
                    if n_coins == 0:
                        self._pil_draw_text_shadow(draw, (cx, coin_y), "无硬币", self._get_pil_font(10, bold=False), (145, 150, 168, 220), anchor="mm")
                    else:
                        max_per_row = 6
                        r_coin = 5.5 if n_coins <= 6 else 4.5
                        step_c = r_coin * 2.5
                        if n_coins <= max_per_row:
                            c_start = cx - ((n_coins - 1) * step_c) / 2.0
                            for ci, coin_obj in enumerate(coins):
                                self._draw_coin_circle_pil(draw, c_start + ci * step_c, coin_y, r_coin, bool(coin_obj.unbreakable or sk.unbreakable))
                        else:
                            for r_i, sub in enumerate((coins[:max_per_row], coins[max_per_row:max_per_row * 2])):
                                c_start = cx - ((len(sub) - 1) * step_c) / 2.0
                                yy = coin_y - 3.0 + r_i * (r_coin * 2.2)
                                for ci, coin_obj in enumerate(sub):
                                    self._draw_coin_circle_pil(draw, c_start + ci * step_c, yy, r_coin, bool(coin_obj.unbreakable or sk.unbreakable))

                    disp_name = sk.name if len(sk.name) <= 7 else (sk.name[:6] + "…")
                    name_col = (255, 224, 130, 255) if is_lit else ((186, 212, 255, 240) if entry["source"] != "template" else (228, 226, 218, 235))
                    self._pil_draw_text_shadow(draw, (tx0 + tile_w / 2.0, ty1 - 14.0), disp_name, f_name, name_col, anchor="mm")

        else:
            pad_x, pad_y = 10, 10
            card_w = max(180, inner_w - pad_x * 2)
            measured_cards: List[Tuple[Passive, bool, List[str], int]] = []
            total_h = pad_y
            for p in passives_list:
                trig = bool(self.engine and hasattr(p, "is_triggered") and p.is_triggered(self.engine, char))
                lines = self._wrap_pil_text(draw, self._get_passive_desc(p), f_pas_body, card_w - 28)
                card_h = 46 + max(1, len(lines)) * 18 + 14
                measured_cards.append((p, trig, lines, card_h))
                total_h += card_h + 10
            content_h = max(total_h, 80)
            max_scroll = float(max(0, content_h - view_h))
            eff_scroll = max(0.0, min(max_scroll, float(scroll_y)))

            if not measured_cards:
                self._pil_draw_text_shadow(draw, (inner_w / 2.0, 48.0), "该角色暂无被动技能", f_pas_title, (165, 170, 185, 255), anchor="mm")
            else:
                cur_y = float(pad_y) - eff_scroll
                for p, trig, lines, card_h in measured_cards:
                    cy0, cy1 = cur_y, cur_y + card_h
                    cur_y += card_h + 10
                    if cy1 < 0 or cy0 > view_h:
                        continue
                    bd_c = (76, 192, 130, 235) if trig else (138, 108, 70, 185)
                    bg_c = (24, 30, 28, 190) if trig else (24, 22, 24, 175)
                    draw.rounded_rectangle((pad_x, cy0, pad_x + card_w, cy1), radius=6, fill=bg_c, outline=bd_c, width=2 if trig else 1)

                    rib_h = 30
                    rib_fill = (82, 62, 34, 235) if trig else (54, 42, 32, 215)
                    draw.polygon([(pad_x + 2, cy0 + 2), (pad_x + card_w - 2, cy0 + 2), (pad_x + card_w - 14, cy0 + 2 + rib_h), (pad_x + 2, cy0 + 2 + rib_h)], fill=rib_fill)
                    draw.line((pad_x + 2, cy0 + 2 + rib_h, pad_x + card_w - 14, cy0 + 2 + rib_h), fill=(196, 152, 86, 200), width=1)

                    self._pil_draw_text_shadow(draw, (pad_x + 12, cy0 + 17), f"✦ {p.name}", f_pas_title, (248, 228, 182, 255), anchor="lm")
                    st_lbl = "已触发" if trig else "常驻 / 未触发"
                    st_col = (108, 230, 162, 255) if trig else (170, 165, 156, 220)
                    self._pil_draw_text_shadow(draw, (pad_x + card_w - 18, cy0 + 17), st_lbl, f_pas_badge, st_col, anchor="rm")

                    ty = cy0 + 42
                    for ln in lines:
                        self._pil_draw_text_shadow(draw, (pad_x + 14, ty), ln, f_pas_body, (232, 234, 240, 245), anchor="la")
                        ty += 18

        sb_rect = None
        thumb_rect = None
        if content_h > view_h:
            sb_x0, sb_x1 = view_w - sb_w - 2, view_w - 2
            sb_rect = (sb_x0, 4, sb_x1, view_h - 4)
            draw.rounded_rectangle(sb_rect, radius=4, fill=(14, 14, 18, 190), outline=(76, 62, 46, 180))
            track_h = max(20, view_h - 8)
            thumb_h = max(28, int(track_h * (view_h / content_h)))
            ratio = eff_scroll / max(1.0, float(content_h - view_h))
            thumb_y0 = 4 + ratio * (track_h - thumb_h)
            thumb_rect = (sb_x0 + 1, thumb_y0, sb_x1 - 1, thumb_y0 + thumb_h)
            draw.rounded_rectangle(thumb_rect, radius=3, fill=(232, 186, 90, 235))

        photo = ImageTk.PhotoImage(img)
        meta = {
            "hit_items": hit_items, "content_h": content_h,
            "max_scroll": float(max(0, content_h - view_h)), "eff_scroll": eff_scroll,
            "sb_rect": sb_rect, "thumb_rect": thumb_rect,
        }
        if len(self._inspect_panel_cache) > 24:
            self._inspect_panel_cache.clear()
        self._inspect_panel_cache[cache_key] = (photo, meta)
        return photo, meta

    def _render_inspect_detail_pil(
        self,
        entry: Dict[str, Any],
        card_w: int,
        min_h: int,
        max_h: int,
        is_pinned: bool,
        detail_scroll_y: float,
    ) -> Tuple[Any, Dict[str, Any]]:
        assert Image is not None and ImageDraw is not None and ImageTk is not None
        sk: Skill = entry["skill"]
        card_w = max(420, int(card_w))
        max_h = max(340, int(max_h))
        min_h = min(max_h, max(300, int(min_h)))

        cache_key = (sk.skill_id, sk.name, sk.base_power, len(sk.coins), card_w, min_h, max_h, is_pinned, int(round(detail_scroll_y)))
        if cache_key in self._inspect_detail_cache:
            return self._inspect_detail_cache[cache_key]

        f_title = self._get_pil_font(21, bold=True)
        f_sub = self._get_pil_font(15, bold=True)
        f_tag = self._get_pil_font(14, bold=False)
        f_body = self._get_pil_font(16, bold=False)
        f_base = self._get_pil_font(28, bold=True)
        f_coin = self._get_pil_font(16, bold=True)

        probe = Image.new("RGBA", (card_w, 10), (0, 0, 0, 0))
        pdraw = ImageDraw.Draw(probe)
        desc_lines = self._wrap_pil_text(pdraw, self._get_skill_desc(sk), f_body, card_w - 52)

        coins = getattr(sk, "coins", []) or []
        coin_detail = ""
        if coins and (len({c.value for c in coins}) > 1 or any(abs(c.probability - 0.5) > 1e-6 for c in coins)):
            coin_detail = "硬币明细: " + ", ".join(
                f"{c.value:+d}({int(round(c.probability * 100))}%{' 固' if (c.unbreakable or sk.unbreakable) else ''})"
                for c in coins
            )
        detail_lines = self._wrap_pil_text(pdraw, coin_detail, f_tag, card_w - 50) if coin_detail else []

        hdr_block_h = 186 + (len(detail_lines) * 22)
        line_h = 26
        body_need_h = max(84, len(desc_lines) * line_h + 28)
        card_h = min(max_h, max(min_h, hdr_block_h + body_need_h + 24))
        body_view_h = max(60, card_h - hdr_block_h - 14)
        max_d_scroll = float(max(0, body_need_h - body_view_h))
        eff_d_scroll = max(0.0, min(max_d_scroll, float(detail_scroll_y)))

        img = Image.new("RGBA", (card_w, card_h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)

        _, _, bd_hex = self._format_slot_skill_badge(sk)
        bd_rgb = _hex_to_rgb(bd_hex)
        draw.rounded_rectangle((2, 2, card_w - 3, card_h - 3), radius=10, fill=(20, 18, 30, 238), outline=(*bd_rgb, 250), width=3)
        draw.rounded_rectangle((5, 5, card_w - 6, 52), radius=7, fill=(44, 30, 58, 245))
        draw.line((5, 53, card_w - 6, 53), fill=(*bd_rgb, 225), width=2)

        self._pil_draw_text_shadow(draw, (card_w * 0.5, 28), sk.name, f_title, (255, 242, 212, 255), anchor="mm")
        hint_txt = "📌 已固定 · ✕" if is_pinned else "点击固定"
        hint_col = (255, 214, 102, 255) if is_pinned else (182, 188, 212, 220)
        self._pil_draw_text_shadow(draw, (card_w - 18, 28), hint_txt, self._get_pil_font(12, bold=True), hint_col, anchor="rm")
        close_btn_rect = (card_w - 118, 8, card_w - 8, 50) if is_pinned else None

        slot_sz = 76
        icon_cx, icon_cy = 88.0, 118.0
        bonus_txt = self._format_skill_coin_bonus(sk)
        _, bfill, bbd = self._format_slot_skill_badge(sk)
        bw = max(46, self._pil_text_size(draw, bonus_txt, f_coin)[0] + 18)
        draw.rounded_rectangle((icon_cx - bw / 2.0, 62, icon_cx + bw / 2.0, 84), radius=4, fill=(*bfill, 245), outline=_hex_to_rgb(bbd) + (255,), width=1)
        self._pil_draw_text_shadow(draw, (icon_cx, 73), bonus_txt, f_coin, (255, 246, 224, 255), anchor="mm")
        self._pil_draw_text_shadow(draw, (icon_cx - slot_sz * 0.5 - 10.0, icon_cy), str(int(sk.base_power)), f_base, (245, 236, 214, 255), anchor="rm")

        slot_img = self._render_slot_rgba(slot_sz, sk, True, is_pinned)
        if slot_img is not None:
            img.paste(slot_img, (int(round(icon_cx - slot_sz / 2.0)), int(round(icon_cy - slot_sz / 2.0))), slot_img)

        rx = 152
        if coins:
            r_c = 9.5 if len(coins) <= 9 else 7.0
            step_c = r_c * 2.5
            for ci, c_obj in enumerate(coins[:12]):
                self._draw_coin_circle_pil(draw, rx + r_c + ci * step_c, 74, r_c, bool(c_obj.unbreakable or sk.unbreakable))
        else:
            self._pil_draw_text_shadow(draw, (rx, 74), "无变动硬币", f_tag, (150, 156, 175, 230), anchor="lm")

        flags = []
        if sk.clash_aoe:
            flags.append("无差别拼点群攻" if sk.indiscriminate else "拼点群攻")
        elif sk.is_aoe:
            flags.append("无差别群攻" if sk.indiscriminate else "范围群攻")
        else:
            flags.append(self._format_skill_target_type(sk))
        flags.append("可拼点" if sk.clashable else "不可拼点")
        if sk.has_unbreakable():
            flags.append("不可摧毁")

        self._pil_draw_text_shadow(draw, (rx, 106), f"公式: {sk.format_formula()}   |   阶位: {sk.tier}", f_sub, (232, 186, 90, 255), anchor="lm")
        self._pil_draw_text_shadow(draw, (rx, 134), " · ".join(flags), f_tag, (118, 212, 166, 255), anchor="lm")
        if sk.tags:
            self._pil_draw_text_shadow(draw, (rx, 160), ("标签: " + " / ".join(sorted(sk.tags)))[:36], f_tag, (186, 162, 240, 240), anchor="lm")

        dy_det = 182
        for dl in detail_lines:
            self._pil_draw_text_shadow(draw, (22, dy_det), dl, f_tag, (206, 200, 176, 240), anchor="la")
            dy_det += 22

        draw.line((18, hdr_block_h - 4, card_w - 18, hdr_block_h - 4), fill=(128, 106, 152, 175), width=1)

        body_img = Image.new("RGBA", (card_w - 26, body_view_h), (0, 0, 0, 0))
        bdraw = ImageDraw.Draw(body_img)
        cur_y = 8.0 - eff_d_scroll
        for ln in desc_lines:
            if -30 <= cur_y <= body_view_h:
                self._pil_draw_text_shadow(bdraw, (12, cur_y), ln, f_body, (238, 240, 248, 252), anchor="la")
            cur_y += float(line_h)
        img.paste(body_img, (13, hdr_block_h), body_img)

        if max_d_scroll > 0:
            sb_x = card_w - 11
            draw.rounded_rectangle((sb_x, hdr_block_h + 6, sb_x + 6, card_h - 12), radius=3, fill=(28, 26, 40, 205))
            tr_h = max(20, body_view_h - 12)
            th_h = max(26, int(tr_h * (body_view_h / body_need_h)))
            th_y = hdr_block_h + 6 + (eff_d_scroll / max_d_scroll) * (tr_h - th_h)
            draw.rounded_rectangle((sb_x, th_y, sb_x + 6, th_y + th_h), radius=3, fill=(*bd_rgb, 235))

        photo = ImageTk.PhotoImage(img)
        meta = {
            "card_w": card_w, "card_h": card_h,
            "max_scroll": max_d_scroll, "eff_scroll": eff_d_scroll, "close_btn_rect": close_btn_rect,
        }
        if len(self._inspect_detail_cache) > 24:
            self._inspect_detail_cache.clear()
        self._inspect_detail_cache[cache_key] = (photo, meta)
        return photo, meta

    def _draw_inspect_overlay(
        self,
        cv: tk.Canvas,
        cw: int,
        ch: int,
        inspected_anchor: Optional[Tuple[float, float]],
    ) -> bool:
        state = self._inspect_state
        if state is None:
            return False

        char: Character = state["char"]
        panel_side: str = state["panel_side"]
        tab: str = state["tab"]
        undo_action: Optional[Action] = state.get("undo_action")

        panel_w = min(780, max(440, int(cw * 0.45)))
        panel_y0, panel_y1 = 56, ch - 18
        panel_h = max(320, panel_y1 - panel_y0)
        panel_x0 = 12 if panel_side == "left" else (cw - panel_w - 12)
        panel_x1 = panel_x0 + panel_w

        bg_photo = self._get_inspect_bg_photo(panel_w, panel_h, panel_side)
        if bg_photo is not None:
            cv.create_image(panel_x0, panel_y0, image=bg_photo, anchor=tk.NW)
            setattr(cv, "_inspect_bg_ref", bg_photo)
        else:
            cv.create_rectangle(panel_x0, panel_y0, panel_x1, panel_y1, fill="#131620", stipple="gray75", outline="#A88248", width=2)

        hdr_x0, hdr_y0, hdr_x1 = panel_x0 + 16, panel_y0 + 14, panel_x1 - 16
        team_col, team_tag = _char_team_color(char), _char_team_tag(char)

        mp = self._arena_mouse_pos
        hover_any = False

        close_x1, close_y0, close_x0, close_y1 = hdr_x1, hdr_y0, hdr_x1 - 84, hdr_y0 + 26
        close_hov = bool(mp is not None and close_x0 <= mp[0] <= close_x1 and close_y0 <= mp[1] <= close_y1)
        hover_any = hover_any or close_hov
        cv.create_rectangle(close_x0, close_y0, close_x1, close_y1,
                            fill="#3B281E" if close_hov else "#231E24",
                            outline=ACCENT_GOLD if close_hov else "#8E6F44", width=1)
        cv.create_text((close_x0 + close_x1) * 0.5, (close_y0 + close_y1) * 0.5,
                       text="✕ 关闭 [Esc]", fill="#FFF2D6" if close_hov else "#D5C5AA", font=(FONT_NAME, 8, "bold"))

        undo_rect: Optional[Tuple[float, float, float, float]] = None
        if undo_action is not None and self._can_undo_now:
            ux1, uy0, ux0, uy1 = close_x0 - 8, hdr_y0, close_x0 - 94, hdr_y0 + 26
            u_hov = bool(mp is not None and ux0 <= mp[0] <= ux1 and uy0 <= mp[1] <= uy1)
            hover_any = hover_any or u_hov
            cv.create_rectangle(ux0, uy0, ux1, uy1, fill="#3D3118" if u_hov else "#242018", outline=ACCENT_GOLD, width=1)
            cv.create_text((ux0 + ux1) * 0.5, (uy0 + uy1) * 0.5, text="↶ 撤回选技", fill=ACCENT_GOLD, font=(FONT_NAME, 8, "bold"))
            undo_rect = (ux0, uy0, ux1, uy1)

        cv.create_rectangle(hdr_x0, hdr_y0 + 3, hdr_x0 + 44, hdr_y0 + 23, fill="#1E2230", outline=team_col, width=1)
        cv.create_text(hdr_x0 + 22, hdr_y0 + 13, text=team_tag, fill=team_col, font=(FONT_NAME, 9, "bold"))
        cv.create_text(hdr_x0 + 54, hdr_y0 + 14, text=char.name if char.alive else f"{char.name} [阵亡]", fill="#F5E8CE", font=(FONT_NAME, 16, "bold"), anchor=tk.W)

        hp_y0 = hdr_y0 + 34
        hp_r = max(0.0, min(1.0, char.hp / max(1, char.max_hp)))
        cv.create_text(hdr_x0, hp_y0 + 9, text="♥ 体力", fill="#E0725E", font=(FONT_NAME, 10, "bold"), anchor=tk.W)
        bar_x0, bar_x1 = hdr_x0 + 58, min(hdr_x1 - 92, hdr_x0 + 288)
        cv.create_rectangle(bar_x0, hp_y0 + 2, bar_x1, hp_y0 + 16, fill="#1A1212", outline="#7A5236", width=1)
        if hp_r > 0:
            hp_fill = "#C9483B" if hp_r > 0.30 else "#E03848"
            cv.create_rectangle(bar_x0 + 1, hp_y0 + 3, bar_x0 + 1 + max(2.0, (bar_x1 - bar_x0 - 2) * hp_r), hp_y0 + 15, fill=hp_fill, outline="")
        cv.create_text(bar_x1 + 10, hp_y0 + 9, text=f"{char.hp} / {char.max_hp}", fill="#F5DEC0", font=("Consolas", 11, "bold"), anchor=tk.W)

        tab_y0, tab_h = hp_y0 + 26, 34
        tab_w = min(168, (panel_w - 48) // 2)
        tab_rects: Dict[str, Tuple[float, float, float, float]] = {}

        for ti, (t_key, t_lbl) in enumerate((("skills", "技能"), ("passives", "被动技能"))):
            tx0, ty1 = hdr_x0 + ti * (tab_w + 10), tab_y0 + tab_h
            tx1 = tx0 + tab_w
            is_act = (tab == t_key)
            t_hov = bool(mp is not None and tx0 <= mp[0] <= tx1 and tab_y0 <= mp[1] <= ty1)
            hover_any = hover_any or t_hov
            fill_c = "#2B2118" if is_act else ("#232533" if t_hov else "#181B24")
            bd_c = ACCENT_GOLD if is_act else ("#B4925A" if t_hov else "#5B4B38")
            cv.create_rectangle(tx0, tab_y0, tx1, ty1, fill=fill_c, outline=bd_c, width=2 if is_act else 1)
            cv.create_text((tx0 + tx1) * 0.5, (tab_y0 + ty1) * 0.5, text=t_lbl, fill="#FFE6AE" if is_act else "#C7BEAE", font=(FONT_NAME, 11, "bold"))
            if is_act:
                mx = (tx0 + tx1) * 0.5
                cv.create_polygon(mx - 6, ty1 + 2, mx + 6, ty1 + 2, mx, ty1 + 9, fill=ACCENT_GOLD, outline="")
            tab_rects[t_key] = (tx0, tab_y0, tx1, ty1)

        cv.create_line(hdr_x0, tab_y0 + tab_h + 11, hdr_x1, tab_y0 + tab_h + 11, fill="#745B3C", width=1)

        view_x0, view_y0 = panel_x0 + 10, tab_y0 + tab_h + 16
        view_w, view_h = panel_w - 20, max(140, panel_y1 - (tab_y0 + tab_h + 16) - 10)
        view_rect = (view_x0, view_y0, view_x0 + view_w, view_y0 + view_h)

        skill_rects: List[Tuple[int, Dict[str, Any], float, float, float, float]] = []
        sb_canvas_rect: Optional[Tuple[float, float, float, float]] = None
        thumb_canvas_rect: Optional[Tuple[float, float, float, float]] = None
        detail_rect: Optional[Tuple[float, float, float, float]] = None
        detail_close_rect: Optional[Tuple[float, float, float, float]] = None

        if _HAS_PIL and Image is not None and ImageTk is not None:
            vp_photo, vp_meta = self._render_inspect_viewport_pil(
                char=char, tab=tab, view_w=view_w, view_h=view_h,
                scroll_y=float(state["scroll_y"]),
                hovered_idx=state.get("hovered_skill_idx"),
                pinned_idx=state.get("pinned_skill_idx"),
            )
            state["max_scroll"] = vp_meta["max_scroll"]
            state["scroll_y"] = vp_meta["eff_scroll"]
            cv.create_image(view_x0, view_y0, image=vp_photo, anchor=tk.NW)
            setattr(cv, "_inspect_vp_ref", vp_photo)

            for item in vp_meta["hit_items"]:
                rx0, ry0, rx1, ry1 = item["rect"]
                cx0, cy0, cx1, cy1 = view_x0 + rx0, view_y0 + ry0, view_x0 + rx1, view_y0 + ry1
                skill_rects.append((item["idx"], item["entry"], cx0, cy0, cx1, cy1))
                if mp is not None and cx0 <= mp[0] <= cx1 and cy0 <= mp[1] <= cy1:
                    hover_any = True

            if vp_meta["sb_rect"] is not None:
                sx0, sy0, sx1, sy1 = vp_meta["sb_rect"]
                sb_canvas_rect = (view_x0 + sx0, view_y0 + sy0, view_x0 + sx1, view_y0 + sy1)
                if mp is not None and sb_canvas_rect[0] <= mp[0] <= sb_canvas_rect[2] and sb_canvas_rect[1] <= mp[1] <= sb_canvas_rect[3]:
                    hover_any = True
            if vp_meta["thumb_rect"] is not None:
                tx0, ty0, tx1, ty1 = vp_meta["thumb_rect"]
                thumb_canvas_rect = (view_x0 + tx0, view_y0 + ty0, view_x0 + tx1, view_y0 + ty1)

            if tab == "skills":
                pinned_idx, hovered_idx = state.get("pinned_skill_idx"), state.get("hovered_skill_idx")
                show_idx = pinned_idx if pinned_idx is not None else hovered_idx
                skills_all = self._get_inspect_skills(char)
                if show_idx is not None and 0 <= show_idx < len(skills_all):
                    entry = skills_all[show_idx]
                    card_w = min(780, max(440, int(cw * 0.41)))
                    dy0 = max(58, int(ch * 0.11))
                    max_card_h = max(360, min(int(ch * 0.70), ch - dy0 - 24))
                    min_card_h = max(340, int(ch * 0.46))
                    det_photo, det_meta = self._render_inspect_detail_pil(
                        entry=entry, card_w=card_w, min_h=min_card_h, max_h=max_card_h,
                        is_pinned=(pinned_idx is not None), detail_scroll_y=float(state.get("detail_scroll_y", 0.0)),
                    )
                    state["detail_max_scroll"] = det_meta["max_scroll"]
                    state["detail_scroll_y"] = det_meta["eff_scroll"]

                    dx0 = min(cw - det_meta["card_w"] - 22, panel_x1 + 12) if panel_side == "left" else max(22, panel_x0 - det_meta["card_w"] - 12)
                    cv.create_image(dx0, dy0, image=det_photo, anchor=tk.NW)
                    setattr(cv, "_inspect_det_ref", det_photo)
                    detail_rect = (dx0, dy0, dx0 + det_meta["card_w"], dy0 + det_meta["card_h"])
                    if det_meta["close_btn_rect"] is not None:
                        bx0, by0, bx1, by1 = det_meta["close_btn_rect"]
                        detail_close_rect = (dx0 + bx0, dy0 + by0, dx0 + bx1, dy0 + by1)
                        if mp is not None and detail_close_rect[0] <= mp[0] <= detail_close_rect[2] and detail_close_rect[1] <= mp[1] <= detail_close_rect[3]:
                            hover_any = True
        else:
            self._draw_inspect_fallback_no_pil(cv, char, tab, view_x0, view_y0, view_w, view_h, state, skill_rects)

        self._inspect_status_hitboxes = []
        statuses = list(char.statuses.values())
        if inspected_anchor is not None:
            ax, ay = inspected_anchor
        else:
            ax = cw * (0.735 if state["char_side"] == "right" else 0.265)
            ay = ch * 0.64

        ax = max(panel_x1 + 120.0, min(cw - 120.0, ax)) if panel_side == "left" else max(120.0, min(panel_x0 - 120.0, ax))

        if statuses:
            box_sz, gap_s = 44, 14
            per_row = max(3, min(6, len(statuses)))
            row_w = per_row * box_sz + (per_row - 1) * gap_s
            start_sx, start_sy = ax - row_w * 0.5, min(ch - 135.0, ay + 12.0)

            cv.create_text(ax, start_sy - 2, text="当前状态（点击图标查看效果）", fill="#D6C6A8", font=(FONT_NAME, 8, "bold"))
            start_sy += 12.0

            for si, st_obj in enumerate(statuses):
                sr, sc = divmod(si, per_row)
                bx0 = start_sx + sc * (box_sz + gap_s)
                by0 = start_sy + sr * (box_sz + 24)
                bx1, by1 = bx0 + box_sz, by0 + box_sz
                if by1 > ch - 6:
                    break

                is_s_hov = bool(mp is not None and bx0 <= mp[0] <= bx1 and by0 <= mp[1] <= by1 + 16)
                hover_any = hover_any or is_s_hov

                icon_photo = self._get_status_icon_photo(st_obj, box_sz, dimmed=False)
                if icon_photo is not None:
                    cv.create_image((bx0 + bx1) * 0.5, (by0 + by1) * 0.5, image=icon_photo, anchor=tk.CENTER)
                    setattr(cv, f"_ist_{id(char)}_{si}", icon_photo)
                else:
                    t_col = "#E05A67" if st_obj.is_debuff else ("#4CC082" if st_obj.is_buff else "#E8BA5A")
                    cv.create_text((bx0 + bx1) * 0.5, (by0 + by1) * 0.5, text=st_obj.name[:2], fill=t_col, font=(FONT_NAME, 12, "bold"))

                stk_txt = str(st_obj.stacks)
                for ox_s, oy_s in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                    cv.create_text(bx1 - 1 + ox_s, by1 - 1 + oy_s, text=stk_txt, fill="#000", font=("Impact", 11), anchor=tk.SE)
                cv.create_text(bx1 - 1, by1 - 1, text=stk_txt, fill="#FFE082" if is_s_hov else "#FFFFFF", font=("Impact", 11), anchor=tk.SE)

                short_st = st_obj.name if len(st_obj.name) <= 4 else (st_obj.name[:3] + "…")
                cv.create_text((bx0 + bx1) * 0.5, by1 + 9, text=short_st, fill="#FFE082" if is_s_hov else "#D5CEBE", font=(FONT_NAME, 8, "bold"))
                if is_s_hov:
                    cv.create_line(bx0 + 6, by1 + 17, bx1 - 6, by1 + 17, fill="#FFE082", width=2)

                self._inspect_status_hitboxes.append((st_obj.name, bx0, by0, bx1, by1 + 18))
        else:
            cv.create_text(ax, min(ch - 32.0, ay + 24.0), text="当前无状态效果", fill=FG_MUTED, font=(FONT_NAME, 9))

        self._inspect_ui_rects = {
            "panel": (panel_x0, panel_y0, panel_x1, panel_y1),
            "close": (close_x0, close_y0, close_x1, close_y1),
            "undo": undo_rect, "tabs": tab_rects, "viewport": view_rect,
            "skills": skill_rects, "scrollbar": sb_canvas_rect, "thumb": thumb_canvas_rect,
            "detail": detail_rect, "detail_close": detail_close_rect,
        }
        return hover_any

    def _draw_inspect_fallback_no_pil(
        self,
        cv: tk.Canvas,
        char: Character,
        tab: str,
        vx0: float,
        vy0: float,
        vw: int,
        vh: int,
        state: Dict[str, Any],
        skill_rects: List[Tuple[int, Dict[str, Any], float, float, float, float]],
    ) -> None:
        if tab == "skills":
            skills_all = self._get_inspect_skills(char)
            cols, gap = 3, 10
            tw, th = (vw - gap * (cols + 1)) / cols, 115
            rows = max(1, math.ceil(len(skills_all) / cols))
            state["max_scroll"] = float(max(0, rows * (th + gap) - vh))
            sc = max(0.0, min(state["max_scroll"], float(state["scroll_y"])))
            for idx, entry in enumerate(skills_all):
                sk: Skill = entry["skill"]
                r, c = divmod(idx, cols)
                x0 = vx0 + gap + c * (tw + gap)
                y0 = vy0 + gap + r * (th + gap) - sc
                if y0 + th < vy0 or y0 > vy0 + vh:
                    continue
                is_lit = (idx == state.get("pinned_skill_idx") or idx == state.get("hovered_skill_idx"))
                cv.create_rectangle(x0, y0, x0 + tw, y0 + th, fill="#222536", outline=ACCENT_GOLD if is_lit else BORDER_COLOR, width=2 if is_lit else 1)
                cv.create_text(x0 + tw / 2, y0 + 18, text=self._format_skill_coin_bonus(sk), fill=ACCENT_GOLD, font=(FONT_NAME, 10, "bold"))
                cv.create_text(x0 + tw / 2 - 22, y0 + 48, text=str(sk.base_power), fill=FG_TEXT, font=(FONT_NAME, 13, "bold"))
                cv.create_text(x0 + tw / 2 + 8, y0 + 48, text=f"[{sk.tier}]", fill=ACCENT_CYAN, font=(FONT_NAME, 12, "bold"))
                cv.create_text(x0 + tw / 2, y0 + 76, text=f"硬币×{len(sk.coins)}", fill=ACCENT_GOLD, font=(FONT_NAME, 9))
                cv.create_text(x0 + tw / 2, y0 + 98, text=sk.name[:8], fill=FG_TEXT, font=(FONT_NAME, 9, "bold"))
                skill_rects.append((idx, entry, x0, max(vy0, y0), x0 + tw, min(vy0 + vh, y0 + th)))
        else:
            passives = list(getattr(char, "passives", []))
            y = vy0 + 10 - float(state["scroll_y"])
            for p in passives:
                if y + 70 >= vy0 and y <= vy0 + vh:
                    cv.create_rectangle(vx0 + 10, y, vx0 + vw - 16, y + 76, fill="#1E202B", outline=BORDER_COLOR)
                    cv.create_text(vx0 + 20, y + 18, text=f"✦ {p.name}", fill=ACCENT_GOLD, font=(FONT_NAME, 10, "bold"), anchor=tk.W)
                    cv.create_text(vx0 + 20, y + 48, text=self._get_passive_desc(p)[:60], fill=FG_TEXT, font=(FONT_NAME, 9), anchor=tk.W)
                y += 86
            state["max_scroll"] = float(max(0, len(passives) * 86 - vh))

    def _update_inspect_hover(self, x: float, y: float) -> None:
        state = self._inspect_state
        if state is None:
            return
        rects = self._inspect_ui_rects
        new_hov: Optional[int] = None
        for idx, _entry, x0, y0, x1, y1 in rects.get("skills", []):
            if x0 <= x <= x1 and y0 <= y <= y1:
                new_hov = idx
                break
        if new_hov != state.get("hovered_skill_idx"):
            state["hovered_skill_idx"] = new_hov
            if state.get("pinned_skill_idx") is None:
                state["detail_scroll_y"] = 0.0

        new_st_hov: Optional[str] = None
        for s_name, sx0, sy0, sx1, sy1 in self._inspect_status_hitboxes:
            if sx0 <= x <= sx1 and sy0 <= y <= sy1:
                new_st_hov = s_name
                break
        state["hovered_status_name"] = new_st_hov

    def _open_status_effect_modal(self, char: Character, focus_status_name: Optional[str] = None) -> None:
        statuses = list(char.statuses.values())
        if not statuses:
            return
        if focus_status_name:
            statuses.sort(key=lambda s: 0 if s.name == focus_status_name else 1)

        dlg = self._open_ingame_modal("status_inspect", width=560, height=490, border_color="#B3844E")
        dlg.configure(bg="#191310")

        hdr = tk.Frame(dlg, bg="#261C16", padx=16, pady=10, highlightbackground="#8D6539", highlightthickness=1)
        hdr.pack(fill=tk.X)
        tk.Label(hdr, text="状态效果", bg="#261C16", fg="#F5E4C8", font=(FONT_NAME, 13, "bold")).pack(side=tk.LEFT)
        tk.Label(hdr, text=f"{char.name} · 当前共 {len(statuses)} 种状态 [Esc 关闭]", bg="#261C16", fg="#B5A48B", font=(FONT_NAME, 9)).pack(side=tk.RIGHT)

        wrap = tk.Frame(dlg, bg="#16110E", padx=14, pady=12)
        wrap.pack(fill=tk.BOTH, expand=True)
        canvas = tk.Canvas(wrap, bg="#16110E", highlightthickness=0)
        scroll = tk.Scrollbar(wrap, orient=tk.VERTICAL, command=canvas.yview)
        inner = tk.Frame(canvas, bg="#16110E")
        inner.bind("<Configure>", lambda _e: self._sync_canvas_scrollregion(canvas))
        win_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.bind("<Configure>", lambda e: (canvas.itemconfigure(win_id, width=e.width), self._sync_canvas_scrollregion(canvas)))
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self._bind_mousewheel(canvas)

        for st in statuses:
            is_focus = (focus_status_name is not None and st.name == focus_status_name)
            cat_txt, cat_col = ("[减益]", ACCENT_RED) if st.is_debuff else (("[增益]", ACCENT_GREEN) if st.is_buff else ("[特殊]", ACCENT_GOLD))

            card = tk.Frame(
                inner, bg="#211814" if is_focus else "#1A1411", padx=12, pady=10,
                highlightbackground=ACCENT_GOLD if is_focus else "#705336", highlightthickness=2 if is_focus else 1,
            )
            card.pack(fill=tk.X, padx=4, pady=5)

            top_row = tk.Frame(card, bg=card.cget("bg"))
            top_row.pack(fill=tk.X)

            icon_photo = self._get_status_icon_photo(st, 36, dimmed=False)
            if icon_photo is not None:
                lbl_ico = tk.Label(top_row, image=icon_photo, bg=card.cget("bg"))
                lbl_ico._photo_ref = icon_photo  # type: ignore[attr-defined]
                lbl_ico.pack(side=tk.LEFT, padx=(0, 10))
            else:
                tk.Label(top_row, text=st.name[:2], bg=card.cget("bg"), fg=cat_col, font=(FONT_NAME, 11, "bold"), width=3).pack(side=tk.LEFT, padx=(0, 8))

            tk.Label(top_row, text=f"{st.name}  {cat_txt}", bg=card.cget("bg"), fg="#F6E8CE", font=(FONT_NAME, 12, "bold")).pack(side=tk.LEFT)
            if is_focus:
                tk.Label(top_row, text="★ 当前选中", bg=card.cget("bg"), fg=ACCENT_GOLD, font=(FONT_NAME, 9, "bold")).pack(side=tk.LEFT, padx=8)
            tk.Label(top_row, text=f"层数  {st.stacks}", bg=card.cget("bg"), fg="#FFE082", font=(FONT_NAME, 11, "bold")).pack(side=tk.RIGHT)

            tk.Label(
                card, text=self._get_status_desc(st), bg=card.cget("bg"), fg="#E2D9CB",
                font=(FONT_NAME, 10), wraplength=460, justify=tk.LEFT, anchor="w",
            ).pack(fill=tk.X, padx=(46, 0), pady=(6, 0))

        foot = tk.Frame(dlg, bg="#191310", padx=18, pady=12)
        foot.pack(fill=tk.X)
        tk.Button(
            foot, text="✓  确认 [Esc]", command=self._close_ingame_modal, bg="#E3D5BA", fg="#1B140E",
            activebackground=ACCENT_GOLD, activeforeground="#111", relief=tk.FLAT,
            padx=20, pady=7, font=(FONT_NAME, 10, "bold"), cursor="hand2",
        ).pack(fill=tk.X)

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
        bx, by = max(est_w / 2 + 12, min(cw - est_w / 2 - 12, cx)), max(est_h / 2 + 56, bottom_y - est_h / 2)
        for dx_o, dy_o in ((-1, 0), (1, 0), (0, -1), (0, 1), (1, 1)):
            cv.create_text(bx + dx_o, by + dy_o, text=disp, fill="#000000", font=(FONT_NAME, 10, "bold"), justify=tk.CENTER)
        cv.create_text(bx, by, text=disp, fill="#FFF4D2", font=(FONT_NAME, 10, "bold"), justify=tk.CENTER)

    def _hit_test_arena(self, x: float, y: float) -> Optional[Character]:
        for char, x0, y0, x1, y1 in reversed(self._arena_hitboxes):
            if x0 <= x <= x1 and y0 <= y <= y1:
                return char
        return None

    def _hit_test_slot(self, x: float, y: float) -> Optional[Tuple[Character, int]]:
        for char, s_idx, x0, y0, x1, y1 in reversed(self._arena_slot_hitboxes):
            if x0 <= x <= x1 and y0 <= y <= y1:
                return char, s_idx
        return None

    @staticmethod
    def _pt_in_rect(x: float, y: float, rect: Optional[Tuple[float, float, float, float]]) -> bool:
        return bool(rect is not None and rect[0] <= x <= rect[2] and rect[1] <= y <= rect[3])

    def _on_arena_left_click(self, event: tk.Event) -> None:
        if self._inspect_state is not None:
            x, y = float(event.x), float(event.y)
            state = self._inspect_state
            rects = self._inspect_ui_rects

            if self._pt_in_rect(x, y, rects.get("close")):
                self._close_character_inspect()
                return

            if self._pt_in_rect(x, y, rects.get("undo")) and state.get("undo_action") is not None and self._can_undo_now:
                u_act = state["undo_action"]
                self._close_character_inspect()
                self._auto_open_skills_on_next_request = True
                self._request_undo_action(u_act)
                return

            for t_key, tr in rects.get("tabs", {}).items():
                if self._pt_in_rect(x, y, tr):
                    if state["tab"] != t_key:
                        state["tab"] = t_key
                        state["scroll_y"] = 0.0
                        state["hovered_skill_idx"] = None
                        state["pinned_skill_idx"] = None
                        state["detail_scroll_y"] = 0.0
                    return

            if self._pt_in_rect(x, y, rects.get("detail_close")):
                state["pinned_skill_idx"] = None
                state["detail_scroll_y"] = 0.0
                return

            sb_rect = rects.get("scrollbar")
            if self._pt_in_rect(x, y, sb_rect) and sb_rect is not None:
                sb_y0, sb_y1 = sb_rect[1], sb_rect[3]
                ratio = max(0.0, min(1.0, (y - sb_y0) / max(1.0, sb_y1 - sb_y0)))
                state["scroll_y"] = ratio * float(state.get("max_scroll", 0.0))
                self._inspect_scrollbar_drag = {"start_y": y, "start_scroll": state["scroll_y"], "track_h": max(1.0, sb_y1 - sb_y0)}
                return

            for idx, _entry, x0, y0, x1, y1 in rects.get("skills", []):
                if x0 <= x <= x1 and y0 <= y <= y1:
                    if state.get("pinned_skill_idx") == idx:
                        state["pinned_skill_idx"] = None
                    else:
                        state["pinned_skill_idx"] = idx
                        state["detail_scroll_y"] = 0.0
                    return

            for s_name, sx0, sy0, sx1, sy1 in self._inspect_status_hitboxes:
                if sx0 <= x <= sx1 and sy0 <= y <= sy1:
                    self._open_status_effect_modal(state["char"], focus_status_name=s_name)
                    return

            return

        ctx = self._pending_action_ctx
        if ctx is None:
            return
        slot_hit = self._hit_test_slot(event.x, event.y)

        if self._dock_substep == "await_char_click":
            if slot_hit is not None and slot_hit[0] is ctx["char"] and slot_hit[1] == ctx["slot_idx"]:
                self._show_skill_cards()
            return

        if self._dock_substep in ("interception", "clash_slot") and slot_hit is not None:
            cb = self._arena_choice_slots.get((id(slot_hit[0]), slot_hit[1]))
            if cb is not None:
                cb()
                return

        char = slot_hit[0] if slot_hit is not None else self._hit_test_arena(event.x, event.y)
        if char is None:
            return
        if self._dock_substep == "targets" and char in self._current_target_candidates and self._current_chosen_skill is not None:
            self._on_target_chosen(
                ctx["char"], self._current_chosen_skill, char, self._current_target_candidates,
                clicked_slot_idx=(slot_hit[1] if slot_hit is not None else None),
            )
        elif slot_hit is not None and slot_hit[0] is ctx["char"] and slot_hit[1] == ctx["slot_idx"] and self._dock_substep in ("targets", "interception", "clash_slot"):
            self._show_skill_cards()

    def _on_arena_left_drag(self, event: tk.Event) -> None:
        if self._inspect_state is None or self._inspect_scrollbar_drag is None:
            return
        drag = self._inspect_scrollbar_drag
        dy = float(event.y) - drag["start_y"]
        max_sc = float(self._inspect_state.get("max_scroll", 0.0))
        if max_sc > 0:
            new_sc = drag["start_scroll"] + (dy / max(1.0, drag["track_h"])) * max_sc * 1.4
            self._inspect_state["scroll_y"] = max(0.0, min(max_sc, new_sc))

    def _on_arena_left_release(self, _event: tk.Event) -> None:
        self._inspect_scrollbar_drag = None

    def _on_arena_mouse_wheel(self, event: tk.Event) -> None:
        if self._inspect_state is None:
            return
        delta = getattr(event, "delta", 0)
        if delta:
            step = -36.0 * (delta / 120.0) if abs(delta) >= 120 else (-36.0 if delta > 0 else 36.0)
        elif getattr(event, "num", None) in (4, 5):
            step = -36.0 if event.num == 4 else 36.0
        else:
            return

        x, y = float(event.x), float(event.y)
        rects = self._inspect_ui_rects
        state = self._inspect_state

        if self._pt_in_rect(x, y, rects.get("detail")) and float(state.get("detail_max_scroll", 0.0)) > 0:
            max_d = float(state["detail_max_scroll"])
            state["detail_scroll_y"] = max(0.0, min(max_d, float(state.get("detail_scroll_y", 0.0)) + step))
            return

        if self._pt_in_rect(x, y, rects.get("panel")) or self._pt_in_rect(x, y, rects.get("viewport")):
            max_s = float(state.get("max_scroll", 0.0))
            if max_s > 0:
                state["scroll_y"] = max(0.0, min(max_s, float(state.get("scroll_y", 0.0)) + step))
                self._update_inspect_hover(x, y)

    def _on_arena_right_click(self, event: tk.Event) -> str:
        if self._inspect_state is not None:
            x, y = float(event.x), float(event.y)
            rects = self._inspect_ui_rects
            if self._pt_in_rect(x, y, rects.get("panel")):
                if self._inspect_state.get("pinned_skill_idx") is not None:
                    self._inspect_state["pinned_skill_idx"] = None
                    return "break"
            hit_char = self._hit_test_arena(x, y)
            if hit_char is not None and hit_char is not self._inspect_state["char"]:
                undo_act = None
                if self.engine and self._can_undo_now:
                    sels = list(getattr(self.engine, "current_turn_selections", ()))
                    undo_act = next((a for a in reversed(sels) if a.actor is hit_char and a.extra.get("_is_manual") and a.skill is not None), None)
                self._open_character_inspect(hit_char, undo_act)
                return "break"
            self._close_character_inspect()
            return "break"

        slot_hit = self._hit_test_slot(event.x, event.y)
        if slot_hit is not None:
            s_char, s_idx = slot_hit
            if self.engine and self._can_undo_now:
                sels = list(getattr(self.engine, "current_turn_selections", ()))
                manual_act = next(
                    (a for a in reversed(sels)
                     if a.actor is s_char and a.extra.get("_slot_idx", 0) == s_idx
                     and a.extra.get("_is_manual") and a.skill is not None),
                    None,
                )
                if manual_act is not None:
                    self._auto_open_skills_on_next_request = True
                    self._request_undo_action(manual_act)
                    return "break"

            if self._pending_action_ctx is not None and s_char is self._pending_action_ctx["char"] and s_idx == self._pending_action_ctx["slot_idx"]:
                if self._dock_substep in ("targets", "interception", "clash_slot") and self._dock_back_fn is not None:
                    self._dock_back_fn()
                elif self._dock_substep == "skills":
                    self._show_await_char_click(s_char, s_idx, max(1, getattr(s_char, "action_slots", 1)))
                return "break"

            self._open_character_inspect(s_char, None)
            return "break"

        char = self._hit_test_arena(event.x, event.y)
        if char is None:
            self._on_dock_right_click()
            return "break"
        undo_act = None
        if self.engine and self._can_undo_now:
            sels = list(getattr(self.engine, "current_turn_selections", ()))
            undo_act = next((a for a in reversed(sels) if a.actor is char and a.extra.get("_is_manual") and a.skill is not None), None)
        self._open_character_inspect(char, undo_act)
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
        if not self._inspect_pause_event.is_set():
            self._inspect_pause_event.wait()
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
            self.battle_mode_lbl.config(text=f"模式 {cur}", fg=FG_MUTED if self._battle_finished else fg)
        if hasattr(self, "settings_btn") and self.settings_btn.winfo_exists():
            self.settings_btn.config(state=tk.DISABLED if self._battle_finished else tk.NORMAL, fg=FG_MUTED if self._battle_finished else FG_TEXT)
        if hasattr(self, "takeover_btn") and self.takeover_btn.winfo_exists():
            if self._battle_finished:
                self.takeover_btn.config(state=tk.DISABLED, bg=BG_INPUT, fg=FG_MUTED, text="▶ 接管P1")
            elif cur == "3" or self._paused:
                self.takeover_btn.config(state=tk.NORMAL, bg=ACCENT_GREEN, fg="#111", text="▶ 接管P1" if cur == "3" else "▶ 继续手动")
            else:
                self.takeover_btn.config(state=tk.DISABLED, bg=BG_INPUT, fg=FG_MUTED, text="▶ 接管P1")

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
                self._hide_dock_overlay()
                self._action_event.set()
        elif self._waiting_clash_start and new_mode == "3":
            self._on_start_clash_clicked()
        if old_mode != new_mode:
            self._append_log(f"[系统] 操控模式切换：{MODE_LABELS.get(new_mode, new_mode)}")
        if auto_unpause and self._paused:
            self._set_paused(False)
        if self._ingame_modal is None:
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

    def wait_for_clash_coin(self, info: Dict[str, Any]) -> None:
        self.check_abort()
        self.wait_if_paused()
        self._coin_event.clear()
        self.post_event("wait_clash_coin", info)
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
                elif kind == "selection_phase":
                    self._selection_phase_active = True
                    self._turn_blackout_hold = False
                    self._turn_blackout_state = None
                    self._turn_clash_time = 0.0
                    self._clash_in_progress = False
                    self._clash_hud_states.clear()
                    if self._inspect_state is None:
                        self._cam_mode, self._cam_targets = "idle", []
                    need_refresh = True
                elif kind == "combat_phase":
                    self._selection_phase_active = self._can_undo_now = False
                    self._turn_blackout_hold = False
                    self._turn_blackout_state = None
                    self._hide_dock_overlay()
                    need_refresh = True
                elif kind == "arena_anim":
                    self._begin_arena_anim(payload)
                elif kind == "clash_hud_init":
                    self._handle_clash_hud_init(payload)
                elif kind == "clash_hud_step":
                    self._handle_clash_hud_step(payload)
                elif kind == "clash_hud_finalize":
                    self._handle_clash_hud_finalize(payload)
                elif kind == "solo_hud_init":
                    self._handle_solo_hud_init(payload)
                elif kind == "solo_hud_begin":
                    self._handle_solo_hud_begin(payload)
                elif kind == "solo_hud_step":
                    self._handle_solo_hud_step(payload)
                elif kind == "solo_hud_finalize":
                    self._handle_solo_hud_finalize(payload)
                elif kind == "clash_hud_remove":
                    ch_rm = payload.get("char")
                    if ch_rm is not None:
                        self._clash_hud_states.pop(id(ch_rm), None)
                elif kind == "wait_clash_coin":
                    self._render_wait_clash_coin(payload)
                elif kind == "float_damage":
                    st = self._arena_actors.get(id(payload["target"]))
                    if st:
                        self._spawn_damage_popup(
                            st,
                            int(payload["damage"]),
                            str(payload["source_type"]),
                            extra=payload.get("extra"),
                            in_turn_end=bool(payload.get("in_turn_end", False)),
                        )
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
                    self._clash_hud_states.clear()
                    self._waiting_clash_coin = False
                    self._hide_roll_pill()
                    for st in self._arena_actors.values():
                        st["z_order"], st["frame_idx"], st["opacity"], st["hidden"] = 0, 0, 1.0, False
                        st["pose"] = "idle" if st["char"].alive else "retire"
                elif kind == "speech":
                    self._set_actor_speech(payload["char"], payload["text"])
                elif kind == "roll_begin":
                    self._selection_phase_active = self._can_undo_now = False
                    self._turn_blackout_hold = False
                    self._turn_blackout_state = None
                    self._hide_dock_overlay()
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
                    self._show_alert_modal("战斗异常", str(payload), ACCENT_RED)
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

    # ---- 头顶拼点/单方面技能 HUD 队列事件处理器 ----
    def _step_hud_coins(self, dt: float) -> None:
        if not self._clash_hud_states:
            return
        for hud in self._clash_hud_states.values():
            for cinfo in hud.get("coins", ()):
                if cinfo.get("state") == "flipping":
                    cinfo["flip_elapsed"] = float(cinfo.get("flip_elapsed", 0.0)) + dt
                    dur = max(0.05, float(cinfo.get("flip_dur", 0.40)))
                    if cinfo["flip_elapsed"] >= dur:
                        cinfo["state"] = "heads" if cinfo.get("result_heads") else "tails"
                        if "target_total" in cinfo:
                            hud["current_val"] = int(cinfo["target_total"])

    @staticmethod
    def _build_hud_coins_list(coins_meta: List[Dict[str, Any]], pre_state: str = "unrevealed") -> List[Dict[str, Any]]:
        return [
            {
                "state": pre_state,
                "unbreakable": bool(cm.get("unbreakable", False)),
                "value": int(cm.get("value", 0)),
                "flip_elapsed": 0.0,
                "flip_dur": 0.40,
                "result_heads": False,
            }
            for cm in coins_meta
        ]

    def _handle_clash_hud_init(self, data: Dict[str, Any]) -> None:
        self._waiting_clash_coin = False
        if not self._paused:
            self.phase_lbl.config(text="[双方拼点掷骰]", fg=ACCENT_GOLD)
        if self.engine and self.engine.auto_roll:
            self._hide_roll_pill()

        for key_c, key_sk, key_base, key_coins in (
            ("c1", "sk1", "base1", "coins1"),
            ("c2", "sk2", "base2", "coins2"),
        ):
            ch_obj: Optional[Character] = data.get(key_c)
            sk: Optional[Skill] = data.get(key_sk)
            if ch_obj is None or sk is None:
                continue
            coins_meta: List[Dict[str, Any]] = list(data.get(key_coins) or ())
            self._clash_hud_states[id(ch_obj)] = {
                "char": ch_obj,
                "skill": sk,
                "current_val": int(data.get(key_base, sk.base_power)),
                "bonus_txt": self._format_coins_meta_bonus(coins_meta),
                "coins": self._build_hud_coins_list(coins_meta),
            }

    def _handle_clash_hud_step(self, data: Dict[str, Any]) -> None:
        self._waiting_clash_coin = False
        self._hide_roll_pill()
        step_idx = int(data.get("step_idx", 0))
        flip_dur = max(0.08, float(data.get("flip_dur", 0.40)))
        for key_c, key_r in (("c1", "res1"), ("c2", "res2")):
            ch_obj = data.get(key_c)
            res = data.get(key_r)
            if ch_obj is None or res is None:
                continue
            hud = self._clash_hud_states.get(id(ch_obj))
            if hud is None:
                continue
            if 0 <= step_idx < len(hud["coins"]):
                ci = hud["coins"][step_idx]
                ci["state"] = "flipping"
                ci["flip_elapsed"] = 0.0
                ci["flip_dur"] = flip_dur
                ci["result_heads"] = bool(res["triggered"])
                ci["target_total"] = int(res["running_total"])
            else:
                hud["current_val"] = int(res["running_total"])

    def _handle_clash_hud_finalize(self, data: Dict[str, Any]) -> None:
        self._waiting_clash_coin = False
        self._hide_roll_pill()
        for key_c, key_f in (("c1", "final1"), ("c2", "final2")):
            ch_obj = data.get(key_c)
            if ch_obj is None:
                continue
            hud = self._clash_hud_states.get(id(ch_obj))
            if hud is not None:
                for ci in hud.get("coins", ()):
                    if ci.get("state") == "flipping":
                        ci["state"] = "heads" if ci.get("result_heads") else "tails"
                hud["current_val"] = int(data.get(key_f, hud["current_val"]))

    def _handle_solo_hud_init(self, data: Dict[str, Any]) -> None:
        ch_obj: Optional[Character] = data.get("actor")
        sk: Optional[Skill] = data.get("skill")
        if ch_obj is None or sk is None:
            return
        self._clash_hud_states.clear()
        coins_meta = [
            {"value": int(c.value), "probability": float(c.probability), "unbreakable": bool(c.unbreakable or sk.unbreakable)}
            for c in getattr(sk, "coins", ())
        ]
        pre_roll = data.get("pre_roll")
        self._clash_hud_states[id(ch_obj)] = {
            "char": ch_obj,
            "skill": sk,
            "current_val": int(pre_roll if pre_roll is not None else sk.base_power),
            "bonus_txt": self._format_coins_meta_bonus(coins_meta),
            "coins": self._build_hud_coins_list(coins_meta),
        }

    def _handle_solo_hud_begin(self, data: Dict[str, Any]) -> None:
        ch_obj: Optional[Character] = data.get("actor")
        sk: Optional[Skill] = data.get("skill")
        if ch_obj is None or sk is None:
            return
        self._waiting_coin = False
        if not self._paused:
            self.phase_lbl.config(text="[技能掷骰]", fg=ACCENT_GOLD)
        if self.engine and self.engine.auto_roll:
            self._hide_roll_pill()
        coins_meta: List[Dict[str, Any]] = list(data.get("coins_meta") or ())
        self._clash_hud_states[id(ch_obj)] = {
            "char": ch_obj,
            "skill": sk,
            "current_val": int(data.get("base_power", sk.base_power)),
            "bonus_txt": self._format_coins_meta_bonus(coins_meta),
            "coins": self._build_hud_coins_list(coins_meta),
        }

    def _handle_solo_hud_step(self, data: Dict[str, Any]) -> None:
        self._waiting_coin = False
        self._hide_roll_pill()
        ch_obj = data.get("actor")
        if ch_obj is None:
            return
        hud = self._clash_hud_states.get(id(ch_obj))
        if hud is None:
            return
        idx = int(data.get("coin_idx", 1)) - 1
        if 0 <= idx < len(hud["coins"]):
            ci = hud["coins"][idx]
            ci["state"] = "flipping"
            ci["flip_elapsed"] = 0.0
            ci["flip_dur"] = 0.40
            ci["result_heads"] = bool(data.get("triggered"))
            ci["target_total"] = int(data.get("running_total", hud["current_val"]))
        else:
            hud["current_val"] = int(data.get("running_total", hud["current_val"]))

    def _handle_solo_hud_finalize(self, data: Dict[str, Any]) -> None:
        self._waiting_coin = False
        self._hide_roll_pill()
        ch_obj = data.get("actor")
        if ch_obj is None:
            return
        hud = self._clash_hud_states.get(id(ch_obj))
        if hud is not None:
            for ci in hud.get("coins", ()):
                if ci.get("state") == "flipping":
                    ci["state"] = "heads" if ci.get("result_heads") else "tails"
            hud["current_val"] = int(data.get("final_total", hud["current_val"]))

    def _render_wait_clash_coin(self, data: Dict[str, Any]) -> None:
        self._waiting_clash_coin = True
        if not self._paused:
            self.phase_lbl.config(text="[等待揭晓双方硬币]", fg=ACCENT_GOLD)
        self.roll_actor_lbl.config(text=f"⚔ 双方拼点掷骰 ({data['c1_name']} VS {data['c2_name']})")
        for w in self.coins_wrap.winfo_children():
            w.destroy()
        self._coin_labels.clear()
        self.roll_score_lbl.config(text=f"第 {data['step_idx']}/{data['max_coins']} 枚")
        self.reveal_btn.config(
            state=tk.NORMAL, bg=ACCENT_GOLD, fg="#111",
            text=f"揭晓双方第 {data['step_idx']}/{data['max_coins']} 枚硬币 [Space]",
        )
        if self._inspect_state is None:
            self._show_roll_pill()
        else:
            self._inspect_had_roll_pill = True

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
        self.round_lbl.config(text="初始化中..." if eng.round_num <= 0 else f"第 {eng.round_num} 轮 · 第 {max(1, eng.turn_in_round)} 回合")
        tr = getattr(eng.bgm, "current_track", None)
        self.bgm_lbl.config(text=f"♪ 《{tr.title}》({tr.owner.name if tr.owner else '场地'})" if tr else "♪ 无")
        self._update_auto_btn(eng.auto_roll)
        self._update_pause_btn(self._paused)
        self._update_mode_buttons()

    # ---- 投掷条、快捷键与浮空叠加选技操作台 ----
    def _render_roll_begin(self, data: Dict[str, Any]) -> None:
        self._waiting_coin = False
        if not self._paused:
            self.phase_lbl.config(text="[拼点/掷骰]", fg=ACCENT_GOLD)
        self.reveal_btn.config(state=tk.DISABLED, bg=BG_INPUT, fg=FG_MUTED, text="揭晓硬币 [Space]")
        self.roll_actor_lbl.config(text=f"{data['actor']} [{data['skill']}] ({data['formula']})")
        self.roll_score_lbl.config(text=f"基础: {data['base_power']}")
        for w in self.coins_wrap.winfo_children():
            w.destroy()
        self._coin_labels.clear()
        if data["total_coins"] == 0:
            tk.Label(self.coins_wrap, text="无变动值", bg="#141824", fg=FG_MUTED, font=(FONT_NAME, 9)).pack(side=tk.LEFT)
        else:
            coins_meta = data.get("coins_meta", [])
            for i in range(data["total_coins"]):
                unb = coins_meta[i]["unbreakable"] if i < len(coins_meta) else False
                lbl = tk.Label(self.coins_wrap, text=" ? ", bg="#151822", fg=FG_MUTED, width=4, pady=3, font=("Consolas", 10, "bold"),
                               highlightbackground=ACCENT_RED if unb else BORDER_COLOR, highlightthickness=2 if unb else 1)
                lbl.pack(side=tk.LEFT, padx=2)
                self._coin_labels.append(lbl)
        if self._inspect_state is None:
            self._show_roll_pill()
        else:
            self._inspect_had_roll_pill = True

    def _render_wait_coin(self, data: Dict[str, Any]) -> None:
        self._waiting_coin = True
        if not self._paused:
            self.phase_lbl.config(text="[等待揭晓硬币]", fg=ACCENT_GOLD)
        self.roll_actor_lbl.config(text=f"{data['actor']} [{data['skill']}]")
        for w in self.coins_wrap.winfo_children():
            w.destroy()
        self._coin_labels.clear()
        self.roll_score_lbl.config(text=f"第 {data['coin_idx']}/{data['total_coins']} 枚")
        self.reveal_btn.config(
            state=tk.NORMAL, bg=ACCENT_GOLD, fg="#111",
            text=f"揭晓第 {data['coin_idx']}/{data['total_coins']} 枚 ({data['value']:+d}, {int(data['probability']*100)}%) [Space]",
        )
        if self._inspect_state is None:
            self._show_roll_pill()
        else:
            self._inspect_had_roll_pill = True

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
        if self._waiting_coin or self._waiting_clash_coin:
            self._waiting_coin = False
            self._waiting_clash_coin = False
            self._coin_event.set()
        self.root.focus_set()

    def _on_toggle_auto(self) -> None:
        if not self.engine:
            return
        state = self.engine.toggle_auto_roll()
        self._update_auto_btn(state)
        self._append_log(f"[系统] 自动投掷已{'开启' if state else '关闭'}！")
        if state and (self._waiting_coin or self._waiting_clash_coin):
            self._waiting_coin = False
            self._waiting_clash_coin = False
            self._hide_roll_pill()
            self._coin_event.set()
        if self._ingame_modal is None:
            self.root.focus_set()

    def _update_auto_btn(self, enabled: bool) -> None:
        if hasattr(self, "auto_btn"):
            self.auto_btn.config(text=f"自动: {'开' if enabled else '关'} [A]", bg=ACCENT_GREEN if enabled else BG_INPUT, fg="#111" if enabled else FG_TEXT)

    def _set_paused(self, paused: bool) -> None:
        if self._paused == paused:
            return
        self._paused = paused
        if paused:
            self._pause_event.clear()
            self._update_pause_btn(True)
            if hasattr(self, "phase_lbl"):
                self._saved_phase_before_pause = (self.phase_lbl.cget("text"), self.phase_lbl.cget("fg"))
                self.phase_lbl.config(text="[已暂停 · Space继续]", fg=ACCENT_GOLD)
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
        return bool(self._ingame_modal is not None or self._inspect_state is not None or isinstance(event.widget, tk.Entry))

    def _on_esc_key(self, _event: tk.Event) -> Optional[str]:
        if self._ingame_modal_kind in ("inspect", "status_inspect", "settings", "alert"):
            self._close_ingame_modal()
            return "break"
        if self._ingame_modal_kind == "prompt":
            return None
        if self._inspect_state is not None:
            self._close_character_inspect()
            return "break"
        if self._log_visible:
            self._toggle_log_drawer()
            return "break"
        self._toggle_settings_dialog()
        return "break"

    def _on_space_key(self, event: tk.Event) -> Optional[str]:
        if self._modal_or_entry_open(event) or not self.engine or self._battle_finished:
            return None
        if self._waiting_coin or self._waiting_clash_coin:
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
        if not self._modal_or_entry_open(event) and self.engine and not self._battle_finished and (self._waiting_coin or self._waiting_clash_coin):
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
        self.selected_chips_frame.pack(fill=tk.X, pady=(2, 2), before=self.dock_canvas_wrap)
        tk.Label(self.selected_chips_frame, text="已选 (悬停凹槽可右键取消):", bg="#141824", fg=FG_MUTED, font=(FONT_NAME, 8, "bold")).pack(side=tk.LEFT, padx=(0, 6))
        for act in actions:
            is_m = bool(act.extra.get("_is_manual") and act.skill is not None)
            s_idx = act.extra.get("_slot_idx", 0)
            s_tag = f"[槽{s_idx + 1}]" if (getattr(act.actor, "action_slots", 1) > 1 or s_idx > 0) else ""
            chip = tk.Label(
                self.selected_chips_frame,
                text=f"{act.actor.name}{s_tag}: {act.skill.name if act.skill else '无'}→{','.join(t.name for t in act.targets) or '-'}",
                bg="#232B3E" if is_m else BG_CARD, fg=ACCENT_GOLD if is_m else FG_MUTED, padx=6, pady=1,
                font=(FONT_NAME, 8, "bold" if is_m else "normal"), highlightbackground=ACCENT_GOLD if is_m else BORDER_COLOR,
                highlightthickness=1, cursor="hand2" if is_m else "",
            )
            chip.pack(side=tk.LEFT, padx=3, pady=1)
            if is_m:
                self._bind_right_click(chip, lambda a=act: (setattr(self, "_auto_open_skills_on_next_request", True), self._request_undo_action(a)))

    def _request_undo_action(self, target_action: Optional[Action]) -> None:
        if not self._can_undo_now or (self._pending_action_ctx is None and not self._waiting_clash_start):
            return
        self._can_undo_now, self._undo_requested, self._undo_target_action, self._pending_action_ctx = False, True, target_action, None
        self._arena_choice_slots.clear()
        self._render_selected_chips([])
        self._clear_dock()
        self._hide_dock_overlay()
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
        self._auto_open_skills_on_next_request = True
        self._request_undo_action(last_m)

    def _on_dock_right_click(self) -> None:
        if self._waiting_clash_start:
            self._request_undo_last_manual()
        elif self._pending_action_ctx is not None:
            if self._dock_substep in ("targets", "interception", "clash_slot") and self._dock_back_fn is not None:
                self._dock_back_fn()
            elif self._dock_substep == "skills":
                ch = self._pending_action_ctx["char"]
                self._show_await_char_click(ch, self._pending_action_ctx["slot_idx"], max(1, getattr(ch, "action_slots", 1)))
            else:
                self._request_undo_last_manual()

    def _render_action_dock(self, data: Dict[str, Any]) -> None:
        self._hide_roll_pill()
        if self._inspect_state is None:
            self._cam_mode, self._cam_targets = "idle", []
        self._waiting_clash_start, self._selection_phase_active, self._can_undo_now = False, True, True
        self._pending_action_ctx, self._current_chosen_skill, self._current_target_candidates = data, None, []
        char: Character = data["char"]
        slot_idx, prev_actions = data["slot_idx"], data.get("prev_actions", [])
        eng = self.engine
        spd = eng.get_speed(char) if (eng and hasattr(eng, "get_speed")) else "?"
        pct = eng.format_hp_percent(char) if (eng and hasattr(eng, "format_hp_percent")) else ""
        t_col, tot_slots = _char_team_color(char), max(1, getattr(char, "action_slots", 1))
        self.phase_lbl.config(text=f"[请点击 {char.name} 凹槽]", fg=t_col)
        self.action_title_lbl.config(text=f"[{_char_team_tag(char)}] {char.name} (速:{spd} | {pct}) 槽位 {slot_idx + 1}/{tot_slots}", fg=t_col)
        self._render_selected_chips(prev_actions)
        if self._auto_open_skills_on_next_request:
            self._auto_open_skills_on_next_request = False
            self._show_skill_cards()
        else:
            self._show_await_char_click(char, slot_idx, tot_slots)

    def _show_await_char_click(self, char: Character, slot_idx: int = 0, tot_slots: int = 1) -> None:
        self._clear_dock()
        self._arena_choice_slots.clear()
        self._dock_substep, self._dock_back_fn, self._current_chosen_skill, self._current_target_candidates = "await_char_click", None, None, []
        s_txt = f"第 {slot_idx + 1}/{tot_slots} 个" if tot_slots > 1 else ""
        self.action_info_lbl.config(text=f"👆 请点击【{char.name}】头顶亮起的{s_txt}凹槽选技（移至已选凹槽可右键取消重选）", fg=ACCENT_GOLD)
        if self._inspect_state is None:
            self._show_dock_overlay(relwidth=0.68, height=62)

    def _show_skill_cards(self) -> None:
        self._clear_dock()
        self._arena_choice_slots.clear()
        self._dock_substep, self._dock_back_fn, self._current_chosen_skill, self._current_target_candidates = "skills", None, None, []
        ctx = self._pending_action_ctx
        if not ctx:
            return
        self.action_info_lbl.config(text=f"已选中【{ctx['char'].name}】，点击技能卡片出招（右键收起或点已选凹槽撤回）：", fg=FG_TEXT)
        usable = ctx["usable"]
        for c in range(3):
            self.dock_inner.columnconfigure(c, weight=1)
        for idx, sk in enumerate(usable):
            r, c = divmod(idx, 3)
            flags = (["拼点群攻"] if sk.clash_aoe else (["群攻"] if sk.is_aoe else [])) + ([] if sk.clashable else ["不可拼点"]) + (["不可摧毁"] if sk.has_unbreakable() else [])
            btn = tk.Button(
                self.dock_inner, text=f"{idx}: {sk.name}  [阶:{sk.tier}]\n公式: {sk.format_formula()}{f' [{chr(183).join(flags)}]' if flags else ''}",
                command=lambda s=sk: self._on_skill_clicked(s), bg=BG_CARD_ALT, fg=FG_TEXT, activebackground=ACCENT_GOLD,
                activeforeground="#111", relief=tk.FLAT, padx=12, pady=8, font=(FONT_NAME, 10, "bold"), justify=tk.LEFT, anchor="w", cursor="hand2", takefocus=0,
            )
            btn.grid(row=r, column=c, sticky="nsew", padx=5, pady=4)
            self._bind_right_click(btn, self._on_dock_right_click)
        rows = max(1, math.ceil(len(usable) / 3))
        if self._inspect_state is None:
            self._show_dock_overlay(relwidth=0.74, height=min(235, 76 + rows * 68))

    def _on_skill_clicked(self, skill: Skill) -> None:
        ctx, eng = self._pending_action_ctx, self.engine
        if not ctx or not eng:
            return
        char: Character = ctx["char"]
        cands = eng.get_selectable_targets(char, skill, for_ai=False)
        if skill.clash_aoe or (not skill.is_aoe and skill.target_type != "self"):
            if not cands:
                self._commit_action(Action(actor=char, skill=skill, targets=[]))
                return
            self.action_info_lbl.config(
                text=f"已选【{skill.name}({skill.format_formula()})】，请移动鼠标点击目标或凹槽（弧线实时瞄准，右键重选）：",
                fg=ACCENT_GOLD,
            )
            self._show_target_cards(char, skill, cands)
        elif skill.is_aoe:
            self._commit_action(Action(actor=char, skill=skill, targets=list(cands)))
        else:
            self._commit_action(Action(actor=char, skill=skill, targets=[char]))

    def _show_target_cards(self, actor: Character, skill: Skill, candidates: List[Character]) -> None:
        self._clear_dock()
        self._arena_choice_slots.clear()
        self._dock_substep, self._dock_back_fn, self._current_chosen_skill, self._current_target_candidates = "targets", self._show_skill_cards, skill, list(candidates)

        row = tk.Frame(self.dock_inner, bg="#141824")
        row.pack(fill=tk.X, pady=2)
        tk.Button(row, text="← 重选技能 [右键]", command=self._show_skill_cards, bg=BG_INPUT, fg=ACCENT_GOLD,
                  relief=tk.FLAT, padx=12, pady=5, font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0).pack(side=tk.LEFT, padx=(0, 8))
        eng = self.engine
        for tgt in candidates:
            if tgt is actor:
                side, fg = "自身", ACCENT_GOLD
            elif getattr(tgt, "is_neutral", False):
                side, fg = "中立", ACCENT_CYAN
            elif eng and eng.is_ally(actor, tgt, include_self=False):
                side, fg = "队友", ACCENT_GREEN
            else:
                side, fg = "敌方", ACCENT_RED
            spd = eng.get_speed(tgt) if (eng and hasattr(eng, "get_speed")) else "?"
            btn = tk.Button(row, text=f"[{side}] {tgt.name}(速:{spd})",
                            command=lambda t=tgt: self._on_target_chosen(actor, skill, t, candidates), bg=BG_CARD_ALT, fg=fg,
                            activebackground=ACCENT_BLUE, activeforeground="#FFF", relief=tk.FLAT, padx=12, pady=5,
                            font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0)
            btn.pack(side=tk.LEFT, padx=4)
            self._bind_right_click(btn, self._on_dock_right_click)
        if self._inspect_state is None:
            self._show_dock_overlay(relwidth=0.76, height=94)

    def _on_target_chosen(
        self, actor: Character, skill: Skill, target: Character,
        candidates: List[Character], clicked_slot_idx: Optional[int] = None,
    ) -> None:
        ctx, eng = self._pending_action_ctx, self.engine
        if not ctx or not eng:
            return
        prev = ctx.get("prev_actions", [])
        inter = eng.get_interceptable_actions(actor, skill, target, prev) if hasattr(eng, "get_interceptable_actions") else []
        clash_cands = eng.get_clashable_target_actions(actor, skill, target, prev) if hasattr(eng, "get_clashable_target_actions") else []

        if clicked_slot_idx is not None:
            matched_inter = next((a for a in inter if a.extra.get("_slot_idx", 0) == clicked_slot_idx), None)
            if matched_inter is not None:
                act = Action(actor=actor, skill=skill, targets=[target])
                act.extra["_target_slot_idx"] = clicked_slot_idx
                eng.configure_interception(act, matched_inter, inter)
                self._commit_action(act)
                return
            matched_clash = next((a for a in clash_cands if a.extra.get("_slot_idx", 0) == clicked_slot_idx), None)
            if matched_clash is not None:
                act = Action(actor=actor, skill=skill, targets=[target])
                act.extra["_target_slot_idx"] = clicked_slot_idx
                eng.configure_clash_target(act, matched_clash)
                self._commit_action(act)
                return
            act = Action(actor=actor, skill=skill, targets=[target])
            act.extra["_target_slot_idx"] = clicked_slot_idx
            if inter:
                eng.configure_interception(act, None, inter)
            self._commit_action(act)
            return

        if inter:
            self._show_interception_cards(actor, skill, target, candidates, inter)
            return
        if len(clash_cands) >= 2:
            self._show_clash_target_cards(actor, skill, target, candidates, clash_cands)
            return
        self._commit_action(Action(actor=actor, skill=skill, targets=[target]))

    def _show_interception_cards(self, actor: Character, skill: Skill, target: Character, candidates: List[Character], interceptables: List[Action]) -> None:
        self._clear_dock()
        self._arena_choice_slots.clear()
        eng = self.engine
        assert eng is not None
        self._current_chosen_skill, self._current_target_candidates = skill, []
        self.action_info_lbl.config(text=f"[速度压制] {actor.name}(速:{eng.get_speed(actor)}) 快于 {target.name}(速:{eng.get_speed(target)})！可点击目标凹槽或下方按钮：", fg=ACCENT_GOLD)
        back_cmd = (lambda: self._show_target_cards(actor, skill, candidates))
        self._dock_substep, self._dock_back_fn = "interception", back_cmd
        row = tk.Frame(self.dock_inner, bg="#141824")
        row.pack(fill=tk.X, pady=3)
        tk.Button(row, text="← 返回 [右键]", command=back_cmd, bg=BG_INPUT, fg=ACCENT_GOLD, relief=tk.FLAT, padx=10, pady=5, font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0).pack(side=tk.LEFT, padx=(0, 8))

        def _pick(i_act: Optional[Action]) -> None:
            act = Action(actor=actor, skill=skill, targets=[target])
            if i_act is not None:
                act.extra["_target_slot_idx"] = i_act.extra.get("_slot_idx", 0)
            eng.configure_interception(act, i_act, interceptables)
            self._commit_action(act)

        b0 = tk.Button(row, text=f"0: 单方面攻击 {target.name}", command=lambda: _pick(None),
                       bg=BG_CARD_ALT, fg=ACCENT_BLUE, activebackground=ACCENT_BLUE, activeforeground="#FFF", relief=tk.FLAT, padx=12, pady=5,
                       font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0)
        b0.pack(side=tk.LEFT, padx=4)
        self._bind_right_click(b0, self._on_dock_right_click)
        for idx, s_act in enumerate(interceptables, start=1):
            s_idx = s_act.extra.get("_slot_idx", 0)
            s_tag = f"[槽{s_idx + 1}]" if (getattr(s_act.actor, "action_slots", 1) > 1 or s_idx > 0) else ""
            assert s_act.skill is not None
            cb = (lambda sa=s_act: _pick(sa))
            self._arena_choice_slots[(id(s_act.actor), s_idx)] = cb
            bi = tk.Button(row, text=f"{idx}: 拦截 {s_tag}【{s_act.skill.name}({s_act.skill.format_formula()})】",
                           command=cb, bg=BG_CARD_ALT, fg=ACCENT_GOLD, activebackground=ACCENT_GOLD, activeforeground="#111",
                           relief=tk.FLAT, padx=12, pady=5, font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0)
            bi.pack(side=tk.LEFT, padx=4)
            self._bind_right_click(bi, self._on_dock_right_click)
        if self._inspect_state is None:
            self._show_dock_overlay(relwidth=0.76, height=96)

    def _show_clash_target_cards(self, actor: Character, skill: Skill, target: Character, candidates: List[Character], clash_cands: List[Action]) -> None:
        self._clear_dock()
        self._arena_choice_slots.clear()
        eng = self.engine
        assert eng is not None
        self._current_chosen_skill, self._current_target_candidates = skill, []
        self.action_info_lbl.config(text=f"[多行动槽拼点] 请点击 {target.name} 头顶对应的凹槽或下方按钮选择拼点槽位：", fg=ACCENT_GOLD)
        back_cmd = (lambda: self._show_target_cards(actor, skill, candidates))
        self._dock_substep, self._dock_back_fn = "clash_slot", back_cmd
        row = tk.Frame(self.dock_inner, bg="#141824")
        row.pack(fill=tk.X, pady=3)
        tk.Button(row, text="← 返回 [右键]", command=back_cmd, bg=BG_INPUT, fg=ACCENT_GOLD, relief=tk.FLAT, padx=10, pady=5, font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0).pack(side=tk.LEFT, padx=(0, 8))

        def _pick(c_act: Action) -> None:
            act = Action(actor=actor, skill=skill, targets=[target])
            act.extra["_target_slot_idx"] = c_act.extra.get("_slot_idx", 0)
            eng.configure_clash_target(act, c_act)
            self._commit_action(act)

        for idx, c_act in enumerate(clash_cands):
            c_idx = c_act.extra.get("_slot_idx", 0)
            assert c_act.skill is not None
            cb = (lambda ca=c_act: _pick(ca))
            self._arena_choice_slots[(id(c_act.actor), c_idx)] = cb
            bc = tk.Button(row, text=f"{idx + 1}: 拼点 [槽{c_idx + 1}]【{c_act.skill.name}({c_act.skill.format_formula()})】",
                           command=cb, bg=BG_CARD_ALT, fg=ACCENT_GOLD, activebackground=ACCENT_GOLD, activeforeground="#111",
                           relief=tk.FLAT, padx=12, pady=5, font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0)
            bc.pack(side=tk.LEFT, padx=4)
            self._bind_right_click(bc, self._on_dock_right_click)
        if self._inspect_state is None:
            self._show_dock_overlay(relwidth=0.76, height=96)

    def _commit_action(self, action: Action) -> None:
        self._pending_action_ctx, self._current_chosen_skill, self._current_target_candidates, self._can_undo_now = None, None, [], False
        self._arena_choice_slots.clear()
        self._render_selected_chips([])
        self._clear_dock()
        self._hide_dock_overlay()
        self.phase_lbl.config(text="[选技处理中]", fg=FG_MUTED)
        self._action_result = action
        self._action_event.set()
        self.root.focus_set()

    def _render_confirm_selections(self, data: Dict[str, Any]) -> None:
        sels: List[Action] = data.get("selections", [])
        self._confirm_selections, self._pending_action_ctx = sels, None
        self._arena_choice_slots.clear()
        self._waiting_clash_start = self._selection_phase_active = self._can_undo_now = True
        self.phase_lbl.config(text="[选技完成 · Space开拼]", fg=ACCENT_GOLD)
        self.action_title_lbl.config(text="全员选技完成！", fg=ACCENT_GOLD)
        self.action_info_lbl.config(text="⌨ 请按 [Space] 空格键开始拼点（鼠标移到己方凹槽可右键取消并重选）", fg=ACCENT_GOLD)
        self._render_selected_chips(sels)
        self._clear_dock()
        row = tk.Frame(self.dock_inner, bg="#141824")
        row.pack(fill=tk.X, pady=2)
        tk.Label(row, text="请确认舞台上的弧线配对，按 [Space] 开始战斗", bg="#141824", fg=FG_TEXT, font=(FONT_NAME, 10, "bold")).pack(side=tk.LEFT)
        tk.Button(row, text="↶ 撤回上一位己方选技", command=self._request_undo_last_manual, bg=BG_INPUT, fg=ACCENT_BLUE,
                  relief=tk.FLAT, padx=14, pady=4, font=(FONT_NAME, 9, "bold"), cursor="hand2", takefocus=0).pack(side=tk.RIGHT)
        if self._inspect_state is None:
            self._show_dock_overlay(relwidth=0.72, height=106)
        self.root.focus_set()

    def _on_start_clash_clicked(self) -> None:
        if self._paused:
            self._set_paused(False)
        if not self._waiting_clash_start:
            return
        self._waiting_clash_start = self._selection_phase_active = self._can_undo_now = False
        self._confirm_selections = []
        self._arena_choice_slots.clear()
        self._render_selected_chips([])
        self._clear_dock()
        self._hide_dock_overlay()
        self.phase_lbl.config(text="[拼点交锋中]", fg=ACCENT_GOLD)
        self._refresh_board()
        self._clash_start_event.set()
        self.root.focus_set()

    # ---- 角色详情与辅助描述方法 ----
    def _close_inspect_dialog(self) -> None:
        if self._ingame_modal_kind in ("inspect", "status_inspect"):
            self._close_ingame_modal()
        if self._inspect_state is not None:
            self._close_character_inspect()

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

    def _open_prompt_dialog(self, payload: Dict[str, Any]) -> None:
        prompt, recent = payload["prompt"], payload["recent"]
        opts, headers = [], []
        for line in recent[-6:]:
            m = re.match(r"^\s*(\d+)\s*[:：]\s*(.+)$", line)
            opts.append((m.group(1), m.group(2).strip())) if m else headers.append(line.strip())

        def _submit(val: str) -> None:
            self._input_result = val
            self._close_ingame_modal(run_cancel=False)
            self._input_event.set()

        dlg = self._open_ingame_modal("prompt", width=460, border_color=ACCENT_GOLD,
                                      on_close=lambda: _submit(opts[0][0] if opts else "0"))
        hdr = tk.Frame(dlg, bg=BG_CARD, padx=16, pady=10)
        hdr.pack(fill=tk.X)
        tk.Label(hdr, text="战斗抉择", bg=BG_CARD, fg=ACCENT_GOLD, font=(FONT_NAME, 11, "bold")).pack(side=tk.LEFT)
        tk.Label(dlg, text=headers[-1] if headers else (prompt.strip() or "请选择"), bg=BG_PANEL, fg=FG_TEXT,
                 font=(FONT_NAME, 11, "bold"), wraplength=410, justify=tk.LEFT, padx=18, pady=12).pack(fill=tk.X)

        if opts:
            box = tk.Frame(dlg, bg=BG_PANEL, padx=18, pady=6)
            box.pack(fill=tk.X, pady=(0, 10))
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

    def _on_game_end(self, winner: Optional[str]) -> None:
        self._battle_finished, self._paused = True, False
        self._pause_event.set()
        self._inspect_pause_event.set()
        self._clash_capture_active = False
        self._clash_captured_rolls.clear()
        self._clash_hud_states.clear()
        self._solo_hud_actor_id = None
        self._turn_clash_time = 0.0
        self._clash_in_progress = False
        self._post_turn_end_pursuit_pending = False
        self._turn_blackout_hold = False
        self._turn_blackout_state = None
        self._waiting_coin = self._waiting_clash_coin = self._waiting_clash_start = self._selection_phase_active = self._can_undo_now = self._auto_open_skills_on_next_request = False
        self._clashing_pair = self._focus_actor_ids = self._turn_banner_state = self._arena_mouse_pos = None
        if self._inspect_state is None:
            self._cam_mode, self._cam_targets = "idle", []
        self._arena_choice_slots.clear()
        self._hide_roll_pill()
        for st in self._arena_actors.values():
            st["opacity"] = 1.0
            st["hidden"] = False
        self._update_pause_btn(False)
        self._update_mode_buttons()
        self._render_selected_chips([])
        self._clear_dock()
        win_txt = "平局 (DRAW)" if winner == "DRAW" else f"胜者：{winner}！"
        self.phase_lbl.config(text="[战斗结束]", fg=ACCENT_GOLD)
        self.action_title_lbl.config(text=f"战斗结束 · {win_txt}", fg=ACCENT_GOLD)
        self.action_info_lbl.config(text="可返回配置或查看上方日志。", fg=FG_MUTED)
        row = tk.Frame(self.dock_inner, bg="#141824")
        row.pack(fill=tk.X, pady=2)
        tk.Button(row, text="返回阵容配置", command=self._abort_and_return_setup, bg=ACCENT_GOLD, fg="#111",
                  relief=tk.FLAT, padx=22, pady=8, font=(FONT_NAME, 10, "bold"), cursor="hand2", takefocus=0).pack(side=tk.LEFT, padx=(0, 8))
        if self.engine and self.engine.bgm.current_track is not None:
            tk.Button(row, text="♪ 停止胜者 BGM", command=self._stop_victory_bgm, bg=BG_INPUT, fg=ACCENT_PURPLE,
                      relief=tk.FLAT, padx=16, pady=8, font=(FONT_NAME, 10, "bold"), cursor="hand2", takefocus=0).pack(side=tk.LEFT)
        if self._inspect_state is None:
            self._show_dock_overlay(relwidth=0.52, height=96)

    def _stop_victory_bgm(self) -> None:
        if self.engine:
            try:
                self.engine.bgm.stop_all()
            except Exception:
                pass
        if hasattr(self, "bgm_lbl"):
            self.bgm_lbl.config(text="♪ 已停止")

    def _release_waits(self) -> None:
        self._abort_flag = True
        self._paused = self._waiting_coin = self._waiting_clash_coin = self._waiting_clash_start = self._selection_phase_active = self._can_undo_now = self._undo_requested = self._auto_open_skills_on_next_request = self._delegate_to_ai_requested = False
        self._turn_banner_state = self._turn_banner_composed_rgba = self._arena_mouse_pos = None
        self._inspect_state = None
        self._inspect_saved_cam = None
        self._inspect_returning_cam = None
        self._clash_capture_active = False
        self._clash_captured_rolls.clear()
        self._clash_hud_states.clear()
        self._solo_hud_actor_id = None
        self._turn_clash_time = 0.0
        self._clash_in_progress = False
        self._in_turn_end_phase = False
        self._turn_end_dot_hits = 0
        self._post_turn_end_pursuit_pending = False
        self._turn_blackout_state = None
        self._turn_blackout_hold = False
        self._turn_banner_frames.clear()
        self._arena_choice_slots.clear()
        self._close_ingame_modal(run_cancel=False)
        for ev in (self._pause_event, self._inspect_pause_event, self._anim_event, self._clash_range_event, self._clash_approach_done_event, self._action_event, self._coin_event, self._clash_start_event, self._input_event):
            ev.set()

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
