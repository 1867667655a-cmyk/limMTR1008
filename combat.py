from __future__ import annotations

import random
from collections import deque
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple, Union

from .bgm import AudioBackend, BGMManager, PygameAudioBackend
from .events import EventBus, EventType
from .math_utils import floor_val
from .models import Action, Character, Coin, DamageContext, Skill, StatusEffect
from .statuses import STATUS_REGISTRY, register_default_statuses


class UndoSelectionRequest(Exception):
    """请求撤回已选定的某个行动，回到该角色重新选技"""

    def __init__(self, target_action: Optional[Action] = None):
        super().__init__("UndoSelectionRequest")
        self.target_action = target_action


class _ForceEndTurn(Exception):
    """内部控制异常：用于从任意结算深度立即中止本回合后续动作"""
    pass


class CombatEngine:
    def __init__(
        self,
        characters: Optional[List[Character]] = None,
        turns_per_round: int = 6,
        max_clash_ties: int = 99,
        max_rounds: int = 50,
        seed: Optional[int] = None,
        logger: Optional[Callable[[str], None]] = None,
        auto_roll: bool = True,
        roll_handler: Optional[Any] = None,
        show_turn_board: bool = True,
        audio_backend: Optional[AudioBackend] = None,
        bgm_dir: Optional[Union[str, Path]] = None,
        allow_ally_target: bool = True,
        allow_ally_clash: bool = True,
        confirm_selections_handler: Optional[
            Callable[["CombatEngine", List[Action]], None]
        ] = None,
    ):
        register_default_statuses()
        self.events = EventBus()
        self.characters: List[Character] = []
        self.turns_per_round = turns_per_round
        self.max_clash_ties = max_clash_ties
        self.max_rounds = max_rounds
        self.rng = random.Random(seed)
        self.logger = logger or print

        self.auto_roll: bool = auto_roll
        self.roll_handler: Optional[Any] = roll_handler
        self.show_turn_board: bool = show_turn_board
        self.allow_ally_target: bool = allow_ally_target
        self.allow_ally_clash: bool = allow_ally_clash
        self.confirm_selections_handler = confirm_selections_handler

        backend = audio_backend or PygameAudioBackend(bgm_dir=bgm_dir or Path("bgm"))
        self.bgm = BGMManager(self, audio_backend=backend)

        self.round_num: int = 0
        self.turn_in_round: int = 0
        self.global_turn: int = 0
        self._tie_turn_starter: str = "P1"

        self.action_queue: Deque[Action] = deque()
        self.current_turn_selections: List[Action] = []
        self._turn_speeds: Dict[int, int] = {}
        self._turn_force_ended: bool = False
        self._in_turn_execution: bool = False
        self.game_over: bool = False
        self.winner_team: Optional[str] = None

        self.manual_selector: Optional[
            Callable[["CombatEngine", Character, int, List[Action]], Optional[Action]]
        ] = None

        if characters:
            for c in characters:
                self.add_character(c)

    def log(self, msg: str) -> None:
        if self.logger:
            self.logger(msg)

    def toggle_auto_roll(self, enabled: Optional[bool] = None) -> bool:
        self.auto_roll = (not self.auto_roll) if enabled is None else bool(enabled)
        self.events.emit(EventType.AUTO_ROLL_TOGGLED, self, auto_roll=self.auto_roll)
        return self.auto_roll

    def add_character(self, char: Character) -> None:
        char.action_slots = max(1, floor_val(getattr(char, "action_slots", 1)))
        char.ensure_slot_skills()
        char.is_neutral = bool(getattr(char, "is_neutral", False))
        if char.is_neutral:
            char.team = "中立"
        self.characters.append(char)
        for p in char.passives:
            p.on_register(self, char)
        for tr in getattr(char, "bgm_tracks", []):
            self.bgm.register_track(tr, owner=char)

    def set_action_slots(
        self,
        char: Character,
        slots: int,
        cancel_excess_selections: bool = False,
        exclude_action: Optional[Action] = None,
        refill_new_slots: bool = True,
    ) -> int:
        new_slots = max(1, floor_val(slots))
        old_slots = max(1, floor_val(getattr(char, "action_slots", 1)))
        existing_slot_keys = set(char.slot_skills.keys())
        char.action_slots = new_slots
        char.ensure_slot_skills()

        if (
            refill_new_slots
            and new_slots > old_slots
            and self.round_num > 0
            and char.skill_template
        ):
            for s_idx in range(old_slots, new_slots):
                if s_idx not in existing_slot_keys and len(char.get_slot_skills(s_idx)) == 0:
                    char.refill_skills(slot_idx=s_idx)

        if cancel_excess_selections and new_slots < old_slots:
            for act in self.current_turn_selections:
                if (
                    act is not exclude_action
                    and act.actor is char
                    and not act.cancelled
                    and act.extra.get("_slot_idx", 0) >= new_slots
                ):
                    act.cancelled = True
        return new_slots

    def force_end_turn(self, reason: str = "") -> None:
        """强制结束当前回合（清空队列、作废剩余未结算行动且不返还手牌）"""
        self._turn_force_ended = True
        self.action_queue.clear()
        for act in self.current_turn_selections:
            if not act.extra.get("action_resolved") and not act.extra.get("aoe_resolved"):
                act.cancelled = True
        if reason:
            self.log(f"[强制结束回合] {reason}")
        else:
            self.log("[强制结束回合] 本回合被强制结束！")
        if self._in_turn_execution:
            raise _ForceEndTurn()

    # ------------------------------------------------------------------
    # 查询与敌我/阵营判定辅助
    # ------------------------------------------------------------------
    @staticmethod
    def is_enemy(actor: Character, other: Character) -> bool:
        if actor is other:
            return False
        if getattr(actor, "is_neutral", False) or getattr(other, "is_neutral", False):
            return True
        return actor.team != other.team

    @staticmethod
    def is_ally(
        actor: Character, other: Character, include_self: bool = True
    ) -> bool:
        if actor is other:
            return include_self
        if getattr(actor, "is_neutral", False) or getattr(other, "is_neutral", False):
            return False
        return actor.team == other.team

    @staticmethod
    def get_faction_key(char: Character) -> str:
        if getattr(char, "is_neutral", False):
            return f"NEUTRAL:{id(char)}"
        return char.team

    @staticmethod
    def get_faction_display_name(char: Character) -> str:
        if getattr(char, "is_neutral", False):
            return f"中立({char.name})"
        return char.team

    def get_living_characters(self, team: Optional[str] = None) -> List[Character]:
        return [
            c
            for c in self.characters
            if c.alive and (team is None or c.team == team)
        ]

    def get_enemies(self, char: Character) -> List[Character]:
        return [
            c
            for c in self.characters
            if c.alive and self.is_enemy(char, c)
        ]

    def get_allies(self, char: Character, include_self: bool = True) -> List[Character]:
        return [
            c
            for c in self.characters
            if c.alive and self.is_ally(char, c, include_self=include_self)
        ]

    def get_living_factions(self) -> List[Tuple[str, str]]:
        seen: Dict[str, str] = {}
        for c in self.characters:
            if c.alive:
                fkey = self.get_faction_key(c)
                if fkey not in seen:
                    seen[fkey] = self.get_faction_display_name(c)
        return list(seen.items())

    def get_teams_alive(self) -> List[str]:
        return [display for _, display in self.get_living_factions()]

    def check_victory(self) -> Optional[str]:
        factions = self.get_living_factions()
        if len(factions) == 1:
            self.game_over = True
            self.winner_team = factions[0][1]
            return self.winner_team
        if len(factions) == 0:
            self.game_over = True
            self.winner_team = "DRAW"
            return "DRAW"
        return None

    def can_target_ally(self, char: Character, skill: Skill) -> bool:
        if skill.target_type in (
            "single_ally",
            "other_ally",
            "single_any",
            "all_allies",
            "all_other_allies",
            "all_others",
        ) or skill.indiscriminate:
            return True
        if skill.target_type == "self":
            return False
        if skill.allow_ally_target is not None:
            return bool(skill.allow_ally_target)
        return self.allow_ally_target

    def get_selectable_targets(
        self, char: Character, skill: Skill, for_ai: bool = False
    ) -> List[Character]:
        enemies = self.get_enemies(char)
        other_allies = self.get_allies(char, include_self=False)
        allies = self.get_allies(char, include_self=True)

        if skill.target_type == "self":
            return [char] if char.alive else []
        if skill.target_type == "single_ally":
            return allies
        if skill.target_type == "other_ally":
            return other_allies
        if skill.target_type == "single_any":
            return enemies + other_allies
        if skill.target_type == "all_allies":
            return allies
        if skill.target_type == "all_other_allies":
            return other_allies
        if skill.is_aoe and not skill.clash_aoe:
            if skill.indiscriminate or skill.target_type == "all_others":
                return [c for c in self.get_living_characters() if c is not char]
            return enemies

        # 单体攻击与拼点群攻的拼点目标：AI 默认不主动攻击队友，玩家手动时可选择攻击队友
        if not for_ai and self.can_target_ally(char, skill):
            return enemies + other_allies
        return enemies

    def _get_aoe_targets(self, act: Action) -> List[Character]:
        assert act.skill is not None
        if act.skill.indiscriminate or act.skill.target_type == "all_others":
            return [c for c in self.get_living_characters() if c is not act.actor]
        if act.skill.target_type == "all_allies":
            return self.get_allies(act.actor, include_self=True)
        if act.skill.target_type == "all_other_allies":
            return self.get_allies(act.actor, include_self=False)
        return self.get_enemies(act.actor)

    # ------------------------------------------------------------------
    # 状态管理
    # ------------------------------------------------------------------
    def apply_status(
        self,
        target: Character,
        status: Union[str, StatusEffect],
        stacks: int = 1,
        source: Optional[Character] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Optional[StatusEffect]:
        if not target.alive:
            return None
        stacks = floor_val(stacks)
        if stacks <= 0 and isinstance(status, str):
            return None

        extra = extra or {}
        if isinstance(status, str):
            name = status
            new_obj: Optional[StatusEffect] = None
        else:
            name = status.name
            new_obj = status
            stacks = status.stacks

        ctx = self.events.emit(
            EventType.STATUS_APPLY,
            self,
            target=target,
            source=source,
            status_name=name,
            status_obj=new_obj,
            stacks=stacks,
            extra=extra,
        )
        if ctx.cancelled:
            return None

        stacks = floor_val(ctx.data["stacks"])
        name = ctx.data["status_name"]
        new_obj = ctx.data["status_obj"]

        existing = target.statuses.get(name)
        if existing:
            existing.on_reapply(self, stacks, extra)
            if existing.stacks <= 0:
                self.remove_status(target, name)
                return None
            self.bgm.evaluate(reason=f"状态变化:{name}")
            return existing

        if stacks <= 0:
            return None

        if new_obj is None:
            cls = STATUS_REGISTRY.get(name)
            if cls is None:
                category = extra.get("category", "neutral")
                new_obj = StatusEffect(name=name, stacks=stacks, category=category)
            else:
                new_obj = cls(stacks=stacks)
        else:
            new_obj.stacks = stacks

        target.statuses[name] = new_obj
        new_obj.on_attach(self, target)
        self.bgm.evaluate(reason=f"获得状态:{name}")
        return new_obj

    def set_status_stacks(self, target: Character, name: str, new_stacks: int) -> None:
        st = target.statuses.get(name)
        if not st:
            return
        new_stacks = floor_val(new_stacks)
        if new_stacks <= 0:
            self.remove_status(target, name)
        else:
            st.stacks = new_stacks

    def consume_status(self, target: Character, name: str, amount: int) -> bool:
        amount = floor_val(amount)
        st = target.statuses.get(name)
        if not st or st.stacks < amount:
            return False
        self.set_status_stacks(target, name, st.stacks - amount)
        return True

    def remove_status(self, target: Character, name: str) -> None:
        st = target.statuses.pop(name, None)
        if st:
            self.events.emit(EventType.STATUS_REMOVE, self, target=target, status=st)
            st.on_detach(self)
            self.bgm.evaluate(reason=f"移除状态:{name}")

    # ------------------------------------------------------------------
    # 掷骰与伤害管线
    # ------------------------------------------------------------------
    def roll_skill(
        self,
        action: Action,
        clash_opponent: Optional[Character] = None,
    ) -> int:
        skill = action.skill
        actor = action.actor
        if skill is None:
            return 0

        roll_state: Dict[str, Any] = {
            "base_power": floor_val(skill.base_power),
            "coins": [c.clone() for c in skill.coins],
            "coin_results": [],
            "total": 0,
            "action": action,
            "clash_opponent": clash_opponent,
        }

        skill.on_before_roll(self, actor, roll_state)
        self.events.emit(
            EventType.BEFORE_SKILL_ROLL,
            self,
            actor=actor,
            skill=skill,
            action=action,
            roll_state=roll_state,
        )

        total = floor_val(roll_state["base_power"])
        coins = roll_state["coins"]
        total_coins = len(coins)

        if self.roll_handler:
            self.roll_handler.on_roll_begin(self, actor, skill, total, total_coins)

        coin_results = []
        for idx, coin in enumerate(coins, start=1):
            if self.roll_handler:
                self.roll_handler.before_coin_reveal(self, actor, skill, idx, total_coins, coin)

            triggered = self.rng.random() < coin.probability
            val = floor_val(coin.value) if triggered else 0
            total += val
            coin_results.append((coin, triggered, val))

            if self.roll_handler:
                self.roll_handler.after_coin_reveal(
                    self, actor, skill, idx, total_coins, coin, triggered, val, total
                )
            else:
                face = f"正面({val:+d})" if triggered else "反面(+0)"
                self.log(
                    f"    [{actor.name}:{skill.name}] 硬币 {idx}/{total_coins} -> {face} (当前:{total})"
                )

            if coin.on_roll:
                coin.on_roll(self, skill, actor, triggered)

        roll_state["coin_results"] = coin_results
        roll_state["total"] = floor_val(total)

        skill.on_after_roll(self, actor, roll_state)
        self.events.emit(
            EventType.AFTER_SKILL_ROLL,
            self,
            actor=actor,
            skill=skill,
            action=action,
            roll_state=roll_state,
        )

        final_total = floor_val(roll_state["total"])
        if self.roll_handler:
            self.roll_handler.on_roll_end(self, actor, skill, final_total)

        return final_total

    def apply_damage(
        self,
        attacker: Optional[Character],
        target: Character,
        raw_damage: int,
        skill: Optional[Skill] = None,
        action: Optional[Action] = None,
        source_type: str = "skill",
        trigger_on_hit_statuses: bool = True,
        allow_breath: bool = True,
        is_dot: Optional[bool] = None,
        is_bonus_damage: bool = False,
        ignore_protection_fragile: Optional[bool] = None,
    ) -> int:
        if not target.alive:
            return 0

        resolved_is_dot = source_type.startswith("dot") if is_dot is None else is_dot
        resolved_is_bonus = is_bonus_damage or (
            source_type in ("bonus", "additional", "extra", "追加伤害")
        )
        resolved_ignore_pf = (
            (resolved_is_dot or resolved_is_bonus)
            if ignore_protection_fragile is None
            else ignore_protection_fragile
        )

        dmg_ctx = DamageContext(
            attacker=attacker,
            target=target,
            raw_damage=floor_val(raw_damage),
            damage=floor_val(raw_damage),
            skill=skill,
            source_type=source_type,
            trigger_on_hit_statuses=trigger_on_hit_statuses,
            allow_breath=allow_breath,
            is_dot=resolved_is_dot,
            is_bonus_damage=resolved_is_bonus,
            ignore_protection_fragile=resolved_ignore_pf,
        )

        if skill and action:
            skill.modify_damage(self, action, dmg_ctx)

        self.events.emit(
            EventType.CALCULATE_DAMAGE,
            self,
            damage_context=dmg_ctx,
            action=action,
        )
        if dmg_ctx.cancelled:
            return 0

        self.events.emit(
            EventType.BEFORE_TAKE_DAMAGE,
            self,
            damage_context=dmg_ctx,
            action=action,
        )
        if dmg_ctx.cancelled:
            return 0

        final_dmg = max(0, floor_val(dmg_ctx.damage))
        dmg_ctx.damage = final_dmg

        actual_loss = min(target.hp, final_dmg)
        target.hp = max(0, target.hp - final_dmg)

        src_label = f"{attacker.name} -> " if attacker else ""
        self.log(
            f"  [伤害] {src_label}{target.name} 受到 {final_dmg} 点伤害 "
            f"(HP: {target.hp}/{target.max_hp})"
        )

        self.events.emit(
            EventType.AFTER_TAKE_DAMAGE,
            self,
            damage_context=dmg_ctx,
            actual_loss=actual_loss,
            action=action,
        )

        if skill and action and target.alive:
            skill.on_hit(self, action, target, dmg_ctx)

        self._check_death(target, killer=attacker, damage_context=dmg_ctx)
        self.bgm.evaluate(reason="生命值变化")
        return actual_loss

    def apply_bonus_damage(
        self,
        attacker: Optional[Character],
        target: Character,
        raw_damage: int,
        skill: Optional[Skill] = None,
        action: Optional[Action] = None,
        trigger_on_hit_statuses: bool = False,
        allow_breath: bool = False,
        source_type: str = "bonus",
    ) -> int:
        """
        追加伤害专用接口：
        自动标记 is_bonus_damage=True、ignore_protection_fragile=True，
        不会因【易损】加伤，也不会因【守护】减伤。
        """
        return self.apply_damage(
            attacker=attacker,
            target=target,
            raw_damage=raw_damage,
            skill=skill,
            action=action,
            source_type=source_type,
            trigger_on_hit_statuses=trigger_on_hit_statuses,
            allow_breath=allow_breath,
            is_bonus_damage=True,
            ignore_protection_fragile=True,
        )

    def _check_death(
        self,
        char: Character,
        killer: Optional[Character] = None,
        damage_context: Optional[DamageContext] = None,
    ) -> None:
        if char.hp <= 0 and char.alive:
            ctx = self.events.emit(
                EventType.CHARACTER_DEATH,
                self,
                character=char,
                killer=killer,
                damage_context=damage_context,
            )
            if not ctx.cancelled and char.hp <= 0:
                char.alive = False
                self.log(f"  [阵亡] {char.name} 倒下了！")

    # ------------------------------------------------------------------
    # 追击与外部动作插入
    # ------------------------------------------------------------------
    def enqueue_action(self, action: Action, front: bool = False) -> None:
        if self._turn_force_ended:
            return
        if front:
            self.action_queue.appendleft(action)
        else:
            self.action_queue.append(action)

    # ------------------------------------------------------------------
    # 速度（1, 2, 3... 数字越大越快；血量%越多速度越慢越先动，血量%越少速度越快越后动）
    # ------------------------------------------------------------------
    @staticmethod
    def get_hp_ratio(char: Character) -> Fraction:
        if char.max_hp <= 0:
            return Fraction(0, 1)
        return Fraction(max(0, char.hp), char.max_hp)

    @staticmethod
    def format_hp_percent(char: Character) -> str:
        if char.max_hp <= 0:
            return "0.0%"
        return f"{(max(0, char.hp) * 100) / char.max_hp:.1f}%"

    def compute_speed_map(self) -> Dict[int, int]:
        living = self.get_living_characters()
        distinct_ratios = sorted(
            {self.get_hp_ratio(c) for c in living},
            reverse=True,
        )
        ratio_to_speed = {ratio: idx for idx, ratio in enumerate(distinct_ratios, start=1)}
        return {id(c): ratio_to_speed[self.get_hp_ratio(c)] for c in living}

    def get_speed(self, char: Character) -> int:
        if self._turn_speeds and id(char) in self._turn_speeds:
            return self._turn_speeds[id(char)]
        return self.compute_speed_map().get(id(char), 1)

    def is_faster_than(self, actor: Character, other: Character) -> bool:
        return self.get_speed(actor) > self.get_speed(other)

    def get_interceptable_actions(
        self,
        attacker: Character,
        skill: Optional[Skill],
        target: Character,
        previous_selections: Optional[List[Action]] = None,
    ) -> List[Action]:
        if (
            skill is None
            or not skill.clashable
            or (skill.is_aoe and not skill.clash_aoe)
            or attacker is target
            or (
                not self.allow_ally_clash
                and self.is_ally(attacker, target, include_self=False)
            )
            or not self.is_faster_than(attacker, target)
        ):
            return []

        pool = (
            self.current_turn_selections
            if previous_selections is None
            else previous_selections
        )
        result: List[Action] = []
        for act in pool:
            if (
                act.actor is target
                and not act.cancelled
                and act.skill is not None
                and act.clashable
                and act.skill.clashable
                and (not act.skill.is_aoe or act.skill.clash_aoe)
                and act.extra.get("intercepted_by") is None
            ):
                result.append(act)
        return result

    def get_clashable_target_actions(
        self,
        attacker: Character,
        skill: Optional[Skill],
        target: Character,
        previous_selections: Optional[List[Action]] = None,
    ) -> List[Action]:
        """
        非高速拦截（同速或更慢）时，获取目标已选出且可与当前技能发生拼点的行动槽列表。
        当目标拥有多个行动槽时，用于让攻击方挑选其中之一进行拼点（含拼点群攻）。
        """
        if (
            skill is None
            or not skill.clashable
            or (skill.is_aoe and not skill.clash_aoe)
            or attacker is target
            or (
                not self.allow_ally_clash
                and self.is_ally(attacker, target, include_self=False)
            )
        ):
            return []

        pool = (
            self.current_turn_selections
            if previous_selections is None
            else previous_selections
        )
        result: List[Action] = []
        for act in pool:
            if (
                act.actor is target
                and not act.cancelled
                and act.skill is not None
                and act.clashable
                and act.skill.clashable
                and (not act.skill.is_aoe or act.skill.clash_aoe)
                and act.extra.get("intercepted_by") is None
                and act.extra.get("clash_reserved_by") is None
                and (skill.clash_aoe or attacker in act.targets)
            ):
                result.append(act)
        return result

    def configure_interception(
        self,
        action: Action,
        intercept_action: Optional[Action],
        interceptable_pool: Optional[List[Action]] = None,
    ) -> None:
        if intercept_action is not None:
            action.extra["intercept_target_action"] = intercept_action
            intercept_action.extra["intercepted_by"] = action
        elif interceptable_pool:
            skip_ids = set(action.extra.get("unopposed_skip_actions", ()))
            for s_act in interceptable_pool:
                skip_ids.add(id(s_act))
            action.extra["unopposed_skip_actions"] = skip_ids

    def configure_clash_target(
        self,
        action: Action,
        target_action: Optional[Action],
    ) -> None:
        if target_action is not None:
            action.extra["clash_target_action"] = target_action
            target_action.extra["clash_reserved_by"] = action

    def compute_selection_order(self) -> List[Tuple[Character, int]]:
        speed_map = self.compute_speed_map()
        self._turn_speeds = speed_map

        living = self.get_living_characters()
        all_slots: List[Tuple[Character, int]] = []
        for c in living:
            slots = max(1, floor_val(getattr(c, "action_slots", 1)))
            for slot_idx in range(slots):
                all_slots.append((c, slot_idx))

        speed_buckets: Dict[int, List[Tuple[Character, int]]] = {}
        for item in all_slots:
            spd = speed_map.get(id(item[0]), 1)
            speed_buckets.setdefault(spd, []).append(item)

        ordered: List[Tuple[Character, int]] = []
        starter = self._tie_turn_starter
        for spd in sorted(speed_buckets.keys()):
            bucket = speed_buckets[spd]
            factions_in_bucket: Dict[str, List[Tuple[Character, int]]] = {}
            for item in bucket:
                fkey = self.get_faction_key(item[0])
                factions_in_bucket.setdefault(fkey, []).append(item)

            faction_keys = list(factions_in_bucket.keys())
            if starter in faction_keys:
                faction_keys.remove(starter)
                faction_keys.insert(0, starter)

            while any(factions_in_bucket[fk] for fk in faction_keys):
                for fk in faction_keys:
                    if factions_in_bucket[fk]:
                        ordered.append(factions_in_bucket[fk].pop(0))

        ctx = self.events.emit(
            EventType.SELECTION_ORDER, self, order=ordered, tie_starter=starter
        )
        return ctx.data["order"]

    def _default_ai_select(
        self, char: Character, slot_idx: int, previous_selections: List[Action]
    ) -> Action:
        usable = [
            sk
            for sk in char.get_usable_skills(self, slot_idx=slot_idx)
            if self.get_selectable_targets(char, sk, for_ai=True)
        ]
        if not usable:
            if getattr(char, "allow_skip_action", False):
                return Action.skip(char)
            return Action(actor=char, skill=None, targets=[], consume_from_hand=False)

        skill = self.rng.choice(usable)
        pool = self.get_selectable_targets(char, skill, for_ai=True)

        if skill.clash_aoe:
            targets = [self.rng.choice(pool)]
        elif skill.is_aoe:
            targets = list(pool)
        elif skill.target_type == "self":
            targets = [char]
        else:
            targets = [self.rng.choice(pool)]

        act = Action(
            actor=char,
            skill=skill,
            targets=targets,
            consume_from_hand=not getattr(char, "infinite_skills", False),
        )

        if len(targets) == 1:
            interceptables = self.get_interceptable_actions(
                char, skill, targets[0], previous_selections
            )
            if interceptables:
                ai_max = floor_val(skill.base_power) + sum(
                    max(0, floor_val(c.value)) for c in skill.coins
                )
                preferred = sorted(
                    interceptables,
                    key=lambda a: 0
                    if (
                        char in a.targets
                        or any(self.is_ally(char, t, include_self=True) for t in a.targets)
                    )
                    else 1,
                )
                cand = preferred[0]
                assert cand.skill is not None
                cand_avg = cand.skill.base_power + sum(
                    c.value * c.probability for c in cand.skill.coins
                )
                if ai_max >= cand_avg or (char in cand.targets and self.rng.random() < 0.75):
                    self.configure_interception(act, cand, interceptables)
                else:
                    self.configure_interception(act, None, interceptables)
            else:
                clash_cands = self.get_clashable_target_actions(
                    char, skill, targets[0], previous_selections
                )
                if len(clash_cands) >= 2:
                    chosen_cand = min(
                        clash_cands,
                        key=lambda a: (
                            a.skill.base_power
                            + sum(c.value * c.probability for c in a.skill.coins)
                        )
                        if a.skill
                        else 0,
                    )
                    self.configure_clash_target(act, chosen_cand)

        return act

    def _rollback_selections_to(
        self, target_action: Optional[Action], fallback_order_idx: int
    ) -> int:
        """撤回到指定已选行动，归还其后所有手牌技能、解除拦截/拼点绑定并还原行动槽变动"""
        if not self.current_turn_selections:
            return fallback_order_idx

        if target_action is None:
            for act in reversed(self.current_turn_selections):
                if act.extra.get("_is_manual"):
                    target_action = act
                    break
            if target_action is None:
                target_action = self.current_turn_selections[-1]

        target_pos: Optional[int] = None
        for idx, act in enumerate(self.current_turn_selections):
            if act is target_action:
                target_pos = idx
                break
        if target_pos is None:
            return fallback_order_idx

        rewind_order_idx = int(target_action.extra.get("_order_idx", 0))
        while len(self.current_turn_selections) > target_pos:
            act = self.current_turn_selections.pop()
            if "_prev_action_slots" in act.extra:
                act.actor.action_slots = max(1, floor_val(act.extra.pop("_prev_action_slots")))

            i_act = act.extra.pop("intercept_target_action", None)
            if i_act is not None and i_act.extra.get("intercepted_by") is act:
                i_act.extra.pop("intercepted_by", None)
            act.extra.pop("intercepted_by", None)
            act.extra.pop("unopposed_skip_actions", None)

            c_act = act.extra.pop("clash_target_action", None)
            if c_act is not None and c_act.extra.get("clash_reserved_by") is act:
                c_act.extra.pop("clash_reserved_by", None)
            act.extra.pop("clash_reserved_by", None)

            if (
                act.skill is not None
                and act.consume_from_hand
                and not getattr(act.actor, "infinite_skills", False)
                and act.actor.alive
                and not act.extra.get("_skip_undo_restore")
            ):
                act_slot_idx = int(act.extra.get("_slot_idx", 0))
                slot_pool = act.actor.get_slot_skills(act_slot_idx)
                if act.skill not in slot_pool:
                    orig_idx = act.extra.pop("_hand_orig_idx", None)
                    if isinstance(orig_idx, int) and 0 <= orig_idx <= len(slot_pool):
                        slot_pool.insert(orig_idx, act.skill)
                    else:
                        slot_pool.append(act.skill)

        self.log(f"[撤回选技] 已撤回 {target_action.actor.name} 的选技，请重新选择！")
        return rewind_order_idx

    # ------------------------------------------------------------------
    # 主流程控制
    # ------------------------------------------------------------------
    def _log_turn_board(self) -> None:
        self.log("[场上状态]")
        if self.bgm.current_track:
            tr = self.bgm.current_track
            owner_name = tr.owner.name if tr.owner else "场地"
            self.log(f"  [当前BGM] 《{tr.title}》({owner_name})")
        for c in self.get_living_characters():
            st_str = (
                " | 状态: "
                + ", ".join(
                    f"{k}({'益' if v.is_buff else '减' if v.is_debuff else '中'}):{v.stacks}"
                    for k, v in c.statuses.items()
                )
                if c.statuses
                else ""
            )
            team_label = "中立" if getattr(c, "is_neutral", False) else c.team
            ctrl_tag = "[不可操控] " if getattr(c, "is_uncontrollable", False) else ""
            slot_str = f" | 行动槽:{c.action_slots}" if c.action_slots > 1 else ""
            if getattr(c, "infinite_skills", False):
                hand_str = "余牌:∞"
            elif c.action_slots > 1:
                counts = "/".join(
                    f"槽{i + 1}:{len(c.get_slot_skills(i))}"
                    for i in range(c.action_slots)
                )
                hand_str = f"余牌:{counts}"
            else:
                hand_str = f"余牌:{len(c.get_slot_skills(0))}"
            self.log(
                f"  [{team_label}] {ctrl_tag}{c.name} 速度:{self.get_speed(c)}{slot_str} "
                f"HP:{c.hp}/{c.max_hp}({self.format_hp_percent(c)}) "
                f"({hand_str}){st_str}"
            )
            p_str = c.format_triggered_passives(self)
            if p_str:
                self.log(f"    当前触发被动：{p_str}")

    def run_game(self) -> Optional[str]:
        self.log("=== 战斗开始 ===")
        self.events.emit(EventType.GAME_START, self)
        self.bgm.evaluate(reason="战斗开始")

        try:
            while not self.game_over and self.round_num < self.max_rounds:
                self.round_num += 1
                self.run_round()
                if self.check_victory():
                    break
        finally:
            pass

        self.events.emit(EventType.GAME_END, self, winner=self.winner_team)
        self.log(f"=== 战斗结束，胜者：{self.winner_team} ===")
        return self.winner_team

    def run_round(self) -> None:
        self.log(f"\n================ 第 {self.round_num} 轮 ================")

        for c in self.get_living_characters():
            c.ensure_slot_skills()
            slots = max(1, floor_val(getattr(c, "action_slots", 1)))

            if getattr(c, "infinite_skills", False):
                for slot_idx in range(slots):
                    if len(c.get_slot_skills(slot_idx)) == 0 and c.skill_template:
                        c.refill_skills(slot_idx=slot_idx)
                self.events.emit(
                    EventType.SKILL_DISTRIBUTE,
                    self,
                    character=c,
                    slot_idx=None,
                    should_refill=False,
                    infinite_skills=True,
                )
                continue

            for slot_idx in range(slots):
                slot_pool = c.get_slot_skills(slot_idx)
                slot_tag = f"[槽位{slot_idx + 1}]" if slots > 1 else ""
                if len(slot_pool) == 0:
                    ctx = self.events.emit(
                        EventType.SKILL_DISTRIBUTE,
                        self,
                        character=c,
                        slot_idx=slot_idx,
                        should_refill=True,
                    )
                    if not ctx.cancelled and ctx.data["should_refill"]:
                        added = c.refill_skills(slot_idx=slot_idx)
                        self.log(
                            f"[技能分发] {c.name}{slot_tag} 技能已用尽，补充 {len(added)} 个技能"
                        )
                else:
                    self.events.emit(
                        EventType.SKILL_DISTRIBUTE,
                        self,
                        character=c,
                        slot_idx=slot_idx,
                        should_refill=False,
                    )
                    self.log(
                        f"[技能分发] {c.name}{slot_tag} 上轮仍有 {len(slot_pool)} 个技能未用完，本轮不补充！"
                    )

        self.events.emit(EventType.ROUND_START, self, round_num=self.round_num)

        for t in range(1, self.turns_per_round + 1):
            if self.check_victory():
                break
            self.turn_in_round = t
            self.global_turn += 1
            self.run_turn()

        self.events.emit(EventType.ROUND_END, self, round_num=self.round_num)

    def run_turn(self) -> None:
        self.log(f"\n--- 第 {self.round_num} 轮 / 第 {self.turn_in_round} 回合 ---")
        self._turn_speeds = self.compute_speed_map()
        self._turn_force_ended = False
        self._in_turn_execution = True
        self.current_turn_selections = []
        try:
            try:
                self.events.emit(
                    EventType.TURN_START,
                    self,
                    round_num=self.round_num,
                    turn_in_round=self.turn_in_round,
                    global_turn=self.global_turn,
                )
                self.bgm.evaluate(reason="回合开始")

                if self.show_turn_board:
                    self._log_turn_board()

                order = self.compute_selection_order()

                order_idx = 0
                while True:
                    while order_idx < len(order):
                        if self._turn_force_ended:
                            break
                        char, slot_idx = order[order_idx]
                        if not char.alive:
                            order_idx += 1
                            continue
                        current_slots = max(1, floor_val(getattr(char, "action_slots", 1)))
                        if slot_idx >= current_slots:
                            order_idx += 1
                            continue

                        pre_ctx = self.events.emit(
                            EventType.BEFORE_SELECT_ACTION,
                            self,
                            character=char,
                            slot_idx=slot_idx,
                            previous_selections=self.current_turn_selections,
                        )
                        if pre_ctx.cancelled:
                            order_idx += 1
                            continue

                        prev_action_slots = max(1, floor_val(getattr(char, "action_slots", 1)))
                        selector = self.manual_selector
                        has_custom_method = type(char).select_action is not Character.select_action
                        try:
                            if "action" in pre_ctx.data:
                                raw_action = pre_ctx.data["action"]
                            elif getattr(char, "fixed_selector", None) is not None:
                                raw_action = char.fixed_selector(
                                    self, char, slot_idx, list(self.current_turn_selections)
                                )
                            elif char.ai_selector:
                                raw_action = char.ai_selector(
                                    self, char, slot_idx, list(self.current_turn_selections)
                                )
                            elif has_custom_method:
                                raw_action = char.select_action(
                                    self, slot_idx, list(self.current_turn_selections)
                                )
                            elif getattr(char, "is_uncontrollable", False):
                                raw_action = self._default_ai_select(
                                    char, slot_idx, list(self.current_turn_selections)
                                )
                            elif selector:
                                raw_action = selector(
                                    self, char, slot_idx, list(self.current_turn_selections)
                                )
                            else:
                                raw_action = self._default_ai_select(
                                    char, slot_idx, list(self.current_turn_selections)
                                )
                        except UndoSelectionRequest as undo_req:
                            char.action_slots = prev_action_slots
                            order_idx = self._rollback_selections_to(
                                undo_req.target_action, order_idx
                            )
                            continue

                        if raw_action is None:
                            action = Action.skip(char)
                        else:
                            action = raw_action

                        action.extra["_order_idx"] = order_idx
                        action.extra["_slot_idx"] = slot_idx

                        if action.skill is not None:
                            if getattr(char, "infinite_skills", False):
                                action.consume_from_hand = False
                            slot_pool = char.get_slot_skills(slot_idx)
                            if action.consume_from_hand and action.skill in slot_pool:
                                orig_idx = slot_pool.index(action.skill)
                                action.extra["_hand_orig_idx"] = orig_idx
                                slot_pool.remove(action.skill)
                            try:
                                action.skill.on_select(self, action)
                            except UndoSelectionRequest as undo_req:
                                char.action_slots = prev_action_slots
                                if (
                                    action.skill is not None
                                    and action.consume_from_hand
                                    and not getattr(char, "infinite_skills", False)
                                    and not action.extra.get("_skip_undo_restore")
                                    and action.skill not in slot_pool
                                ):
                                    orig_idx = action.extra.pop("_hand_orig_idx", None)
                                    if isinstance(orig_idx, int) and 0 <= orig_idx <= len(slot_pool):
                                        slot_pool.insert(orig_idx, action.skill)
                                    else:
                                        slot_pool.append(action.skill)
                                order_idx = self._rollback_selections_to(
                                    undo_req.target_action, order_idx
                                )
                                continue

                        new_action_slots = max(1, floor_val(getattr(char, "action_slots", 1)))
                        if new_action_slots != prev_action_slots:
                            action.extra["_prev_action_slots"] = prev_action_slots

                        self.current_turn_selections.append(action)
                        self.events.emit(
                            EventType.AFTER_SELECT_ACTION,
                            self,
                            action=action,
                            all_selections=self.current_turn_selections,
                        )

                        slot_tag = (
                            f"[槽位{slot_idx + 1}]"
                            if (char.action_slots > 1 or slot_idx > 0 or prev_action_slots > 1)
                            else ""
                        )
                        if action.skill:
                            tgt_names = ",".join(
                                f"{t.name}[队友]"
                                if self.is_ally(char, t, include_self=False)
                                else (f"{t.name}[中立]" if getattr(t, "is_neutral", False) else t.name)
                                for t in action.targets
                            )
                            if action.extra.get("intercept_target_action") is not None:
                                i_act = action.extra["intercept_target_action"]
                                i_sk = i_act.skill.name if i_act.skill else "?"
                                i_slot_idx = i_act.extra.get("_slot_idx", 0)
                                i_slot = (
                                    f"[槽位{i_slot_idx + 1}]"
                                    if (i_act.actor.action_slots > 1 or i_slot_idx > 0)
                                    else ""
                                )
                                mode_tag = f" [拦截拼点 -> {i_act.actor.name}{i_slot}({i_sk})]"
                            elif action.extra.get("clash_target_action") is not None:
                                c_act = action.extra["clash_target_action"]
                                c_sk = c_act.skill.name if c_act.skill else "?"
                                c_slot_idx = c_act.extra.get("_slot_idx", 0)
                                c_slot = (
                                    f"[槽位{c_slot_idx + 1}]"
                                    if (c_act.actor.action_slots > 1 or c_slot_idx > 0)
                                    else ""
                                )
                                mode_tag = f" [指定拼点 -> {c_act.actor.name}{c_slot}({c_sk})]"
                            elif action.extra.get("unopposed_skip_actions"):
                                mode_tag = " [单方面攻击(不换目标)]"
                            else:
                                mode_tag = ""
                            self.log(
                                f"[选技] {char.name}{slot_tag}(速度:{self.get_speed(char)}) 选择 "
                                f"[{action.skill.name}({action.skill.format_formula()})] -> {tgt_names}{mode_tag}"
                            )
                        elif action.extra.get("skipped") or getattr(char, "is_uncontrollable", False):
                            skip_reason = action.extra.get("skip_reason")
                            reason_str = f"（{skip_reason}）" if skip_reason else ""
                            self.log(
                                f"[选技] {char.name}{slot_tag}(速度:{self.get_speed(char)}) 本回合不使用任何技能{reason_str}"
                            )
                        else:
                            self.log(
                                f"[选技] {char.name}{slot_tag}(速度:{self.get_speed(char)}) 无可用技能（本回合只能挨打）"
                            )

                        order_idx += 1

                    if (
                        not self._turn_force_ended
                        and self.confirm_selections_handler is not None
                        and any(a.extra.get("_is_manual") for a in self.current_turn_selections)
                        and not self.check_victory()
                    ):
                        try:
                            self.confirm_selections_handler(self, list(self.current_turn_selections))
                        except UndoSelectionRequest as undo_req:
                            order_idx = self._rollback_selections_to(
                                undo_req.target_action, order_idx
                            )
                            continue
                    break

                factions = [fk for fk, _ in self.get_living_factions()]
                if len(factions) >= 2:
                    if self._tie_turn_starter in factions:
                        idx = factions.index(self._tie_turn_starter)
                        self._tie_turn_starter = factions[(idx + 1) % len(factions)]
                    else:
                        self._tie_turn_starter = factions[0]

                planned = [
                    a for a in self.current_turn_selections
                    if not a.cancelled and a.skill is not None
                ]

                # 1) 非拼点群攻优先结算
                non_clash_aoes = [
                    a for a in planned
                    if a.skill is not None and a.skill.is_aoe and not a.skill.clash_aoe and a.actor.alive
                ]
                if len(non_clash_aoes) == 1 and not self._turn_force_ended:
                    self._resolve_aoe(non_clash_aoes[0])
                    self._drain_pursuit_queue()
                elif len(non_clash_aoes) > 1 and not self._turn_force_ended:
                    if self._need_aoe_contest(non_clash_aoes):
                        winners = self._resolve_aoe_contest(non_clash_aoes)
                    else:
                        winners = non_clash_aoes

                    for aoe_act in winners:
                        if self._turn_force_ended or self.check_victory():
                            break
                        if aoe_act.cancelled or not aoe_act.actor.alive:
                            continue
                        self._resolve_aoe(
                            aoe_act,
                            pre_rolled_aoe=aoe_act.extra.get("aoe_contest_roll"),
                        )
                        self._drain_pursuit_queue()

                    if winners and not self._turn_force_ended and not self.check_victory():
                        for act in non_clash_aoes:
                            if self._turn_force_ended or self.check_victory():
                                break
                            if (
                                act.extra.get("aoe_contest_lost")
                                and act.actor.alive
                                and act.skill is not None
                                and (act.skill.has_unbreakable() or act.extra.get("force_unbreakable"))
                            ):
                                u_act = self._build_unbreakable_action(winners[0], act, from_aoe=True)
                                if u_act is not None:
                                    self._resolve_unbreakable_attack(u_act)
                                    self._drain_pursuit_queue()

                # 2) 拼点群攻与其余常规技能进入拼点/单方面攻击阶段
                if not self._turn_force_ended and not self.check_victory():
                    remaining = [
                        a for a in planned
                        if not a.cancelled
                        and a.skill is not None
                        and not a.extra.get("aoe_resolved")
                    ]
                    self.events.emit(EventType.RESOLVE_MATCHUPS, self, actions=remaining)

                    clashes, unopposed = self._pair_actions(remaining)

                    for act1, act2 in clashes:
                        if self._turn_force_ended or self.check_victory():
                            break
                        self._resolve_clash(act1, act2)
                        self._drain_pursuit_queue()

                    if not self._turn_force_ended and not self.check_victory():
                        for act in unopposed:
                            self.action_queue.append(act)
                        self._drain_pursuit_queue()
            except _ForceEndTurn:
                pass
            finally:
                self._in_turn_execution = False

            if not self.check_victory():
                self.events.emit(
                    EventType.TURN_END,
                    self,
                    round_num=self.round_num,
                    turn_in_round=self.turn_in_round,
                    force_ended=self._turn_force_ended,
                )
            if self._turn_force_ended:
                self.action_queue.clear()
            else:
                self._drain_pursuit_queue()
            self.bgm.evaluate(reason="回合结束")
        finally:
            self._in_turn_execution = False
            self._turn_force_ended = False
            self._turn_speeds.clear()

    def _pair_actions(
        self, actions: List[Action]
    ) -> Tuple[List[Tuple[Action, Action]], List[Action]]:
        used = set()
        clashes: List[Tuple[Action, Action]] = []
        unopposed: List[Action] = []
        idx_map: Dict[int, int] = {id(act): idx for idx, act in enumerate(actions)}

        def _can_clash(act: Action) -> bool:
            return (
                not act.cancelled
                and act.skill is not None
                and act.clashable
                and act.skill.clashable
                and (not act.skill.is_aoe or act.skill.clash_aoe)
            )

        def _skip_pair(a1: Action, a2: Action) -> bool:
            return (
                id(a2) in a1.extra.get("unopposed_skip_actions", ())
                or id(a1) in a2.extra.get("unopposed_skip_actions", ())
            )

        # 1) 高速拦截拼点
        for i in reversed(range(len(actions))):
            if i in used or not _can_clash(actions[i]):
                continue
            a1 = actions[i]
            s_act: Optional[Action] = a1.extra.get("intercept_target_action")
            if s_act is None:
                continue
            j = idx_map.get(id(s_act))
            if j is None or j == i or j in used or not _can_clash(s_act):
                continue
            if a1.actor is s_act.actor:
                continue
            if not self.allow_ally_clash and self.is_ally(a1.actor, s_act.actor, include_self=False):
                continue

            used.add(i)
            used.add(j)
            assert s_act.skill is not None
            if not s_act.skill.is_aoe and a1.actor not in s_act.targets:
                orig_names = ",".join(t.name for t in s_act.targets) or "-"
                s_act.extra["original_targets"] = list(s_act.targets)
                s_act.targets = [a1.actor]
                s_slot_idx = s_act.extra.get("_slot_idx", 0)
                a1_slot_idx = a1.extra.get("_slot_idx", 0)
                s_slot = (
                    f"[槽位{s_slot_idx + 1}]"
                    if (s_act.actor.action_slots > 1 or s_slot_idx > 0)
                    else ""
                )
                a1_slot = (
                    f"[槽位{a1_slot_idx + 1}]"
                    if (a1.actor.action_slots > 1 or a1_slot_idx > 0)
                    else ""
                )
                self.log(
                    f"[拦截拼点] {a1.actor.name}{a1_slot}(速度:{self.get_speed(a1.actor)}) 拦截了 "
                    f"{s_act.actor.name}{s_slot}(速度:{self.get_speed(s_act.actor)}) 的"
                    f"【{s_act.skill.name}】(原目标 {orig_names} -> 改为 {a1.actor.name})！"
                )
            clashes.append((a1, s_act))

        # 2) 显式指定拼点槽位（多行动槽二选一）
        for i, a1 in enumerate(actions):
            if i in used or not _can_clash(a1):
                continue
            s_act = a1.extra.get("clash_target_action")
            if s_act is None:
                continue
            j = idx_map.get(id(s_act))
            if j is None or j == i or j in used or not _can_clash(s_act):
                continue
            if a1.actor is s_act.actor:
                continue
            if not self.allow_ally_clash and self.is_ally(a1.actor, s_act.actor, include_self=False):
                continue
            if _skip_pair(a1, s_act):
                continue
            assert a1.skill is not None
            valid = (
                (a1.skill.clash_aoe and s_act.actor in a1.targets)
                or (s_act.actor in a1.targets and a1.actor in s_act.targets)
            )
            if not valid:
                continue
            used.add(i)
            used.add(j)
            clashes.append((a1, s_act))

        # 3) 双向互指自动配对（拼点群攻优先）
        indices = sorted(
            range(len(actions)),
            key=lambda idx: 0 if (actions[idx].skill and actions[idx].skill.clash_aoe) else 1,
        )
        for i in indices:
            if i in used or not _can_clash(actions[i]):
                continue
            a1 = actions[i]
            for j in range(len(actions)):
                if j == i or j in used or not _can_clash(actions[j]):
                    continue
                a2 = actions[j]
                if a1.actor is a2.actor:
                    continue
                if not self.allow_ally_clash and self.is_ally(a1.actor, a2.actor, include_self=False):
                    continue
                if _skip_pair(a1, a2):
                    continue
                if a2.actor in a1.targets and a1.actor in a2.targets:
                    used.add(i)
                    used.add(j)
                    clashes.append((a1, a2))
                    break

        # 4) 剩余拼点群攻拉取指定目标的一个可拼点行动槽
        for i, a1 in enumerate(actions):
            if i in used or not _can_clash(a1) or not a1.skill.clash_aoe:
                continue
            for j, a2 in enumerate(actions):
                if j == i or j in used or not _can_clash(a2):
                    continue
                if a1.actor is a2.actor:
                    continue
                if not self.allow_ally_clash and self.is_ally(a1.actor, a2.actor, include_self=False):
                    continue
                if _skip_pair(a1, a2):
                    continue
                if a2.actor in a1.targets:
                    used.add(i)
                    used.add(j)
                    clashes.append((a1, a2))
                    break

        for i, act in enumerate(actions):
            if i not in used and not act.cancelled and act.skill is not None:
                unopposed.append(act)

        return clashes, unopposed

    def _drain_pursuit_queue(self) -> None:
        while self.action_queue and not self._turn_force_ended and not self.check_victory():
            act = self.action_queue.popleft()
            if act.cancelled or not act.actor.alive or act.skill is None:
                continue
            if act.skill.is_aoe and not act.skill.clash_aoe:
                self._resolve_aoe(act)
            else:
                self._resolve_unopposed(act)

    # ------------------------------------------------------------------
    # 非拼点群攻结算（不视为拼点）
    # ------------------------------------------------------------------
    def _need_aoe_contest(self, aoe_actions: List[Action]) -> bool:
        if len(aoe_actions) <= 1:
            return False
        return any(
            self._are_aoe_rivals(aoe_actions[i], aoe_actions[j])
            for i in range(len(aoe_actions))
            for j in range(i + 1, len(aoe_actions))
        )

    def _are_aoe_rivals(self, a: Action, b: Action) -> bool:
        if a is b:
            return False
        if self.is_enemy(a.actor, b.actor):
            return True
        return bool(
            (a.skill and a.skill.indiscriminate)
            or (b.skill and b.skill.indiscriminate)
        )

    def _resolve_aoe_contest(self, aoe_actions: List[Action]) -> List[Action]:
        self.log(
            f"[群攻竞争] 场上共 {len(aoe_actions)} 个群攻技能存在释放冲突，先行掷骰决定释放权！"
        )
        start_ctx = self.events.emit(
            EventType.AOE_CONTEST_START, self, actions=aoe_actions
        )
        if self._turn_force_ended or start_ctx.cancelled:
            for act in aoe_actions:
                act.cancelled = True
            return []

        contenders = [a for a in aoe_actions if not a.cancelled and a.actor.alive]
        final_winners: List[Action] = []
        tie_count = 0

        while contenders and not self._turn_force_ended:
            rolls: Dict[int, int] = {}
            roll_list: List[Tuple[Action, int]] = []
            for act in contenders:
                if not act.actor.alive or act.cancelled:
                    continue
                r = self.roll_skill(act, clash_opponent=None)
                act.extra["aoe_contest_roll"] = r
                if not self.roll_handler:
                    self.log(f"  [群攻先行掷骰] {act.actor.name}[{act.skill.name}] 掷出 {r} 点")
                rolls[id(act)] = r
                roll_list.append((act, r))

            if not roll_list:
                return final_winners

            self.events.emit(
                EventType.AOE_CONTEST_ROLL,
                self,
                results=roll_list,
                tie_count=tie_count,
            )

            survivors: List[Action] = []
            eliminated: List[Tuple[Action, int, int]] = []
            for act, r in roll_list:
                rival_rolls = [
                    other_r
                    for other_act, other_r in roll_list
                    if self._are_aoe_rivals(act, other_act)
                ]
                if not rival_rolls:
                    survivors.append(act)
                    continue
                max_rival = max(rival_rolls)
                if r < max_rival:
                    eliminated.append((act, r, max_rival))
                else:
                    survivors.append(act)

            for loser_act, loser_roll, max_rival in eliminated:
                loser_act.cancelled = True
                loser_act.extra["aoe_contest_lost"] = True
                if loser_act.skill and loser_act.skill.has_unbreakable():
                    self.log(
                        f"  [群攻落败] {loser_act.actor.name}[{loser_act.skill.name}] "
                        f"点数 {loser_roll} < {max_rival}，将在群攻结束后以碎币生效！"
                    )
                else:
                    self.log(
                        f"  [群攻落败] {loser_act.actor.name}[{loser_act.skill.name}] "
                        f"点数 {loser_roll} < {max_rival}，本回合无法释放群攻！"
                    )
                self.events.emit(
                    EventType.AOE_CONTEST_LOSE,
                    self,
                    action=loser_act,
                    roll=loser_roll,
                    max_roll=max_rival,
                )

            if not survivors:
                return final_winners

            tied_contenders: List[Action] = []
            decided_winners: List[Action] = []
            for act in survivors:
                r = rolls[id(act)]
                surviving_rival_rolls = [
                    rolls[id(other)]
                    for other in survivors
                    if self._are_aoe_rivals(act, other)
                ]
                if surviving_rival_rolls and r <= max(surviving_rival_rolls):
                    tied_contenders.append(act)
                else:
                    decided_winners.append(act)

            for win_act in decided_winners:
                win_roll = win_act.extra["aoe_contest_roll"]
                self.log(
                    f"  [群攻胜出] {win_act.actor.name}[{win_act.skill.name}] "
                    f"以 {win_roll} 点获得本回合群攻释放权！"
                )
                self.events.emit(
                    EventType.AOE_CONTEST_WIN,
                    self,
                    action=win_act,
                    roll=win_roll,
                )
                final_winners.append(win_act)

            if not tied_contenders:
                return final_winners

            tie_count += 1
            if tie_count >= self.max_clash_ties:
                self.log(
                    f"  [群攻平局取消] 连续 {self.max_clash_ties} 次平局，取消平局双方群攻！"
                )
                for act in tied_contenders:
                    act.cancelled = True
                    act.extra["aoe_contest_lost"] = True
                return final_winners

            names = "、".join(a.actor.name for a in tied_contenders)
            self.log(f"  [群攻平局] {names} 点数打平，平局重投以决出释放权！")
            contenders = tied_contenders

        return final_winners

    def _resolve_aoe(
        self,
        aoe_act: Action,
        pre_rolled_aoe: Optional[int] = None,
    ) -> None:
        if self._turn_force_ended or aoe_act.cancelled or not aoe_act.actor.alive or aoe_act.skill is None:
            return

        skill = aoe_act.skill
        if aoe_act.targets:
            targets = [t for t in aoe_act.targets if t.alive]
        else:
            targets = self._get_aoe_targets(aoe_act)

        if not targets:
            aoe_act.extra["aoe_resolved"] = True
            return

        label = "无差别群攻" if skill.indiscriminate else "群攻"
        tgt_names = ",".join(t.name for t in targets)
        self.log(
            f"[{label}] {aoe_act.actor.name}[{skill.name}({skill.format_formula()})] -> {tgt_names}"
        )
        skill.on_aoe_start(self, aoe_act)
        start_ctx = self.events.emit(
            EventType.AOE_START, self, action=aoe_act, targets=targets
        )
        if self._turn_force_ended or start_ctx.cancelled or not aoe_act.actor.alive:
            aoe_act.extra["aoe_resolved"] = True
            return

        if pre_rolled_aoe is not None:
            aoe_roll = floor_val(pre_rolled_aoe)
            self.log(f"  [群攻点数] {aoe_act.actor.name} 沿用先行掷出的 {aoe_roll} 点")
        else:
            aoe_roll = self.roll_skill(aoe_act, clash_opponent=None)
            if not self.roll_handler:
                self.log(f"  [群攻掷骰] {aoe_act.actor.name} 掷出 {aoe_roll} 点")

        hit_targets: List[Character] = []
        deferred_unbreakables: List[Action] = []

        for tgt in targets:
            if self._turn_force_ended or not tgt.alive:
                continue

            # 多行动槽目标：只取首个仍可对抗的行动槽（若第1槽无技能/已消耗/已取消，则顺延第2槽顶上）
            candidate_actions: List[Action] = []
            for a in self.current_turn_selections:
                if a.actor is not tgt or a is aoe_act or a.skill is None:
                    continue
                if a.extra.get("aoe_resolved") or a.extra.get("action_resolved"):
                    continue
                if a.cancelled:
                    if (
                        a.extra.get("aoe_contest_lost")
                        and "aoe_contest_roll" in a.extra
                        and not a.extra.get("aoe_contest_consumed")
                    ):
                        candidate_actions.append(a)
                else:
                    candidate_actions.append(a)

            candidate_actions.sort(
                key=lambda a: (a.extra.get("_slot_idx", 0), a.extra.get("_order_idx", 0))
            )

            if not candidate_actions:
                t_ctx = self.events.emit(
                    EventType.AOE_TARGET_ROLL,
                    self,
                    aoe_action=aoe_act,
                    aoe_roll=aoe_roll,
                    target=tgt,
                    target_action=None,
                    target_roll=0,
                )
                eff_roll = floor_val(t_ctx.data["target_roll"])
                if eff_roll < aoe_roll:
                    self.log(
                        f"  [群攻判定] {tgt.name} 本回合无可用技能（点数 {eff_roll} < {aoe_roll}），受到群攻影响！"
                    )
                    hit_targets.append(tgt)
                else:
                    self.log(
                        f"  [群攻判定] {tgt.name}（点数 {eff_roll} >= {aoe_roll}）未受群攻影响"
                    )
                continue

            defending_act = candidate_actions[0]
            assert defending_act.skill is not None
            def_slot_idx = defending_act.extra.get("_slot_idx", 0)
            slot_tag = (
                f"[槽位{def_slot_idx + 1}]"
                if (tgt.action_slots > 1 or def_slot_idx > 0)
                else ""
            )

            if defending_act.extra.get("aoe_contest_lost"):
                defending_act.extra["aoe_contest_consumed"] = True
                raw_t_roll = floor_val(defending_act.extra["aoe_contest_roll"])
                t_ctx = self.events.emit(
                    EventType.AOE_TARGET_ROLL,
                    self,
                    aoe_action=aoe_act,
                    aoe_roll=aoe_roll,
                    target=tgt,
                    target_action=defending_act,
                    target_roll=raw_t_roll,
                )
                eff_roll = floor_val(t_ctx.data["target_roll"])
                if eff_roll < aoe_roll:
                    self.log(
                        f"  [群攻判定] {tgt.name}{slot_tag}[{defending_act.skill.name}] "
                        f"先行点数 {eff_roll} < {aoe_roll}，将受到群攻影响！"
                    )
                    hit_targets.append(tgt)
                else:
                    self.log(
                        f"  [群攻判定] {tgt.name}{slot_tag}[{defending_act.skill.name}] "
                        f"先行点数 {eff_roll} >= {aoe_roll}，虽未夺得释放权但抵御了本次群攻！"
                    )
                continue

            u_act: Optional[Action] = None
            raw_t_roll = self.roll_skill(defending_act, clash_opponent=None)
            t_ctx = self.events.emit(
                EventType.AOE_TARGET_ROLL,
                self,
                aoe_action=aoe_act,
                aoe_roll=aoe_roll,
                target=tgt,
                target_action=defending_act,
                target_roll=raw_t_roll,
            )
            eff_roll = floor_val(t_ctx.data["target_roll"])

            if eff_roll < aoe_roll:
                defending_act.cancelled = True
                if (
                    defending_act.skill.has_unbreakable()
                    or defending_act.extra.get("force_unbreakable")
                ):
                    u_act = self._build_unbreakable_action(
                        aoe_act, defending_act, from_aoe=True
                    )

                self.events.emit(
                    EventType.AOE_SUPPRESS,
                    self,
                    aoe_action=aoe_act,
                    aoe_roll=aoe_roll,
                    target=tgt,
                    target_action=defending_act,
                    target_roll=eff_roll,
                    suppressed=True,
                    unbreakable_action=u_act,
                )
                if u_act is not None:
                    assert u_act.skill is not None
                    deferred_unbreakables.append(u_act)
                    if u_act.skill.is_aoe:
                        orig_tgts = ",".join(x.name for x in self._get_aoe_targets(u_act)) or "敌方全体"
                        desc = f"以范围群攻({orig_tgts})生效"
                    else:
                        orig_tgts = ",".join(x.name for x in u_act.targets) or tgt.name
                        desc = f"攻击原定目标({orig_tgts})"
                    self.log(
                        f"  [群攻判定] {tgt.name}{slot_tag}[{defending_act.skill.name}] 点数 {eff_roll} < {aoe_roll}，"
                        f"触发【不可摧毁】碎币 [{u_act.skill.format_formula()}]，将在群攻结束后{desc}！"
                    )
                else:
                    self.log(
                        f"  [群攻判定] {tgt.name}{slot_tag}[{defending_act.skill.name}] 点数 {eff_roll} < {aoe_roll}，"
                        f"本回合该槽位无法使用且将受到群攻影响！"
                    )
                hit_targets.append(tgt)
            else:
                self.log(
                    f"  [群攻判定] {tgt.name}{slot_tag}[{defending_act.skill.name}] 点数 {eff_roll} >= {aoe_roll}，抵御群攻！"
                )

        for tgt in hit_targets:
            if self._turn_force_ended or not aoe_act.actor.alive:
                break
            if not tgt.alive:
                continue
            self.apply_damage(
                attacker=aoe_act.actor,
                target=tgt,
                raw_damage=aoe_roll,
                skill=skill,
                action=aoe_act,
                source_type="aoe",
                trigger_on_hit_statuses=True,
                allow_breath=True,
            )

        aoe_act.extra["aoe_resolved"] = True
        aoe_act.extra["action_resolved"] = True
        skill.on_attack_end(self, aoe_act)
        skill.on_aoe_end(self, aoe_act, hit_targets)
        self.events.emit(
            EventType.AOE_END,
            self,
            action=aoe_act,
            aoe_roll=aoe_roll,
            hit_targets=hit_targets,
        )

        for deferred_act in deferred_unbreakables:
            if self._turn_force_ended or self.check_victory():
                break
            if deferred_act.actor.alive:
                self._resolve_unbreakable_attack(deferred_act)
                self._drain_pursuit_queue()

    # ------------------------------------------------------------------
    # 拼点与不可摧毁结算
    # ------------------------------------------------------------------
    def _build_unbreakable_action(
        self,
        winner_act: Action,
        loser_act: Action,
        from_aoe: bool = False,
    ) -> Optional[Action]:
        assert loser_act.skill is not None
        skill = loser_act.skill

        force_destroy = bool(loser_act.extra.get("destroy_unbreakable", False))
        force_unbreakable = bool(loser_act.extra.get("force_unbreakable", False))

        if force_destroy:
            surviving_coins: List[Coin] = []
            broken_coins: List[Coin] = [c.clone() for c in skill.coins]
            survives = False
        elif force_unbreakable or skill.unbreakable:
            surviving_coins = [c.clone() for c in skill.coins]
            broken_coins = []
            survives = True
        else:
            surviving_coins = [c.clone() for c in skill.coins if c.unbreakable]
            broken_coins = [c.clone() for c in skill.coins if not c.unbreakable]
            survives = len(surviving_coins) > 0

        default_keep_aoe = loser_act.extra.get("unbreakable_keep_aoe", skill.is_aoe)

        ctx = self.events.emit(
            EventType.BEFORE_UNBREAKABLE_RESOLVE,
            self,
            winner_action=winner_act,
            loser_action=loser_act,
            surviving_coins=surviving_coins,
            broken_coins=broken_coins,
            survives=survives,
            forced_coin_value=1,
            keep_aoe=bool(default_keep_aoe),
            targets=list(loser_act.targets),
            from_aoe=from_aoe,
        )

        if ctx.cancelled or not ctx.data["survives"]:
            return None

        final_coins: List[Coin] = ctx.data["surviving_coins"]
        forced_val = floor_val(ctx.data["forced_coin_value"])

        if not final_coins and not (skill.unbreakable or force_unbreakable):
            return None

        new_skill = skill.clone()
        new_skill.coins = []
        for c in final_coins:
            nc = c.clone()
            nc.value = forced_val
            new_skill.coins.append(nc)

        if ctx.data.get("keep_aoe", False):
            new_skill.is_aoe = True
            new_skill.clash_aoe = False
            new_skill.indiscriminate = skill.indiscriminate
        else:
            new_skill.is_aoe = False
            new_skill.clash_aoe = False
            new_skill.indiscriminate = False

        return Action(
            actor=loser_act.actor,
            skill=new_skill,
            targets=list(ctx.data["targets"]),
            consume_from_hand=False,
            is_pursuit=False,
            is_unbreakable_attack=True,
            clashable=False,
            extra={
                "after_clash_lose": not from_aoe,
                "after_aoe_lose": from_aoe,
                "broken_coins_count": len(ctx.data["broken_coins"]),
                "clash_winner": winner_act.actor,
            },
        )

    def _resolve_clash(self, act1: Action, act2: Action) -> None:
        if self._turn_force_ended:
            return
        if not act1.actor.alive or not act2.actor.alive:
            if act1.actor.alive and not act2.actor.alive:
                self._resolve_unopposed(act1)
            elif act2.actor.alive and not act1.actor.alive:
                self._resolve_unopposed(act2)
            return

        self.log(
            f"[拼点] {act1.actor.name}[{act1.skill.name}] VS {act2.actor.name}[{act2.skill.name}]"
        )
        act1.skill.on_clash_start(self, act1, act2)
        act2.skill.on_clash_start(self, act2, act1)

        start_ctx = self.events.emit(EventType.CLASH_START, self, action1=act1, action2=act2)
        if self._turn_force_ended or start_ctx.cancelled or not act1.actor.alive or not act2.actor.alive:
            return

        tie_count = 0
        winner_act: Optional[Action] = None
        loser_act: Optional[Action] = None
        win_roll = 0
        lose_roll = 0

        while True:
            r1 = self.roll_skill(act1, clash_opponent=act2.actor)
            r2 = self.roll_skill(act2, clash_opponent=act1.actor)
            self.events.emit(
                EventType.CLASH_ROLL, self, action1=act1, action2=act2, roll1=r1, roll2=r2
            )
            if self._turn_force_ended:
                return

            if r1 > r2:
                winner_act, loser_act = act1, act2
                win_roll, lose_roll = r1, r2
                break
            elif r2 > r1:
                winner_act, loser_act = act2, act1
                win_roll, lose_roll = r2, r1
                break
            else:
                tie_count += 1
                self.events.emit(
                    EventType.CLASH_TIE,
                    self,
                    action1=act1,
                    action2=act2,
                    roll=r1,
                    tie_count=tie_count,
                )
                if tie_count >= self.max_clash_ties:
                    self.log(
                        f"  [平局取消] 连续 {self.max_clash_ties} 次平局（点数 {r1}），直接取消双方技能！"
                    )
                    act1.cancelled = True
                    act2.cancelled = True
                    self.events.emit(EventType.CLASH_CANCEL_99, self, action1=act1, action2=act2)
                    return

        loser_act.skill.on_clash_lose(self, loser_act, winner_act, lose_roll)
        winner_act.skill.on_clash_win(self, winner_act, loser_act, win_roll)
        if self._turn_force_ended:
            return

        unbreakable_act = self._build_unbreakable_action(winner_act, loser_act, from_aoe=False)
        destroyed = unbreakable_act is None

        if destroyed:
            loser_act.cancelled = True
            self.log(
                f"  [拼点结果] {winner_act.actor.name}({win_roll}) 胜出！ "
                f"{loser_act.actor.name}({lose_roll}) 技能被摧毁"
            )
            self.events.emit(
                EventType.CLASH_LOSE,
                self,
                winner_action=winner_act,
                loser_action=loser_act,
                roll=lose_roll,
                destroyed=True,
            )
            self.events.emit(EventType.SKILL_DESTROYED, self, action=loser_act)
        else:
            assert unbreakable_act.skill is not None
            loser_act.extra["action_resolved"] = True
            self.log(
                f"  [拼点结果] {winner_act.actor.name}({win_roll}) 胜出！ "
                f"{loser_act.actor.name}({lose_roll}) 触发【不可摧毁】，保留为 [{unbreakable_act.skill.format_formula()}]"
            )
            self.events.emit(
                EventType.CLASH_LOSE,
                self,
                winner_action=winner_act,
                loser_action=loser_act,
                roll=lose_roll,
                destroyed=False,
                unbreakable_action=unbreakable_act,
            )

        self.events.emit(
            EventType.CLASH_WIN,
            self,
            winner_action=winner_act,
            loser_action=loser_act,
            roll=win_roll,
        )
        if self._turn_force_ended:
            return

        self._execute_skill_hits(winner_act, win_roll)

        if (
            not self._turn_force_ended
            and unbreakable_act is not None
            and unbreakable_act.actor.alive
            and not self.check_victory()
        ):
            self._resolve_unbreakable_attack(unbreakable_act)

    def _resolve_unbreakable_attack(self, act: Action) -> None:
        if self._turn_force_ended or not act.actor.alive or act.skill is None:
            return
        if act.skill.is_aoe:
            tgt_names = ",".join(t.name for t in self._get_aoe_targets(act))
        else:
            tgt_names = ",".join(t.name for t in act.targets if t.alive)
        if not tgt_names and act.skill.target_type != "self":
            return
        self.log(
            f"[不可摧毁攻击] {act.actor.name}[{act.skill.name}({act.skill.format_formula()})] -> {tgt_names or act.actor.name}"
        )
        act.skill.on_unbreakable_attack_start(self, act)
        self.events.emit(EventType.UNBREAKABLE_ATTACK_START, self, action=act)
        if self._turn_force_ended:
            return
        roll_val = self.roll_skill(act)
        if not self.roll_handler:
            self.log(f"  [掷骰] {act.actor.name} 不可摧毁攻击掷出 {roll_val} 点")
        self._execute_skill_hits(act, roll_val, source_type="unbreakable")

    def _resolve_unopposed(self, act: Action) -> None:
        if self._turn_force_ended or not act.actor.alive or act.skill is None:
            return
        prefix = "追击" if act.is_pursuit else "单方面攻击"
        if act.skill.is_aoe:
            tgt_names = ",".join(t.name for t in self._get_aoe_targets(act))
        else:
            tgt_names = ",".join(t.name for t in act.targets if t.alive)
        if not tgt_names and act.skill.target_type != "self":
            return
        self.log(f"[{prefix}] {act.actor.name}[{act.skill.name}] -> {tgt_names or act.actor.name}")
        act.skill.on_unopposed_start(self, act)
        self.events.emit(EventType.UNOPPOSED_ATTACK_START, self, action=act)
        if self._turn_force_ended:
            return
        roll_val = self.roll_skill(act)
        if not self.roll_handler:
            self.log(f"  [掷骰] {act.actor.name} 掷出 {roll_val} 点")
        self._execute_skill_hits(
            act, roll_val, source_type="pursuit" if act.is_pursuit else "skill"
        )

    def _execute_skill_hits(
        self, act: Action, roll_val: int, source_type: str = "skill"
    ) -> None:
        if self._turn_force_ended:
            return
        assert act.skill is not None
        if act.skill.is_aoe:
            targets = self._get_aoe_targets(act)
            if act.is_unbreakable_attack and targets:
                mode = "无差别碎币群攻" if act.skill.indiscriminate else "碎币群攻"
                tgt_names = ",".join(t.name for t in targets)
                self.log(
                    f"  [{mode}释放] {act.actor.name}[{act.skill.name}] 以碎币释放范围攻击 -> {tgt_names}"
                )
            elif act.skill.clash_aoe and targets:
                mode = "无差别拼点群攻" if act.skill.indiscriminate else "拼点群攻"
                tgt_names = ",".join(t.name for t in targets)
                self.log(
                    f"  [{mode}释放] {act.actor.name}[{act.skill.name}] 直接释放群攻 -> {tgt_names}"
                )
        else:
            targets = [t for t in act.targets if t.alive]
            if not targets and act.skill.target_type == "self" and act.actor.alive:
                targets = [act.actor]

        final_source = (
            "aoe" if (act.skill.is_aoe and source_type == "skill") else source_type
        )
        for tgt in targets:
            if self._turn_force_ended or not act.actor.alive:
                break
            if not tgt.alive:
                continue
            self.apply_damage(
                attacker=act.actor,
                target=tgt,
                raw_damage=roll_val,
                skill=act.skill,
                action=act,
                source_type=final_source,
                trigger_on_hit_statuses=True,
                allow_breath=True,
            )

        act.extra["action_resolved"] = True
        act.skill.on_attack_end(self, act)
