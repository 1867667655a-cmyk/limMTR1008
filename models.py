from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Set, Tuple

from .events import EventContext, EventType
from .math_utils import floor_mul, floor_val

if TYPE_CHECKING:
    from .combat import CombatEngine


@dataclass
class Coin:
    """变动值（硬币）"""
    value: int
    probability: float = 0.5
    label: str = ""
    unbreakable: bool = False  # 是否为不可摧毁变动值
    on_roll: Optional[Callable[..., None]] = None

    def clone(self) -> "Coin":
        return Coin(
            value=self.value,
            probability=self.probability,
            label=self.label,
            unbreakable=self.unbreakable,
            on_roll=self.on_roll,
        )


@dataclass
class DamageContext:
    attacker: Optional["Character"]
    target: "Character"
    raw_damage: int
    damage: int
    skill: Optional["Skill"] = None
    source_type: str = "skill"  # "skill" | "dot_*" | "pursuit" | "unbreakable" | "aoe" | "bonus"
    trigger_on_hit_statuses: bool = True
    allow_breath: bool = True
    is_dot: bool = False
    is_bonus_damage: bool = False
    ignore_protection_fragile: bool = False  # True 时无视易损与守护
    cancelled: bool = False
    extra: Dict[str, Any] = field(default_factory=dict)

    def add_flat(self, amount: int) -> None:
        self.damage = floor_val(self.damage + amount)

    def mul_percent(self, percent: int) -> None:
        self.damage = floor_mul(self.damage, percent, 100)

    def mul_ratio(self, numerator: int, denominator: int) -> None:
        self.damage = floor_mul(self.damage, numerator, denominator)


class Skill:
    """技能基类"""

    def __init__(
        self,
        skill_id: str,
        name: str,
        tier: Any = 1,
        base_power: int = 0,
        coins: Optional[List[Coin]] = None,
        target_type: str = "single_enemy",
        clashable: bool = True,
        unbreakable: bool = False,              # True 表示整个技能为不可摧毁技能
        is_aoe: Optional[bool] = None,          # True 表示群攻技能（默认按 target_type / clash_aoe / indiscriminate 自动识别）
        clash_aoe: bool = False,                # True 表示拼点群攻（先与1人拼点，胜出直接释放群攻）
        indiscriminate: Optional[bool] = None,  # True 表示无差别攻击（同时攻击敌人与队友）
        allow_ally_target: Optional[bool] = None,  # None=跟随引擎设置；True=允许选队友；False=禁止选队友
        tags: Optional[Set[str]] = None,
        extra_data: Optional[Dict[str, Any]] = None,
        description: str = "",                  # 技能介绍
    ):
        self.skill_id = skill_id
        self.name = name
        self.tier = tier
        self.base_power = base_power
        self.coins: List[Coin] = coins if coins is not None else []
        self.target_type = target_type
        self.clashable = clashable
        self.unbreakable = unbreakable
        self.clash_aoe: bool = bool(clash_aoe)
        self.indiscriminate: bool = (
            (target_type == "all_others")
            if indiscriminate is None
            else bool(indiscriminate)
        )
        self.is_aoe: bool = (
            (
                self.clash_aoe
                or self.indiscriminate
                or target_type in ("all_enemies", "all_allies", "all_other_allies", "all_others", "aoe")
            )
            if is_aoe is None
            else bool(is_aoe)
        )
        self.allow_ally_target: Optional[bool] = allow_ally_target
        self.tags: Set[str] = set(tags) if tags else set()
        self.extra_data: Dict[str, Any] = dict(extra_data) if extra_data else {}
        self.description: str = description

    def has_unbreakable(self) -> bool:
        return self.unbreakable or any(c.unbreakable for c in self.coins)

    def format_formula(self) -> str:
        if not self.coins:
            formula = f"{self.base_power}[不可摧毁]" if self.unbreakable else f"{self.base_power}"
        else:
            parts = []
            for c in self.coins:
                s = f"+{c.value}" if c.value >= 0 else f"{c.value}"
                if c.unbreakable and not self.unbreakable:
                    s += "[固]"
                parts.append(s)
            formula = f"{self.base_power}{''.join(parts)}"
            if self.unbreakable:
                formula += "[不可摧毁]"

        if self.clash_aoe and self.indiscriminate:
            formula += "[无差别拼点群攻]"
        elif self.clash_aoe:
            formula += "[拼点群攻]"
        elif self.is_aoe and self.indiscriminate:
            formula += "[无差别群攻]"
        elif self.is_aoe:
            formula += "[群攻]"
        return formula

    def get_description(self) -> str:
        """获取技能介绍：优先显式 description，其次 extra_data['description']，最后读取子类 docstring"""
        desc = (getattr(self, "description", "") or "").strip()
        if desc:
            return desc
        extra_desc = (self.extra_data.get("description") or "").strip() if self.extra_data else ""
        if extra_desc:
            return extra_desc
        if type(self) is not Skill:
            doc = inspect.getdoc(type(self))
            if doc:
                return doc.strip()
        return "暂无技能介绍。"

    def clone(self) -> "Skill":
        cls = self.__class__
        if cls is Skill:
            return Skill(
                skill_id=self.skill_id,
                name=self.name,
                tier=self.tier,
                base_power=self.base_power,
                coins=[c.clone() for c in self.coins],
                target_type=self.target_type,
                clashable=self.clashable,
                unbreakable=self.unbreakable,
                is_aoe=self.is_aoe,
                clash_aoe=self.clash_aoe,
                indiscriminate=self.indiscriminate,
                allow_ally_target=self.allow_ally_target,
                tags=set(self.tags),
                extra_data=dict(self.extra_data),
                description=self.description,
            )
        obj = cls.__new__(cls)
        obj.__dict__.update(self.__dict__)
        obj.coins = [c.clone() for c in self.coins]
        obj.tags = set(self.tags)
        obj.extra_data = dict(self.extra_data)
        obj.description = getattr(self, "description", "")
        return obj

    # ---- 钩子方法 ----
    def can_use(self, engine: "CombatEngine", actor: "Character") -> bool:
        return True

    def on_select(self, engine: "CombatEngine", action: "Action") -> None:
        pass

    def on_before_roll(
        self, engine: "CombatEngine", actor: "Character", roll_state: Dict[str, Any]
    ) -> None:
        pass

    def on_after_roll(
        self, engine: "CombatEngine", actor: "Character", roll_state: Dict[str, Any]
    ) -> None:
        pass

    def on_clash_start(
        self, engine: "CombatEngine", self_action: "Action", opp_action: "Action"
    ) -> None:
        pass

    def on_clash_win(
        self, engine: "CombatEngine", self_action: "Action", opp_action: "Action", roll_value: int
    ) -> None:
        pass

    def on_clash_lose(
        self, engine: "CombatEngine", self_action: "Action", opp_action: "Action", roll_value: int
    ) -> None:
        pass

    def on_unopposed_start(self, engine: "CombatEngine", action: "Action") -> None:
        pass

    def on_unbreakable_attack_start(self, engine: "CombatEngine", action: "Action") -> None:
        pass

    def on_aoe_start(self, engine: "CombatEngine", action: "Action") -> None:
        pass

    def on_aoe_end(
        self, engine: "CombatEngine", action: "Action", hit_targets: List["Character"]
    ) -> None:
        pass

    def modify_damage(
        self, engine: "CombatEngine", action: "Action", dmg_ctx: DamageContext
    ) -> None:
        pass

    def on_hit(
        self, engine: "CombatEngine", action: "Action", target: "Character", dmg_ctx: DamageContext
    ) -> None:
        pass

    def on_attack_end(self, engine: "CombatEngine", action: "Action") -> None:
        pass

    def __repr__(self) -> str:
        return f"<Skill {self.name}({self.format_formula()})>"


@dataclass
class Action:
    actor: "Character"
    skill: Optional[Skill]
    targets: List["Character"] = field(default_factory=list)
    consume_from_hand: bool = True
    is_pursuit: bool = False
    is_unbreakable_attack: bool = False
    clashable: bool = True
    cancelled: bool = False
    extra: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def skip(cls, actor: "Character", reason: str = "") -> "Action":
        """构造一个本槽位不使用任何技能（跳过/待机）的行动"""
        extra: Dict[str, Any] = {"skipped": True}
        if reason:
            extra["skip_reason"] = reason
        return cls(
            actor=actor,
            skill=None,
            targets=[],
            consume_from_hand=False,
            clashable=False,
            extra=extra,
        )
class Passive:
    """角色被动/特性基类"""

    def __init__(self, name: str, description: str = ""):
        self.name = name
        self.description = description
        self.owner: Optional["Character"] = None
        self.last_triggered_turn: int = -1
        self.last_triggered_round: int = -1
        self._listener_ids: List[int] = []

    def get_description(self) -> str:
        """获取被动介绍：优先显式 description，其次子类 docstring"""
        desc = (getattr(self, "description", "") or "").strip()
        if desc:
            return desc
        if type(self) is not Passive:
            doc = inspect.getdoc(type(self))
            if doc:
                return doc.strip()
        return "暂无被动介绍。"

    def bind(
        self,
        engine: "CombatEngine",
        event_type: EventType,
        callback: Callable[[EventContext], None],
        priority: int = 0,
    ) -> None:
        lid = engine.events.subscribe(event_type, callback, priority=priority, owner=self)
        self._listener_ids.append(lid)

    def on_register(self, engine: "CombatEngine", owner: "Character") -> None:
        self.owner = owner

    def on_unregister(self, engine: "CombatEngine", owner: "Character") -> None:
        engine.events.unsubscribe_by_owner(self)
        self._listener_ids.clear()
        self.owner = None

    def is_active(self, engine: "CombatEngine", owner: "Character") -> bool:
        return False

    def is_triggered(self, engine: "CombatEngine", owner: "Character") -> bool:
        if type(self).is_active is not Passive.is_active:
            return self.is_active(engine, owner)
        return self.last_triggered_turn == engine.global_turn

    def notify_triggered(
        self,
        engine: "CombatEngine",
        detail: str = "",
        log: bool = True,
    ) -> None:
        self.last_triggered_turn = engine.global_turn
        self.last_triggered_round = engine.round_num
        engine.events.emit(
            EventType.PASSIVE_TRIGGERED,
            engine,
            passive=self,
            owner=self.owner,
            detail=detail,
        )
        if log:
            owner_prefix = f"[{self.owner.name}] " if self.owner else ""
            suffix = f"（{detail}）" if detail else ""
            engine.log(f"  {owner_prefix}当前触发被动：{self.name}{suffix}")


class StatusEffect:
    """状态效果基类"""

    def __init__(
        self,
        name: str,
        stacks: int = 1,
        category: str = "neutral",  # "buff" | "debuff" | "neutral"
        data: Optional[Dict[str, Any]] = None,
    ):
        self.name = name
        self.stacks = floor_val(stacks)
        self.category = category
        self.data: Dict[str, Any] = dict(data) if data else {}
        self.owner: Optional["Character"] = None
        self._listener_ids: List[int] = []

    @property
    def is_buff(self) -> bool:
        return self.category == "buff"

    @property
    def is_debuff(self) -> bool:
        return self.category == "debuff"

    def bind(
        self,
        engine: "CombatEngine",
        event_type: EventType,
        callback: Callable[[EventContext], None],
        priority: int = 0,
    ) -> None:
        lid = engine.events.subscribe(event_type, callback, priority=priority, owner=self)
        self._listener_ids.append(lid)

    def on_attach(self, engine: "CombatEngine", owner: "Character") -> None:
        self.owner = owner

    def on_reapply(self, engine: "CombatEngine", add_stacks: int, extra: Dict[str, Any]) -> None:
        self.stacks = floor_val(self.stacks + add_stacks)

    def on_detach(self, engine: "CombatEngine") -> None:
        engine.events.unsubscribe_by_owner(self)
        self._listener_ids.clear()
        self.owner = None
NEUTRAL_TEAM_NAMES = {"NEUTRAL", "中立", "中立单位"}

class Character:
    """角色实体"""

    def __init__(
        self,
        char_id: str,
        name: str,
        team: str,
        max_hp: int = 100,
        hp: Optional[int] = None,
        skill_template: Optional[List[Tuple[Skill, int]]] = None,
        passives: Optional[List[Passive]] = None,
        action_slots: int = 1,
        scale_skills_by_action_slots: bool = True,
        is_neutral: Optional[bool] = None,
        custom_state: Optional[Dict[str, Any]] = None,
        bgm_tracks: Optional[List[Any]] = None,
        extra_skills: Optional[List[Skill]] = None,
        is_special_unit: bool = False,
        is_uncontrollable: bool = False,
        infinite_skills: Optional[bool] = None,
        allow_skip_action: Optional[bool] = None,
        fixed_selector: Optional[Callable[..., Optional[Action]]] = None,
    ):
        self.char_id = char_id
        self.name = name
        team_str = str(team).strip()
        detected_neutral = team_str.upper() in NEUTRAL_TEAM_NAMES or team_str in NEUTRAL_TEAM_NAMES
        self.is_neutral: bool = detected_neutral if is_neutral is None else bool(is_neutral)
        self.team = "中立" if (self.is_neutral and not detected_neutral) else team_str
        self.max_hp = floor_val(max_hp)
        self.hp = floor_val(hp) if hp is not None else self.max_hp
        self.alive: bool = self.hp > 0

        self.skill_template: List[Tuple[Skill, int]] = skill_template or []
        self.action_slots: int = max(1, floor_val(action_slots))
        self.slot_skills: Dict[int, List[Skill]] = {
            i: [] for i in range(self.action_slots)
        }
        self.extra_skills: List[Skill] = list(extra_skills) if extra_skills else []

        self.passives: List[Passive] = list(passives) if passives else []
        self.statuses: Dict[str, StatusEffect] = {}
        self.scale_skills_by_action_slots: bool = bool(scale_skills_by_action_slots)
        self.custom_state: Dict[str, Any] = dict(custom_state) if custom_state else {}
        self.bgm_tracks: List[Any] = list(bgm_tracks) if bgm_tracks else []

        self.is_special_unit: bool = bool(is_special_unit)
        self.is_uncontrollable: bool = bool(is_uncontrollable)
        self._infinite_skills_explicit: bool = infinite_skills is not None
        self.infinite_skills: bool = (
            bool(infinite_skills)
            if infinite_skills is not None
            else self.is_uncontrollable
        )
        self._allow_skip_explicit: bool = allow_skip_action is not None
        self.allow_skip_action: bool = (
            bool(allow_skip_action)
            if allow_skip_action is not None
            else self.is_uncontrollable
        )

        self.fixed_selector: Optional[Callable[..., Optional[Action]]] = fixed_selector
        self.ai_selector: Optional[Callable[..., Optional[Action]]] = None

    @property
    def available_skills(self) -> List[Skill]:
        """兼容接口：单槽位时直接返回槽位 0 列表；多槽位时返回所有槽位的余牌汇总"""
        self.ensure_slot_skills()
        if self.action_slots <= 1:
            return self.slot_skills[0]
        return [
            sk
            for idx in range(self.action_slots)
            for sk in self.slot_skills.get(idx, [])
        ]

    @available_skills.setter
    def available_skills(self, skills: List[Skill]) -> None:
        self.ensure_slot_skills()
        self.slot_skills[0] = list(skills)

    def ensure_slot_skills(self) -> None:
        slots = max(1, floor_val(getattr(self, "action_slots", 1)))
        for idx in range(slots):
            if idx not in self.slot_skills:
                self.slot_skills[idx] = []

    def get_slot_skills(self, slot_idx: int = 0) -> List[Skill]:
        self.ensure_slot_skills()
        if slot_idx not in self.slot_skills:
            self.slot_skills[slot_idx] = []
        return self.slot_skills[slot_idx]

    def set_slot_skills(self, slot_idx: int, skills: List[Skill]) -> None:
        self.slot_skills[slot_idx] = list(skills)

    def add_skill_to_slot(self, skill: Skill, slot_idx: int = 0) -> None:
        self.get_slot_skills(slot_idx).append(skill)

    def set_standard_skills(self, skill1: Skill, skill2: Skill, skill3: Skill) -> None:
        self.skill_template = [(skill3, 1), (skill2, 2), (skill1, 3)]

    def refill_skills(self, slot_idx: Optional[int] = None) -> List[Skill]:
        """为指定行动槽（或全部行动槽）补充独立技能库"""
        self.ensure_slot_skills()
        target_slots = (
            [slot_idx] if slot_idx is not None else list(range(self.action_slots))
        )
        added_all: List[Skill] = []
        for s_idx in target_slots:
            pool = self.get_slot_skills(s_idx)
            new_skills: List[Skill] = []
            for proto, count in self.skill_template:
                for _ in range(count):
                    new_skills.append(proto.clone())
            pool.extend(new_skills)
            added_all.extend(new_skills)
        return added_all

    def get_usable_skills(
        self, engine: "CombatEngine", slot_idx: Optional[int] = None
    ) -> List[Skill]:
        idx = 0 if slot_idx is None else slot_idx
        pool = self.get_slot_skills(idx)
        if not pool and self.infinite_skills and self.skill_template:
            pool = [proto for proto, _ in self.skill_template]
        return [s for s in pool if s.can_use(engine, self)]

    # ---- 不可操控 / 固定行动角色扩展接口 ----
    def select_action(
        self,
        engine: "CombatEngine",
        slot_idx: int,
        previous_selections: List[Action],
    ) -> Optional[Action]:
        """
        供 Character 子类重写的固定行动接口。
        返回 Action 执行该行动；返回 None 或 self.pass_action() 表示本回合该槽位不使用任何技能。
        """
        return None

    def pass_action(self, reason: str = "") -> Action:
        """快捷构造：本回合当前槽位不使用任何技能"""
        return Action.skip(self, reason=reason)

    def create_action(
        self,
        skill: Optional[Skill],
        targets: Optional[List["Character"]] = None,
        consume_from_hand: Optional[bool] = None,
        skip_reason: str = "",
        **extra: Any,
    ) -> Action:
        """快捷构造行动：若 skill is None 则视为不使用技能；无限技能角色默认不消耗手牌"""
        if skill is None:
            return self.pass_action(reason=skip_reason)
        consume = (not self.infinite_skills) if consume_from_hand is None else bool(consume_from_hand)
        return Action(
            actor=self,
            skill=skill,
            targets=list(targets) if targets is not None else [],
            consume_from_hand=consume,
            extra=dict(extra),
        )

    def get_skill_catalog(self) -> List[Dict[str, Any]]:
        """汇总角色的模板技能、当前手牌技能及衍生/特殊技能，供界面展示"""
        entries: List[Dict[str, Any]] = []
        seen: Dict[Tuple[str, str], int] = {}

        self.ensure_slot_skills()
        hand_snapshot = [
            sk
            for idx in range(self.action_slots)
            for sk in self.slot_skills.get(idx, [])
        ]
        hand_counts: Dict[Tuple[str, str], int] = {}
        for sk in hand_snapshot:
            key = (sk.skill_id or sk.name, sk.name)
            hand_counts[key] = hand_counts.get(key, 0) + 1

        for proto, tpl_count in list(self.skill_template):
            key = (proto.skill_id or proto.name, proto.name)
            if key in seen:
                entries[seen[key]]["template_count"] += tpl_count
            else:
                seen[key] = len(entries)
                entries.append(
                    {
                        "skill": proto,
                        "source": "template",
                        "template_count": tpl_count,
                        "hand_count": hand_counts.get(key, 0),
                    }
                )

        for sk in hand_snapshot:
            key = (sk.skill_id or sk.name, sk.name)
            if key not in seen:
                seen[key] = len(entries)
                entries.append(
                    {
                        "skill": sk,
                        "source": "hand",
                        "template_count": 0,
                        "hand_count": hand_counts.get(key, 0),
                    }
                )

        extra_pool: List[Skill] = list(getattr(self, "extra_skills", []))
        custom_extra = (
            self.custom_state.get("extra_skills")
            if isinstance(getattr(self, "custom_state", None), dict)
            else None
        )
        if isinstance(custom_extra, (list, tuple)):
            extra_pool.extend(s for s in custom_extra if isinstance(s, Skill))

        for sk in extra_pool:
            key = (sk.skill_id or sk.name, sk.name)
            if key not in seen:
                seen[key] = len(entries)
                entries.append(
                    {
                        "skill": sk,
                        "source": "extra",
                        "template_count": 0,
                        "hand_count": hand_counts.get(key, 0),
                    }
                )

        return entries

    def get_status(self, name: str) -> Optional[StatusEffect]:
        return self.statuses.get(name)

    def get_status_stacks(self, name: str) -> int:
        st = self.statuses.get(name)
        return st.stacks if st else 0

    def get_buffs(self) -> List[StatusEffect]:
        return [s for s in self.statuses.values() if s.is_buff]

    def get_debuffs(self) -> List[StatusEffect]:
        return [s for s in self.statuses.values() if s.is_debuff]

    def get_triggered_passives(self, engine: "CombatEngine") -> List[Passive]:
        return [p for p in self.passives if p.is_triggered(engine, self)]

    def format_triggered_passives(self, engine: "CombatEngine") -> str:
        triggered = self.get_triggered_passives(engine)
        return "、".join(p.name for p in triggered)

    def __repr__(self) -> str:
        return f"<Char {self.name}[{self.team}] HP:{self.hp}/{self.max_hp}>"
