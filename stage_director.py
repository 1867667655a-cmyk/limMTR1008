from __future__ import annotations

import math
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from battle_runtime import (
    BattleController,
    CLASH_ROLL_TRIGGER_DIST_RATIO,
    get_clash_action_steps,
    resolve_damage_status_info,
)
from engine import Character, Skill
from engine.sprites import SpriteManager

ACCENT_GOLD = "#E8BA5A"
ACCENT_RED = "#E05A67"


def ease_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - t) ** 3


class StageDirector:
    """2D 运镜与角色舞台动作导演：负责镜头推拉跟随、角色站位、动作序列插值、击退与粒子特效"""

    def __init__(
        self,
        rt: BattleController,
        sprite_mgr: SpriteManager,
        get_canvas_size: Callable[[], Tuple[int, int]],
        is_camera_enabled: Callable[[], bool],
        has_status_icon: Callable[[str], bool],
        on_turn_end_clear: Callable[[], None],
        on_turn_start_prepare: Callable[[int, int, int], None],
        on_turn_banner_done: Callable[[], None],
    ):
        self.rt = rt
        self.sprite_mgr = sprite_mgr
        self.get_canvas_size = get_canvas_size
        self.is_camera_enabled = is_camera_enabled
        self.has_status_icon = has_status_icon
        self.on_turn_end_clear = on_turn_end_clear
        self.on_turn_start_prepare = on_turn_start_prepare
        self.on_turn_banner_done = on_turn_banner_done

        self.actors: Dict[int, Dict[str, Any]] = {}
        self.active_anim: Optional[Dict[str, Any]] = None
        self.fx_list: List[Dict[str, Any]] = []
        self.shake_amp: float = 0.0
        self.clashing_pair: Optional[Tuple[Dict[str, Any], Dict[str, Any]]] = None
        self.focus_actor_ids: Optional[set[int]] = None

        # 运镜状态
        self.cam_x: float = 680.0
        self.cam_y: float = 440.0
        self.cam_zoom: float = 1.0
        self.last_drawn_cam_zoom: float = 1.0
        self.cam_mode: str = "idle"       # "idle" | "follow" | "pair" | "group" | "hold" | "wide"
        self.cam_targets: List[int] = []
        self.cam_desired_zoom: float = 1.38
        self.inspect_returning_cam: Optional[Tuple[float, float, float]] = None

        # 回合帷幕与横幅状态
        self.turn_blackout_state: Optional[Dict[str, Any]] = None
        self.turn_blackout_hold: bool = False
        self.turn_banner_state: Optional[Dict[str, Any]] = None

    def reset_for_battle(self) -> None:
        self.active_anim = self.clashing_pair = self.focus_actor_ids = None
        self.actors.clear()
        self.fx_list.clear()
        self.shake_amp = 0.0
        self.cam_mode, self.cam_targets, self.cam_zoom, self.cam_desired_zoom = "idle", [], 1.0, 1.38
        self.last_drawn_cam_zoom = 1.0
        self.inspect_returning_cam = None
        self.turn_blackout_state = self.turn_banner_state = None
        self.turn_blackout_hold = False

    def reset_all(self) -> None:
        self.active_anim = self.clashing_pair = self.focus_actor_ids = None
        self.inspect_returning_cam = None
        self.turn_blackout_state = self.turn_banner_state = None
        self.turn_blackout_hold = False

    def reset_camera_idle(self) -> None:
        self.cam_mode, self.cam_targets = "idle", []

    def init_actors(self, roster: List[Character], cw: int, ch: int) -> None:
        self.actors.clear()
        for c in roster:
            self.actors[id(c)] = {
                "char": c, "home_x": 200.0, "home_y": 300.0, "cur_x": 200.0, "cur_y": 300.0,
                "ground_y": 300.0, "pose": "idle" if c.alive else "retire", "frame_idx": 0, "opacity": 1.0,
                "hidden": False, "face_right": (not getattr(c, "is_neutral", False) and c.team == "P1"),
                "z_order": 0, "shake_amp": 0.0, "speech_text": "", "speech_until": 0.0,
                "dot_stack_ts": 0.0, "dot_stack_count": 0,
            }
        self.recompute_layout(cw, ch, snap=True)
        self.cam_x, self.cam_y, self.cam_zoom = cw * 0.5, ch * 0.5, 1.0

    def on_resize(self, cw: int, ch: int, inspect_active: bool) -> None:
        self.recompute_layout(cw, ch, snap=(self.active_anim is None))
        if self.cam_mode == "idle" and not inspect_active:
            self.cam_x, self.cam_y, self.cam_zoom = cw * 0.5, ch * 0.5, 1.0

    def recompute_layout(self, cw: int, ch: int, snap: bool = False) -> None:
        ground_y = ch * 0.62
        p1_list = [s for s in self.actors.values() if not getattr(s["char"], "is_neutral", False) and s["char"].team == "P1"]
        p2_list = [s for s in self.actors.values() if not getattr(s["char"], "is_neutral", False) and s["char"].team != "P1"]
        neu_list = [s for s in self.actors.values() if getattr(s["char"], "is_neutral", False)]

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
                    hx, hy = cw * xf, (ground_y if nn <= 2 else max(ch * 0.48, min(ch * 0.70, ground_y + (i - (nn - 1) / 2.0) * 28.0)))
                else:
                    hx = cw * (0.50 if nn == 1 else (0.43 + 0.14 * (i / max(1, nn - 1))))
                    hy = max(ch * 0.46, ground_y - ch * 0.10 + (i % 2) * 28.0)
                was_home = abs(st["cur_x"] - st["home_x"]) < 2.0 and abs(st["cur_y"] - st["home_y"]) < 2.0
                st["home_x"], st["home_y"] = hx, hy
                if snap or was_home:
                    st["cur_x"], st["cur_y"], st["ground_y"], st["face_right"] = hx, hy, hy, (hx <= cw * 0.5)

    # ---- 运镜数学与投影 ----
    def cam_transform(self, wx: float, wy: float, cw: int, ch: int, ox: float = 0.0, oy: float = 0.0) -> Tuple[float, float]:
        z = self.cam_zoom
        return (wx - self.cam_x) * z + cw * 0.5 + ox, (wy - self.cam_y) * z + ch * 0.5 + oy

    def compute_desired_camera(
        self, cw: int, ch: int, selection_phase_active: bool, inspect_state: Optional[Dict[str, Any]]
    ) -> Tuple[float, float, float]:
        if inspect_state is not None:
            st = self.actors.get(id(inspect_state["char"]))
            if st is not None:
                tz = 1.44
                target_sx = cw * (0.735 if inspect_state.get("char_side", "right") == "right" else 0.265)
                return float(st["cur_x"]) - (target_sx - cw * 0.5) / tz, float(st["cur_y"]) - (ch * 0.54 - ch * 0.5) / tz, tz

        if self.inspect_returning_cam is not None:
            return self.inspect_returning_cam

        if not self.is_camera_enabled() or self.cam_mode == "idle" or selection_phase_active or self.turn_banner_state is not None:
            return cw * 0.5, ch * 0.5, 1.0

        if self.cam_mode == "hold":
            return self.cam_x, self.cam_y, self.cam_zoom

        if self.cam_mode == "wide":
            z_wide = max(0.75, min(1.05, float(self.cam_desired_zoom or 0.88)))
            if self.cam_targets:
                states = [self.actors[cid] for cid in self.cam_targets if cid in self.actors]
                if states:
                    xs, ys = [float(s["cur_x"]) for s in states], [float(s["cur_y"]) for s in states]
                    return max(cw * 0.30, min(cw * 0.70, (min(xs) + max(xs)) * 0.5)), max(ch * 0.34, min(ch * 0.60, (min(ys) + max(ys)) * 0.5 - ch * 0.12)), z_wide
            return cw * 0.5, ch * 0.5, z_wide

        if self.cam_mode == "follow" and self.cam_targets:
            st = self.actors.get(self.cam_targets[0])
            if st is None:
                return cw * 0.5, ch * 0.5, 1.0
            return max(cw * 0.14, min(cw * 0.86, float(st["cur_x"]))), max(ch * 0.22, min(ch * 0.65, float(st["cur_y"]) - ch * 0.14)), max(1.0, min(1.58, float(self.cam_desired_zoom or 1.38)))

        if self.cam_mode in ("pair", "group") and self.cam_targets:
            states = [self.actors[cid] for cid in self.cam_targets if cid in self.actors]
            if not states:
                return cw * 0.5, ch * 0.5, 1.0
            if len(states) == 1:
                st = states[0]
                return max(cw * 0.14, min(cw * 0.86, float(st["cur_x"]))), max(ch * 0.26, min(ch * 0.65, float(st["cur_y"]) - ch * 0.14)), 1.38
            xs, ys = [float(s["cur_x"]) for s in states], [float(s["cur_y"]) for s in states]
            min_x, max_x, min_y, max_y = min(xs), max(xs), min(ys), max(ys)
            zx = (cw * 0.86) / max(120.0, (max_x - min_x) + cw * 0.28)
            zy = (ch * 0.80) / max(140.0, (max_y - min_y) + ch * 0.44)
            return (min_x + max_x) * 0.5, max(ch * 0.28, min(ch * 0.62, (min_y + max_y) * 0.5 - ch * 0.13)), max(0.84, min(1.46 if len(states) == 2 else 1.34, min(zx, zy)))

        return cw * 0.5, ch * 0.5, 1.0

    def step_camera(self, dt: float, cw: int, ch: int, selection_phase_active: bool, inspect_state: Optional[Dict[str, Any]]) -> None:
        if inspect_state is None and self.active_anim is not None and self.active_anim.get("drives_camera"):
            return
        tx, ty, tz = self.compute_desired_camera(cw, ch, selection_phase_active, inspect_state)
        k = 1.0 - math.exp(-dt * (11.5 if (inspect_state is not None or self.inspect_returning_cam is not None) else 9.0))
        self.cam_x += (tx - self.cam_x) * k
        self.cam_y += (ty - self.cam_y) * k
        self.cam_zoom += (tz - self.cam_zoom) * k
        if self.inspect_returning_cam is not None and abs(self.cam_x - tx) < 0.6 and abs(self.cam_y - ty) < 0.6 and abs(self.cam_zoom - tz) < 0.004:
            self.cam_x, self.cam_y, self.cam_zoom = tx, ty, tz
            self.inspect_returning_cam = None

    # ---- 角色瞬时状态操作 ----
    def set_speech(self, char: Character, text: str) -> None:
        st = self.actors.get(id(char))
        if st is not None:
            st["speech_text"], st["speech_until"] = text.strip(), time.monotonic() + 3.2

    def retire_actor(self, char: Character) -> None:
        st = self.actors.get(id(char))
        if st is not None:
            st["pose"], st["frame_idx"] = "retire", 0

    def unfade_actor(self, char: Character) -> None:
        st = self.actors.get(id(char))
        if st is not None:
            st["opacity"] = 1.0

    def reset_poses_in_place(self) -> None:
        self.clashing_pair = self.focus_actor_ids = None
        for st in self.actors.values():
            st["z_order"], st["frame_idx"], st["opacity"], st["hidden"] = 0, 0, 1.0, False
            st["pose"] = "idle" if st["char"].alive else "retire"

    def on_game_end(self, inspect_active: bool) -> None:
        self.turn_blackout_hold, self.turn_blackout_state = False, None
        self.clashing_pair = self.focus_actor_ids = self.turn_banner_state = None
        if not inspect_active:
            self.reset_camera_idle()
        for st in self.actors.values():
            st["opacity"], st["hidden"] = 1.0, False

    def spawn_damage_popup(
        self, target: Character, dmg: int, source_type: str, heavy: bool = False,
        extra: Optional[Dict[str, Any]] = None, in_turn_end: bool = False,
    ) -> None:
        st = self.actors.get(id(target))
        if st is None:
            return
        now = time.monotonic()
        status_name, status_cat, st_col = resolve_damage_status_info(
            source_type, target=st["char"], extra=extra, has_icon_fn=self.has_status_icon,
        )
        if status_name is not None:
            st["dot_stack_count"] = int(st.get("dot_stack_count", 0)) + 1 if (now - float(st.get("dot_stack_ts", 0.0)) < 0.75) else 0
            st["dot_stack_ts"] = now
            self.fx_list.append({
                "kind": "float_text", "text": f"-{dmg}", "status_name": status_name, "status_category": status_cat,
                "x": st["cur_x"], "y": st["cur_y"] - (138 + st["dot_stack_count"] * 30),
                "elapsed": 0.0, "duration": 1.25 if in_turn_end else 1.0, "color": st_col, "big": in_turn_end,
            })
            if in_turn_end:
                st["shake_amp"], st["pose"] = 11.0, ("dmg" if st["char"].alive else "retire")
                self.fx_list.append({"kind": "clash_spark", "x": st["cur_x"], "y": st["cur_y"] - 74, "elapsed": 0.0, "duration": 0.42, "color": st_col})
        else:
            self.fx_list.append({
                "kind": "float_text", "text": f"{'暴击重创 ' if heavy else ''}-{dmg}",
                "x": st["cur_x"] + (14 if not st["face_right"] else -14), "y": st["cur_y"] - 140,
                "elapsed": 0.0, "duration": 0.95, "color": ACCENT_GOLD if heavy else ACCENT_RED, "big": heavy,
            })

    # ---- 每帧驱动 ----
    def tick(
        self, dt: float, cw: int, ch: int, now: float,
        paused: bool, selection_phase_active: bool, inspect_state: Optional[Dict[str, Any]],
    ) -> None:
        if not paused:
            if (
                inspect_state is None
                and not self.rt.waiting_clash_coin
                and not self.rt.waiting_coin
                and (
                    self.rt.clash_in_progress
                    or (self.active_anim is not None and self.active_anim["kind"] in ("clash_approach", "clash_approach_async", "clash_exchange", "clash_tie"))
                )
            ):
                self.rt.turn_clash_time += dt
            self.step_anim(dt, cw, ch)
            self.step_camera(dt, cw, ch, selection_phase_active, inspect_state)
            self.fx_list = [fx for fx in self.fx_list if not fx.__setitem__("elapsed", fx["elapsed"] + dt) and fx["elapsed"] < fx["duration"]]
            self.shake_amp = 0.0 if self.shake_amp < 0.4 else self.shake_amp * 0.82
            for st in self.actors.values():
                if st["shake_amp"] > 0:
                    st["shake_amp"] = 0.0 if st["shake_amp"] < 0.4 else st["shake_amp"] * 0.84
                if st["speech_text"] and now > st["speech_until"]:
                    st["speech_text"] = ""
        elif inspect_state is not None or self.inspect_returning_cam is not None:
            self.step_camera(dt, cw, ch, selection_phase_active, inspect_state)

    # ---- 动画触发与步进 ----
    def begin_anim(self, data: Dict[str, Any]) -> None:
        kind = data["kind"]
        cw, ch = self.get_canvas_size()

        if kind in ("camera_focus", "focus_fade", "clash_approach", "clash_approach_async", "unopposed_approach", "aoe_approach", "clash_exchange", "skill_anim_seq", "hit_impact"):
            self.turn_blackout_hold = False
            self.turn_blackout_state = None

        if kind == "turn_end_center":
            self.rt.turn_clash_time = 0.0
            self.rt.clash_in_progress = False
            self.clashing_pair = self.focus_actor_ids = None
            self.on_turn_end_clear()
            self.cam_mode, self.cam_targets, self.cam_desired_zoom = "idle", [], 1.0
            faders, fallers = [], []
            for st in self.actors.values():
                st["frame_idx"], st["z_order"], st["hidden"] = 0, 0, False
                st["pose"] = "idle" if st["char"].alive else "retire"
                sop = float(st.get("opacity", 1.0))
                if sop < 0.99:
                    faders.append((st, sop))
                cy, gy = float(st["cur_y"]), float(st.get("ground_y", st["home_y"]))
                if abs(cy - gy) > 1.5:
                    fallers.append((st, cy, gy))
            cam_dist, zoom_diff = math.hypot(self.cam_x - cw * 0.5, self.cam_y - ch * 0.5), abs(self.cam_zoom - 1.0)
            dur = 0.08 if (not faders and not fallers and cam_dist < 4.0 and zoom_diff < 0.02) else 0.40
            self.active_anim = {
                "kind": "turn_end_center", "elapsed": 0.0, "duration": dur, "drives_camera": True,
                "cam_sx": float(self.cam_x), "cam_sy": float(self.cam_y), "cam_sz": float(self.cam_zoom),
                "cam_tx": cw * 0.5, "cam_ty": ch * 0.5, "faders": faders, "fallers": fallers,
            }

        elif kind == "turn_end_dot_hold":
            self.active_anim = {"kind": "turn_end_dot_hold", "elapsed": 0.0, "duration": max(0.25, float(data.get("duration", 0.85)))}

        elif kind == "turn_end_blackout":
            self.turn_blackout_hold = False
            self.turn_blackout_state = {"open_ratio": 1.45}
            self.active_anim = {"kind": "turn_end_blackout", "elapsed": 0.0, "duration": 0.54}

        elif kind == "turn_start_intro":
            t_num = int(data.get("turn_num", 1))
            self.rt.turn_clash_time = 0.0
            self.rt.clash_in_progress = False
            self.clashing_pair = self.focus_actor_ids = None
            self.on_turn_end_clear()
            for st in self.actors.values():
                ch_obj = st["char"]
                st["z_order"], st["frame_idx"], st["opacity"], st["hidden"] = 0, 0, 1.0, False
                st["cur_x"], st["cur_y"], st["ground_y"] = st["home_x"], st["home_y"], st["home_y"]
                st["face_right"] = (st["home_x"] <= cw * 0.5) if getattr(ch_obj, "is_neutral", False) else (ch_obj.team == "P1")
                st["pose"] = "idle" if ch_obj.alive else "retire"

            self.on_turn_start_prepare(t_num, cw, ch)
            self.cam_mode, self.cam_targets, self.cam_desired_zoom = "idle", [], 1.0

            if self.turn_blackout_hold:
                self.turn_blackout_hold = False
                self.turn_blackout_state = {"open_ratio": 0.0}
                self.cam_x, self.cam_y, self.cam_zoom = cw * 0.5, ch * 0.5, 2.15
                self.turn_banner_state = {"turn_num": t_num, "opacity": 0.0}
                self.active_anim = {
                    "kind": "turn_start_intro", "from_blackout": True, "drives_camera": True,
                    "elapsed": 0.0, "reveal_dur": 0.20, "zoom_start": 2.15, "zoom_dur": 0.42,
                    "banner_delay": 0.05, "hold": 0.35, "fade": 0.75, "duration": 1.15,
                }
            else:
                self.turn_blackout_state = None
                self.cam_x, self.cam_y, self.cam_zoom = cw * 0.5, ch * 0.5, 1.0
                self.turn_banner_state = {"turn_num": t_num, "opacity": 1.0}
                self.active_anim = {"kind": "turn_start_intro", "from_blackout": False, "drives_camera": False, "elapsed": 0.0, "hold": 0.35, "fade": 0.80, "duration": 1.15}

        elif kind == "camera_focus":
            act_ch = data.get("actor")
            if act_ch is None or id(act_ch) not in self.actors:
                self.rt.anim_event.set()
                return
            self.cam_mode, self.cam_targets, self.cam_desired_zoom = "follow", [id(act_ch)], float(data.get("zoom", 1.38))
            self.active_anim = {"kind": "camera_focus", "elapsed": 0.0, "duration": float(data.get("duration", 0.28))}

        elif kind == "focus_fade":
            focus_ids = set(data.get("focus_ids") or ())
            self.focus_actor_ids = focus_ids
            faders = [(st, float(st.get("opacity", 1.0)), 1.0 if (not focus_ids or cid in focus_ids) else 0.30)
                      for cid, st in self.actors.items() if abs(st.get("opacity", 1.0) - (1.0 if (not focus_ids or cid in focus_ids) else 0.30)) > 0.02]
            if not faders:
                self.rt.anim_event.set()
                return
            self.active_anim = {"kind": "focus_fade", "elapsed": 0.0, "duration": 0.14, "faders": faders}

        elif kind in ("clash_approach", "clash_approach_async"):
            s1, s2 = self.actors.get(id(data["c1"])), self.actors.get(id(data["c2"]))
            is_async = (kind == "clash_approach_async")
            if not s1 or not s2:
                self.rt.clash_range_event.set()
                self.rt.clash_approach_done_event.set()
                if not is_async:
                    self.rt.anim_event.set()
                return
            self.cam_mode, self.cam_targets = "pair", [id(data["c1"]), id(data["c2"])]
            mid_x, mid_y, gap = (s1["home_x"] + s2["home_x"]) / 2.0, (s1["home_y"] + s2["home_y"]) / 2.0, min(175.0, max(100.0, cw * 0.13))
            lf = s1["home_x"] <= s2["home_x"]
            tx1, tx2 = mid_x - (gap / 2.0 if lf else -gap / 2.0), mid_x + (gap / 2.0 if lf else -gap / 2.0)
            s1["face_right"], s2["face_right"], s1["pose"], s2["pose"], s1["frame_idx"], s2["frame_idx"] = (tx1 <= tx2), (tx2 < tx1), "move", "move", 0, 0
            if abs(s1["cur_x"] - s2["cur_x"]) <= max(240.0, cw * CLASH_ROLL_TRIGGER_DIST_RATIO):
                self.rt.clash_range_event.set()
            spd = self.rt.get_clash_speed_mult()
            self.active_anim = {
                "kind": kind, "elapsed": 0.0, "duration": max(0.14, (0.62 if is_async else 0.42) / spd),
                "is_async": is_async, "movers": [(s1, s1["cur_x"], s1["cur_y"], tx1, mid_y), (s2, s2["cur_x"], s2["cur_y"], tx2, mid_y)],
            }

        elif kind == "unopposed_approach":
            sa, st = self.actors.get(id(data["actor"])), self.actors.get(id(data["target"]))
            if not sa or not st:
                self.rt.anim_event.set()
                return
            self.cam_mode, self.cam_targets = "pair", [id(data["actor"]), id(data["target"])]
            sa["face_right"] = sa["home_x"] <= st["cur_x"]
            tx = st["cur_x"] - (1.0 if sa["face_right"] else -1.0) * min(135.0, cw * 0.11)
            sa["pose"], sa["frame_idx"], sa["z_order"] = "move", 0, 10
            self.active_anim = {"kind": "unopposed_approach", "elapsed": 0.0, "duration": 0.36, "movers": [(sa, sa["cur_x"], sa["cur_y"], tx, st["cur_y"])]}

        elif kind == "aoe_approach":
            sa = self.actors.get(id(data["actor"]))
            if not sa:
                self.rt.anim_event.set()
                return
            self.cam_mode, self.cam_targets, self.cam_desired_zoom = "follow", [id(data["actor"])], 1.36
            tx = sa["home_x"] + (1.0 if sa["face_right"] else -1.0) * min(140.0, cw * 0.11)
            sa["pose"], sa["frame_idx"], sa["z_order"] = "move", 0, 10
            self.active_anim = {"kind": "aoe_approach", "elapsed": 0.0, "duration": 0.34, "movers": [(sa, sa["cur_x"], sa["cur_y"], tx, sa["ground_y"])]}

        elif kind == "clash_exchange":
            s1, s2 = self.actors.get(id(data["c1"])), self.actors.get(id(data["c2"]))
            if not s1 or not s2:
                self.rt.anim_event.set()
                return
            self.cam_mode, self.cam_targets = "pair", [id(data["c1"]), id(data["c2"])]
            spd = self.rt.get_clash_speed_mult()
            st1 = [(pn, fi, max(0.025, sd / spd)) for pn, fi, sd in get_clash_action_steps(self.sprite_mgr, s1["char"], data.get("sk1"))]
            st2 = [(pn, fi, max(0.025, sd / spd)) for pn, fi, sd in get_clash_action_steps(self.sprite_mgr, s2["char"], data.get("sk2"))]
            self.active_anim = {"kind": "clash_exchange", "elapsed": 0.0, "duration": max(0.06, sum(d for _, _, d in st1), sum(d for _, _, d in st2)), "s1": s1, "s2": s2, "steps1": st1, "steps2": st2}

        elif kind == "clash_tie":
            s1, s2 = self.actors.get(id(data["c1"])), self.actors.get(id(data["c2"]))
            if not s1 or not s2:
                self.rt.anim_event.set()
                return
            self.cam_mode, self.cam_targets = "pair", [id(data["c1"]), id(data["c2"])]
            self.fx_list.append({"kind": "clash_spark", "x": (s1["cur_x"] + s2["cur_x"]) / 2.0, "y": (s1["cur_y"] + s2["cur_y"]) / 2.0 - 75.0, "elapsed": 0.0, "duration": 0.28, "color": ACCENT_GOLD})
            self.active_anim = {"kind": "clash_tie", "elapsed": 0.0, "duration": max(0.06, 0.22 / self.rt.get_clash_speed_mult()), "s1": s1, "s2": s2, "x1": s1["cur_x"], "x2": s2["cur_x"]}

        elif kind == "skill_anim_seq":
            sa, st = self.actors.get(id(data["attacker"])), self.actors.get(id(data["target"])) if data.get("target") else None
            steps = list(data.get("steps") or [])
            if not sa or not steps:
                self.rt.anim_event.set()
                return
            self.cam_mode, self.cam_targets, self.cam_desired_zoom = "follow", [id(data["attacker"])], 1.42
            if st is not None and st is not sa:
                sa["face_right"], st["z_order"] = sa["cur_x"] <= st["cur_x"], 5
            sa["z_order"] = 22
            tl, acc = [], 0.0
            for s in steps:
                d = max(0.04, float(s.get("dur", 0.18)))
                tl.append((acc, acc + d, s))
                acc += d
            self.active_anim = {
                "kind": "skill_anim_seq", "elapsed": 0.0, "duration": max(0.05, acc), "sa": sa, "st": st,
                "timeline": tl, "active_idx": -1, "sa_base_x": sa["cur_x"], "sa_base_y": sa["cur_y"],
                "sa_base_ground": float(sa.get("ground_y", sa["cur_y"])),
                "move_sx": sa["cur_x"], "move_sy": sa["cur_y"], "move_tx": sa["cur_x"], "move_ty": sa["cur_y"],
                "smooth_move": False, "lunge_sx": sa["cur_x"], "lunge_tx": sa["cur_x"], "step_s": 0.0, "step_e": 0.1,
                "kb_sx": st["cur_x"] if st else 0.0, "kb_tx": st["cur_x"] if st else 0.0, "kb_active": False, "kb_s": 0.0, "kb_e": 0.1,
            }

        elif kind == "hit_impact":
            st = self.actors.get(id(data["target"]))
            sa = self.actors.get(id(data["attacker"])) if data.get("attacker") else None
            dmg, kb = int(data.get("damage", 0)), float(data.get("knockback", 36.0))
            nearby_kb = float(data.get("nearby_knockback", 0.0))
            nearby_rad = max(320.0, cw * 0.34, float(data.get("nearby_radius", 420.0)))
            pushed_ids, heavy = data.get("pushed_ids"), bool(data.get("heavy", kb >= 80.0))
            if st is None:
                self.rt.anim_event.set()
                return

            hit_cam_mode = str(data.get("hit_cam_mode", "")).lower()
            if hit_cam_mode == "wide":
                self.cam_mode = "wide"
                self.cam_targets = [id(sa["char"]), id(st["char"])] if (sa is not None and sa is not st) else [id(st["char"])]
                self.cam_desired_zoom = float(data.get("hit_cam_zoom", 0.88))
            elif sa is not None and sa is not st:
                self.cam_mode, self.cam_targets = "pair", [id(sa["char"]), id(st["char"])]
            else:
                self.cam_mode, self.cam_targets, self.cam_desired_zoom = "follow", [id(st["char"])], 1.40

            st["pose"], st["frame_idx"], st["shake_amp"] = ("dmg" if st["char"].alive else "retire"), 0, (20.0 if heavy else 14.0)
            self.shake_amp = 12.0 if heavy else 6.0
            sign = 1.0 if (sa and st["cur_x"] >= sa["cur_x"]) or not st["face_right"] else -1.0
            impact_x, impact_y = float(st["cur_x"]), float(st["cur_y"])
            kb_x = max(65.0, min(cw - 65.0, impact_x + sign * kb))
            if isinstance(pushed_ids, set):
                pushed_ids.add(id(st["char"]))

            nearby_movers: List[Tuple[Dict[str, Any], float, float]] = []
            if nearby_kb > 0.0:
                self.fx_list.append({"kind": "shockwave_ring", "x": impact_x, "y": impact_y - 50, "elapsed": 0.0, "duration": 0.42, "color": ACCENT_GOLD if heavy else ACCENT_RED})
                for cid, nst in self.actors.items():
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

            self.spawn_damage_popup(st["char"], dmg, data.get("source_type", "skill"), heavy=heavy)
            self.fx_list.append({"kind": ("heavy_burst" if heavy else "slash_hit"), "x": impact_x, "y": impact_y - 72, "elapsed": 0.0, "duration": (0.36 if heavy else 0.28), "color": (ACCENT_GOLD if heavy else ACCENT_RED)})
            self.active_anim = {
                "kind": "hit_impact", "elapsed": 0.0, "duration": (0.44 if (heavy or nearby_movers) else 0.28),
                "st": st, "sx": impact_x, "tx": kb_x, "nearby_movers": nearby_movers,
            }
        else:
            self.rt.anim_event.set()

    def step_anim(self, dt: float, cw: int, ch: int) -> None:
        anim = self.active_anim
        if anim is None:
            return
        anim["elapsed"] += dt
        t, dur, kind = anim["elapsed"], max(0.01, anim["duration"]), anim["kind"]

        if kind == "turn_end_center":
            k = ease_out_cubic(t / dur)
            for st, sop in anim["faders"]:
                st["opacity"] = sop + (1.0 - sop) * k
            for st, sy, gy in anim["fallers"]:
                st["cur_y"] = sy + (gy - sy) * k
            self.cam_x = anim["cam_sx"] + (anim["cam_tx"] - anim["cam_sx"]) * k
            self.cam_y = anim["cam_sy"] + (anim["cam_ty"] - anim["cam_sy"]) * k
            self.cam_zoom = anim["cam_sz"] + (1.0 - anim["cam_sz"]) * k
            if t >= dur:
                self.cam_x, self.cam_y, self.cam_zoom = anim["cam_tx"], anim["cam_ty"], 1.0
                for st, _ in anim["faders"]:
                    st["opacity"] = 1.0
                for st, _, gy in anim["fallers"]:
                    st["cur_y"] = gy
                self.active_anim = None
                self.rt.anim_event.set()

        elif kind == "turn_end_dot_hold":
            if t >= dur:
                for st in self.actors.values():
                    st["pose"] = "idle" if st["char"].alive else "retire"
                self.active_anim = None
                self.rt.anim_event.set()

        elif kind == "turn_end_blackout":
            p = min(1.0, t / dur)
            self.turn_blackout_state = {"open_ratio": max(0.0, 1.45 * (1.0 - (1.0 - (1.0 - p) ** 3.2)))}
            if t >= dur:
                self.turn_blackout_state, self.turn_blackout_hold, self.active_anim = None, True, None
                self.rt.anim_event.set()

        elif kind == "turn_start_intro":
            if anim.get("from_blackout"):
                rev_dur, z_dur, b_delay, hold, fade = anim["reveal_dur"], anim["zoom_dur"], anim["banner_delay"], anim["hold"], anim["fade"]
                self.turn_blackout_state = {"open_ratio": 1.48 * ease_out_cubic(t / rev_dur)} if t < rev_dur else None
                zp = ease_out_cubic(min(1.0, t / max(0.01, z_dur)))
                self.cam_x, self.cam_y, self.cam_zoom = cw * 0.5, ch * 0.5, anim["zoom_start"] + (1.0 - anim["zoom_start"]) * zp
                if self.turn_banner_state is not None:
                    bt = t - b_delay
                    op = 0.0 if bt <= 0 else (bt / 0.10 if bt <= 0.10 else (1.0 if bt <= 0.10 + hold else max(0.0, 1.0 - (bt - 0.10 - hold) / max(0.01, fade))))
                    self.turn_banner_state["opacity"] = op
            else:
                hold, fade = anim["hold"], anim["fade"]
                if self.turn_banner_state is not None:
                    self.turn_banner_state["opacity"] = 1.0 if t <= hold else max(0.0, 1.0 - (t - hold) / max(0.01, fade))

            if t >= dur:
                self.cam_x, self.cam_y, self.cam_zoom = cw * 0.5, ch * 0.5, 1.0
                self.turn_blackout_state, self.turn_blackout_hold = None, False
                self.turn_banner_state = None
                self.on_turn_banner_done()
                self.active_anim = None
                self.rt.anim_event.set()

        elif kind == "camera_focus":
            if t >= dur:
                self.active_anim = None
                self.rt.anim_event.set()

        elif kind == "focus_fade":
            p = min(1.0, t / dur)
            for st, s_op, t_op in anim["faders"]:
                cur = s_op + (t_op - s_op) * p
                st["opacity"] = t_op if (abs(cur - t_op) < 0.08 or t >= dur) else (0.30 if cur < 0.50 else (0.65 if cur < 0.85 else 1.0))
            if t >= dur:
                for st, _, t_op in anim["faders"]:
                    st["opacity"] = t_op
                self.active_anim = None
                self.rt.anim_event.set()

        elif kind in ("clash_approach", "clash_approach_async", "unopposed_approach", "aoe_approach"):
            p = min(1.0, t / dur)
            k = (0.35 * p + 0.65 * ease_out_cubic(p)) if kind == "clash_approach_async" else ease_out_cubic(p)
            for st, sx, sy, tx, ty in anim["movers"]:
                st["cur_x"], st["cur_y"] = sx + (tx - sx) * k, sy + (ty - sy) * k
                st["ground_y"] = st["cur_y"]
            if kind == "clash_approach_async" and len(anim["movers"]) == 2:
                if abs(anim["movers"][0][0]["cur_x"] - anim["movers"][1][0]["cur_x"]) <= max(240.0, cw * CLASH_ROLL_TRIGGER_DIST_RATIO):
                    self.rt.clash_range_event.set()
            if t >= dur:
                for st, _, _, tx, ty in anim["movers"]:
                    st["cur_x"], st["cur_y"], st["ground_y"], st["frame_idx"] = tx, ty, ty, 0
                    st["pose"] = "retire" if not st["char"].alive else ("clash" if kind in ("clash_approach", "clash_approach_async") else "idle")
                if kind in ("clash_approach", "clash_approach_async") and len(anim["movers"]) == 2:
                    self.clashing_pair = (anim["movers"][0][0], anim["movers"][1][0])
                self.active_anim = None
                if kind == "clash_approach_async":
                    self.rt.clash_range_event.set()
                    self.rt.clash_approach_done_event.set()
                else:
                    self.rt.anim_event.set()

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
                self.active_anim = None
                self.rt.anim_event.set()

        elif kind == "clash_tie":
            rec = math.sin(min(1.0, t / dur) * math.pi) * 24.0
            s1, s2, d1 = anim["s1"], anim["s2"], (-1.0 if anim["x1"] <= anim["x2"] else 1.0)
            s1["cur_x"], s2["cur_x"] = anim["x1"] + d1 * rec, anim["x2"] - d1 * rec
            if t >= dur:
                s1["cur_x"], s2["cur_x"] = anim["x1"], anim["x2"]
                self.active_anim = None
                self.rt.anim_event.set()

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
                    self.cam_mode = "hold"
                elif cam_req == "target" and st is not None:
                    self.cam_mode, self.cam_targets = "follow", [id(st["char"])]
                    if s_info.get("cam_zoom") is not None:
                        self.cam_desired_zoom = float(s_info["cam_zoom"])
                elif cam_req == "actor":
                    self.cam_mode, self.cam_targets = "follow", [id(sa["char"])]
                    if s_info.get("cam_zoom") is not None:
                        self.cam_desired_zoom = float(s_info["cam_zoom"])
                elif cam_req == "pair" and st is not None:
                    self.cam_mode, self.cam_targets = "pair", [id(sa["char"]), id(st["char"])]
                elif cam_req == "wide":
                    self.cam_mode = "wide"
                    self.cam_targets = [id(sa["char"]), id(st["char"])] if st is not None else [id(sa["char"])]
                    if s_info.get("cam_zoom") is not None:
                        self.cam_desired_zoom = float(s_info["cam_zoom"])

                pos, y_off = s_info.get("pos", "self"), float(s_info.get("y_offset", 0.0))
                prev_x, prev_y = float(sa["cur_x"]), float(sa["cur_y"])
                tgt_x, tgt_y, ground_plane = anim["sa_base_x"], anim["sa_base_y"], anim["sa_base_ground"]
                if pos == "home":
                    tgt_x, tgt_y, ground_plane = sa["home_x"], sa["home_y"], sa["home_y"]
                elif pos == "self_air":
                    tgt_x, ground_plane = anim["sa_base_x"], anim["sa_base_ground"]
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
                anim["move_sx"], anim["move_sy"], anim["move_tx"], anim["move_ty"] = prev_x, prev_y, tgt_x, tgt_y
                sa["ground_y"] = ground_plane
                if not is_smooth:
                    if not sa["hidden"] and pos in ("mid", "mid_top", "enemy", "target"):
                        self.fx_list.append({"kind": "dash_line", "x0": prev_x, "y0": prev_y - 50, "x1": tgt_x, "y1": tgt_y - 50, "elapsed": 0.0, "duration": 0.28, "color": (ACCENT_RED if s_info.get("fx") == "burst" else ACCENT_GOLD)})
                    sa["cur_x"], sa["cur_y"] = tgt_x, tgt_y

                anim["lunge_sx"], anim["lunge_tx"] = tgt_x, tgt_x + sign * float(s_info.get("lunge", 0.0))
                anim["step_s"], anim["step_e"] = s_start, s_end
                kb_dist = float(s_info.get("knockback", 0.0))
                if kb_dist > 0 and st is not None and st is not sa:
                    st["pose"], st["frame_idx"], st["shake_amp"], self.shake_amp = "dmg", 0, 16.0, 8.0
                    anim["kb_sx"], anim["kb_tx"] = st["cur_x"], max(75.0, min(cw - 75.0, st["cur_x"] + sign * kb_dist))
                    anim["kb_s"], anim["kb_e"], anim["kb_active"] = s_start, s_end, True
                else:
                    anim["kb_active"] = False

                fx_name = s_info.get("fx")
                if fx_name and fx_name not in ("charge", "charge_strong"):
                    fxt = st if (st is not None and st is not sa) else sa
                    if fx_name == "spark" and st is not None:
                        fx_x, fx_y, fxk, fxc = (sa["cur_x"] + st["cur_x"]) / 2.0, st["cur_y"] - 70, "clash_spark", ACCENT_GOLD
                    elif fx_name == "burst":
                        fx_x, fx_y, fxk, fxc = fxt["cur_x"], fxt["cur_y"] - 72, "heavy_burst", ACCENT_RED
                    else:
                        fx_x, fx_y, fxk, fxc = fxt["cur_x"], fxt["cur_y"] - 72, "slash_hit", ACCENT_GOLD
                    self.fx_list.append({"kind": fxk, "x": fx_x, "y": fx_y, "elapsed": 0.0, "duration": 0.30, "color": fxc})

            sub_p = ease_out_cubic((t - anim["step_s"]) / max(0.01, anim["step_e"] - anim["step_s"]))
            if anim.get("smooth_move"):
                sa["cur_x"] = anim["move_sx"] + (anim["move_tx"] - anim["move_sx"]) * sub_p
                sa["cur_y"] = anim["move_sy"] + (anim["move_ty"] - anim["move_sy"]) * sub_p
            elif abs(anim["lunge_tx"] - anim["lunge_sx"]) > 0.1:
                sa["cur_x"] = anim["lunge_sx"] + (anim["lunge_tx"] - anim["lunge_sx"]) * sub_p
            if anim["kb_active"] and st is not None:
                kb_p = ease_out_cubic((t - anim["kb_s"]) / max(0.01, anim["kb_e"] - anim["kb_s"]))
                st["cur_x"] = anim["kb_sx"] + (anim["kb_tx"] - anim["kb_sx"]) * kb_p
            if t >= dur:
                sa["hidden"] = False
                if anim.get("smooth_move"):
                    sa["cur_x"], sa["cur_y"] = anim["move_tx"], anim["move_ty"]
                if anim["kb_active"] and st is not None:
                    st["cur_x"] = anim["kb_tx"]
                self.active_anim = None
                self.rt.anim_event.set()

        elif kind == "hit_impact":
            k, st = ease_out_cubic(t / dur), anim["st"]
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
                self.active_anim = None
                self.rt.anim_event.set()
