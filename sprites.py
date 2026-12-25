from __future__ import annotations

import json
import math
import re
import tkinter as tk
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from PIL import Image, ImageOps, ImageSequence, ImageTk

    _HAS_PIL = True
except ImportError:
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]
    ImageSequence = None  # type: ignore[assignment]
    ImageTk = None  # type: ignore[assignment]
    _HAS_PIL = False


IMAGE_EXTS = (".png", ".webp", ".jpg", ".jpeg", ".bmp", ".gif")
TK_EXTS = (".png", ".gif", ".ppm", ".pgm")

# 方案 A 统一语义命名 + 兼容 Skill2 / Skill5 命名
POSE_ALIASES: Dict[str, Tuple[str, ...]] = {
    "idle": ("idle", "wait", "stand", "default", "ready", "0", "1"),
    "move": ("move", "dash", "approach", "run", "move/move"),
    "clash": ("clash", "guard", "parry", "vs"),
    "clash_action": ("clash_action", "clash_act", "clash"),
    "dmg": ("dmg", "hurt", "hit", "damage", "dmg/dmg"),
    "retire": ("retire", "dead", "death", "defeat", "ko", "retire/retire"),
    "windup": ("windup", "atk_ready", "skill2/10", "skill2_10", "skill2-10", "10"),
    "attack": ("attack", "atk", "slash", "skill2/12", "skill2_12", "skill2-12", "12"),
    "skill5_mid": ("skill5/17", "skill5_17", "skill5-17", "17"),
    "skill5_finisher": ("skill5/20", "skill5_20", "skill5-20", "20"),
}

POSE_COMPAT_MAP: Dict[str, str] = {
    "skill2_windup": "windup",
    "skill2_attack": "attack",
}

RESERVED_POSE_DIRS = {
    "move", "dmg", "retire", "clash", "clash_action", "clash_act",
    "windup", "attack", "atk", "skill2", "skill5", "skills",
    "statuses", "status", "effects", "effect", "icons",
}

POSE_BOX_RATIOS: Dict[str, Tuple[float, float]] = {
    "idle": (0.98, 1.00),
    "move": (1.28, 0.78),
    "clash": (1.12, 0.96),
    "clash_action": (1.32, 0.96),
    "dmg": (1.02, 0.74),
    "retire": (1.08, 0.74),
    "windup": (1.42, 1.18),
    "attack": (1.38, 0.84),
    "skill5_mid": (1.26, 0.86),
    "skill5_finisher": (1.22, 0.84),
}


def _natural_sort_key(path: Path) -> List[Any]:
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", path.stem)]


class CharacterSpritePack:
    """单个角色的 2D 动作立绘包（方案 A 统一命名 + 方案 B 技能/衍生技文件夹）"""

    def __init__(
        self,
        char_name: str,
        sprite_dir: Optional[Path],
        fallback_portrait: Optional[Path] = None,
        native_facing: str = "left",
    ):
        self.char_name = char_name
        self.sprite_dir = sprite_dir
        self.fallback_portrait = fallback_portrait
        self.native_facing = native_facing
        self.pose_paths: Dict[str, Path] = {}
        self.pose_frames: Dict[str, List[Path]] = {}
        self.skill_frames: Dict[str, List[Path]] = {}
        self.skill_configs: Dict[str, Dict[str, Any]] = {}
        self.pose_scales: Dict[str, float] = {}
        self.ref_size: Optional[Tuple[int, int]] = None
        self._index_files()
        self._measure_ref_size()

    def _index_files(self) -> None:
        supported = IMAGE_EXTS if _HAS_PIL else TK_EXTS
        indexed: Dict[str, Path] = {}
        all_files: List[Tuple[str, Path]] = []

        if self.sprite_dir is not None and self.sprite_dir.exists() and self.sprite_dir.is_dir():
            cfg_path = self.sprite_dir / "sprite_config.json"
            if cfg_path.exists():
                try:
                    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                    if isinstance(cfg, dict):
                        nf = str(cfg.get("native_facing", "")).lower()
                        if nf in ("left", "right"):
                            self.native_facing = nf
                        ps = cfg.get("pose_scales")
                        if isinstance(ps, dict):
                            for k, v in ps.items():
                                try:
                                    self.pose_scales[str(k).lower()] = float(v)
                                except Exception:
                                    pass
                        sk_cfg = cfg.get("skills")
                        if isinstance(sk_cfg, dict):
                            for k, v in sk_cfg.items():
                                if isinstance(v, dict):
                                    self.skill_configs[str(k).strip().lower()] = dict(v)
                except Exception:
                    pass

            for p in sorted(self.sprite_dir.rglob("*"), key=_natural_sort_key):
                if not p.is_file() or p.suffix.lower() not in supported:
                    continue
                rel_posix = p.relative_to(self.sprite_dir).with_suffix("").as_posix().lower()
                if rel_posix.startswith(("statuses/", "status/", "effects/", "effect/", "icons/")):
                    continue
                stem = p.stem.lower()
                indexed.setdefault(rel_posix, p)
                indexed.setdefault(stem, p)
                all_files.append((rel_posix, p))

                # 方案 B：索引 skills/<技能名>/...、skills/<技能名>.png 或自定义子文件夹 <技能名>/...
                parts = p.relative_to(self.sprite_dir).parts
                if len(parts) >= 3 and parts[0].lower() == "skills":
                    skey = parts[1].strip().lower()
                    self.skill_frames.setdefault(skey, []).append(p)
                elif len(parts) == 2 and parts[0].lower() == "skills":
                    skey = p.stem.strip().lower()
                    self.skill_frames.setdefault(skey, []).append(p)
                elif len(parts) >= 2 and parts[0].lower() not in RESERVED_POSE_DIRS:
                    skey = parts[0].strip().lower()
                    self.skill_frames.setdefault(skey, []).append(p)

            for skey, lst in self.skill_frames.items():
                self.skill_frames[skey] = sorted(lst, key=_natural_sort_key)

        # 1) 索引方案 A 多帧序列（如 clash_action/、attack/、attack_1.png）
        for pose, aliases in POSE_ALIASES.items():
            if pose == "clash":
                continue
            frames: List[Path] = []
            for rel, p in all_files:
                if rel.startswith("skills/"):
                    continue
                stem = p.stem.lower()
                if any(
                    rel.startswith(f"{a}/")
                    or re.fullmatch(rf"{re.escape(a)}[_-]?\d+", stem)
                    for a in aliases
                ):
                    frames.append(p)
            if frames:
                self.pose_frames[pose] = sorted(frames, key=_natural_sort_key)
                self.pose_paths[pose] = self.pose_frames[pose][0]

        # 2) 索引方案 A 单图动作
        for pose, aliases in POSE_ALIASES.items():
            if pose in self.pose_paths:
                continue
            for alias in aliases:
                if alias in indexed:
                    self.pose_paths[pose] = indexed[alias]
                    self.pose_frames[pose] = [indexed[alias]]
                    break

        if "clash" not in self.pose_paths and "clash_action" in self.pose_frames:
            self.pose_paths["clash"] = self.pose_frames["clash_action"][0]
            self.pose_frames["clash"] = [self.pose_frames["clash_action"][0]]

        if "idle" not in self.pose_paths:
            cname_key = self.char_name.strip().lower()
            if cname_key in indexed:
                self.pose_paths["idle"] = indexed[cname_key]
                self.pose_frames["idle"] = [indexed[cname_key]]
            elif self.fallback_portrait is not None and self.fallback_portrait.exists():
                self.pose_paths["idle"] = self.fallback_portrait
                self.pose_frames["idle"] = [self.fallback_portrait]

        if "retire" not in self.pose_paths and "dmg" in self.pose_paths:
            self.pose_paths["retire"] = self.pose_paths["dmg"]
            self.pose_frames["retire"] = self.pose_frames.get("dmg", [self.pose_paths["dmg"]])

    def _measure_ref_size(self) -> None:
        if not _HAS_PIL or Image is None:
            return
        idle_path = self.pose_paths.get("idle")
        if idle_path is None or not idle_path.exists():
            return
        if self.sprite_dir is None and idle_path == self.fallback_portrait:
            return
        try:
            with Image.open(idle_path) as im:
                rgba = im.convert("RGBA")
                bbox = rgba.getchannel("A").getbbox()
                if bbox is not None:
                    self.ref_size = (max(1, bbox[2] - bbox[0]), max(1, bbox[3] - bbox[1]))
                else:
                    self.ref_size = (max(1, rgba.width), max(1, rgba.height))
        except Exception:
            self.ref_size = None

    def get_frames(self, pose: str) -> List[Path]:
        norm = POSE_COMPAT_MAP.get(pose, pose)
        if norm.startswith("skill:"):
            skey = norm[6:].strip().lower()
            if skey in self.skill_frames and self.skill_frames[skey]:
                return self.skill_frames[skey]
            return self.get_frames("attack")
        if norm in self.pose_frames and self.pose_frames[norm]:
            return self.pose_frames[norm]
        if norm == "clash_action":
            return self.pose_frames.get("clash") or self.pose_frames.get("idle", [])
        if norm == "retire":
            return self.pose_frames.get("dmg") or self.pose_frames.get("idle", [])
        return self.pose_frames.get("idle", [])


class SpriteManager:
    """统一管理 2D 动作加载、透明裁边、镜像、统一缩放比例、技能文件夹与运镜缩放缓存"""

    def __init__(self, root_dir: Path, char_dir: Path, portrait_dir: Path):
        self.root_dir = root_dir
        self.char_dir = char_dir
        self.portrait_dir = portrait_dir
        self._packs: Dict[int, CharacterSpritePack] = {}
        self._photo_cache: Dict[Any, Tuple[Any, int, int]] = {}
        self._src_rgba_cache: Dict[Any, Tuple[Any, float]] = {}
        self._gif_cache: Dict[str, List[Any]] = {}

    def clear(self) -> None:
        self._packs.clear()
        self._photo_cache.clear()
        self._src_rgba_cache.clear()
        self._gif_cache.clear()

    def _find_sprite_dir(self, char: Any, source_file: Optional[Path]) -> Optional[Path]:
        cstate = getattr(char, "custom_state", None)
        if isinstance(cstate, dict) and cstate.get("sprite_dir"):
            p = Path(str(cstate["sprite_dir"]))
            if p.exists() and p.is_dir():
                return p
            rel = self.root_dir / str(cstate["sprite_dir"])
            if rel.exists() and rel.is_dir():
                return rel

        names: List[str] = []
        if isinstance(cstate, dict) and cstate.get("_orig_name"):
            names.append(str(cstate["_orig_name"]))
        if getattr(char, "name", None):
            clean = re.sub(r"#\d+\((P\d+|中立)\)$", "", str(char.name))
            names.append(clean)
            names.append(str(char.name))
        if source_file is not None:
            names.append(source_file.stem)
            names.append(f"{source_file.stem}_sprites")
        cid = getattr(char, "char_id", "") or ""
        if cid:
            base_cid = re.sub(r"_(P\d+|中立)(_\d+)?$", "", cid)
            names.append(base_cid)
            names.append(cid)

        base_dirs = [
            self.root_dir / "sprites",
            self.root_dir / "assets" / "sprites",
            self.char_dir,
            self.portrait_dir,
            self.root_dir / "assets" / "portraits",
        ]
        for bdir in base_dirs:
            if not bdir.exists():
                continue
            for nm in names:
                if not nm:
                    continue
                cand = bdir / nm
                if cand.exists() and cand.is_dir():
                    return cand
        return None

    def register_character(
        self, char: Any, source_file: Optional[Path] = None, fallback_portrait: Optional[Path] = None
    ) -> CharacterSpritePack:
        sdir = self._find_sprite_dir(char, source_file)
        cstate = getattr(char, "custom_state", None)
        native_facing = "left"
        if isinstance(cstate, dict) and cstate.get("sprite_facing") in ("left", "right"):
            native_facing = str(cstate["sprite_facing"])

        orig_name = (
            str(cstate["_orig_name"])
            if isinstance(cstate, dict) and cstate.get("_orig_name")
            else str(getattr(char, "name", ""))
        )
        pack = CharacterSpritePack(
            char_name=orig_name, sprite_dir=sdir, fallback_portrait=fallback_portrait, native_facing=native_facing
        )
        self._packs[id(char)] = pack
        return pack

    def has_pose(self, char: Any, pose: str) -> bool:
        pack = self._packs.get(id(char))
        norm = POSE_COMPAT_MAP.get(pose, pose)
        if not pack:
            return False
        if norm.startswith("skill:"):
            return bool(pack.skill_frames.get(norm[6:].strip().lower()))
        return bool(pack.pose_frames.get(norm))

    def get_pose_frame_count(self, char: Any, pose: str) -> int:
        pack = self._packs.get(id(char))
        norm = POSE_COMPAT_MAP.get(pose, pose)
        if not pack:
            return 0
        if norm.startswith("skill:"):
            return len(pack.skill_frames.get(norm[6:].strip().lower(), []))
        return len(pack.pose_frames.get(norm, []))

    def get_skill_config(self, char: Any, skill: Any) -> Dict[str, Any]:
        pack = self._packs.get(id(char))
        if not pack or skill is None:
            return {}
        for key in (getattr(skill, "skill_id", ""), getattr(skill, "name", "")):
            k = str(key or "").strip().lower()
            if k and k in pack.skill_configs:
                return pack.skill_configs[k]
        return {}

    def resolve_skill_frames(
        self, char: Any, skill: Any, custom_name: Optional[str] = None
    ) -> Tuple[Optional[str], List[Path]]:
        """查找技能/衍生技专属文件夹图片；若无图片（或文件夹为空），返回 (None, []) 以回退方案 A"""
        pack = self._packs.get(id(char))
        if not pack:
            return None, []
        candidates: List[str] = []
        if custom_name:
            candidates.append(str(custom_name))
        if skill is not None:
            if getattr(skill, "skill_id", ""):
                candidates.append(str(skill.skill_id))
            if getattr(skill, "name", ""):
                candidates.append(str(skill.name))
        for cand in candidates:
            skey = cand.strip().lower()
            if skey.startswith("skills/"):
                skey = skey[7:]
            frames = pack.skill_frames.get(skey)
            if frames:
                return f"skill:{skey}", frames
        return None, []

    def find_frame_index(self, char: Any, pose: str, frame_spec: Any) -> int:
        pack = self._packs.get(id(char))
        if not pack:
            return 0
        frames = pack.get_frames(pose)
        if not frames:
            return 0
        if isinstance(frame_spec, int):
            return frame_spec % len(frames)
        s = str(frame_spec).strip().lower()
        for idx, p in enumerate(frames):
            if p.stem.lower() == s:
                return idx
        if s.isdigit():
            val = int(s)
            if 0 <= val < len(frames):
                return val
        return 0

    def get_pose_photo(
        self, char: Any, pose: str, face_right: bool, base_height: int,
        dimmed: bool = False, frame_idx: int = 0, alpha_scale: float = 1.0,
        fast: bool = False,
    ) -> Optional[Tuple[Any, int, int]]:
        pack = self._packs.get(id(char))
        if pack is None:
            return None
        norm = POSE_COMPAT_MAP.get(pose, pose)
        frames = pack.get_frames(norm)
        if not frames:
            return None

        path = frames[frame_idx % len(frames)]
        if not path.exists():
            return None

        try:
            resolved = path.resolve()
            mtime = resolved.stat().st_mtime
        except OSError:
            return None

        uniform_scale: Optional[float] = None
        if pack.ref_size is not None:
            ref_w, ref_h = pack.ref_size
            uniform_scale = min(base_height / max(1, ref_h), (base_height * 1.15) / max(1, ref_w))
            uniform_scale *= float(pack.pose_scales.get(norm.lower(), 1.0))

        w_rat, h_rat = POSE_BOX_RATIOS.get(norm, (1.25, 1.0))
        max_w, max_h = max(48, int(base_height * w_rat)), max(48, int(base_height * h_rat))
        need_flip = (face_right and pack.native_facing == "left") or (not face_right and pack.native_facing == "right")

        gif_sub_idx = 0
        if _HAS_PIL and Image is not None and ImageSequence is not None and resolved.suffix.lower() == ".gif":
            gif_key = str(resolved)
            if gif_key not in self._gif_cache:
                try:
                    with Image.open(resolved) as gim:
                        self._gif_cache[gif_key] = [f.convert("RGBA") for f in ImageSequence.Iterator(gim)]
                except Exception:
                    self._gif_cache[gif_key] = []
            gif_frames = self._gif_cache[gif_key]
            if gif_frames:
                gif_sub_idx = frame_idx % len(gif_frames)

        alpha_q = round(max(0.05, min(1.0, float(alpha_scale))), 2)
        key = (str(resolved), norm, mtime, gif_sub_idx, base_height, need_flip, dimmed, alpha_q, bool(fast))
        if key in self._photo_cache:
            return self._photo_cache[key]

        try:
            if _HAS_PIL and Image is not None and ImageTk is not None and ImageOps is not None:
                src_key = (str(resolved), mtime, gif_sub_idx, need_flip, dimmed, alpha_q)
                if src_key not in self._src_rgba_cache:
                    if resolved.suffix.lower() == ".gif" and self._gif_cache.get(str(resolved)):
                        raw_im = self._gif_cache[str(resolved)][gif_sub_idx].convert("RGBA")
                    else:
                        with Image.open(resolved) as im:
                            raw_im = im.convert("RGBA")
                    bbox = raw_im.getchannel("A").getbbox()
                    if bbox is not None:
                        raw_im = raw_im.crop(bbox)
                    if need_flip:
                        raw_im = ImageOps.mirror(raw_im)
                    if dimmed or alpha_q < 0.99:
                        r_c, g_c, b_c, a_c = raw_im.split()
                        if dimmed:
                            r_c = r_c.point(lambda v: int(v * 0.45))
                            g_c = g_c.point(lambda v: int(v * 0.45))
                            b_c = b_c.point(lambda v: int(v * 0.45))
                            a_c = a_c.point(lambda v: int(v * 0.85 * alpha_q))
                        else:
                            a_c = a_c.point(lambda v: int(v * alpha_q))
                        raw_im = Image.merge("RGBA", (r_c, g_c, b_c, a_c))

                    # 预降采样超大图（保留原比例换算系数），极大加速缩放时帧率
                    src_pre_scale = 1.0
                    max_src_dim = 720
                    if raw_im.width > max_src_dim or raw_im.height > max_src_dim:
                        src_pre_scale = max_src_dim / max(raw_im.width, raw_im.height)
                        res0 = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
                        raw_im = raw_im.resize(
                            (max(1, int(round(raw_im.width * src_pre_scale))), max(1, int(round(raw_im.height * src_pre_scale)))),
                            res0,
                        )

                    while len(self._src_rgba_cache) >= 300:
                        self._src_rgba_cache.pop(next(iter(self._src_rgba_cache)))
                    self._src_rgba_cache[src_key] = (raw_im, src_pre_scale)

                src_rgba, src_pre_scale = self._src_rgba_cache[src_key]
                iw, ih = src_rgba.size
                if iw <= 0 or ih <= 0:
                    return None
                orig_iw = iw / src_pre_scale
                orig_ih = ih / src_pre_scale
                if uniform_scale is not None:
                    nw = max(1, int(round(orig_iw * uniform_scale)))
                    nh = max(1, int(round(orig_ih * uniform_scale)))
                    msw, msh = max(64, int(base_height * 2.50)), max(64, int(base_height * 1.90))
                    if nw > msw or nh > msh:
                        cl = min(msw / nw, msh / nh)
                        nw, nh = max(1, int(round(nw * cl))), max(1, int(round(nh * cl)))
                else:
                    sc = min(max_w / orig_iw, max_h / orig_ih)
                    nw, nh = max(1, int(orig_iw * sc)), max(1, int(orig_ih * sc))

                res_attr = getattr(Image, "Resampling", Image)
                if fast:
                    res_a = getattr(res_attr, "BILINEAR", Image.BILINEAR)
                else:
                    res_a = getattr(res_attr, "LANCZOS", Image.BICUBIC)
                photo = ImageTk.PhotoImage(src_rgba.resize((nw, nh), res_a))
            else:
                img = tk.PhotoImage(file=str(resolved))
                iw, ih = img.width(), img.height()
                if iw > max_w or ih > max_h:
                    factor = max(1, math.ceil(max(iw / max_w, ih / max_h)))
                    img = img.subsample(factor, factor)
                photo = img
                nw, nh = img.width(), img.height()

            while len(self._photo_cache) >= 1200:
                self._photo_cache.pop(next(iter(self._photo_cache)))
            self._photo_cache[key] = (photo, nw, nh)
            return photo, nw, nh
        except Exception:
            return None
