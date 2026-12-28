from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path
from typing import Any, List, Optional

from .math_utils import floor_val
from .models import Character


def resolve_character_path(
    file_input: str | Path, search_dir: Optional[str | Path] = None
) -> Path:
    """
    智能解析角色卡文件名：
    支持传入 'flame_knight'、'flame_knight.py' 或完整/相对路径。
    """
    raw = str(file_input).strip().strip('"').strip("'")
    if not raw:
        raise FileNotFoundError("文件名为空")

    candidates: List[Path] = []
    p = Path(raw)
    candidates.append(p)
    if p.suffix != ".py":
        candidates.append(Path(f"{raw}.py"))

    if search_dir is not None:
        sdir = Path(search_dir)
        candidates.append(sdir / raw)
        if p.suffix != ".py":
            candidates.append(sdir / f"{raw}.py")

    for c in candidates:
        if c.exists() and c.is_file():
            return c.resolve()

    raise FileNotFoundError(f"找不到角色卡文件: {file_input}")


def _accepts_kwarg(fn: Any, kw: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
    return kw in sig.parameters


def load_character_from_file(
    file_path: str | Path,
    team: str = "P1",
    search_dir: Optional[str | Path] = None,
    **kwargs: Any,
) -> Character:
    """
    从外部 .py 文件动态加载角色卡。
    支持参数/模块常量：
      - ACTION_SLOTS / action_slots
      - SCALE_SKILLS_BY_ACTION_SLOTS / scale_skills_by_action_slots
      - IS_NEUTRAL / is_neutral
      - IS_SPECIAL_UNIT / is_special_unit
      - IS_UNCONTROLLABLE / is_uncontrollable
      - INFINITE_SKILLS / infinite_skills
      - ALLOW_SKIP_ACTION / allow_skip_action
    """
    path = resolve_character_path(file_path, search_dir=search_dir)

    module_name = f"ext_char_{path.stem}_{abs(hash(str(path)))}"
    spec = importlib.util.spec_from_file_location(module_name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载角色模块: {path}")

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    override_slots = kwargs.get("action_slots", None)
    override_scale = kwargs.get("scale_skills_by_action_slots", None)
    override_neutral = kwargs.get("is_neutral", None)
    override_special = kwargs.get("is_special_unit", None)
    override_uncontrollable = kwargs.get("is_uncontrollable", None)
    override_infinite = kwargs.get("infinite_skills", None)
    override_allow_skip = kwargs.get("allow_skip_action", None)

    optional_keys = (
        "action_slots",
        "scale_skills_by_action_slots",
        "is_neutral",
        "is_special_unit",
        "is_uncontrollable",
        "infinite_skills",
        "allow_skip_action",
    )

    char: Optional[Character] = None
    if hasattr(module, "create_character") and callable(module.create_character):
        call_kwargs = dict(kwargs)
        for opt_key in optional_keys:
            if opt_key in call_kwargs and not _accepts_kwarg(module.create_character, opt_key):
                call_kwargs.pop(opt_key)
        char = module.create_character(team=team, **call_kwargs)
        if not isinstance(char, Character):
            raise TypeError(f"{path} 的 create_character 必须返回 Character 实例")
    else:
        for attr in vars(module).values():
            if isinstance(attr, type) and issubclass(attr, Character) and attr is not Character:
                call_kwargs = dict(kwargs)
                for opt_key in optional_keys:
                    if opt_key in call_kwargs and not _accepts_kwarg(attr.__init__, opt_key):
                        call_kwargs.pop(opt_key)
                char = attr(team=team, **call_kwargs)
                break

    if char is None:
        raise ValueError(f"{path} 中未找到 create_character 函数或 Character 子类")

    if override_slots is not None:
        char.action_slots = max(1, floor_val(override_slots))
    elif hasattr(module, "ACTION_SLOTS") and getattr(char, "action_slots", 1) == 1:
        char.action_slots = max(1, floor_val(getattr(module, "ACTION_SLOTS")))
    else:
        char.action_slots = max(1, floor_val(getattr(char, "action_slots", 1)))
    char.ensure_slot_skills()

    if override_scale is not None:
        char.scale_skills_by_action_slots = bool(override_scale)
    elif hasattr(module, "SCALE_SKILLS_BY_ACTION_SLOTS") and getattr(
        char, "scale_skills_by_action_slots", True
    ) is True:
        char.scale_skills_by_action_slots = bool(
            getattr(module, "SCALE_SKILLS_BY_ACTION_SLOTS")
        )
    else:
        char.scale_skills_by_action_slots = bool(
            getattr(char, "scale_skills_by_action_slots", True)
        )

    if override_neutral is not None:
        char.is_neutral = bool(override_neutral)
    elif hasattr(module, "IS_NEUTRAL") and not getattr(char, "is_neutral", False):
        char.is_neutral = bool(getattr(module, "IS_NEUTRAL"))
    else:
        char.is_neutral = bool(getattr(char, "is_neutral", False))

    if char.is_neutral:
        char.team = "中立"

    if override_special is not None:
        char.is_special_unit = bool(override_special)
    elif hasattr(module, "IS_SPECIAL_UNIT") and not getattr(char, "is_special_unit", False):
        char.is_special_unit = bool(getattr(module, "IS_SPECIAL_UNIT"))
    else:
        char.is_special_unit = bool(getattr(char, "is_special_unit", False))

    if override_uncontrollable is not None:
        char.is_uncontrollable = bool(override_uncontrollable)
    elif hasattr(module, "IS_UNCONTROLLABLE") and not getattr(char, "is_uncontrollable", False):
        char.is_uncontrollable = bool(getattr(module, "IS_UNCONTROLLABLE"))
    else:
        char.is_uncontrollable = bool(getattr(char, "is_uncontrollable", False))

    if override_infinite is not None:
        char.infinite_skills = bool(override_infinite)
    elif hasattr(module, "INFINITE_SKILLS"):
        char.infinite_skills = bool(getattr(module, "INFINITE_SKILLS"))
    elif not getattr(char, "_infinite_skills_explicit", False):
        char.infinite_skills = bool(getattr(char, "infinite_skills", False) or char.is_uncontrollable)

    if override_allow_skip is not None:
        char.allow_skip_action = bool(override_allow_skip)
    elif hasattr(module, "ALLOW_SKIP_ACTION"):
        char.allow_skip_action = bool(getattr(module, "ALLOW_SKIP_ACTION"))
    elif not getattr(char, "_allow_skip_explicit", False):
        char.allow_skip_action = bool(getattr(char, "allow_skip_action", False) or char.is_uncontrollable)

    return char


def load_characters_from_dir(dir_path: str | Path) -> List[tuple[Path, str]]:
    """扫描目录下所有合法外置角色 .py 文件"""
    p = Path(dir_path)
    if not p.exists():
        return []
    files = sorted(f for f in p.glob("*.py") if not f.name.startswith("_"))
    return [(f, f.stem) for f in files]
