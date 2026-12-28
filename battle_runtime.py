from __future__ import annotations

import builtins
import inspect
import queue
import re
import sys
import threading
import time
import traceback
from pathlib import Path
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


class BattleAborted(Exception):
    """用户中止战斗或关闭窗口"""


PIL_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")
TK_EXTS = (".png", ".gif", ".ppm", ".pgm")

# 拼点双方移动时开始同时掷硬币的触发距离（占舞台宽度的比例）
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


def safe_resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except Exception:
        return path


def find_portrait_path(
    root_dir: Path,
    char_dir: Path,
    portrait_dir: Path,
    char: Optional[Character],
    source_file: Optional[Path] = None,
    has_pil: bool = True,
    warned_paths: Optional[set[str]] = None,
) -> Optional[Path]:
    search_dirs = [
        portrait_dir, root_dir / "assets" / "portraits",
        root_dir / "sprites", root_dir / "assets" / "sprites",
        root_dir / "assets", char_dir, root_dir,
    ]
    if source_file is not None:
        search_dirs.insert(0, source_file.parent)
    uniq_dirs, seen_dirs = [], set()
    for d in search_dirs:
        rd = safe_resolve(d)
        if rd not in seen_dirs and d.exists() and d.is_dir():
            seen_dirs.add(rd)
            uniq_dirs.append(d)

    candidates: List[Path] = []
    supported = PIL_EXTS if has_pil else TK_EXTS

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
                return safe_resolve(c)
            if not has_pil and ext in PIL_EXTS:
                key = str(safe_resolve(c))
                if warned_paths is not None and key not in warned_paths:
                    warned_paths.add(key)
                    print(f"[提示] 检测到立绘 {c.name}，安装 pillow 后可显示此格式: pip install pillow", file=sys.__stderr__)
    return None


def format_skill_target_type(skill: Skill) -> str:
    mapping = {
        "single_enemy": "单体目标", "all_enemies": "全体敌方", "self": "自身",
        "single_ally": "单体友方", "other_ally": "其他友方", "single_any": "任意单体",
        "all_allies": "全体友方", "all_other_allies": "其他友方全体", "aoe": "范围群攻",
    }
    if skill.clash_aoe:
        return "无差别拼点群攻" if skill.indiscriminate else "拼点群攻（全体敌人）"
    return "无差别群攻" if (skill.indiscriminate or skill.target_type == "all_others") else mapping.get(skill.target_type, skill.target_type)


def get_skill_desc(skill: Skill) -> str:
    if hasattr(skill, "get_description"):
        return skill.get_description()
    return (getattr(skill, "description", "") or "").strip() or (inspect.getdoc(type(skill)) or "暂无技能介绍。").strip()


def get_passive_desc(passive: Any) -> str:
    if hasattr(passive, "get_description"):
        return passive.get_description()
    return (getattr(passive, "description", "") or "").strip() or (inspect.getdoc(type(passive)) or "暂无被动介绍。").strip()


def get_char_skill_catalog(char: Character) -> List[Dict[str, Any]]:
    if hasattr(char, "get_skill_catalog"):
        return char.get_skill_catalog()
    return [{"skill": p, "source": "template", "template_count": cnt, "hand_count": 0} for p, cnt in getattr(char, "skill_template", [])]


def get_inspect_skills(char: Character) -> List[Dict[str, Any]]:
    entries = list(get_char_skill_catalog(char))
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


def format_skill_coin_bonus(skill: Skill) -> str:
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


def format_coins_meta_bonus(coins_meta: List[Dict[str, Any]]) -> str:
    if not coins_meta:
        return "+0"
    vals = [int(c["value"]) for c in coins_meta]
    uniq = list(dict.fromkeys(vals))
    if len(uniq) == 1:
        return f"{uniq[0]:+d}"
    if len(uniq) <= 2:
        return "/".join(f"{v:+d}" for v in uniq)
    return f"{min(vals):+d}~{max(vals):+d}"


def get_status_desc(status: StatusEffect) -> str:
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


def resolve_damage_status_info(
    source_type: str,
    target: Optional[Character] = None,
    extra: Optional[Dict[str, Any]] = None,
    has_icon_fn: Optional[Callable[[str], bool]] = None,
) -> Tuple[Optional[str], str, str]:
    if isinstance(extra, dict) and extra.get("status_name"):
        return str(extra["status_name"]), str(extra.get("status_category", "debuff")), "#E8BA5A"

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
            st_obj = target.get_status(cand) if target is not None else None
            return cand, (st_obj.category if st_obj is not None else "debuff"), "#E8BA5A"

    if st_l and st_l not in ("skill", "aoe", "unbreakable", "pursuit", "bonus", "additional", "extra", "追加伤害"):
        st_obj = target.get_status(st_l) if target is not None else None
        if st_obj is not None or (has_icon_fn is not None and has_icon_fn(st_l)):
            return st_l, (st_obj.category if st_obj is not None else "debuff"), "#E8BA5A"

    return None, "neutral", "#E05A67"


def compute_preview_links(eng: Optional[CombatEngine], cur_sels: List[Action]) -> Tuple[List[Tuple[Action, Action]], List[Action]]:
    planned = [a for a in cur_sels if not a.cancelled and a.skill is not None]
    used_ids: set[int] = set()
    clashes: List[Tuple[Action, Action]] = []
    id_map = {id(a): a for a in planned}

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


def get_clash_action_steps(sprite_mgr: SpriteManager, char: Character, skill: Optional[Skill]) -> List[Tuple[str, int, float]]:
    n = sprite_mgr.get_pose_frame_count(char, "clash_action")
    if n > 0:
        return [*[("clash_action", i, 0.11) for i in range(n)], ("clash", 0, 0.08)]
    if sprite_mgr.has_pose(char, "clash"):
        return [("clash", 0, 0.10), ("windup", 0, 0.14), ("clash", 0, 0.10)]
    return [("idle", 0, 0.22)]


def resolve_skill_anim_plan(sprite_mgr: SpriteManager, actor: Character, skill: Optional[Skill]) -> Dict[str, Any]:
    extra = dict(getattr(skill, "extra_data", None) or {}) if skill else {}
    cfg = sprite_mgr.get_skill_config(actor, skill)
    skip_approach = bool(extra.get("skip_approach", cfg.get("skip_approach", False)))
    hit_knockback = float(extra.get("hit_knockback", cfg.get("hit_knockback", 36.0)))
    nearby_knockback = float(extra.get("nearby_knockback", cfg.get("nearby_knockback", 0.0)))
    nearby_radius = float(extra.get("nearby_radius", cfg.get("nearby_radius", 420.0)))
    hit_cam_mode = str(extra.get("hit_cam_mode", cfg.get("hit_cam_mode", ""))).lower()
    hit_cam_zoom = float(extra.get("hit_cam_zoom", cfg.get("hit_cam_zoom", 0.88)))
    heavy_hit = bool(extra.get("heavy_hit", cfg.get("heavy_hit", hit_knockback >= 80.0)))
    custom_dir = extra.get("anim_dir") or extra.get("anim_frames") or cfg.get("frames")

    skill_pose, skill_files = sprite_mgr.resolve_skill_frames(actor, skill, custom_name=custom_dir)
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
                if hasattr(sprite_mgr, "resolve_skill_pose_or_fallback") and "frame" not in item:
                    p_name, f_idx = sprite_mgr.resolve_skill_pose_or_fallback(
                        actor, skill, req_p, fallback=fb_p, custom_name=custom_dir
                    )
                else:
                    p_name = req_p if (sprite_mgr.has_pose(actor, req_p) or not sprite_mgr.has_pose(actor, fb_p)) else fb_p
                    f_idx = sprite_mgr.find_frame_index(actor, p_name, item.get("frame", 0))
            elif skill_pose is not None and not is_hidden:
                p_name = skill_pose
                f_idx = sprite_mgr.find_frame_index(actor, p_name, item.get("frame", idx))
            else:
                p_name = "windup" if idx == 0 else "attack"
                if not sprite_mgr.has_pose(actor, p_name):
                    p_name = "attack" if sprite_mgr.has_pose(actor, "attack") else "idle"
                f_idx = 0
            raw_fx = str(item.get("fx", "")).lower()
            fx_clean = "" if raw_fx in ("charge", "charge_strong") else raw_fx
            norm_steps.append({
                "pose": p_name, "frame_idx": f_idx, "pos": str(item.get("pos", "self")).lower(),
                "y_offset": float(item.get("y_offset", 0.0)), "hidden": is_hidden,
                "smooth": bool(item.get("smooth", item.get("pos") == "self_air")),
                "dur": max(0.04, float(item.get("dur", default_dur))), "knockback": float(item.get("knockback", 0.0)),
                "fx": fx_clean, "lunge": float(item.get("lunge", 0.0)),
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
    if sprite_mgr.has_pose(actor, "windup"):
        opt_a.append({"pose": "windup", "frame_idx": 0, "pos": "self", "y_offset": 0.0, "hidden": False, "smooth": False, "dur": 0.26, "knockback": 0.0, "fx": "", "lunge": 0.0, "cam": "", "cam_zoom": None})
    atk_cnt = sprite_mgr.get_pose_frame_count(actor, "attack")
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
    """引擎掷骰钩子实现（支持拼点双人捕获与单方面攻击头顶抛币）"""

    def __init__(self, rt: "BattleController", auto_delay: float = 0.16):
        self.rt = rt
        self.auto_delay = auto_delay

    def on_roll_begin(self, engine: CombatEngine, actor: Character, skill: Skill, base_power: int, total_coins: int) -> None:
        self.rt.check_abort()
        self.rt.wait_if_paused()

        act_id = self.rt.clash_last_captured_action_id
        captured_meta = self.rt.clash_captured_coins_meta.pop(act_id, None) if act_id is not None else None
        if captured_meta is not None and len(captured_meta) == total_coins:
            coins_meta = captured_meta
        else:
            coins_meta = [
                {"value": int(c.value), "probability": float(c.probability), "unbreakable": bool(c.unbreakable or skill.unbreakable)}
                for c in getattr(skill, "coins", [])
            ]

        if self.rt.clash_capture_active:
            self.rt.clash_active_capture = {
                "actor": actor, "skill": skill, "base_power": int(base_power),
                "total_coins": int(total_coins), "coins_meta": coins_meta,
                "results": [], "final_total": int(base_power),
            }
            return

        self.rt.post_event("solo_hud_begin", {
            "actor": actor, "skill": skill, "base_power": int(base_power),
            "total_coins": int(total_coins), "coins_meta": coins_meta,
        })
        mode_str = "开启" if engine.auto_roll else "关闭"
        if total_coins == 0:
            engine.log(f"  [投掷] {actor.name} [{skill.name}] (基础值: {base_power}, 无变动值)")
        else:
            engine.log(f"  [投掷] {actor.name} [{skill.name}] (基础值: {base_power}, 共 {total_coins} 枚变动值 | 自动投掷: {mode_str})")

    def before_coin_reveal(self, engine: CombatEngine, actor: Character, skill: Skill, coin_idx: int, total_coins: int, coin: Coin) -> None:
        self.rt.check_abort()
        self.rt.wait_if_paused()
        if self.rt.clash_capture_active:
            return
        if engine.auto_roll:
            try:
                delay = max(0.06, float(self.rt.get_delay()))
            except Exception:
                delay = max(0.06, self.auto_delay)
            end_t = time.monotonic() + delay
            while time.monotonic() < end_t:
                self.rt.check_abort()
                self.rt.wait_if_paused()
                if not engine.auto_roll:
                    break
                time.sleep(0.025)
        if not engine.auto_roll:
            self.rt.wait_for_coin({
                "actor": actor.name, "skill": skill.name, "coin_idx": coin_idx,
                "total_coins": total_coins, "value": coin.value, "probability": coin.probability,
            })

    def after_coin_reveal(self, engine: CombatEngine, actor: Character, skill: Skill, coin_idx: int,
                          total_coins: int, coin: Coin, triggered: bool, added_val: int, running_total: int) -> None:
        self.rt.check_abort()
        self.rt.wait_if_paused()
        if self.rt.clash_capture_active and self.rt.clash_active_capture is not None:
            self.rt.clash_active_capture["results"].append({
                "coin_idx": int(coin_idx), "triggered": bool(triggered),
                "added_val": int(added_val), "running_total": int(running_total),
            })
            return

        self.rt.post_event("solo_hud_step", {
            "actor": actor, "coin_idx": int(coin_idx), "triggered": bool(triggered),
            "added_val": int(added_val), "running_total": int(running_total),
        })
        face = f"正面 ({added_val:+d})" if triggered else "反面 (+0)"
        engine.log(f"    硬币 {coin_idx}/{total_coins}: [{face}] -> 当前点数: {running_total}")

    def on_roll_end(self, engine: CombatEngine, actor: Character, skill: Skill, final_total: int) -> None:
        self.rt.check_abort()
        self.rt.wait_if_paused()
        if self.rt.clash_capture_active and self.rt.clash_active_capture is not None:
            self.rt.clash_active_capture["final_total"] = int(final_total)
            self.rt.clash_captured_rolls.append(self.rt.clash_active_capture)
            self.rt.clash_active_capture = None
            return

        if getattr(skill, "coins", None) and (self.rt.solo_hud_actor_id == id(actor) or not engine.auto_roll):
            end_t = time.monotonic() + 0.42
            while time.monotonic() < end_t:
                self.rt.check_abort()
                self.rt.wait_if_paused()
                time.sleep(0.025)

        self.rt.post_event("solo_hud_finalize", {"actor": actor, "final_total": int(final_total)})
        engine.log(f"  [投掷结果] {actor.name} [{skill.name}] 最终点数: {final_total}")
        if engine.auto_roll:
            end_t = time.monotonic() + 0.06
            while time.monotonic() < end_t:
                self.rt.check_abort()
                self.rt.wait_if_paused()
                time.sleep(0.02)


class BattleController:
    """战斗后端运行时：管理 CombatEngine、工作线程、事件订阅、同步信号与角色元数据"""

    def __init__(
        self,
        root_dir: Path,
        char_dir: Path,
        bgm_dir: Path,
        portrait_dir: Path,
        sprite_mgr: SpriteManager,
        get_delay: Callable[[], float],
        is_camera_enabled: Callable[[], bool],
        has_pil: bool = True,
    ):
        self.root_dir = root_dir
        self.char_dir = char_dir
        self.bgm_dir = bgm_dir
        self.portrait_dir = portrait_dir
        self.sprite_mgr = sprite_mgr
        self.get_delay = get_delay
        self.is_camera_enabled = is_camera_enabled
        self.has_pil = has_pil

        self._char_meta_cache: Dict[Path, Tuple[float, Dict[str, Any]]] = {}
        self.warned_no_pil_paths: set[str] = set()

        self.engine: Optional[CombatEngine] = None
        self.battle_thread: Optional[threading.Thread] = None
        self._worker_ident: Optional[int] = None
        self.ui_queue: queue.Queue[Tuple[str, Any]] = queue.Queue()

        self.abort_flag = False
        self.battle_finished = False
        self.paused = False

        self.pause_event = threading.Event()
        self.pause_event.set()
        self.inspect_pause_event = threading.Event()
        self.inspect_pause_event.set()

        self.action_event = threading.Event()
        self.action_result: Optional[Action] = None
        self.clash_start_event = threading.Event()
        self.coin_event = threading.Event()
        self.waiting_coin = False
        self.waiting_clash_coin = False
        self.waiting_clash_start = False
        self.input_event = threading.Event()
        self.input_result = "0"
        self.recent_stdout_lines: List[str] = []

        self.undo_requested = False
        self.undo_target_action: Optional[Action] = None
        self.delegate_to_ai_requested = False
        self.auto_open_skills_on_next_request = False

        self.anim_event = threading.Event()
        self.anim_event.set()
        self.clash_range_event = threading.Event()
        self.clash_range_event.set()
        self.clash_approach_done_event = threading.Event()
        self.clash_approach_done_event.set()

        self.clash_capture_active = False
        self.clash_last_captured_action_id: Optional[int] = None
        self.clash_captured_coins_meta: Dict[int, List[Dict[str, Any]]] = {}
        self.clash_active_capture: Optional[Dict[str, Any]] = None
        self.clash_captured_rolls: List[Dict[str, Any]] = []
        self.solo_hud_actor_id: Optional[int] = None
        self.pending_offensive_action_id: Optional[int] = None
        self.last_explicit_speech: Tuple[int, str, float] = (0, "", 0.0)

        self.turn_clash_time: float = 0.0
        self.clash_in_progress: bool = False
        self.in_turn_end_phase: bool = False
        self.turn_end_dot_hits: int = 0
        self.post_turn_end_pursuit_pending: bool = False

    def post_event(self, kind: str, payload: Any) -> None:
        self.ui_queue.put((kind, payload))

    def check_abort(self) -> None:
        if self.abort_flag:
            raise BattleAborted()

    def wait_if_paused(self) -> None:
        self.check_abort()
        if not self.pause_event.is_set():
            self.pause_event.wait()
            self.check_abort()
        if not self.inspect_pause_event.is_set():
            self.inspect_pause_event.wait()
            self.check_abort()

    def get_clash_speed_mult(self) -> float:
        return max(1.0, min(3.5, 1.0 + self.turn_clash_time * 0.22))

    def resolve_character_meta(self, path: Path, force_reload: bool = False) -> Dict[str, Any]:
        resolved = safe_resolve(path)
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
                "portrait_path": find_portrait_path(
                    self.root_dir, self.char_dir, self.portrait_dir, char,
                    source_file=resolved, has_pil=self.has_pil, warned_paths=self.warned_no_pil_paths,
                ),
            }
            self._char_meta_cache[resolved] = (mtime, meta)
            return meta
        except Exception:
            return {"ok": False, "name": path.name, "max_hp": 0, "char_id": "", "action_slots": 1, "is_neutral": False, "portrait_path": None}

    def build_roster(self, p1_paths: List[Path], p2_paths: List[Path], neutral_paths: List[Path]) -> List[Character]:
        roster: List[Character] = []
        name_counts: Dict[str, int] = {}
        for team, paths, is_neu in (("P1", p1_paths, False), ("P2", p2_paths, False), ("中立", neutral_paths, True)):
            for idx, path in enumerate(paths, start=1):
                char = load_character_from_file(path, team=team, search_dir=self.char_dir, **({"is_neutral": True} if is_neu else {}))
                tag = "中立" if getattr(char, "is_neutral", False) else char.team
                char.char_id = f"{char.char_id}_{tag}_{idx}"
                char.custom_state["_source_path"] = str(safe_resolve(path))
                char.custom_state["_orig_name"] = char.name
                name_counts[char.name] = name_counts.get(char.name, 0) + 1
                roster.append(char)

        seen_cnt: Dict[str, int] = {}
        for c in roster:
            if name_counts[c.name] > 1:
                seen_cnt[c.name] = seen_cnt.get(c.name, 0) + 1
                tag = "中立" if getattr(c, "is_neutral", False) else c.team
                c.name = f"{c.name}#{seen_cnt[c.name]}({tag})"
        return roster

    def apply_engine_mode(self, mode: str, engine: Optional[CombatEngine] = None) -> None:
        eng = engine or self.engine
        if eng is None:
            return
        if mode == "1":
            eng.manual_selector = self._gui_manual_selector
        elif mode == "2":
            eng.manual_selector = lambda e, ch, slot, prev: (
                self._gui_manual_selector(e, ch, slot, prev)
                if (not getattr(ch, "is_neutral", False) and ch.team == "P1")
                else e._default_ai_select(ch, slot, prev)
            )
        else:
            eng.manual_selector = None

    def start_battle(self, roster: List[Character], mode: str, auto_roll: bool, enable_bgm: bool) -> CombatEngine:
        self.abort_flag = self.battle_finished = self.paused = False
        self.pause_event.set()
        self.inspect_pause_event.set()
        self.waiting_coin = self.waiting_clash_coin = self.waiting_clash_start = False
        self.undo_requested = self.delegate_to_ai_requested = self.auto_open_skills_on_next_request = False
        self.undo_target_action = self.action_result = None

        self.anim_event.set()
        self.clash_range_event.set()
        self.clash_approach_done_event.set()
        self.clash_capture_active = False
        self.clash_last_captured_action_id = None
        self.clash_captured_coins_meta.clear()
        self.clash_active_capture = None
        self.clash_captured_rolls.clear()
        self.solo_hud_actor_id = self.pending_offensive_action_id = None
        self.turn_clash_time = 0.0
        self.clash_in_progress = False
        self.in_turn_end_phase = self.post_turn_end_pursuit_pending = False
        self.turn_end_dot_hits = 0
        self.recent_stdout_lines.clear()
        while not self.ui_queue.empty():
            try:
                self.ui_queue.get_nowait()
            except queue.Empty:
                break

        for c in roster:
            src_str = c.custom_state.get("_source_path")
            src_p = Path(src_str) if src_str else None
            fb = find_portrait_path(
                self.root_dir, self.char_dir, self.portrait_dir, c,
                source_file=src_p, has_pil=self.has_pil, warned_paths=self.warned_no_pil_paths,
            )
            self.sprite_mgr.register_character(c, source_file=src_p, fallback_portrait=fb)

        roll_handler = GUIRollHandler(self, auto_delay=self.get_delay())
        kwargs: Dict[str, Any] = {
            "characters": roster, "auto_roll": bool(auto_roll),
            "roll_handler": roll_handler, "logger": self._emit_worker_log,
            "show_turn_board": False, "bgm_dir": self.bgm_dir,
            "confirm_selections_handler": self._gui_confirm_selections,
        }
        if not enable_bgm and NullAudioBackend is not None:
            kwargs["audio_backend"] = NullAudioBackend()
        sig = inspect.signature(CombatEngine.__init__)
        engine = CombatEngine(**{k: v for k, v in kwargs.items() if k in sig.parameters})
        self.apply_engine_mode(mode, engine=engine)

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
        n_p1 = sum(1 for c in roster if not c.is_neutral and c.team == "P1")
        n_p2 = sum(1 for c in roster if not c.is_neutral and c.team != "P1")
        n_neu = sum(1 for c in roster if c.is_neutral)

        def _worker() -> None:
            self._worker_ident = threading.get_ident()
            orig_out, orig_in = sys.stdout, builtins.input
            interceptor = _ScopedStdout(orig_out, lambda: self._worker_ident, self._emit_worker_log, self.recent_stdout_lines)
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
                if self.abort_flag:
                    self.stop_bgm()

        self.battle_thread = threading.Thread(target=_worker, daemon=True)
        self.battle_thread.start()
        return engine

    def _trigger_anim_sync(self, kind: str, payload: Dict[str, Any]) -> None:
        self.check_abort()
        self.wait_if_paused()
        self.anim_event.clear()
        self.post_event("arena_anim", {"kind": kind, **payload})
        while not self.anim_event.wait(timeout=0.04):
            self.check_abort()

    def _focus_actors_sync(self, active_chars: List[Optional[Character]]) -> None:
        self._trigger_anim_sync("focus_fade", {"focus_ids": {id(c) for c in active_chars if c is not None}})

    def _focus_camera_actor_sync(self, actor: Optional[Character], zoom: float = 1.38) -> None:
        if actor is None or not self.is_camera_enabled():
            return
        self._trigger_anim_sync("camera_focus", {"actor": actor, "zoom": zoom, "duration": 0.28})

    def _trigger_skill_attack_anim(self, act: Action, target: Optional[Character]) -> None:
        plan = resolve_skill_anim_plan(self.sprite_mgr, act.actor, act.skill)
        act.extra["_anim_windup_done"] = True
        act.extra["_anim_hit_knockback"] = plan["hit_knockback"]
        act.extra["_anim_nearby_knockback"] = plan["nearby_knockback"]
        act.extra["_anim_nearby_radius"] = plan["nearby_radius"]
        act.extra["_anim_hit_cam_mode"] = plan["hit_cam_mode"]
        act.extra["_anim_hit_cam_zoom"] = plan["hit_cam_zoom"]
        act.extra["_anim_heavy_hit"] = plan["heavy_hit"]
        self._trigger_anim_sync("skill_anim_seq", {"attacker": act.actor, "target": target, "steps": plan["steps"]})

    # ---- 引擎事件响应 ----
    def _on_evt_selection_phase(self, _ctx: Any) -> None:
        self.post_event("selection_phase", None)

    def _on_evt_combat_phase(self, _ctx: Any) -> None:
        self.post_event("combat_phase", None)

    def _on_evt_aoe_contest_start(self, ctx: Any) -> None:
        self.post_event("combat_phase", None)
        actions: List[Action] = list(ctx.data.get("actions") or [])
        if actions:
            self._focus_camera_actor_sync(actions[0].actor, zoom=1.36)

    def _on_evt_capture_before_roll(self, ctx: Any) -> None:
        if not self.clash_capture_active:
            return
        rs = ctx.data.get("roll_state") or {}
        act: Optional[Action] = rs.get("action")
        if act is not None:
            self.clash_last_captured_action_id = id(act)
            self.clash_captured_coins_meta[id(act)] = [
                {
                    "value": int(c.value), "probability": float(c.probability),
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

        self.clash_in_progress = True
        self.clash_capture_active = True
        self.clash_captured_rolls.clear()
        self.clash_captured_coins_meta.clear()
        self.clash_active_capture = None
        self.clash_range_event.clear()
        self.clash_approach_done_event.clear()

        self.post_event("arena_anim", {"kind": "clash_approach_async", "c1": act1.actor, "c2": act2.actor})

    def _on_evt_clash_roll(self, ctx: Any) -> None:
        act1: Action = ctx.data["action1"]
        act2: Action = ctx.data["action2"]
        eng: CombatEngine = ctx.engine

        rec1 = rec2 = None
        for rec in self.clash_captured_rolls:
            if rec1 is None and rec["actor"] is act1.actor and rec["skill"] is act1.skill:
                rec1 = rec
            elif rec2 is None and rec["actor"] is act2.actor and rec["skill"] is act2.skill:
                rec2 = rec
        if rec1 is None and len(self.clash_captured_rolls) >= 1:
            rec1 = self.clash_captured_rolls[0]
        if rec2 is None and len(self.clash_captured_rolls) >= 2:
            rec2 = self.clash_captured_rolls[1]
        self.clash_captured_rolls.clear()

        if rec1 is None:
            sk1, r1_val = act1.skill, int(ctx.data.get("roll1", 0))
            rec1 = {
                "actor": act1.actor, "skill": sk1, "base_power": int(sk1.base_power if sk1 else r1_val),
                "total_coins": len(sk1.coins) if sk1 else 0,
                "coins_meta": [{"value": int(c.value), "probability": float(c.probability), "unbreakable": bool(c.unbreakable or (sk1.unbreakable if sk1 else False))} for c in (sk1.coins if sk1 else ())],
                "results": [], "final_total": r1_val,
            }
        if rec2 is None:
            sk2, r2_val = act2.skill, int(ctx.data.get("roll2", 0))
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

        while not self.clash_range_event.wait(timeout=0.03):
            self.check_abort()
            self.wait_if_paused()

        max_coins = max(len(rec1["results"]), len(rec2["results"]))
        for step_idx in range(max_coins):
            self.check_abort()
            self.wait_if_paused()
            spd = self.get_clash_speed_mult()
            if eng.auto_roll:
                try:
                    base_delay = max(0.06, float(self.get_delay()))
                except Exception:
                    base_delay = 0.16
                end_t = time.monotonic() + max(0.03, base_delay / spd)
                while time.monotonic() < end_t:
                    self.check_abort()
                    self.wait_if_paused()
                    if not eng.auto_roll:
                        break
                    time.sleep(0.02)
            if not eng.auto_roll:
                self.wait_for_clash_coin({
                    "step_idx": step_idx + 1, "max_coins": max_coins,
                    "c1_name": rec1["actor"].name, "c2_name": rec2["actor"].name,
                })

            flip_dur = max(0.14, 0.40 / self.get_clash_speed_mult())
            res1 = rec1["results"][step_idx] if step_idx < len(rec1["results"]) else None
            res2 = rec2["results"][step_idx] if step_idx < len(rec2["results"]) else None
            self.post_event("clash_hud_step", {
                "step_idx": step_idx, "flip_dur": flip_dur,
                "c1": act1.actor, "res1": res1, "c2": act2.actor, "res2": res2,
            })
            for rec, res in ((rec1, res1), (rec2, res2)):
                if res is not None and rec["skill"] is not None:
                    face = f"正面 ({res['added_val']:+d})" if res["triggered"] else "反面 (+0)"
                    eng.log(f"    [{rec['actor'].name}] 硬币 {res['coin_idx']}/{rec['total_coins']}: [{face}] -> 当前点数: {res['running_total']}")

        if max_coins > 0:
            end_t = time.monotonic() + max(0.14, 0.42 / self.get_clash_speed_mult())
            while time.monotonic() < end_t:
                self.check_abort()
                self.wait_if_paused()
                time.sleep(0.02)

        self.post_event("clash_hud_finalize", {"c1": act1.actor, "final1": rec1["final_total"], "c2": act2.actor, "final2": rec2["final_total"]})
        for rec in (rec1, rec2):
            if rec["skill"] is not None:
                eng.log(f"  [投掷结果] {rec['actor'].name} [{rec['skill'].name}] 最终点数: {rec['final_total']}")

        while not self.clash_approach_done_event.wait(timeout=0.03):
            self.check_abort()
            self.wait_if_paused()

        self._trigger_anim_sync("clash_exchange", {"c1": act1.actor, "c2": act2.actor, "sk1": act1.skill, "sk2": act2.skill})

    def _on_evt_clash_tie(self, ctx: Any) -> None:
        self._trigger_anim_sync("clash_tie", {"c1": ctx.data["action1"].actor, "c2": ctx.data["action2"].actor})

    def _on_evt_clash_lose(self, ctx: Any) -> None:
        self.post_event("clash_hud_remove", {"char": ctx.data["loser_action"].actor})

    def _on_evt_clash_win(self, ctx: Any) -> None:
        self.clash_in_progress = False
        self.clash_capture_active = False
        self.clash_captured_rolls.clear()
        self._trigger_skill_attack_anim(ctx.data["winner_action"], ctx.data["loser_action"].actor)

    def _on_evt_unopposed_start(self, ctx: Any) -> None:
        self.clash_in_progress = False
        self.clash_capture_active = False
        act: Action = ctx.data["action"]
        self.post_event("combat_phase", None)
        self.pending_offensive_action_id = id(act)
        self.solo_hud_actor_id = id(act.actor)
        if act.skill is not None:
            self.post_event("solo_hud_init", {"actor": act.actor, "skill": act.skill})
        targets = self.engine._get_aoe_targets(act) if (act.skill and act.skill.is_aoe and self.engine) else [t for t in act.targets if t.alive]
        self._focus_actors_sync([act.actor, *targets])
        self._focus_camera_actor_sync(act.actor, zoom=1.38)
        if not resolve_skill_anim_plan(self.sprite_mgr, act.actor, act.skill)["skip_approach"]:
            if targets and targets[0] is not act.actor and not (act.skill and act.skill.is_aoe):
                self._trigger_anim_sync("unopposed_approach", {"actor": act.actor, "target": targets[0]})
            elif act.skill and act.skill.is_aoe:
                self._trigger_anim_sync("aoe_approach", {"actor": act.actor})

    def _on_evt_aoe_start(self, ctx: Any) -> None:
        self.clash_in_progress = False
        self.clash_capture_active = False
        act: Action = ctx.data["action"]
        targets: List[Character] = list(ctx.data.get("targets") or [])
        self.post_event("combat_phase", None)
        self.pending_offensive_action_id = id(act)
        self.solo_hud_actor_id = id(act.actor)
        if act.skill is not None:
            self.post_event("solo_hud_init", {"actor": act.actor, "skill": act.skill, "pre_roll": act.extra.get("aoe_contest_roll")})
        self._focus_actors_sync([act.actor, *targets])
        self._focus_camera_actor_sync(act.actor, zoom=1.38)
        if not resolve_skill_anim_plan(self.sprite_mgr, act.actor, act.skill)["skip_approach"]:
            self._trigger_anim_sync("aoe_approach", {"actor": act.actor})
        if act.extra.get("aoe_contest_roll") is not None:
            self.pending_offensive_action_id = None
            self.solo_hud_actor_id = None
            self._trigger_skill_attack_anim(act, targets[0] if targets else None)

    def _on_evt_after_skill_roll(self, ctx: Any) -> None:
        act: Optional[Action] = ctx.data.get("action")
        if act is None or act.extra.get("_anim_windup_done") or id(act) != self.pending_offensive_action_id:
            return
        self.pending_offensive_action_id = None
        self.solo_hud_actor_id = None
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
            if self.in_turn_end_phase:
                self.turn_end_dot_hits += 1
            self.post_event("float_damage", {
                "target": dmg_ctx.target, "damage": dmg_val, "source_type": src_type,
                "extra": dict(getattr(dmg_ctx, "extra", None) or {}),
                "in_turn_end": self.in_turn_end_phase,
            })

    def _on_evt_char_death(self, ctx: Any) -> None:
        if ctx.data.get("character") is not None:
            self.post_event("char_retire", {"char": ctx.data["character"]})

    def _on_evt_reset_in_place(self, _ctx: Any) -> None:
        self.clash_in_progress = False
        self.clash_capture_active = False
        self.clash_captured_rolls.clear()
        self.post_event("pose_reset_in_place", None)

    def _on_evt_turn_end_center(self, _ctx: Any) -> None:
        self.clash_in_progress = False
        self.clash_capture_active = False
        self.clash_captured_rolls.clear()
        self.post_turn_end_pursuit_pending = False
        self.in_turn_end_phase = True
        self.turn_end_dot_hits = 0
        self._trigger_anim_sync("turn_end_center", {})

    def _on_evt_turn_end_outro(self, ctx: Any) -> None:
        self.in_turn_end_phase = False
        if self.turn_end_dot_hits > 0:
            self.turn_end_dot_hits = 0
            self._trigger_anim_sync("turn_end_dot_hold", {"duration": 0.85})
        eng = ctx.engine
        if eng.check_victory():
            return
        if eng.round_num >= eng.max_rounds and eng.turn_in_round >= eng.turns_per_round:
            return
        if len(eng.action_queue) > 0 and not getattr(eng, "_turn_force_ended", False):
            self.post_turn_end_pursuit_pending = True
            return
        self._trigger_anim_sync("turn_end_blackout", {})

    def _on_evt_post_pursuit_check(self, ctx: Any) -> None:
        if not self.post_turn_end_pursuit_pending:
            return
        eng = ctx.engine
        if len(eng.action_queue) > 0 and not getattr(eng, "_turn_force_ended", False):
            return
        self.post_turn_end_pursuit_pending = False
        self._trigger_anim_sync("turn_end_center", {})
        if eng.check_victory():
            return
        if eng.round_num >= eng.max_rounds and eng.turn_in_round >= eng.turns_per_round:
            return
        self._trigger_anim_sync("turn_end_blackout", {})

    def _on_evt_turn_start_banner(self, ctx: Any) -> None:
        self.clash_in_progress = False
        self.clash_capture_active = False
        self.clash_captured_rolls.clear()
        self.post_turn_end_pursuit_pending = False
        turn_num = int(ctx.data.get("global_turn") or getattr(self.engine, "global_turn", 1) or 1)
        self.post_event("refresh", None)
        self._trigger_anim_sync("turn_start_intro", {"turn_num": turn_num})

    def _on_evt_speech(self, ctx: Any) -> None:
        speaker, text = ctx.data.get("speaker"), str(ctx.data.get("text", "")).strip()
        if speaker is not None and text:
            self.last_explicit_speech = (id(speaker), text, time.monotonic())
            self.post_event("speech", {"char": speaker, "text": text})

    # ---- 手动选技/同步桥梁与台词解析 ----
    def _gui_manual_selector(self, engine: CombatEngine, char: Character, slot_idx: int, previous_selections: List[Action]) -> Action:
        self.check_abort()
        self.wait_if_paused()
        usable = [sk for sk in char.get_usable_skills(engine, slot_idx=slot_idx) if sk.is_aoe or sk.clash_aoe or engine.get_selectable_targets(char, sk, for_ai=False)]
        if not usable:
            self.post_event("log", f"[选技] {char.name} 无可用技能（本回合该槽位只能挨打）")
            return Action(actor=char, skill=None, targets=[], consume_from_hand=False)
        self.action_result, self.undo_requested, self.delegate_to_ai_requested, self.undo_target_action = None, False, False, None
        self.action_event.clear()
        self.post_event("request_action", {"char": char, "slot_idx": slot_idx, "usable": usable, "prev_actions": list(previous_selections)})
        self.action_event.wait()
        self.check_abort()
        if self.delegate_to_ai_requested:
            self.delegate_to_ai_requested = False
            return engine._default_ai_select(char, slot_idx, previous_selections)
        if self.undo_requested:
            t_act = self.undo_target_action
            self.undo_requested, self.undo_target_action = False, None
            raise UndoSelectionRequest(t_act)
        assert self.action_result is not None
        self.action_result.extra["_is_manual"] = True
        return self.action_result

    def _gui_confirm_selections(self, engine: CombatEngine, selections: List[Action]) -> None:
        self.check_abort()
        self.wait_if_paused()
        self.undo_requested, self.undo_target_action = False, None
        self.clash_start_event.clear()
        self.post_event("confirm_selections", {"selections": list(selections)})
        self.clash_start_event.wait()
        self.check_abort()
        if self.undo_requested:
            t_act = self.undo_target_action
            self.undo_requested, self.undo_target_action = False, None
            raise UndoSelectionRequest(t_act)

    def wait_for_coin(self, info: Dict[str, Any]) -> None:
        self.check_abort()
        self.wait_if_paused()
        self.coin_event.clear()
        self.post_event("wait_coin", info)
        self.coin_event.wait()
        self.check_abort()

    def wait_for_clash_coin(self, info: Dict[str, Any]) -> None:
        self.check_abort()
        self.wait_if_paused()
        self.coin_event.clear()
        self.post_event("wait_clash_coin", info)
        self.coin_event.wait()
        self.check_abort()

    def _gui_input_bridge(self, prompt: str = "") -> str:
        self.check_abort()
        self.input_result = "0"
        self.input_event.clear()
        self.post_event("request_input", {"prompt": prompt, "recent": list(self.recent_stdout_lines[-12:])})
        self.input_event.wait()
        self.check_abort()
        return self.input_result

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

    def detect_speech_from_log(self, msg: str, speaker_hint: Optional[Character] = None) -> Optional[Tuple[Character, str]]:
        if not self.engine:
            return None
        s = msg.strip()
        if not s or any(s.startswith(p) for p in _SYSTEM_LOG_PREFIXES) or "当前触发被动" in s or "硬币 " in s:
            return None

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

        def _check_dup(ch: Character, speech: str) -> Optional[Tuple[Character, str]]:
            lid, ltxt, lts = self.last_explicit_speech
            if lid == id(ch) and ltxt == speech and (now - lts) < 0.6:
                return None
            return ch, speech

        for c in self.engine.characters:
            sp = _extract(c.name)
            if sp:
                return _check_dup(c, sp)

        matches: List[Tuple[Character, str]] = []
        for c in self.engine.characters:
            oname = str(c.custom_state.get("_orig_name") or c.name) if isinstance(c.custom_state, dict) else c.name
            if oname and oname != c.name:
                sp = _extract(oname)
                if sp:
                    matches.append((c, sp))
        if not matches:
            return None
        if speaker_hint is not None:
            for c, sp in matches:
                if c is speaker_hint:
                    return _check_dup(c, sp)
        return _check_dup(matches[0][0], matches[0][1])

    # ---- UI 线程调用的快捷控制方法 ----
    def set_paused(self, paused: bool) -> None:
        self.paused = paused
        if paused:
            self.pause_event.clear()
        else:
            self.pause_event.set()

    def set_inspect_paused(self, paused: bool) -> None:
        if paused:
            self.inspect_pause_event.clear()
        else:
            self.inspect_pause_event.set()

    def submit_manual_action(self, action: Action) -> None:
        self.action_result = action
        self.action_event.set()

    def delegate_current_action_to_ai(self) -> None:
        self.delegate_to_ai_requested = True
        self.action_event.set()

    def request_undo(self, target_action: Optional[Action]) -> None:
        self.undo_requested = True
        self.undo_target_action = target_action
        if self.waiting_clash_start:
            self.waiting_clash_start = False
            self.clash_start_event.set()
        else:
            self.action_event.set()

    def confirm_start_clash(self) -> None:
        self.waiting_clash_start = False
        self.clash_start_event.set()

    def reveal_coin(self) -> None:
        self.waiting_coin = False
        self.waiting_clash_coin = False
        self.coin_event.set()

    def submit_input_bridge(self, val: str) -> None:
        self.input_result = val
        self.input_event.set()

    def stop_bgm(self) -> None:
        if self.engine:
            try:
                self.engine.bgm.stop_all()
            except Exception:
                pass

    def release_waits(self) -> None:
        self.abort_flag = True
        self.paused = self.waiting_coin = self.waiting_clash_coin = self.waiting_clash_start = False
        self.undo_requested = self.auto_open_skills_on_next_request = self.delegate_to_ai_requested = False
        self.clash_capture_active = False
        self.clash_captured_rolls.clear()
        self.solo_hud_actor_id = None
        self.turn_clash_time = 0.0
        self.clash_in_progress = False
        self.in_turn_end_phase = self.post_turn_end_pursuit_pending = False
        self.turn_end_dot_hits = 0
        for ev in (self.pause_event, self.inspect_pause_event, self.anim_event,
                   self.clash_range_event, self.clash_approach_done_event,
                   self.action_event, self.coin_event, self.clash_start_event, self.input_event):
            ev.set()

    def abort_and_wait(self) -> None:
        self.release_waits()
        self.stop_bgm()
        if self.battle_thread and self.battle_thread.is_alive():
            self.battle_thread.join(timeout=0.5)
        self.engine = None
