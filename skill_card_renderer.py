from __future__ import annotations

import colorsys
import math
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from battle_runtime import PIL_EXTS, safe_resolve
from engine import Character, Skill
from engine.sprites import SpriteManager

try:
    from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageTk

    _HAS_PIL = True
except ImportError:
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageFilter = None  # type: ignore[assignment]
    ImageFont = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]
    ImageTk = None  # type: ignore[assignment]
    _HAS_PIL = False


def _resampling(name: str) -> Any:
    if Image is None:
        return 0
    res_attr = getattr(Image, "Resampling", Image)
    return getattr(res_attr, name, getattr(Image, name, 1))


class SkillCardRenderer:
    """《废墟图书馆》风格技能卡合成与缓存渲染器"""

    TEMPLATE_ALIASES: Dict[str, Tuple[str, ...]] = {
        "skill1": (
            "card_skill1", "skill1_card", "skill1", "card_1", "card1", "skill_1",
            "一技能", "1技能", "1技", "一技能模板", "1技能模板",
            "card_green", "green_card", "green", "绿色",
        ),
        "skill2": (
            "card_skill2", "skill2_card", "skill2", "card_2", "card2", "skill_2",
            "二技能", "2技能", "2技", "二技能模板", "2技能模板",
            "card_blue", "blue_card", "blue", "蓝色",
        ),
        "skill3": (
            "card_skill3", "skill3_card", "skill3", "card_3", "card3", "skill_3",
            "三技能", "3技能", "3技", "三技能模板", "3技能模板",
            "card_purple", "purple_card", "purple", "紫色",
        ),
        "special": (
            "card_special", "special_card", "skill_special", "special",
            "特殊技能", "特殊书页", "特殊", "强化技能", "强化",
            "特殊技能模板", "强化技能模板", "enhanced", "card_enhanced",
            "card_red", "red_card", "ego", "card_ego",
        ),
        "derived": (
            "card_derived", "derived_card", "derived",
            "card_gold", "gold_card", "gold",
            "衍生技", "衍生", "衍生技模板", "金色", "card_extra", "extra_card",
        ),
    }

    CARD_DIR_HINTS = ("cards", "skill_cards")

    def __init__(
        self,
        root_dir: Path,
        char_dir: Path,
        portrait_dir: Path,
        sprite_mgr: SpriteManager,
        get_pil_font: Callable[[int, bool], Any],
    ):
        self.root_dir = root_dir
        self.char_dir = char_dir
        self.portrait_dir = portrait_dir
        self.sprite_mgr = sprite_mgr
        self.get_pil_font = get_pil_font

        self._asset_path_cache: Dict[str, Optional[Path]] = {}
        self._art_path_cache: Dict[Tuple[int, str, str], Optional[Path]] = {}
        self._template_cache: Dict[Tuple[str, int, int], Tuple[Any, Dict[str, Any]]] = {}
        self._card_full_cache: Dict[Tuple[Any, ...], Any] = {}
        self._card_frame_cache: Dict[Tuple[Any, ...], Tuple[Any, int, int]] = {}

    def clear(self) -> None:
        self._asset_path_cache.clear()
        self._art_path_cache.clear()
        self._template_cache.clear()
        self._card_full_cache.clear()
        self._card_frame_cache.clear()

    # ------------------------------------------------------------------
    # 技能分类判定
    # ------------------------------------------------------------------
    @staticmethod
    def _pool_contains_skill(pool: Any, skill: Skill) -> bool:
        if not pool:
            return False
        sk_id = getattr(skill, "skill_id", "")
        sk_name = getattr(skill, "name", "")
        for item in pool:
            cand = item[0] if isinstance(item, tuple) else item
            if cand is skill:
                return True
            if isinstance(cand, Skill):
                if (sk_id and cand.skill_id == sk_id and cand.name == sk_name) or (
                    not sk_id and cand.name == sk_name
                ):
                    return True
        return False

    def classify_skill_card(
        self, actor: Optional[Character], skill: Skill
    ) -> Tuple[str, str]:
        """返回 (template_kind, tier_label)"""
        extra = getattr(skill, "extra_data", None) or {}
        tags = {str(t).strip().lower() for t in (getattr(skill, "tags", None) or ())}
        t_raw = str(getattr(skill, "tier", 1)).strip()
        t_low = t_raw.lower()

        m_digit = re.search(r"(\d+)", t_raw)
        tier_num = int(m_digit.group(1)) if m_digit else None

        ct = str(
            extra.get("card_type")
            or extra.get("template")
            or extra.get("skill_card_type")
            or ""
        ).strip().lower()

        explicit_kind: Optional[str] = None
        if ct in ("1", "skill1", "green", "一技能", "绿色"):
            explicit_kind = "skill1"
        elif ct in ("2", "skill2", "blue", "二技能", "蓝色"):
            explicit_kind = "skill2"
        elif ct in ("3", "skill3", "purple", "三技能", "紫色"):
            explicit_kind = "skill3"
        elif ct in ("special", "enhanced", "ego", "red", "特殊", "强化", "特殊技能", "强化技能"):
            explicit_kind = "special"
        elif ct in ("derived", "gold", "extra", "衍生", "衍生技", "金色"):
            explicit_kind = "derived"

        is_special_flag = bool(
            extra.get("is_special")
            or extra.get("special")
            or extra.get("is_enhanced")
            or extra.get("enhanced")
        )
        is_derived_flag = bool(
            extra.get("is_derived")
            or extra.get("derived")
        )

        has_special_tag = any(
            k in tg
            for tg in tags
            for k in ("特殊", "强化", "强力", "超", "special", "enhanced", "enhance", "ego")
        )
        has_derived_tag = any(
            k in tg for tg in tags for k in ("衍生", "derived")
        )
        has_special_tier = any(
            k in t_low for k in ("特", "强", "超", "special", "enhanced", "ego")
        )
        has_derived_tier = any(
            k in t_low for k in ("衍", "derived", "gold")
        )

        cstate = getattr(actor, "custom_state", None) if actor is not None else None
        in_special_pool = bool(
            isinstance(cstate, dict)
            and self._pool_contains_skill(cstate.get("special_skills"), skill)
        )
        in_derived_pool = bool(
            (actor is not None and self._pool_contains_skill(getattr(actor, "extra_skills", None), skill))
            or (isinstance(cstate, dict) and self._pool_contains_skill(cstate.get("derived_skills"), skill))
        )
        has_tpl = bool(actor is not None and getattr(actor, "skill_template", None))
        in_tpl = bool(
            has_tpl and actor is not None and self._pool_contains_skill(actor.skill_template, skill)
        )

        if explicit_kind is not None:
            kind = explicit_kind
        elif is_special_flag or has_special_tag or has_special_tier or in_special_pool or (
            tier_num is not None and tier_num >= 4
        ):
            kind = "special"
        elif is_derived_flag or has_derived_tag or has_derived_tier or in_derived_pool or (
            has_tpl and not in_tpl
        ):
            kind = "derived"
        elif tier_num == 1:
            kind = "skill1"
        elif tier_num == 2:
            kind = "skill2"
        elif tier_num is not None and tier_num >= 3:
            kind = "skill3"
        else:
            kind = "skill1"

        explicit_label = str(
            extra.get("tier_label") or extra.get("card_label") or ""
        ).strip()
        if explicit_label:
            tl_label = explicit_label[:2]
        elif kind == "derived" and (tier_num is None or tier_num == 1):
            tl_label = "衍"
        elif tier_num is not None:
            tl_label = str(tier_num)
        elif "强力" in t_raw or "超" in t_raw:
            tl_label = "超"
        elif kind == "special" or has_special_tier:
            tl_label = "特"
        elif kind == "derived" or has_derived_tier:
            tl_label = "衍"
        elif t_raw:
            tl_label = t_raw[:2]
        else:
            tl_label = "1"

        return kind, tl_label

    # ------------------------------------------------------------------
    # 素材文件查找
    # ------------------------------------------------------------------
    def _candidate_ui_dirs(self) -> List[Path]:
        raw_dirs = [
            self.root_dir / "cards",
            self.root_dir / "skill_cards",
            self.root_dir / "ui" / "cards",
            self.root_dir / "ui" / "skills",
            self.root_dir / "ui",
            self.root_dir / "assets" / "cards",
            self.root_dir / "assets" / "skill_cards",
            self.root_dir / "assets" / "ui",
            self.root_dir / "assets" / "skills",
            self.root_dir / "assets",
            self.root_dir / "sprites" / "cards",
            self.root_dir / "sprites" / "ui",
            self.root_dir / "sprites",
            self.portrait_dir / "cards",
            self.portrait_dir,
            self.root_dir,
        ]
        out: List[Path] = []
        seen = set()
        for d in raw_dirs:
            rd = safe_resolve(d)
            if rd not in seen and d.exists() and d.is_dir():
                seen.add(rd)
                out.append(d)
        return out

    def _find_ui_asset(self, key: str, aliases: Tuple[str, ...], allow_bare_num: Optional[str] = None) -> Optional[Path]:
        if key in self._asset_path_cache:
            return self._asset_path_cache[key]

        dirs = self._candidate_ui_dirs()
        found: Optional[Path] = None
        for d in dirs:
            names = list(aliases)
            if allow_bare_num and d.name.lower() in self.CARD_DIR_HINTS:
                names.append(allow_bare_num)
            for nm in names:
                for ext in PIL_EXTS:
                    p = d / f"{nm}{ext}"
                    if p.exists() and p.is_file():
                        found = safe_resolve(p)
                        break
                if found is not None:
                    break
            if found is not None:
                break

        self._asset_path_cache[key] = found
        return found

    def _find_skill_art_path(self, actor: Optional[Character], skill: Skill) -> Tuple[Optional[Path], bool]:
        """返回 (图片路径, 是否属于全画幅卡图/非透明角色帧)"""
        cache_key = (id(actor) if actor else 0, getattr(skill, "skill_id", ""), getattr(skill, "name", ""))
        extra = getattr(skill, "extra_data", None) or {}

        if cache_key not in self._art_path_cache:
            found: Optional[Path] = None
            pack = self.sprite_mgr._packs.get(id(actor)) if actor is not None else None
            sdir = pack.sprite_dir if pack is not None else None

            for k in ("card_art", "card_image", "skill_art", "skill_image", "art", "cover", "image", "icon"):
                val = extra.get(k)
                if not val:
                    continue
                vp = Path(str(val))
                cands = [vp, self.root_dir / vp]
                if sdir is not None:
                    cands.extend([sdir / vp, sdir / "cards" / vp, sdir / "skills" / vp])
                for c in cands:
                    if c.exists() and c.is_file() and c.suffix.lower() in PIL_EXTS:
                        found = safe_resolve(c)
                        break
                if found is not None:
                    break

            sk_names = [n for n in (getattr(skill, "skill_id", ""), getattr(skill, "name", "")) if n]
            if found is None and sdir is not None and sdir.exists():
                for sub_name in ("cards", "skill_arts", "card_arts"):
                    sub_dir = sdir / sub_name
                    if sub_dir.exists() and sub_dir.is_dir():
                        for nm in sk_names:
                            for ext in PIL_EXTS:
                                p = sub_dir / f"{nm}{ext}"
                                if p.exists() and p.is_file():
                                    found = safe_resolve(p)
                                    break
                            if found is not None:
                                break
                    if found is not None:
                        break

                if found is None:
                    for nm in sk_names:
                        for base_sub in (sdir / "skills" / nm, sdir / nm):
                            if base_sub.exists() and base_sub.is_dir():
                                for cover_nm in ("card", "art", "cover", "icon", "preview"):
                                    for ext in PIL_EXTS:
                                        p = base_sub / f"{cover_nm}{ext}"
                                        if p.exists() and p.is_file():
                                            found = safe_resolve(p)
                                            break
                                    if found is not None:
                                        break
                            if found is not None:
                                break
                        if found is not None:
                            break

            if found is None:
                global_art_dirs = [
                    self.root_dir / "skill_arts",
                    self.root_dir / "assets" / "skill_arts",
                    self.root_dir / "cards" / "arts",
                    self.root_dir / "sprites" / "skill_arts",
                    self.portrait_dir / "skills",
                ]
                orig_name = ""
                if actor is not None and isinstance(getattr(actor, "custom_state", None), dict):
                    orig_name = str(actor.custom_state.get("_orig_name") or "")
                cand_names = list(sk_names)
                if orig_name:
                    cand_names = [f"{orig_name}_{n}" for n in sk_names] + cand_names
                for gd in global_art_dirs:
                    if not gd.exists() or not gd.is_dir():
                        continue
                    for nm in cand_names:
                        for ext in PIL_EXTS:
                            p = gd / f"{nm}{ext}"
                            if p.exists() and p.is_file():
                                found = safe_resolve(p)
                                break
                        if found is not None:
                            break
                    if found is not None:
                        break

            self._art_path_cache[cache_key] = found

        explicit_art = self._art_path_cache[cache_key]
        if explicit_art is not None:
            return explicit_art, True

        if actor is not None:
            custom_dir = extra.get("anim_dir") or extra.get("anim_frames")
            _, frames = self.sprite_mgr.resolve_skill_frames(actor, skill, custom_name=custom_dir)
            if frames:
                return frames[len(frames) // 2], False

            pack = self.sprite_mgr._packs.get(id(actor))
            if pack is not None:
                kind, _ = self.classify_skill_card(actor, skill)
                pose_order = (
                    ("windup", "attack", "clash_action", "idle")
                    if kind == "skill1"
                    else (("attack", "windup", "clash_action", "idle")
                          if kind == "skill2"
                          else ("skill5_finisher", "clash_action", "attack", "windup", "idle"))
                )
                for p_name in pose_order:
                    p_frames = pack.get_frames(p_name)
                    if p_frames:
                        return p_frames[len(p_frames) // 2], False

        return None, False

    # ------------------------------------------------------------------
    # 模板外围阴影裁剪、色相迁移与几何校准
    # ------------------------------------------------------------------
    @staticmethod
    def _linfit(pts: List[Tuple[float, float]]) -> Tuple[float, float]:
        n = len(pts)
        if n < 2:
            return 0.0, (pts[0][1] if pts else 0.0)
        sx = sum(p[0] for p in pts)
        sy = sum(p[1] for p in pts)
        sxx = sum(p[0] * p[0] for p in pts)
        sxy = sum(p[0] * p[1] for p in pts)
        den = n * sxx - sx * sx
        if abs(den) < 1e-6:
            return 0.0, sy / n
        m = (n * sxy - sx * sy) / den
        b = (sy - m * sx) / n
        return m, b

    @classmethod
    def _detect_gray_quad(cls, rgba: Any) -> Tuple[Tuple[float, float], Tuple[float, float], Tuple[float, float], Tuple[float, float]]:
        w, h = rgba.size
        sw = 160
        sh = max(80, int(round(sw * h / max(1, w))))
        small = rgba.resize((sw, sh), _resampling("BILINEAR"))
        px = small.load()

        col_runs: List[Tuple[int, int, int]] = []
        for x in range(int(sw * 0.03), int(sw * 0.97)):
            best_len = 0
            best_a, best_b = 0, 0
            cur_a: Optional[int] = None
            for y in range(int(sh * 0.18), int(sh * 0.80)):
                r, g, b, a = px[x, y]
                mx = max(r, g, b)
                mn = min(r, g, b)
                is_gray = (36 <= mx <= 122) and ((mx - mn) <= 22) and (a >= 180)
                if is_gray:
                    if cur_a is None:
                        cur_a = y
                else:
                    if cur_a is not None:
                        ln = y - cur_a
                        if ln > best_len:
                            best_len, best_a, best_b = ln, cur_a, y - 1
                        cur_a = None
            if cur_a is not None:
                ln = int(sh * 0.80) - cur_a
                if ln > best_len:
                    best_len, best_a, best_b = ln, cur_a, int(sh * 0.80) - 1
            if best_len >= int(sh * 0.18):
                col_runs.append((x, best_a, best_b))

        sx_scale = w / float(sw)
        sy_scale = h / float(sh)

        if len(col_runs) >= int(sw * 0.32):
            x_left = col_runs[0][0] * sx_scale
            x_right = col_runs[-1][0] * sx_scale
            margin = max(2, len(col_runs) // 10)
            core = col_runs[margin:len(col_runs) - margin] if len(col_runs) > margin * 2 + 2 else col_runs
            mt, bt = cls._linfit([(c[0] * sx_scale, c[1] * sy_scale) for c in core])
            mb, bb = cls._linfit([(c[0] * sx_scale, c[2] * sy_scale) for c in core])
            tl = (x_left, mt * x_left + bt)
            tr = (x_right, mt * x_right + bt)
            bl = (x_left, mb * x_left + bb)
            br = (x_right, mb * x_right + bb)
            return tl, tr, br, bl

        return (w * 0.08, h * 0.33), (w * 0.92, h * 0.24), (w * 0.91, h * 0.65), (w * 0.09, h * 0.73)

    @classmethod
    def _clean_template_alpha(cls, rgba: Any) -> Any:
        """裁掉模板外围多余黑色/灰色阴影块，保留紧凑干净的卡面边框与底部硬币区"""
        assert Image is not None and ImageDraw is not None and ImageFilter is not None
        alpha = rgba.getchannel("A")
        amin, amax = alpha.getextrema()
        if amin < 220 and amax > 16:
            trim_bbox = alpha.point(lambda a: 255 if a > 16 else 0).getbbox()
            if trim_bbox is not None:
                rgba = rgba.crop(trim_bbox)

        w, h = rgba.size
        tl, tr, br, bl = cls._detect_gray_quad(rgba)
        quad_w = max(40.0, tr[0] - tl[0])

        rgb = rgba.convert("RGB")
        px_rgb = rgb.load()
        px_a = rgba.getchannel("A").load()

        bright_mask = Image.new("L", (w, h), 0)
        bpx = bright_mask.load()
        for y in range(h):
            for x in range(w):
                if px_a[x, y] < 160:
                    continue
                r, g, b = px_rgb[x, y]
                mx = max(r, g, b)
                mn = min(r, g, b)
                if mx >= 56 and not (mx <= 115 and (mx - mn) <= 18 and (x < tl[0] or x > tr[0] or y < min(tl[1], tr[1]) * 0.65)):
                    bpx[x, y] = 255

        bright_clean = bright_mask.filter(ImageFilter.MinFilter(size=3)).filter(ImageFilter.MaxFilter(size=3))
        bc_bbox = bright_clean.getbbox()

        if bc_bbox is not None:
            bx0, by0, bx1, by1 = bc_bbox
            bcp = bright_clean.load()

            top_ys: List[int] = []
            x_t0 = max(bx0, int(tl[0] + quad_w * 0.14))
            x_t1 = min(bx1, int(tr[0] - quad_w * 0.24))
            for x in range(x_t0, max(x_t0 + 1, x_t1), 2):
                for y in range(by0, min(h, int(min(tl[1], tr[1])))):
                    if bcp[x, y] > 0:
                        top_ys.append(y)
                        break
            if top_ys:
                top_ys.sort()
                cy0 = float(top_ys[len(top_ys) // 3])
            else:
                cy0 = float(by0)

            bot_ys: List[int] = []
            x_b0 = max(bx0, int(bl[0] + quad_w * 0.20))
            x_b1 = min(bx1, int(br[0] - quad_w * 0.04))
            for x in range(x_b0, max(x_b0 + 1, x_b1), 2):
                for y in range(by1 - 1, max(0, int(max(bl[1], br[1]))), -1):
                    if bcp[x, y] > 0:
                        bot_ys.append(y)
                        break
            if bot_ys:
                bot_ys.sort()
                cy1 = float(bot_ys[int(len(bot_ys) * 0.72)])
            else:
                cy1 = float(by1)

            cx0 = max(float(bx0), min(tl[0], bl[0]) - quad_w * 0.048)
            cx1 = min(float(bx1), max(tr[0], br[0]) + quad_w * 0.042)
            left_bright = [
                x
                for y in range(int(cy0 + h * 0.15), int(cy1 - h * 0.15), 4)
                for x in range(bx0, min(w, int(tl[0])))
                if bcp[x, y] > 0
            ]
            if left_bright:
                cx0 = min(cx0, max(float(bx0), float(min(left_bright)) - 2.0))

            pad = 4
            m2x = Image.new("L", ((w + pad * 2) * 2, (h + pad * 2) * 2), 0)
            rad = max(8, int((cx1 - cx0) * 0.045))
            ImageDraw.Draw(m2x).rounded_rectangle(
                ((cx0 + pad) * 2.0, (cy0 + pad) * 2.0, (cx1 + pad) * 2.0, (cy1 + pad) * 2.0),
                radius=rad * 2,
                fill=255,
            )
            rect_mask = m2x.resize((w + pad * 2, h + pad * 2), _resampling("LANCZOS"))

            glow_pad = Image.new("L", (w + pad * 2, h + pad * 2), 0)
            glow_pad.paste(bright_clean.filter(ImageFilter.MaxFilter(size=5)), (pad, pad))
            glow_pad = glow_pad.filter(ImageFilter.GaussianBlur(radius=0.8))

            padded_card = Image.new("RGBA", (w + pad * 2, h + pad * 2), (0, 0, 0, 0))
            padded_card.paste(rgba, (pad, pad), rgba)
            p_px = padded_card.load()
            r_px = rect_mask.load()
            g_px = glow_pad.load()
            pw, ph = padded_card.size
            for y in range(ph):
                for x in range(pw):
                    r, g, b, a = p_px[x, y]
                    keep_a = max(r_px[x, y], g_px[x, y])
                    na = min(a, keep_a)
                    p_px[x, y] = (r, g, b, na)

            final_bbox = padded_card.getchannel("A").point(lambda a: 255 if a > 14 else 0).getbbox()
            if final_bbox is not None:
                rgba = padded_card.crop(final_bbox)

        return rgba

    def _calibrate_template_layout(self, rgba: Any) -> Dict[str, Any]:
        """在裁除外围杂边后的紧凑模板上，精确标定灰区、名字色带与下方硬币区"""
        assert Image is not None
        w, h = rgba.size
        tl, tr, br, bl = self._detect_gray_quad(rgba)
        quad_w = max(40.0, tr[0] - tl[0])

        # 向内安全收窄灰框左右边缘，防止技能插画超出卡面边框
        inset_l = max(2.0, quad_w * 0.022)
        inset_r = max(2.0, quad_w * 0.032)
        tl = (tl[0] + inset_l, tl[1])
        bl = (bl[0] + inset_l, bl[1])
        tr = (tr[0] - inset_r, tr[1])
        br = (br[0] - inset_r, br[1])
        quad_w = max(40.0, tr[0] - tl[0])

        sw = 160
        sh = max(80, int(round(sw * h / max(1, w))))
        small = rgba.resize((sw, sh), _resampling("BILINEAR"))
        px = small.load()
        sx_scale = w / float(sw)
        sy_scale = h / float(sh)

        # 1) 定位上方斜向名字亮色条带
        x_mid_s = int(round(((tl[0] + tr[0]) * 0.5) / sx_scale))
        y_top_mid_s = int(round(((tl[1] + tr[1]) * 0.5) / sy_scale))
        bright_ys: List[int] = []
        y_scan_hi = max(1, y_top_mid_s - int(sh * 0.015))
        y_scan_lo = max(0, y_top_mid_s - int(sh * 0.16))
        for ys in range(y_scan_lo, y_scan_hi):
            lum_acc = 0.0
            cnt = 0
            for xs in range(max(0, x_mid_s - 18), min(sw, x_mid_s + 19)):
                r, g, b, a = px[xs, ys]
                if a > 160:
                    lum_acc += 0.299 * r + 0.587 * g + 0.114 * b
                    cnt += 1
            if cnt > 0 and (lum_acc / cnt) >= 145.0:
                bright_ys.append(ys)

        if len(bright_ys) >= 2:
            y_rib_mid = ((bright_ys[0] + bright_ys[-1]) * 0.5) * sy_scale
            rib_h = max(h * 0.056, (bright_ys[-1] - bright_ys[0] + 1) * sy_scale)
            dy_rib = y_rib_mid - ((tl[1] + tr[1]) * 0.5)
        else:
            dy_rib = -h * 0.068
            rib_h = h * 0.075

        rib_left = (tl[0], tl[1] + dy_rib)
        rib_right = (tr[0], tr[1] + dy_rib)

        # 2) 底部硬币居中锚点
        frame_bot_y = h * 0.96
        bx_lo = max(0, int(round(bl[0] / sx_scale)))
        bx_hi = min(sw, int(round(br[0] / sx_scale)))
        for ys in range(sh - 1, max(0, int(round(max(bl[1], br[1]) / sy_scale))), -1):
            hit = False
            for xs in range(bx_lo, bx_hi, 2):
                r, g, b, a = px[xs, ys]
                if a >= 180 and max(r, g, b) >= 48:
                    hit = True
                    break
            if hit:
                frame_bot_y = ys * sy_scale
                break

        coin_center = (
            (bl[0] + br[0]) * 0.5,
            min(frame_bot_y - h * 0.055, (max(bl[1], br[1]) + frame_bot_y) * 0.5),
        )

        return {
            "quad": (tl, tr, br, bl),
            "quad_w": quad_w,
            "rib_left": rib_left,
            "rib_right": rib_right,
            "rib_h": rib_h,
            "coin_center": coin_center,
            "frame_bot_y": frame_bot_y,
        }

    @staticmethod
    def _recolor_hue(rgba: Any, target_hue_deg: float, sat_mul: float = 1.0) -> Any:
        assert Image is not None
        out = rgba.copy()
        px = out.load()
        w, h = out.size
        target_h = (target_hue_deg % 360.0) / 360.0
        for y in range(h):
            for x in range(w):
                r, g, b, a = px[x, y]
                if a <= 12:
                    continue
                mx = max(r, g, b)
                mn = min(r, g, b)
                if mx - mn <= 18:
                    continue
                _, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
                if s <= 0.12:
                    continue
                nr, ng, nb = colorsys.hsv_to_rgb(target_h, min(1.0, s * sat_mul), v)
                px[x, y] = (int(nr * 255), int(ng * 255), int(nb * 255), a)
        return out

    @staticmethod
    def _build_procedural_template(kind: str, w: int, h: int) -> Any:
        assert Image is not None and ImageDraw is not None
        palette = {
            "skill1": ((72, 224, 118), (168, 255, 192)),
            "skill2": ((78, 178, 255), (176, 232, 255)),
            "skill3": ((184, 110, 255), (226, 186, 255)),
            "special": ((248, 66, 108), (255, 222, 236)),
            "derived": ((242, 184, 58), (255, 236, 148)),
        }
        accent, ribbon_c = palette.get(kind, palette["skill1"])
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)

        rad = max(10, int(w * 0.055))
        draw.rounded_rectangle((3, 3, w - 4, h - 4), radius=rad, fill=(10, 12, 16, 245), outline=(*accent, 235), width=max(2, w // 70))
        draw.rounded_rectangle((7, 7, w - 8, h - 8), radius=max(6, rad - 3), outline=(*accent, 110), width=1)

        tl, tr, br, bl = (w * 0.06, h * 0.31), (w * 0.94, h * 0.22), (w * 0.93, h * 0.65), (w * 0.07, h * 0.74)
        draw.polygon([tl, tr, br, bl], fill=(74, 74, 78, 255), outline=(14, 14, 18, 255))

        rib_pts = [
            (tl[0] - 2, tl[1] - h * 0.100),
            (tr[0] + 2, tr[1] - h * 0.100),
            (tr[0] + 2, tr[1] - h * 0.018),
            (tl[0] - 2, tl[1] - h * 0.018),
        ]
        draw.polygon(rib_pts, fill=(*ribbon_c, 255), outline=(*accent, 245))
        return img

    def _get_template_and_layout(self, kind: str, target_w: int, target_h: int) -> Tuple[Any, Dict[str, Any]]:
        assert Image is not None
        key = (kind, int(target_w), int(target_h))
        if key in self._template_cache:
            return self._template_cache[key]

        bare_map = {"skill1": "1", "skill2": "2", "skill3": "3"}
        path = self._find_ui_asset(f"tpl:{kind}", self.TEMPLATE_ALIASES[kind], allow_bare_num=bare_map.get(kind))

        base_rgba: Optional[Any] = None
        if path is not None:
            try:
                with Image.open(path) as im:
                    base_rgba = self._clean_template_alpha(im.convert("RGBA"))
            except Exception:
                base_rgba = None

        if base_rgba is None:
            src_kind: Optional[str] = None
            hue_target = 278.0
            sat_mul = 1.05
            if kind == "skill3":
                hue_target, sat_mul = 276.0, 1.08
                for cand in ("skill2", "skill1"):
                    if self._find_ui_asset(f"tpl:{cand}", self.TEMPLATE_ALIASES[cand], allow_bare_num=bare_map.get(cand)) is not None:
                        src_kind = cand
                        break
            elif kind == "derived":
                hue_target, sat_mul = 42.0, 1.05
                for cand in ("skill1", "skill2"):
                    if self._find_ui_asset(f"tpl:{cand}", self.TEMPLATE_ALIASES[cand], allow_bare_num=bare_map.get(cand)) is not None:
                        src_kind = cand
                        break
            elif kind == "special":
                hue_target, sat_mul = 342.0, 1.10
                for cand in ("skill2", "skill1"):
                    if self._find_ui_asset(f"tpl:{cand}", self.TEMPLATE_ALIASES[cand], allow_bare_num=bare_map.get(cand)) is not None:
                        src_kind = cand
                        break
            elif kind == "skill2":
                hue_target, sat_mul = 212.0, 1.05
                if self._find_ui_asset("tpl:skill1", self.TEMPLATE_ALIASES["skill1"], allow_bare_num="1") is not None:
                    src_kind = "skill1"

            if src_kind is not None:
                src_path = self._find_ui_asset(f"tpl:{src_kind}", self.TEMPLATE_ALIASES[src_kind], allow_bare_num=bare_map.get(src_kind))
                if src_path is not None:
                    try:
                        with Image.open(src_path) as im:
                            cleaned = self._clean_template_alpha(im.convert("RGBA"))
                        scaled = cleaned.resize((target_w, target_h), _resampling("LANCZOS"))
                        base_rgba = self._recolor_hue(scaled, hue_target, sat_mul=sat_mul)
                    except Exception:
                        base_rgba = None

        if base_rgba is None:
            base_rgba = self._build_procedural_template(kind, target_w, target_h)

        if base_rgba.size != (target_w, target_h):
            base_rgba = base_rgba.resize((target_w, target_h), _resampling("LANCZOS"))

        layout = self._calibrate_template_layout(base_rgba)
        if len(self._template_cache) > 24:
            self._template_cache.clear()
        self._template_cache[key] = (base_rgba, layout)
        return base_rgba, layout

    # ------------------------------------------------------------------
    # 卡面合成（贴入灰区插画、斜向技能名、底部硬币）
    # ------------------------------------------------------------------
    @staticmethod
    def _draw_coin_glyph(draw: Any, cx: float, cy: float, r: float, unbreakable: bool) -> None:
        if unbreakable:
            fill_c = (212, 46, 62, 255)
            rim_c = (255, 168, 176, 255)
            in_c = (118, 16, 28, 235)
            glint_c = (255, 224, 228, 185)
        else:
            fill_c = (224, 170, 56, 255)
            rim_c = (255, 234, 152, 255)
            in_c = (132, 88, 18, 230)
            glint_c = (255, 248, 210, 185)

        draw.ellipse((cx - r - 1.5, cy - r - 1.5, cx + r + 1.5, cy + r + 1.5), fill=(0, 0, 0, 190))
        w_rim = max(1, int(round(r * 0.18)))
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=fill_c, outline=rim_c, width=w_rim)
        ri = max(2.0, r * 0.56)
        draw.ellipse((cx - ri, cy - ri, cx + ri, cy + ri), outline=in_c, width=max(1, int(round(r * 0.12))))
        draw.arc(
            (cx - r * 0.72, cy - r * 0.72, cx + r * 0.72, cy + r * 0.72),
            start=205,
            end=295,
            fill=glint_c,
            width=max(1, int(round(r * 0.14))),
        )

    def _paint_skill_art_into_quad(
        self,
        card_img: Any,
        layout: Dict[str, Any],
        actor: Optional[Character],
        skill: Skill,
        kind: str,
    ) -> None:
        assert Image is not None and ImageDraw is not None and ImageOps is not None and ImageFilter is not None
        tl, tr, br, bl = layout["quad"]
        xs = [tl[0], tr[0], br[0], bl[0]]
        ys = [tl[1], tr[1], br[1], bl[1]]
        qx0 = max(0, int(math.floor(min(xs))))
        qy0 = max(0, int(math.floor(min(ys))))
        qx1 = min(card_img.width, int(math.ceil(max(xs))))
        qy1 = min(card_img.height, int(math.ceil(max(ys))))
        qw = max(8, qx1 - qx0)
        qh = max(8, qy1 - qy0)

        rel_poly = [
            (tl[0] - qx0, tl[1] - qy0),
            (tr[0] - qx0, tr[1] - qy0),
            (br[0] - qx0, br[1] - qy0),
            (bl[0] - qx0, bl[1] - qy0),
        ]
        mask_2x = Image.new("L", (qw * 2, qh * 2), 0)
        ImageDraw.Draw(mask_2x).polygon([(p[0] * 2.0, p[1] * 2.0) for p in rel_poly], fill=255)
        poly_mask = mask_2x.resize((qw, qh), _resampling("LANCZOS"))

        art_path, is_card_art = self._find_skill_art_path(actor, skill)
        patch = Image.new("RGBA", (qw, qh), (48, 50, 56, 255))

        tint_map = {
            "skill1": (44, 64, 52),
            "skill2": (40, 58, 76),
            "skill3": (62, 46, 78),
            "special": (74, 38, 54),
            "derived": (74, 62, 36),
        }
        tr_c, tg_c, tb_c = tint_map.get(kind, (54, 56, 64))
        bg_draw = ImageDraw.Draw(patch)
        bg_draw.rectangle((0, 0, qw, qh), fill=(26, 27, 32, 255))
        cx_p, cy_p = qw * 0.5, qh * 0.52
        for step in range(5, 0, -1):
            frac = step / 5.0
            rx, ry = qw * 0.52 * frac, qh * 0.52 * frac
            k = 1.0 - frac
            col = (
                int(26 + (tr_c - 26) * k),
                int(27 + (tg_c - 27) * k),
                int(32 + (tb_c - 32) * k),
                255,
            )
            bg_draw.ellipse((cx_p - rx, cy_p - ry, cx_p + rx, cy_p + ry), fill=col)

        if art_path is not None:
            try:
                with Image.open(art_path) as im:
                    art_rgba = im.convert("RGBA")
                alpha_ch = art_rgba.getchannel("A")
                amin, _ = alpha_ch.getextrema()
                opaque_like = is_card_art and amin >= 220

                if not opaque_like and amin < 220:
                    abbox = alpha_ch.point(lambda a: 255 if a > 12 else 0).getbbox()
                    if abbox is not None:
                        art_rgba = art_rgba.crop(abbox)
                    a_hist = art_rgba.getchannel("A").histogram()
                    trans_px = sum(a_hist[:200])
                    tot_px = max(1, art_rgba.width * art_rgba.height)
                    opaque_like = (trans_px / tot_px) < 0.12

                if opaque_like:
                    fitted = ImageOps.fit(art_rgba, (qw, qh), method=_resampling("LANCZOS"))
                    patch.paste(fitted, (0, 0), fitted)
                else:
                    iw, ih = art_rgba.size
                    if iw > 0 and ih > 0:
                        sc = min((qw * 0.94) / iw, (qh * 0.96) / ih)
                        nw, nh = max(1, int(round(iw * sc))), max(1, int(round(ih * sc)))
                        spr = art_rgba.resize((nw, nh), _resampling("LANCZOS"))
                        patch.paste(spr, ((qw - nw) // 2, (qh - nh) // 2), spr)
            except Exception:
                pass

        pdraw = ImageDraw.Draw(patch)
        pdraw.line([rel_poly[0], rel_poly[1]], fill=(10, 10, 14, 220), width=max(2, qh // 42))
        pdraw.line([rel_poly[3], rel_poly[2]], fill=(8, 8, 12, 235), width=max(2, qh // 38))
        pdraw.line([rel_poly[0], rel_poly[3]], fill=(10, 10, 14, 210), width=max(1, qw // 90))
        pdraw.line([rel_poly[1], rel_poly[2]], fill=(10, 10, 14, 210), width=max(1, qw // 90))

        card_img.paste(patch, (qx0, qy0), poly_mask)

    def _compose_full_card_rgba(
        self,
        actor: Optional[Character],
        skill: Skill,
        full_w: int,
        full_h: int,
    ) -> Any:
        assert Image is not None and ImageDraw is not None
        kind, _ = self.classify_skill_card(actor, skill)
        base_tpl, layout = self._get_template_and_layout(kind, full_w, full_h)
        card = base_tpl.copy()

        # 1) 中间灰色插画区
        self._paint_skill_art_into_quad(card, layout, actor, skill, kind)

        draw = ImageDraw.Draw(card)

        # 2) 上方斜向色带技能名称
        rlx, rly = layout["rib_left"]
        rrx, rry = layout["rib_right"]
        rib_h = layout["rib_h"]
        rib_len = max(40.0, math.hypot(rrx - rlx, rry - rly))
        tilt_deg = math.degrees(math.atan2(-(rry - rly), rrx - rlx))

        sk_name = str(getattr(skill, "name", "") or "技能")
        tmp_w = max(80, int(round(rib_len * 1.10)))
        tmp_h = max(32, int(round(rib_h * 2.2)))
        txt_tmp = Image.new("RGBA", (tmp_w, tmp_h), (0, 0, 0, 0))
        tdraw = ImageDraw.Draw(txt_tmp)

        f_sz = max(11, int(round(rib_h * 0.70)))
        f_name = self.get_pil_font(f_sz, True)
        max_text_w = rib_len * 0.86
        while f_sz > 10:
            f_name = self.get_pil_font(f_sz, True)
            if hasattr(tdraw, "textbbox"):
                bx0, _, bx1, _ = tdraw.textbbox((0, 0), sk_name, font=f_name)
                tw = bx1 - bx0
            else:
                tw, _ = tdraw.textsize(sk_name, font=f_name)
            if tw <= max_text_w:
                break
            f_sz -= 1

        try:
            tdraw.text((tmp_w * 0.5, tmp_h * 0.5), sk_name, font=f_name, fill=(16, 14, 20, 255), anchor="mm")
        except Exception:
            tdraw.text((tmp_w * 0.2, tmp_h * 0.2), sk_name, font=f_name, fill=(16, 14, 20, 255))

        rot_txt = txt_tmp.rotate(tilt_deg, expand=True, resample=_resampling("BICUBIC"))
        rib_mx = (rlx + rrx) * 0.5
        rib_my = (rly + rry) * 0.5
        card.paste(
            rot_txt,
            (int(round(rib_mx - rot_txt.width * 0.5)), int(round(rib_my - rot_txt.height * 0.5))),
            rot_txt,
        )

        # 3) 最下方硬币摆放（有多少枚硬币就摆多少枚）
        coins = list(getattr(skill, "coins", ()) or ())
        n_coins = len(coins)
        if n_coins > 0:
            coin_cx, coin_cy = layout["coin_center"]
            quad_w = layout["quad_w"]
            is_skill_unb = bool(getattr(skill, "unbreakable", False))
            if n_coins <= 6:
                coin_r = max(5.0, min(full_w * 0.056, (quad_w * 0.84) / max(1.0, n_coins * 2.50)))
                step = coin_r * 2.42
                sx = coin_cx - ((n_coins - 1) * step) * 0.5
                for ci, c_obj in enumerate(coins):
                    self._draw_coin_glyph(
                        draw,
                        sx + ci * step,
                        coin_cy,
                        coin_r,
                        bool(is_skill_unb or getattr(c_obj, "unbreakable", False)),
                    )
            else:
                show_coins = coins[:12]
                coin_r = max(4.0, min(full_w * 0.040, (quad_w * 0.84) / (6 * 2.50)))
                step = coin_r * 2.38
                row_gap = coin_r * 2.25
                rows = (show_coins[:6], show_coins[6:])
                for r_i, row_coins in enumerate(rows):
                    if not row_coins:
                        continue
                    ry = coin_cy + (r_i - 0.5) * row_gap
                    sx = coin_cx - ((len(row_coins) - 1) * step) * 0.5
                    for ci, c_obj in enumerate(row_coins):
                        self._draw_coin_glyph(
                            draw,
                            sx + ci * step,
                            ry,
                            coin_r,
                            bool(is_skill_unb or getattr(c_obj, "unbreakable", False)),
                        )

        return card

    # ------------------------------------------------------------------
    # 对外渲染接口（支持 60fps 悬停放大 + 倾斜插值缓存）
    # ------------------------------------------------------------------
    def get_card_frame_photo(
        self,
        actor: Optional[Character],
        skill: Skill,
        card_w: int,
        card_h: int,
        hover_t: float,
        max_scale: float = 1.30,
    ) -> Optional[Tuple[Any, int, int]]:
        if not _HAS_PIL or Image is None or ImageTk is None:
            return None

        card_w = max(90, int(card_w))
        card_h = max(112, int(card_h))
        full_w = max(110, int(round(card_w * max_scale)))
        full_h = max(136, int(round(card_h * max_scale)))

        art_path, _ = self._find_skill_art_path(actor, skill)
        kind, _ = self.classify_skill_card(actor, skill)
        coins_sig = tuple(
            bool(getattr(skill, "unbreakable", False) or getattr(c, "unbreakable", False))
            for c in (getattr(skill, "coins", ()) or ())
        )
        full_key = (
            id(actor) if actor else 0,
            getattr(skill, "skill_id", ""),
            getattr(skill, "name", ""),
            kind,
            coins_sig,
            str(art_path) if art_path else "",
            full_w,
            full_h,
        )
        if full_key not in self._card_full_cache:
            if len(self._card_full_cache) > 64:
                self._card_full_cache.clear()
            self._card_full_cache[full_key] = self._compose_full_card_rgba(
                actor, skill, full_w, full_h
            )

        base_full = self._card_full_cache[full_key]
        q_step = max(0, min(10, int(round(max(0.0, min(1.0, hover_t)) * 10.0))))
        frame_key = (full_key, q_step)
        if frame_key in self._card_frame_cache:
            return self._card_frame_cache[frame_key]

        t = q_step / 10.0
        u = 1.0 - (1.0 - t) ** 3
        scale = 1.0 + (max_scale - 1.0) * u
        angle = -4.5 * (1.0 - u)

        cur_w = max(48, int(round(card_w * scale)))
        cur_h = max(60, int(round(card_h * scale)))
        resamp = _resampling("LANCZOS") if q_step in (0, 10) else _resampling("BILINEAR")
        im = base_full if (cur_w == full_w and cur_h == full_h) else base_full.resize((cur_w, cur_h), resamp)

        if abs(angle) > 0.15:
            im = im.rotate(angle, expand=True, resample=_resampling("BICUBIC"))

        photo = ImageTk.PhotoImage(im)
        if len(self._card_frame_cache) > 220:
            self._card_frame_cache.clear()
        self._card_frame_cache[frame_key] = (photo, im.width, im.height)
        return self._card_frame_cache[frame_key]
