from __future__ import annotations

from typing import Any, Dict, List, Optional, Set, Tuple

try:
    from engine.bgm import BGMTrack
    from engine.events import EventContext, EventType
    from engine.math_utils import floor_mul, floor_val
    from engine.models import (
        Action,
        Character,
        Coin,
        DamageContext,
        Passive,
        Skill,
        StatusEffect,
    )
    from engine.statuses import STATUS_CATEGORIES
except ImportError:
    from bgm import BGMTrack
    from events import EventContext, EventType
    from math_utils import floor_mul, floor_val
    from models import (
        Action,
        Character,
        Coin,
        DamageContext,
        Passive,
        Skill,
        StatusEffect,
    )
    from statuses import STATUS_CATEGORIES


# ==============================================================================
# 全局共享血宴（Bloodfeast）与状态辅助工具
# ==============================================================================

MAX_NEVER_ENDING = 18
MAX_PROGENITOR_BLOOD = 90


def get_bf_state(engine: Any) -> Dict[str, Any]:
    """获取挂载在引擎上的全场共用血宴状态"""
    state = getattr(engine, "_bloodfeast_state", None)
    if state is None:
        state = {
            "pool": 0,
            "consumed": 0,
            "king_listeners": [],
        }
        engine._bloodfeast_state = state
    return state


def get_bloodfeast(engine: Any) -> int:
    return int(get_bf_state(engine)["pool"])


def get_consumed_bloodfeast(engine: Any) -> int:
    return int(get_bf_state(engine)["consumed"])


def add_bloodfeast(engine: Any, amount: int, reason: str = "") -> int:
    amount = floor_val(amount)
    if amount <= 0:
        return 0
    st = get_bf_state(engine)
    st["pool"] += amount
    suffix = f"（{reason}）" if reason else ""
    engine.log(f"  [血宴] 增加 {amount} 层{suffix}（当前血宴: {st['pool']}）")
    return amount


def consume_bloodfeast(
    engine: Any, max_amount: int, consumer: Optional[Character] = None, reason: str = ""
) -> int:
    """
    消耗至多 max_amount 层血宴（不足则全部消耗）；
    只要实际消耗 > 0，就会触发所有二阶段堂吉诃德的【血魔之王】。
    """
    max_amount = floor_val(max_amount)
    if max_amount <= 0:
        return 0
    st = get_bf_state(engine)
    avail = int(st["pool"])
    if avail <= 0:
        return 0

    consumed = min(avail, max_amount)
    st["pool"] = avail - consumed
    st["consumed"] += consumed

    who = f"{consumer.name} " if consumer else ""
    suffix = f"（{reason}）" if reason else ""
    engine.log(
        f"  [血宴消耗] {who}消耗 {consumed} 层血宴{suffix} "
        f"（剩余: {st['pool']} | 累计已消耗: {st['consumed']}）"
    )

    for cb in list(st["king_listeners"]):
        cb(engine, consumed)

    return consumed


def trigger_bleed_once(
    engine: Any, target: Character, source: Optional[Character] = None
) -> int:
    """
    流血触发/引爆：造成等同目标当前流血层数的伤害，不扣减流血层数；
    会通过 CALCULATE_DAMAGE（dot_bleed_trigger）正常增加等量血宴。
    """
    if not target.alive or target.hp <= 0:
        return 0
    stacks = target.get_status_stacks("流血")
    if stacks <= 0:
        return 0
    engine.log(f"  [流血引爆] {target.name} 引爆 {stacks} 层流血（层数不扣减）")
    return engine.apply_damage(
        attacker=source,
        target=target,
        raw_damage=stacks,
        source_type="dot_bleed_trigger",
        trigger_on_hit_statuses=False,
        allow_breath=False,
        is_dot=True,
        ignore_protection_fragile=True,
    )


def heal_character(engine: Any, char: Character, amount: int, reason: str = "") -> int:
    amount = floor_val(amount)
    if not char.alive or amount <= 0:
        return 0
    before = char.hp
    char.hp = min(char.max_hp, char.hp + amount)
    actual = char.hp - before
    suffix = f"（{reason}）" if reason else ""
    engine.log(
        f"  [恢复] {char.name} 回复 {actual} 点生命{suffix} (HP: {char.hp}/{char.max_hp})"
    )
    engine.bgm.evaluate(reason="生命值恢复")
    return actual


# ==============================================================================
# 角色专属状态与辅助查询
# ==============================================================================

def has_ferris_wheel(char: Character) -> bool:
    return char.get_status_stacks("摩天轮") > 0


def is_in_phase2(char: Character) -> bool:
    return bool(char.custom_state.get("in_phase2", False))


def get_never_ending(char: Character) -> int:
    return min(MAX_NEVER_ENDING, max(0, char.get_status_stacks("永不停止..")))


def sync_bleed_floor_with_never_ending(engine: Any, char: Character) -> None:
    """二阶段且未免疫负面状态时，保证自身流血不少于【永不停止..】层数"""
    if not char.alive or not is_in_phase2(char) or has_ferris_wheel(char):
        return
    u = get_never_ending(char)
    if u <= 0:
        return
    cur = char.get_status_stacks("流血")
    if cur < u and not char.custom_state.get("_restoring_bleed"):
        char.custom_state["_restoring_bleed"] = True
        try:
            engine.apply_status(char, "流血", u - cur, source=char)
        finally:
            char.custom_state["_restoring_bleed"] = False


def add_never_ending(engine: Any, char: Character, amount: int) -> int:
    amount = floor_val(amount)
    if not char.alive or amount <= 0:
        return get_never_ending(char)
    cur = get_never_ending(char)
    new_val = min(MAX_NEVER_ENDING, cur + amount)
    added = new_val - cur
    if added > 0:
        engine.apply_status(char, NeverEndingStatus(stacks=added), source=char)
        engine.log(f"  [永不停止..] {char.name} 获得 {added} 层（当前: {new_val}/{MAX_NEVER_ENDING}）")
        if new_val >= MAX_NEVER_ENDING:
            char.custom_state["replace_next_active_la_sangre"] = True
            engine.log(
                f"  [堂吉诃德] {char.name} 的【永不停止..】已达上限 {MAX_NEVER_ENDING} 层，"
                f"下一个释放的主动技能将替换为【La Sangre】！"
            )
    sync_bleed_floor_with_never_ending(engine, char)
    return new_val


def get_progenitor_blood(char: Character) -> int:
    return int(char.custom_state.get("progenitor_blood", 0))


def get_progenitor_tier(char: Character) -> int:
    if not is_in_phase2(char):
        return 0
    pb = get_progenitor_blood(char)
    if pb >= 60:
        return 3
    if pb >= 30:
        return 2
    return 1


def _sync_progenitor_status(engine: Any, char: Character) -> None:
    """在状态栏同步展示始祖之血层数与当前阶位"""
    if not char.alive or not is_in_phase2(char):
        return
    pb = get_progenitor_blood(char)
    tier = get_progenitor_tier(char)
    for t in (1, 2, 3):
        name = f"始祖之血{t}"
        if t == tier:
            if name not in char.statuses:
                char.statuses[name] = StatusEffect(name=name, stacks=max(1, pb), category="buff")
            else:
                char.statuses[name].stacks = max(1, pb)
        else:
            char.statuses.pop(name, None)


def add_progenitor_blood(engine: Any, char: Character, amount: int, reason: str = "") -> int:
    amount = floor_val(amount)
    if not char.alive or not is_in_phase2(char) or amount <= 0:
        return get_progenitor_blood(char)
    if has_ferris_wheel(char):
        engine.log(f"  [摩天轮] {char.name} 处于摩天轮上，无法获得始祖之血！")
        return get_progenitor_blood(char)
    old_pb = get_progenitor_blood(char)
    old_tier = get_progenitor_tier(char)
    new_pb = min(MAX_PROGENITOR_BLOOD, old_pb + amount)
    char.custom_state["progenitor_blood"] = new_pb
    new_tier = get_progenitor_tier(char)
    _sync_progenitor_status(engine, char)
    suffix = f"（{reason}）" if reason else ""
    if new_pb > old_pb:
        engine.log(
            f"  [始祖之血] {char.name} 获得 {new_pb - old_pb} 层{suffix} "
            f"(当前: {new_pb}/{MAX_PROGENITOR_BLOOD} | 阶位: 始祖之血{new_tier})"
        )
    if new_tier != old_tier:
        engine.log(f"  [始祖之血突破] {char.name} 转化为【始祖之血{new_tier}】！")
    return new_pb


def consume_progenitor_blood(engine: Any, char: Character, max_amount: int) -> int:
    max_amount = floor_val(max_amount)
    if not char.alive or is_in_phase2(char) is False or max_amount <= 0:
        return 0
    old_pb = get_progenitor_blood(char)
    consumed = min(old_pb, max_amount)
    char.custom_state["progenitor_blood"] = old_pb - consumed
    _sync_progenitor_status(engine, char)
    if consumed > 0:
        engine.log(
            f"  [始祖之血消耗] {char.name} 消耗 {consumed} 层始祖之血 "
            f"(剩余: {char.custom_state['progenitor_blood']} | 阶位: 始祖之血{get_progenitor_tier(char)})"
        )
    return consumed


class FerrisWheelStatus(StatusEffect):
    """摩天轮 [增益]：一阶段及奥义·球再次获得时存在"""

    def __init__(self, stacks: int = 1):
        super().__init__("摩天轮", stacks=stacks, category="buff")


class NeverEndingStatus(StatusEffect):
    """永不停止.. [增益]：上限 18 层，二阶段下使自身流血不少于该层数"""

    def __init__(self, stacks: int = 1):
        super().__init__("永不停止..", stacks=min(MAX_NEVER_ENDING, stacks), category="buff")

    def on_reapply(self, engine: Any, add_stacks: int, extra: Dict[str, Any]) -> None:
        self.stacks = min(MAX_NEVER_ENDING, floor_val(self.stacks + add_stacks))


def _is_don_quixote(char: Optional[Character]) -> bool:
    return bool(char is not None and char.custom_state.get("is_don_quixote_bloodfiend"))


def _get_action_primary_target(
    engine: Any, action: Optional[Action], clash_opponent: Optional[Character]
) -> Optional[Character]:
    if clash_opponent is not None and clash_opponent.alive:
        return clash_opponent
    if action and action.targets:
        for t in action.targets:
            if t.alive:
                return t
    return None


def _is_lost_clash_or_aoe(action: Optional[Action]) -> bool:
    if action is None:
        return False
    return bool(
        action.is_unbreakable_attack
        or action.extra.get("after_clash_lose")
        or action.extra.get("after_aoe_lose")
        or action.extra.get("aoe_contest_lost")
    )


def _apply_progenitor_unbreakable_to_skill(char: Character, skill: Skill) -> None:
    """始祖之血2：最后一枚硬币不可摧毁；始祖之血3：全部硬币不可摧毁（La Sangre 除外）"""
    if skill.skill_id == "la_sangre" or skill.name == "La Sangre":
        return
    tier = get_progenitor_tier(char)
    if tier >= 3:
        for c in skill.coins:
            c.unbreakable = True
        if not skill.coins:
            skill.unbreakable = True
    elif tier == 2 and skill.coins:
        skill.coins[-1].unbreakable = True


def _mark_no_bleed_decay_all(engine: Any, char: Character) -> None:
    turns: Set[int] = char.custom_state.setdefault("no_bleed_decay_turns", set())
    turns.add(engine.global_turn)


def _mark_no_bleed_decay_target(engine: Any, char: Character, target: Character) -> None:
    mp: Dict[int, Set[int]] = char.custom_state.setdefault("no_bleed_decay_targets", {})
    mp.setdefault(engine.global_turn, set()).add(id(target))


# ==============================================================================
# 一阶段技能
# ==============================================================================

class EternalFestivalSkill(Skill):
    """永恒庆典 (6+12，无差别群攻)：命中时若对方上回合造成了伤害，本技能不造成伤害；命中时施加10流血。"""

    def __init__(self):
        super().__init__(
            skill_id="eternal_festival",
            name="永恒庆典",
            tier=1,
            base_power=6,
            coins=[Coin(12, 0.5)],
            target_type="all_others",
            is_aoe=True,
            indiscriminate=True,
            description=(
                "6+12 无差别群攻。命中时若目标上回合对任意角色造成过伤害，则本技能对其不造成伤害；"
                "命中时施加 10 层流血。"
            ),
        )

    def modify_damage(self, engine: Any, action: Action, dmg_ctx: DamageContext) -> None:
        dealt_map: Dict[int, Set[int]] = action.actor.custom_state.get("damage_dealt_by_turn", {})
        if id(dmg_ctx.target) in dealt_map.get(engine.global_turn - 1, set()):
            dmg_ctx.damage = 0
            engine.log(f"  [永恒庆典] {dmg_ctx.target.name} 上回合造成过伤害，本技能对其不造成伤害！")

    def on_hit(
        self, engine: Any, action: Action, target: Character, dmg_ctx: DamageContext
    ) -> None:
        engine.apply_status(target, "流血", 10, source=action.actor)


class UnendingParadeSkill(Skill):
    """永不停止的游行 (5+5+5+5+5，无差别群攻)：上回合造成过伤害则不造成伤害；命中时施加10流血；本回合结束流血不扣层。"""

    def __init__(self):
        super().__init__(
            skill_id="unending_parade",
            name="永不停止的游行",
            tier=2,
            base_power=5,
            coins=[Coin(5, 0.5) for _ in range(4)],
            target_type="all_others",
            is_aoe=True,
            indiscriminate=True,
            description=(
                "5+5+5+5+5 无差别群攻。命中时若目标上回合造成过伤害则对其不造成伤害；"
                "命中时施加 10 层流血；本回合结束全场流血不扣层。"
            ),
        )

    def modify_damage(self, engine: Any, action: Action, dmg_ctx: DamageContext) -> None:
        dealt_map: Dict[int, Set[int]] = action.actor.custom_state.get("damage_dealt_by_turn", {})
        if id(dmg_ctx.target) in dealt_map.get(engine.global_turn - 1, set()):
            dmg_ctx.damage = 0
            engine.log(f"  [永不停止的游行] {dmg_ctx.target.name} 上回合造成过伤害，本技能对其不造成伤害！")

    def on_hit(
        self, engine: Any, action: Action, target: Character, dmg_ctx: DamageContext
    ) -> None:
        engine.apply_status(target, "流血", 10, source=action.actor)

    def on_attack_end(self, engine: Any, action: Action) -> None:
        _mark_no_bleed_decay_all(engine, action.actor)


# ==============================================================================
# 二阶段常规牌库技能（饥渴 / 楔血 / 欲望）
# ==============================================================================

class HungerSkill(Skill):
    """一技能·饥渴 (5+4+4)：双方流血总和每5层最终威力+1(至多5)；至多耗30血宴每5层额外施加3流血并获1始祖之血；命中+6流血(拼点失败减半)。"""

    def __init__(self):
        super().__init__(
            skill_id="hunger_s1",
            name="饥渴",
            tier=1,
            base_power=5,
            coins=[Coin(4, 0.5), Coin(4, 0.5)],
            target_type="single_enemy",
            description=(
                "5+4+4。目标与自身流血总和每有 5 层最终威力+1（至多+5）；"
                "至多消耗 30 层血宴，每消耗 5 层额外施加 3 层流血并使自身获得 1 层始祖之血；"
                "命中时施加 6 层流血（拼点失败施加的流血减半，且造成伤害-50%）。"
            ),
        )

    def on_after_roll(
        self, engine: Any, actor: Character, roll_state: Dict[str, Any]
    ) -> None:
        action: Optional[Action] = roll_state.get("action")
        tgt = _get_action_primary_target(engine, action, roll_state.get("clash_opponent"))
        if tgt is not None:
            total_bleed = actor.get_status_stacks("流血") + tgt.get_status_stacks("流血")
            bonus = min(5, total_bleed // 5)
            if bonus > 0:
                roll_state["total"] += bonus

    def on_hit(
        self, engine: Any, action: Action, target: Character, dmg_ctx: DamageContext
    ) -> None:
        actor = action.actor
        consumed = consume_bloodfeast(engine, 30, consumer=actor, reason="饥渴")
        steps = consumed // 5
        if steps > 0:
            add_progenitor_blood(engine, actor, steps, reason="饥渴")

        total_bleed_apply = 6 + (steps * 3)
        if _is_lost_clash_or_aoe(action):
            total_bleed_apply = total_bleed_apply // 2

        if total_bleed_apply > 0:
            engine.apply_status(target, "流血", total_bleed_apply, source=actor)


class ImpaleBloodSkill(Skill):
    """二技能·楔血 (6+3+3+3，第2枚不可摧毁)：流血总和每5层硬币威力+1(至多4)；至多耗55血宴每5层双方+2流血自身+1始祖之血；命中+5流血且不败时耗15血宴双方+6流血并引爆流血一次。"""

    def __init__(self):
        super().__init__(
            skill_id="impale_blood_s2",
            name="楔血",
            tier=2,
            base_power=6,
            coins=[
                Coin(3, 0.5),
                Coin(3, 0.5, unbreakable=True),
                Coin(3, 0.5),
            ],
            target_type="single_enemy",
            description=(
                "6+3+3+3（第2枚不可摧毁）。目标与自身流血总和每有 5 层硬币威力+1（至多+4）；"
                "至多消耗 55 层血宴，每消耗 5 层使双方施加 2 层流血、自身获得 1 层始祖之血；"
                "命中时施加 5 层流血，若未拼点失败则消耗 15 层血宴使双方再施加 6 层流血；命中时流血引爆一次。"
            ),
        )

    def on_before_roll(
        self, engine: Any, actor: Character, roll_state: Dict[str, Any]
    ) -> None:
        action: Optional[Action] = roll_state.get("action")
        tgt = _get_action_primary_target(engine, action, roll_state.get("clash_opponent"))
        if tgt is not None:
            total_bleed = actor.get_status_stacks("流血") + tgt.get_status_stacks("流血")
            bonus = min(4, total_bleed // 5)
            if bonus > 0:
                for c in roll_state["coins"]:
                    c.value += bonus

    def on_hit(
        self, engine: Any, action: Action, target: Character, dmg_ctx: DamageContext
    ) -> None:
        actor = action.actor
        consumed55 = consume_bloodfeast(engine, 55, consumer=actor, reason="楔血")
        steps = consumed55 // 5
        if steps > 0:
            engine.apply_status(target, "流血", steps * 2, source=actor)
            engine.apply_status(actor, "流血", steps * 2, source=actor)
            add_progenitor_blood(engine, actor, steps, reason="楔血")

        engine.apply_status(target, "流血", 5, source=actor)

        if not _is_lost_clash_or_aoe(action):
            consumed15 = consume_bloodfeast(engine, 15, consumer=actor, reason="楔血追加")
            if consumed15 >= 15:
                engine.apply_status(target, "流血", 6, source=actor)
                engine.apply_status(actor, "流血", 6, source=actor)

        trigger_bleed_once(engine, target, source=actor)


class DesireSkill(Skill):
    """三技能·欲望 (8+4+4+4+4，普通群攻，不可摧毁)：流血总和每5层硬币威力+1(至多5)+始祖阶位点；至多耗250血宴增伤1%/层且每50层战后引爆流血(失败至多3次)；命中施加流血与耗5血宴。"""

    def __init__(self):
        super().__init__(
            skill_id="desire_s3",
            name="欲望",
            tier=3,
            base_power=8,
            coins=[Coin(4, 0.5) for _ in range(4)],
            target_type="all_enemies",
            is_aoe=True,
            unbreakable=True,
            description=(
                "8+4+4+4+4 不可摧毁群攻。敌我流血总和每 5 层硬币威力+1（至多+5），额外+始祖之血序列号点；"
                "至多消耗 250 层血宴每层+1%伤害，每 50 层在攻击后引爆流血 1 次（拼点失败最多引爆 3 次）；"
                "命中施加 5 流血及（未失败时）始祖之血/5 层流血，并额外耗 5 血宴使双方+5流血。"
            ),
        )

    def on_before_roll(
        self, engine: Any, actor: Character, roll_state: Dict[str, Any]
    ) -> None:
        enemies = engine.get_enemies(actor)
        max_enemy_bleed = max((e.get_status_stacks("流血") for e in enemies), default=0)
        total_bleed = actor.get_status_stacks("流血") + max_enemy_bleed
        bonus = min(5, total_bleed // 5) + get_progenitor_tier(actor)
        if bonus > 0:
            for c in roll_state["coins"]:
                c.value += bonus

    def _ensure_250_consumed(self, engine: Any, action: Action) -> int:
        if "desire_consumed_250" not in action.extra:
            action.extra["desire_consumed_250"] = consume_bloodfeast(
                engine, 250, consumer=action.actor, reason="欲望"
            )
        return int(action.extra["desire_consumed_250"])

    def on_aoe_start(self, engine: Any, action: Action) -> None:
        self._ensure_250_consumed(engine, action)

    def on_unbreakable_attack_start(self, engine: Any, action: Action) -> None:
        self._ensure_250_consumed(engine, action)

    def modify_damage(self, engine: Any, action: Action, dmg_ctx: DamageContext) -> None:
        consumed = self._ensure_250_consumed(engine, action)
        if consumed > 0:
            dmg_ctx.mul_percent(100 + consumed)

    def on_hit(
        self, engine: Any, action: Action, target: Character, dmg_ctx: DamageContext
    ) -> None:
        actor = action.actor
        action.extra.setdefault("desire_hit_targets", []).append(target)

        if not _is_lost_clash_or_aoe(action):
            pb_bleed = get_progenitor_blood(actor) // 5
            if pb_bleed > 0:
                engine.apply_status(target, "流血", pb_bleed, source=actor)

        engine.apply_status(target, "流血", 5, source=actor)

        if "desire_consumed_5" not in action.extra:
            action.extra["desire_consumed_5"] = consume_bloodfeast(
                engine, 5, consumer=actor, reason="欲望追加"
            )
        if action.extra["desire_consumed_5"] >= 5:
            engine.apply_status(target, "流血", 5, source=actor)
            if not action.extra.get("desire_self_5_applied"):
                action.extra["desire_self_5_applied"] = True
                engine.apply_status(actor, "流血", 5, source=actor)

    def on_attack_end(self, engine: Any, action: Action) -> None:
        actor = action.actor
        consumed = int(action.extra.get("desire_consumed_250", 0))
        burst_times = consumed // 50
        if _is_lost_clash_or_aoe(action):
            burst_times = min(3, burst_times)

        hit_targets: List[Character] = action.extra.get("desire_hit_targets", [])
        if burst_times > 0 and hit_targets:
            for _ in range(burst_times):
                for tgt in hit_targets:
                    if tgt.alive and tgt.hp > 0:
                        trigger_bleed_once(engine, tgt, source=actor)


# ==============================================================================
# 二阶段特殊/追击/反击技能
# ==============================================================================

class BloodfeastTimeSkill(Skill):
    """血宴时刻 (9+9，无差别群攻)：双方施加 (1+永不停止)*5 流血，生成 (1+永不停止)*16 血宴；至多耗10血宴多加5流血并获10始祖之血。"""

    def __init__(self):
        super().__init__(
            skill_id="bloodfeast_time",
            name="血宴时刻",
            tier="SP",
            base_power=9,
            coins=[Coin(9, 0.5)],
            target_type="all_others",
            is_aoe=True,
            indiscriminate=True,
            description=(
                "9+9 无差别群攻。使双方施加 (1+永不停止..)*5 层流血，生成 (1+永不停止..)*16 层血宴；"
                "至多消耗 10 层血宴（不足不生效），多施加 5 层流血并获得 10 层始祖之血。"
            ),
        )

    def _prepare_once(self, engine: Any, action: Action) -> None:
        if action.extra.get("_bf_time_prepared"):
            return
        action.extra["_bf_time_prepared"] = True
        actor = action.actor
        u = get_never_ending(actor)
        bleed_amt = (1 + u) * 5
        gen_bf = (1 + u) * 16

        action.extra["bf_time_bleed"] = bleed_amt
        engine.apply_status(actor, "流血", bleed_amt, source=actor)
        add_bloodfeast(engine, gen_bf, reason="血宴时刻")

        consumed = consume_bloodfeast(engine, 10, consumer=actor, reason="血宴时刻")
        if consumed >= 10:
            action.extra["bf_time_extra_bleed"] = 5
            engine.apply_status(actor, "流血", 5, source=actor)
            add_progenitor_blood(engine, actor, consumed, reason="血宴时刻")
        else:
            action.extra["bf_time_extra_bleed"] = 0

    def on_aoe_start(self, engine: Any, action: Action) -> None:
        self._prepare_once(engine, action)

    def on_unbreakable_attack_start(self, engine: Any, action: Action) -> None:
        self._prepare_once(engine, action)

    def on_hit(
        self, engine: Any, action: Action, target: Character, dmg_ctx: DamageContext
    ) -> None:
        self._prepare_once(engine, action)
        total_bleed = int(action.extra.get("bf_time_bleed", 5)) + int(
            action.extra.get("bf_time_extra_bleed", 0)
        )
        if total_bleed > 0:
            engine.apply_status(target, "流血", total_bleed, source=action.actor)


class HardbloodCloakSkill(Skill):
    """硬血派斗篷 (9+7)：拼点时至多耗5血宴回10血；失败至多耗5血宴双方+5流血且下次受击减伤(阶位*10)%；命中+5流血获1始祖之血。"""

    def __init__(self):
        super().__init__(
            skill_id="hardblood_cloak",
            name="硬血派斗篷",
            tier="SP",
            base_power=9,
            coins=[Coin(7, 0.5)],
            target_type="single_enemy",
            description=(
                "9+7。拼点时至多消耗 5 血宴回复 10 生命；"
                "拼点失败时至多消耗 5 血宴为双方施加 5 层流血，下次受到攻击减伤（始祖之血阶位×10）%；"
                "命中时施加 5 层流血，获得 1 层始祖之血。"
            ),
        )

    def on_clash_start(
        self, engine: Any, self_action: Action, opp_action: Action
    ) -> None:
        actor = self_action.actor
        consumed = consume_bloodfeast(engine, 5, consumer=actor, reason="硬血派斗篷拼点")
        if consumed >= 5:
            heal_character(engine, actor, 10, reason="硬血派斗篷")

    def on_clash_lose(
        self, engine: Any, self_action: Action, opp_action: Action, roll_value: int
    ) -> None:
        actor = self_action.actor
        consumed = consume_bloodfeast(engine, 5, consumer=actor, reason="硬血派斗篷败北")
        if consumed >= 5:
            engine.apply_status(actor, "流血", 5, source=actor)
            engine.apply_status(opp_action.actor, "流血", 5, source=actor)
        dr = get_progenitor_tier(actor) * 10
        if dr > 0:
            actor.custom_state["cloak_next_hit_dr"] = dr
            engine.log(f"  [硬血派斗篷] {actor.name} 获得下一次受击减伤 {dr}%！")

    def on_hit(
        self, engine: Any, action: Action, target: Character, dmg_ctx: DamageContext
    ) -> None:
        actor = action.actor
        engine.apply_status(target, "流血", 5, source=actor)
        add_progenitor_blood(engine, actor, 1, reason="硬血派斗篷命中")


class FragileVulnerabilitySkill(Skill):
    """脆弱不堪 (5+5+5)：拼点时施加5流血并至多耗40血宴每10层额外+3流血且终威与硬币+1；拼点胜利对方回合结束流血不扣层；命中增伤始祖之血*2%。"""

    def __init__(self):
        super().__init__(
            skill_id="fragile_vulnerability",
            name="脆弱不堪",
            tier="SP",
            base_power=5,
            coins=[Coin(5, 0.5), Coin(5, 0.5)],
            target_type="single_enemy",
            description=(
                "5+5+5。拼点时施加 5 层流血，至多消耗 40 层血宴每 10 层额外施加 3 层流血"
                "并使本技能最终威力与硬币威力+1；拼点胜利使对方本回合结束流血不扣层；"
                "命中时伤害增加（始祖之血层数×2）%。"
            ),
        )

    def on_clash_start(
        self, engine: Any, self_action: Action, opp_action: Action
    ) -> None:
        actor = self_action.actor
        opp = opp_action.actor
        engine.apply_status(opp, "流血", 5, source=actor)
        consumed = consume_bloodfeast(engine, 40, consumer=actor, reason="脆弱不堪")
        steps = consumed // 10
        if steps > 0:
            engine.apply_status(opp, "流血", steps * 3, source=actor)
            self_action.extra["fragile_power_bonus"] = (
                int(self_action.extra.get("fragile_power_bonus", 0)) + steps
            )

    def on_before_roll(
        self, engine: Any, actor: Character, roll_state: Dict[str, Any]
    ) -> None:
        action: Optional[Action] = roll_state.get("action")
        if action:
            bonus = int(action.extra.get("fragile_power_bonus", 0))
            if bonus > 0:
                for c in roll_state["coins"]:
                    c.value += bonus

    def on_after_roll(
        self, engine: Any, actor: Character, roll_state: Dict[str, Any]
    ) -> None:
        action: Optional[Action] = roll_state.get("action")
        if action:
            bonus = int(action.extra.get("fragile_power_bonus", 0))
            if bonus > 0:
                roll_state["total"] += bonus

    def on_clash_win(
        self, engine: Any, self_action: Action, opp_action: Action, roll_value: int
    ) -> None:
        _mark_no_bleed_decay_target(engine, self_action.actor, opp_action.actor)
        engine.log(f"  [脆弱不堪] {opp_action.actor.name} 本回合结束流血不扣层！")

    def modify_damage(self, engine: Any, action: Action, dmg_ctx: DamageContext) -> None:
        pb = get_progenitor_blood(action.actor)
        if pb > 0:
            dmg_ctx.mul_percent(100 + pb * 2)


class ExciseSkill(Skill):
    """剜除 (9+16，无差别群攻)：90始祖之血改放奥义·球；最终威力+自身流血；过渡自身流血给对方；耗至多100血宴增伤1%/层并触发流血。"""

    def __init__(self):
        super().__init__(
            skill_id="excise",
            name="剜除",
            tier="SP",
            base_power=9,
            coins=[Coin(16, 0.5)],
            target_type="all_others",
            is_aoe=True,
            indiscriminate=True,
            description=(
                "9+16 无差别群攻。若拥有 90 层始祖之血则改为释放【硬血派奥义·球】。"
                "最终威力增加自身流血层数；使用时将自身流血过渡给所有目标（自身流血不低于永不停止层），"
                "回合结束全场流血不扣层；命中至多耗 100 血宴每层+1%伤害且额外施加耗量/10流血；"
                "命中触发流血 1 次并施加 10 层流血；战后获得失去流血层数层始祖之血。"
            ),
        )

    def on_after_roll(
        self, engine: Any, actor: Character, roll_state: Dict[str, Any]
    ) -> None:
        roll_state["total"] += actor.get_status_stacks("流血")

    def _transfer_bleed(self, engine: Any, action: Action) -> None:
        if action.extra.get("_excise_transferred"):
            return
        action.extra["_excise_transferred"] = True
        actor = action.actor
        _mark_no_bleed_decay_all(engine, actor)

        self_bleed = actor.get_status_stacks("流血")
        min_bleed = get_never_ending(actor)
        after_bleed = min(self_bleed, min_bleed) if min_bleed > 0 else 0
        lost_bleed = max(0, self_bleed - after_bleed)
        action.extra["excise_lost_bleed"] = lost_bleed

        if self_bleed > 0:
            actor.custom_state["_restoring_bleed"] = True
            try:
                if after_bleed <= 0:
                    engine.remove_status(actor, "流血")
                else:
                    engine.set_status_stacks(actor, "流血", after_bleed)
            finally:
                actor.custom_state["_restoring_bleed"] = False

            targets = (
                [t for t in action.targets if t.alive]
                if action.targets
                else [c for c in engine.get_living_characters() if c is not actor]
            )
            for tgt in targets:
                engine.apply_status(tgt, "流血", self_bleed, source=actor)
            engine.log(
                f"  [剜除] {actor.name} 将 {self_bleed} 层流血过渡给全场其他角色"
                f"（自身保留 {after_bleed} 层，失去 {lost_bleed} 层）"
            )

    def on_aoe_start(self, engine: Any, action: Action) -> None:
        self._transfer_bleed(engine, action)

    def on_unbreakable_attack_start(self, engine: Any, action: Action) -> None:
        self._transfer_bleed(engine, action)

    def _ensure_100_consumed(self, engine: Any, action: Action) -> int:
        if "excise_consumed_100" not in action.extra:
            action.extra["excise_consumed_100"] = consume_bloodfeast(
                engine, 100, consumer=action.actor, reason="剜除"
            )
        return int(action.extra["excise_consumed_100"])

    def modify_damage(self, engine: Any, action: Action, dmg_ctx: DamageContext) -> None:
        consumed = self._ensure_100_consumed(engine, action)
        if consumed > 0:
            dmg_ctx.mul_percent(100 + consumed)

    def on_hit(
        self, engine: Any, action: Action, target: Character, dmg_ctx: DamageContext
    ) -> None:
        actor = action.actor
        consumed = self._ensure_100_consumed(engine, action)
        trigger_bleed_once(engine, target, source=actor)
        extra_bleed = consumed // 10
        engine.apply_status(target, "流血", 10 + extra_bleed, source=actor)

    def on_attack_end(self, engine: Any, action: Action) -> None:
        lost = int(action.extra.get("excise_lost_bleed", 0))
        if lost > 0:
            add_progenitor_blood(engine, action.actor, lost, reason="剜除")


class HardbloodUltimateBallSkill(Skill):
    """硬血派奥义·球 (32+5+5+5+5，敌方群攻)：耗全部血宴下轮初获摩天轮；每正面追加始祖之血伤；获2永不停止..；耗至多60始祖之血施加等量流血并引爆。"""

    def __init__(self):
        super().__init__(
            skill_id="hardblood_ultimate_ball",
            name="硬血派奥义·球",
            tier="EGO",
            base_power=32,
            coins=[Coin(5, 0.5) for _ in range(4)],
            target_type="all_enemies",
            is_aoe=True,
            description=(
                "32+5+5+5+5 敌方群攻。使用时消耗全部血宴使自身下轮开始获得【摩天轮】，并获得 2 层【永不停止..】；"
                "每有 1 枚正面追加（消耗前）始祖之血层数等量伤害；命中至多消耗 60 层始祖之血并施加等量流血，随后引爆 1 次流血。"
            ),
        )

    def on_after_roll(
        self, engine: Any, actor: Character, roll_state: Dict[str, Any]
    ) -> None:
        action: Optional[Action] = roll_state.get("action")
        if action is not None:
            heads = sum(1 for (_, trig, _) in roll_state.get("coin_results", []) if trig)
            action.extra["ball_heads"] = heads

    def _on_cast_once(self, engine: Any, action: Action) -> None:
        if action.extra.get("_ball_cast_done"):
            return
        action.extra["_ball_cast_done"] = True
        actor = action.actor
        pool = get_bloodfeast(engine)
        if pool > 0:
            consume_bloodfeast(engine, pool, consumer=actor, reason="硬血派奥义·球")
        actor.custom_state["gain_ferris_next_round"] = True
        engine.log(f"  [硬血派奥义·球] {actor.name} 下轮开始时将获得【摩天轮】！")
        add_never_ending(engine, actor, 2)

    def on_aoe_start(self, engine: Any, action: Action) -> None:
        self._on_cast_once(engine, action)

    def on_unbreakable_attack_start(self, engine: Any, action: Action) -> None:
        self._on_cast_once(engine, action)

    def on_hit(
        self, engine: Any, action: Action, target: Character, dmg_ctx: DamageContext
    ) -> None:
        if dmg_ctx.is_bonus_damage or dmg_ctx.source_type == "bonus":
            return

        actor = action.actor
        if "ball_pb_consumed" not in action.extra:
            pb_before = get_progenitor_blood(actor)
            consumed_pb = consume_progenitor_blood(engine, actor, 60)
            action.extra["ball_pb_before"] = pb_before
            action.extra["ball_pb_consumed"] = consumed_pb

        pb_before = int(action.extra["ball_pb_before"])
        consumed_pb = int(action.extra["ball_pb_consumed"])
        heads = int(action.extra.get("ball_heads", 0))

        if heads > 0 and pb_before > 0 and target.alive and target.hp > 0:
            engine.apply_bonus_damage(
                attacker=actor,
                target=target,
                raw_damage=heads * pb_before,
                skill=None,
                action=None,
                source_type="bonus",
            )

        if consumed_pb > 0 and target.alive and target.hp > 0:
            engine.apply_status(target, "流血", consumed_pb, source=actor)

        if target.alive and target.hp > 0:
            trigger_bleed_once(engine, target, source=actor)


class LaSangreSkill(Skill):
    """La Sangre (99+1，单体敌方)：不受威力增减影响，不会被转化为不可摧毁；改写对方拼点技能；堂吉诃德命中即杀并清永不停止..；非堂吉诃德对调99与1。"""

    def __init__(self, swapped: bool = False):
        super().__init__(
            skill_id="la_sangre",
            name="La Sangre",
            tier="EX",
            base_power=1 if swapped else 99,
            coins=[Coin(99 if swapped else 1, 0.5)],
            target_type="single_enemy",
            unbreakable=False,
            description=(
                "99+1 单体敌方技能（不会被转化为不可摧毁，不受威力增减影响）。"
                "拼点时若对方技能不是 La Sangre，则将其也改为 La Sangre（非堂吉诃德释放则基础值与加值对调为 1+99）。"
                "堂吉诃德命中目标时直接击杀对方并失去所有【永不停止..】；堂吉诃德被此技能击中时失去所有【永不停止..】。"
            ),
        )

    def on_before_roll(
        self, engine: Any, actor: Character, roll_state: Dict[str, Any]
    ) -> None:
        action: Optional[Action] = roll_state.get("action")
        if action is not None:
            action.extra["ignore_power_mods"] = True
        if not _is_don_quixote(actor):
            self.base_power = 1
            if self.coins:
                self.coins[0].value = 99
            roll_state["base_power"] = 1
            if roll_state["coins"]:
                roll_state["coins"][0].value = 99
        else:
            self.base_power = 99
            if self.coins:
                self.coins[0].value = 1

    def on_clash_start(
        self, engine: Any, self_action: Action, opp_action: Action
    ) -> None:
        self_action.extra["ignore_power_mods"] = True
        opp_action.extra["ignore_power_mods"] = True
        if opp_action.skill is not None and opp_action.skill.skill_id != "la_sangre":
            is_don = _is_don_quixote(opp_action.actor)
            opp_action.skill = LaSangreSkill(swapped=not is_don)
            opp_action.clashable = True
            engine.log(
                f"  [La Sangre] {opp_action.actor.name} 的技能被强制改写为 "
                f"【La Sangre({opp_action.skill.format_formula()})】！"
            )

    def on_hit(
        self, engine: Any, action: Action, target: Character, dmg_ctx: DamageContext
    ) -> None:
        actor = action.actor
        if _is_don_quixote(actor):
            if target.alive:
                engine.log(f"  [La Sangre] 堂吉诃德的血枪贯穿了 {target.name}（即死）！")
                target.hp = 0
                engine._check_death(target, killer=actor, damage_context=dmg_ctx)
            if actor.get_status("永不停止.."):
                engine.remove_status(actor, "永不停止..")
                actor.custom_state["replace_next_active_la_sangre"] = False
                engine.log(f"  [La Sangre] {actor.name} 失去了所有【永不停止..】！")

        if _is_don_quixote(target):
            if target.get_status("永不停止.."):
                engine.remove_status(target, "永不停止..")
                target.custom_state["replace_next_active_la_sangre"] = False
                engine.log(f"  [La Sangre] {target.name} 被击中，失去了所有【永不停止..】！")


# ==============================================================================
# 阶段切换与牌库/BGM调度
# ==============================================================================

def _equip_ferris_deck(char: Character, refill_now: bool = True) -> None:
    char.skill_template = [
        (EternalFestivalSkill(), 4),
        (UnendingParadeSkill(), 2),
    ]
    if refill_now:
        char.available_skills.clear()
        char.refill_skills()


def _equip_phase2_deck(char: Character, refill_now: bool = True) -> None:
    char.set_standard_skills(HungerSkill(), ImpaleBloodSkill(), DesireSkill())
    if refill_now:
        char.available_skills.clear()
        char.refill_skills()


def _get_desired_bgm_id(
    char: Character, has_fw_override: Optional[bool] = None
) -> Optional[str]:
    gain_count = int(char.custom_state.get("ferris_gain_count", 0))
    has_fw = has_ferris_wheel(char) if has_fw_override is None else has_fw_override

    if gain_count <= 0:
        return None
    if gain_count == 1:
        return "hero-1-1" if has_fw else "hero-1-2"
    if gain_count == 2:
        return "hero-2-1" if has_fw else "hero-2-2"
    return "hero-3"


def _prepare_own_bgm_switch(char: Character, has_fw: bool) -> None:
    """
    自身阶段变化导致 BGM 曲目切换时，将新旧曲目进度归零（自身切换不继承时间戳）；
    若 desired_id 未变（如第3次之后），则不重置进度。
    """
    old_id = char.custom_state.get("active_bgm_id")
    new_id = _get_desired_bgm_id(char, has_fw_override=has_fw)
    if new_id != old_id:
        for tr in getattr(char, "bgm_tracks", []):
            if tr.track_id in (old_id, new_id):
                tr.progress_sec = 0.0
    char.custom_state["active_bgm_id"] = new_id


def _update_bgm_state(engine: Any, char: Character) -> None:
    desired_id = _get_desired_bgm_id(char)
    old_id = char.custom_state.get("active_bgm_id")
    if desired_id != old_id:
        for tr in getattr(char, "bgm_tracks", []):
            if tr.track_id in (old_id, desired_id):
                tr.progress_sec = 0.0
        char.custom_state["active_bgm_id"] = desired_id
    engine.bgm.evaluate(reason=f"{char.name} BGM状态更新({desired_id})")


def _grant_ferris_wheel(engine: Any, char: Character, reason: str) -> None:
    if not char.alive:
        return
    if not has_ferris_wheel(char):
        count = int(char.custom_state.get("ferris_gain_count", 0)) + 1
        char.custom_state["ferris_gain_count"] = count
        _prepare_own_bgm_switch(char, has_fw=True)
        engine.apply_status(char, FerrisWheelStatus(stacks=1), source=char)
        _equip_ferris_deck(char, refill_now=True)
        char.custom_state["round_used_actions"] = []
        engine.log(f"[摩天轮] {char.name} 第 {count} 次获得【摩天轮】({reason})，牌库切换为摩天轮技能组！")
        _update_bgm_state(engine, char)


def _remove_ferris_wheel(engine: Any, char: Character, reason: str) -> None:
    if not has_ferris_wheel(char):
        return
    loss_count = int(char.custom_state.get("ferris_loss_count", 0)) + 1
    char.custom_state["ferris_loss_count"] = loss_count
    _prepare_own_bgm_switch(char, has_fw=False)
    engine.remove_status(char, "摩天轮")
    engine.log(f"[摩天轮] {char.name} 第 {loss_count} 次失去【摩天轮】({reason})！")

    if not is_in_phase2(char):
        char.custom_state["in_phase2"] = True
        char.custom_state.setdefault("progenitor_blood", 0)
        engine.log(f"[阶段转换] {char.name} 进入【二阶段：血魔之王】！")

    _sync_progenitor_status(engine, char)
    _equip_phase2_deck(char, refill_now=True)
    sync_bleed_floor_with_never_ending(engine, char)
    _update_bgm_state(engine, char)


# ==============================================================================
# 核心被动系统
# ==============================================================================

class BloodfiendCorePassive(Passive):
    """
    整合堂吉诃德一/二阶段全部机制：
    - 全场共享血宴监听、血魔之王触发（回复消耗量 50% 生命）
    - 摩天轮常驻减伤、免疫负面状态、受伤反挂流血、拼点胜利+永不停止..、轮末追击0伤技能、不可获得始祖之血
    - 始祖之血阶位加成、强制拼点（斗篷 & 脆弱不堪）、不可摧毁转化
    - 堂吉诃德阈值锁血无敌（18回合冷却）与追击剜除、每(永不停止+1)回合血宴时刻、La Sangre 替换
    - 衰老最终威力修正、全技能拼点失败伤害-50%、流血不扣层控制
    """

    def __init__(self):
        super().__init__(
            name="血魔之王·堂吉诃德",
            description=(
                "一阶段【摩天轮】：每回合初获9守护，受击-60%伤，免疫负面状态，无法获得始祖之血，"
                "受伤反挂等量流血，拼点胜+1永不停止..，轮末追击所有未造成伤害技能后移除摩天轮进入二阶段。\n"
                "二阶段【血魔之王 / 始祖之血 / 堂吉诃德 / 衰老】：共享血宴触发 50% 回复与强壮/始祖之血；"
                "按始祖之血阶位强化威力、减免负面伤害并强制拼点硬血派斗篷/脆弱不堪；"
                "75%/50%/25%/5%阈值锁血无敌（冷却18回合）并在下回合初追击剜除；"
                "衰老最终威力 -8+已耗血宴/30（至多+3）；自身所有技能拼点失败时造成的伤害-50%。"
            ),
        )

    def is_active(self, engine: Any, owner: Character) -> bool:
        return owner.alive

    def on_register(self, engine: Any, owner: Character) -> None:
        super().on_register(engine, owner)
        owner.custom_state["is_don_quixote_bloodfiend"] = True
        owner.custom_state.setdefault("in_phase2", False)
        owner.custom_state.setdefault("progenitor_blood", 0)
        owner.custom_state.setdefault("ferris_gain_count", 0)
        owner.custom_state.setdefault("ferris_loss_count", 0)
        owner.custom_state.setdefault("damage_dealt_by_turn", {})
        owner.custom_state.setdefault("round_used_actions", [])
        owner.custom_state.setdefault("threshold_cooldowns", {})
        owner.custom_state.setdefault("next_turn_strength", 0)
        owner.custom_state.setdefault("next_turn_coin_up", 0)
        owner.custom_state.setdefault("next_turn_dmg_up", 0)
        owner.custom_state.setdefault("phase2_turn_counter", 0)
        owner.custom_state.setdefault("no_bleed_decay_turns", set())
        owner.custom_state.setdefault("no_bleed_decay_targets", {})

        bf_state = get_bf_state(engine)
        bf_state["king_listeners"].append(lambda eng, amt: self._on_bloodfeast_consumed(eng, owner, amt))

        self.bind(engine, EventType.GAME_START, self._on_game_start, priority=0)
        self.bind(engine, EventType.ROUND_START, self._on_round_start, priority=0)
        self.bind(engine, EventType.ROUND_END, self._on_round_end, priority=10)
        self.bind(engine, EventType.TURN_START, self._on_turn_start, priority=0)
        self.bind(engine, EventType.TURN_END, self._on_turn_end_snapshot, priority=5)
        self.bind(engine, EventType.TURN_END, self._on_turn_end_restore, priority=12)

        self.bind(engine, EventType.STATUS_APPLY, self._on_status_apply, priority=-10)
        self.bind(engine, EventType.STATUS_REMOVE, self._on_status_remove, priority=0)

        self.bind(engine, EventType.AFTER_SELECT_ACTION, self._on_after_select_action, priority=0)
        self.bind(engine, EventType.RESOLVE_MATCHUPS, self._on_resolve_matchups, priority=50)

        self.bind(engine, EventType.BEFORE_SKILL_ROLL, self._on_before_skill_roll_buffs, priority=10)
        self.bind(engine, EventType.BEFORE_SKILL_ROLL, self._on_before_skill_roll_ignore, priority=999)
        self.bind(engine, EventType.AFTER_SKILL_ROLL, self._on_after_skill_roll_buffs, priority=10)
        self.bind(engine, EventType.AFTER_SKILL_ROLL, self._on_after_skill_roll_ignore, priority=999)

        self.bind(engine, EventType.CLASH_WIN, self._on_clash_win, priority=10)
        self.bind(engine, EventType.CALCULATE_DAMAGE, self._on_calculate_damage, priority=15)
        self.bind(engine, EventType.BEFORE_TAKE_DAMAGE, self._on_before_take_damage_reduce, priority=20)
        self.bind(engine, EventType.BEFORE_TAKE_DAMAGE, self._on_before_take_damage_threshold, priority=999)
        self.bind(engine, EventType.AFTER_TAKE_DAMAGE, self._on_after_take_damage, priority=10)
        self.bind(engine, EventType.CHARACTER_DEATH, self._on_character_death, priority=-10)

    def _on_bloodfeast_consumed(self, engine: Any, owner: Character, consumed: int) -> None:
        if not owner.alive or not is_in_phase2(owner) or consumed <= 0:
            return
        tier = get_progenitor_tier(owner)
        heal_amt = floor_mul(consumed, 50, 100)
        if heal_amt > 0:
            heal_character(engine, owner, heal_amt, reason="血魔之王")

        owner.custom_state["next_turn_strength"] = int(owner.custom_state.get("next_turn_strength", 0)) + 1
        if tier >= 3:
            owner.custom_state["next_turn_coin_up"] = int(owner.custom_state.get("next_turn_coin_up", 0)) + 1
            owner.custom_state["next_turn_dmg_up"] = int(owner.custom_state.get("next_turn_dmg_up", 0)) + 1
            engine.log(
                f"  [血魔之王(三阶)] {owner.name} 下回合将获得 1 层强壮、1 层硬币威力强化、1 层伤害提升！"
            )
        else:
            engine.log(f"  [血魔之王] {owner.name} 下回合将获得 1 层强壮！")
        add_progenitor_blood(engine, owner, 1, reason="血魔之王")

    def _on_game_start(self, ctx: EventContext) -> None:
        owner = self.owner
        if owner is None or not owner.alive:
            return
        _grant_ferris_wheel(ctx.engine, owner, reason="游戏开始")

    def _on_round_start(self, ctx: EventContext) -> None:
        owner = self.owner
        if owner is None or not owner.alive:
            return
        owner.custom_state["round_used_actions"] = []
        if owner.custom_state.pop("gain_ferris_next_round", False):
            _grant_ferris_wheel(ctx.engine, owner, reason="硬血派奥义·球")

    def _on_turn_start(self, ctx: EventContext) -> None:
        owner = self.owner
        engine = ctx.engine
        if owner is None or not owner.alive:
            return

        owner.custom_state["intercepted_enemy_actions"] = set()

        # 摩天轮：每回合开始获得9层守护
        if has_ferris_wheel(owner):
            cur_prot = owner.get_status_stacks("守护")
            if cur_prot < 9:
                engine.apply_status(owner, "守护", 9 - cur_prot, source=owner)

        # 二阶段：发放血魔之王延后至本回合的增益
        if is_in_phase2(owner):
            _sync_progenitor_status(engine, owner)
            s_amt = int(owner.custom_state.pop("next_turn_strength", 0))
            c_amt = int(owner.custom_state.pop("next_turn_coin_up", 0))
            d_amt = int(owner.custom_state.pop("next_turn_dmg_up", 0))
            if s_amt > 0:
                engine.apply_status(owner, "强壮", s_amt, source=owner)
            if c_amt > 0:
                engine.apply_status(owner, "硬币威力强化", c_amt, source=owner)
            if d_amt > 0:
                engine.apply_status(owner, "伤害提升", d_amt, source=owner)

            sync_bleed_floor_with_never_ending(engine, owner)

            # 阈值触发后下回合初追击【剜除】（90始祖之血改为【硬血派奥义·球】）
            if owner.custom_state.get("threshold_invuln") and not engine.check_victory():
                self._try_pursue_excise(engine, owner)

            # 每 (永不停止层数 + 1) 回合开始追击一次【血宴时刻】
            owner.custom_state["phase2_turn_counter"] = int(owner.custom_state.get("phase2_turn_counter", 0)) + 1
            interval = get_never_ending(owner) + 1
            if owner.custom_state["phase2_turn_counter"] >= interval and not engine.check_victory():
                owner.custom_state["phase2_turn_counter"] = 0
                self._pursue_aoe_skill(engine, owner, BloodfeastTimeSkill(), label="血宴时刻追击")

    def _pursue_aoe_skill(
        self, engine: Any, owner: Character, skill: Skill, label: str = "追击"
    ) -> bool:
        if not owner.alive or engine.check_victory():
            return False
        _apply_progenitor_unbreakable_to_skill(owner, skill)
        act = Action(
            actor=owner,
            skill=skill,
            targets=[],
            consume_from_hand=False,
            is_pursuit=True,
            clashable=False,
        )
        engine.log(f"[{label}] {owner.name} 追击释放【{skill.name}({skill.format_formula()})】！")
        saved_selections = list(engine.current_turn_selections)
        engine.current_turn_selections = []
        try:
            engine._resolve_aoe(act)
            engine._drain_pursuit_queue()
        finally:
            engine.current_turn_selections = saved_selections
        return bool(act.extra.get("aoe_resolved") or act.extra.get("action_resolved"))

    def _try_pursue_excise(self, engine: Any, owner: Character) -> None:
        if get_progenitor_blood(owner) >= 90:
            skill: Skill = HardbloodUltimateBallSkill()
            lbl = "阈值追击(90始祖之血转化)"
        else:
            skill = ExciseSkill()
            lbl = "阈值追击"

        fired = self._pursue_aoe_skill(engine, owner, skill, label=lbl)
        if fired:
            owner.custom_state["threshold_invuln"] = False
            th_key = owner.custom_state.pop("pending_threshold_key", None)
            if th_key is not None:
                cooldowns: Dict[str, int] = owner.custom_state.setdefault("threshold_cooldowns", {})
                cooldowns[th_key] = engine.global_turn + 18
            engine.log(f"  [堂吉诃德] {owner.name} 已追击出【{skill.name}】，无敌状态解除（阈值冷却18回合）！")
        else:
            engine.log(f"  [堂吉诃德] {owner.name} 本回合未能追击出【{skill.name}】，将继续保持无敌并尝试追击！")

    def _on_round_end(self, ctx: EventContext) -> None:
        owner = self.owner
        engine = ctx.engine
        if owner is None or not owner.alive or not has_ferris_wheel(owner):
            return

        used_actions: List[Action] = list(owner.custom_state.get("round_used_actions", []))
        owner.custom_state["round_used_actions"] = []

        unharmed = [
            act
            for act in used_actions
            if act.skill is not None and int(act.extra.get("_total_damage_dealt", 0)) <= 0
        ]

        if unharmed and not engine.check_victory():
            engine.log(
                f"[摩天轮·轮末追击] {owner.name} 本轮共有 {len(unharmed)} 个已使用但未造成伤害的技能，全部追击！"
            )
            saved_selections = list(engine.current_turn_selections)
            engine.current_turn_selections = []
            try:
                for orig_act in unharmed:
                    if not owner.alive or engine.check_victory():
                        break
                    sk_clone = orig_act.skill.clone()
                    _apply_progenitor_unbreakable_to_skill(owner, sk_clone)
                    p_act = Action(
                        actor=owner,
                        skill=sk_clone,
                        targets=[] if sk_clone.is_aoe else [t for t in orig_act.targets if t.alive],
                        consume_from_hand=False,
                        is_pursuit=True,
                        clashable=False,
                    )
                    if not sk_clone.is_aoe and not p_act.targets:
                        enemies = engine.get_enemies(owner)
                        if not enemies:
                            continue
                        p_act.targets = [enemies[0]]
                    engine.enqueue_action(p_act)
                engine._drain_pursuit_queue()
            finally:
                engine.current_turn_selections = saved_selections

        if owner.alive and not engine.check_victory():
            _remove_ferris_wheel(engine, owner, reason="一轮结束")

    def _on_turn_end_snapshot(self, ctx: EventContext) -> None:
        owner = self.owner
        if owner is None:
            return
        snap = {
            id(c): (c, c.get_status_stacks("流血"))
            for c in ctx.engine.get_living_characters()
            if c.get_status_stacks("流血") > 0
        }
        owner.custom_state["_turn_end_bleed_snap"] = snap

    def _on_turn_end_restore(self, ctx: EventContext) -> None:
        owner = self.owner
        engine = ctx.engine
        if owner is None:
            return
        snap: Dict[int, Tuple[Character, int]] = owner.custom_state.pop("_turn_end_bleed_snap", {})
        no_decay_all = engine.global_turn in owner.custom_state.get("no_bleed_decay_turns", set())
        no_decay_targets: Set[int] = owner.custom_state.get("no_bleed_decay_targets", {}).get(
            engine.global_turn, set()
        )

        for cid, (char, prev_stacks) in snap.items():
            if not char.alive:
                continue
            if no_decay_all or cid in no_decay_targets:
                cur = char.get_status_stacks("流血")
                if cur < prev_stacks:
                    char.custom_state["_restoring_bleed"] = True
                    try:
                        engine.apply_status(char, "流血", prev_stacks - cur, source=owner)
                    finally:
                        char.custom_state["_restoring_bleed"] = False

        sync_bleed_floor_with_never_ending(engine, owner)

    def _on_status_apply(self, ctx: EventContext) -> None:
        owner = self.owner
        if owner is None or ctx.data.get("target") is not owner:
            return
        if not has_ferris_wheel(owner):
            return

        st_obj = ctx.data.get("status_obj")
        st_name = ctx.data.get("status_name", "")
        extra = ctx.data.get("extra", {}) or {}
        is_debuff = bool(
            (st_obj is not None and st_obj.is_debuff)
            or STATUS_CATEGORIES.get(st_name) == "debuff"
            or extra.get("category") == "debuff"
        )
        if is_debuff:
            ctx.cancelled = True
            ctx.engine.log(f"  [摩天轮] {owner.name} 免疫负面状态【{st_name}】！")

    def _on_status_remove(self, ctx: EventContext) -> None:
        owner = self.owner
        if owner is None or ctx.data.get("target") is not owner:
            return
        st = ctx.data.get("status")
        if st is not None and st.name == "流血":
            sync_bleed_floor_with_never_ending(ctx.engine, owner)

    def _on_after_select_action(self, ctx: EventContext) -> None:
        owner = self.owner
        engine = ctx.engine
        action: Optional[Action] = ctx.data.get("action")
        if owner is None or action is None or action.actor is not owner or action.skill is None:
            return

        # 永不停止.. 达到 18 层时替换下一个主动释放技能为 La Sangre
        if owner.custom_state.get("replace_next_active_la_sangre"):
            owner.custom_state["replace_next_active_la_sangre"] = False
            enemies = engine.get_enemies(owner)
            if enemies:
                action.skill = LaSangreSkill(swapped=False)
                if len(action.targets) != 1 or action.targets[0] not in enemies:
                    action.targets = [enemies[0]]
                action.clashable = True
                action.extra["_replaced_by_la_sangre"] = True
                engine.log(f"  [堂吉诃德] 下一个主动技能已替换为【La Sangre(99+1)】！")

        # 始祖之血 2/3 阶：转化技能不可摧毁（La Sangre 除外）
        if is_in_phase2(owner):
            _apply_progenitor_unbreakable_to_skill(owner, action.skill)

        # 摩天轮阶段记录所有本轮使用的非追击技能
        if has_ferris_wheel(owner) and not action.is_pursuit:
            action.extra.setdefault("_total_damage_dealt", 0)
            owner.custom_state.setdefault("round_used_actions", []).append(action)

    # ------------------------------------------------------------------
    # 二阶段强制拼点调度（硬血派斗篷 & 脆弱不堪）
    # ------------------------------------------------------------------
    def _run_clash_pair(
        self, engine: Any, act1: Action, act2: Action
    ) -> Tuple[Optional[Action], Optional[Action], int, int]:
        """执行单场拼点（不立即触发胜者伤害，由调用方按顺序结算伤害与不可摧毁）"""
        engine.log(
            f"[强制拼点] {act1.actor.name}[{act1.skill.name}] VS {act2.actor.name}[{act2.skill.name}]"
        )
        act1.skill.on_clash_start(engine, act1, act2)
        act2.skill.on_clash_start(engine, act2, act1)
        start_ctx = engine.events.emit(EventType.CLASH_START, engine, action1=act1, action2=act2)
        if start_ctx.cancelled or not act1.actor.alive or not act2.actor.alive:
            return None, None, 0, 0

        tie_count = 0
        while True:
            r1 = engine.roll_skill(act1, clash_opponent=act2.actor)
            r2 = engine.roll_skill(act2, clash_opponent=act1.actor)
            engine.events.emit(
                EventType.CLASH_ROLL, engine, action1=act1, action2=act2, roll1=r1, roll2=r2
            )
            if r1 > r2:
                winner_act, loser_act, win_roll, lose_roll = act1, act2, r1, r2
                break
            elif r2 > r1:
                winner_act, loser_act, win_roll, lose_roll = act2, act1, r2, r1
                break
            else:
                tie_count += 1
                engine.events.emit(
                    EventType.CLASH_TIE, engine, action1=act1, action2=act2, roll=r1, tie_count=tie_count
                )
                if tie_count >= engine.max_clash_ties:
                    engine.log(
                        f"  [平局取消] 连续 {engine.max_clash_ties} 次平局（点数 {r1}），取消双方技能！"
                    )
                    act1.cancelled = True
                    act2.cancelled = True
                    engine.events.emit(EventType.CLASH_CANCEL_99, engine, action1=act1, action2=act2)
                    return None, None, 0, 0

        loser_act.skill.on_clash_lose(engine, loser_act, winner_act, lose_roll)
        winner_act.skill.on_clash_win(engine, winner_act, loser_act, win_roll)
        return winner_act, loser_act, win_roll, lose_roll

    def _finalize_loser(
        self, engine: Any, winner_act: Action, loser_act: Action, win_roll: int, lose_roll: int
    ) -> Optional[Action]:
        u_act = engine._build_unbreakable_action(winner_act, loser_act, from_aoe=False)
        if u_act is None:
            loser_act.cancelled = True
            engine.log(
                f"  [拼点结果] {winner_act.actor.name}({win_roll}) 胜出！ "
                f"{loser_act.actor.name}({lose_roll}) 技能被摧毁"
            )
            engine.events.emit(
                EventType.CLASH_LOSE,
                engine,
                winner_action=winner_act,
                loser_action=loser_act,
                roll=lose_roll,
                destroyed=True,
            )
            engine.events.emit(EventType.SKILL_DESTROYED, engine, action=loser_act)
        else:
            loser_act.extra["action_resolved"] = True
            engine.log(
                f"  [拼点结果] {winner_act.actor.name}({win_roll}) 胜出！ "
                f"{loser_act.actor.name}({lose_roll}) 触发【不可摧毁】，保留为 [{u_act.skill.format_formula()}]"
            )
            engine.events.emit(
                EventType.CLASH_LOSE,
                engine,
                winner_action=winner_act,
                loser_action=loser_act,
                roll=lose_roll,
                destroyed=False,
                unbreakable_action=u_act,
            )

        engine.events.emit(
            EventType.CLASH_WIN,
            engine,
            winner_action=winner_act,
            loser_action=loser_act,
            roll=win_roll,
        )
        return u_act

    def _on_resolve_matchups(self, ctx: EventContext) -> None:
        owner = self.owner
        engine = ctx.engine
        if owner is None or not owner.alive or not is_in_phase2(owner):
            return
        if owner.custom_state.get("_in_forced_clash"):
            return

        remaining: List[Action] = ctx.data.get("actions", [])
        intercepted_ids: Set[int] = owner.custom_state.setdefault("intercepted_enemy_actions", set())

        # 若堂吉诃德正主动用 La Sangre 与该敌人互拼，不抢先用斗篷截掉 La Sangre 的拼点机会
        la_sangre_targets: Set[int] = {
            id(t)
            for a in remaining
            if a.actor is owner and not a.cancelled and a.skill and a.skill.skill_id == "la_sangre"
            for t in a.targets
        }

        owner.custom_state["_in_forced_clash"] = True
        try:
            for e_act in list(remaining):
                if not owner.alive or engine.check_victory():
                    break
                if (
                    e_act.cancelled
                    or e_act.skill is None
                    or e_act.actor is owner
                    or not e_act.actor.alive
                    or owner not in e_act.targets
                    or not e_act.clashable
                    or not e_act.skill.clashable
                    or (e_act.skill.is_aoe and not e_act.skill.clash_aoe)
                    or id(e_act) in intercepted_ids
                ):
                    continue
                if id(e_act.actor) in la_sangre_targets:
                    continue

                intercepted_ids.add(id(e_act))
                tier = get_progenitor_tier(owner)

                # 1) 先以【硬血派斗篷】强制拼点
                cloak_skill = HardbloodCloakSkill()
                _apply_progenitor_unbreakable_to_skill(owner, cloak_skill)
                cloak_act = Action(
                    actor=owner,
                    skill=cloak_skill,
                    targets=[e_act.actor],
                    consume_from_hand=False,
                    is_pursuit=False,
                    clashable=True,
                )

                w1, l1, wr1, lr1 = self._run_clash_pair(engine, cloak_act, e_act)
                if w1 is None:
                    continue

                if w1 is cloak_act:
                    e_unbreak = self._finalize_loser(engine, cloak_act, e_act, wr1, lr1)
                    e_act.cancelled = True
                    engine._execute_skill_hits(cloak_act, wr1)
                    if e_unbreak is not None and e_unbreak.actor.alive and not engine.check_victory():
                        engine._resolve_unbreakable_attack(e_unbreak)
                    engine._drain_pursuit_queue()
                    continue

                # 敌人赢下了硬血派斗篷
                cloak_unbreak = self._finalize_loser(engine, e_act, cloak_act, wr1, lr1)
                e_act.cancelled = True

                # 2) 若为始祖之血3且双方仍存活，敌方继续与【脆弱不堪】强制拼点
                if tier >= 3 and owner.alive and e_act.actor.alive and not engine.check_victory():
                    fragile_skill = FragileVulnerabilitySkill()
                    _apply_progenitor_unbreakable_to_skill(owner, fragile_skill)
                    fragile_act = Action(
                        actor=owner,
                        skill=fragile_skill,
                        targets=[e_act.actor],
                        consume_from_hand=False,
                        is_pursuit=False,
                        clashable=True,
                    )
                    w2, l2, wr2, lr2 = self._run_clash_pair(engine, fragile_act, e_act)
                    if w2 is None:
                        if cloak_unbreak is not None and cloak_unbreak.actor.alive:
                            engine._resolve_unbreakable_attack(cloak_unbreak)
                        continue

                    if w2 is fragile_act:
                        e_unbreak2 = self._finalize_loser(engine, fragile_act, e_act, wr2, lr2)
                        engine._execute_skill_hits(fragile_act, wr2)
                        if cloak_unbreak is not None and cloak_unbreak.actor.alive and not engine.check_victory():
                            engine._resolve_unbreakable_attack(cloak_unbreak)
                        if e_unbreak2 is not None and e_unbreak2.actor.alive and not engine.check_victory():
                            engine._resolve_unbreakable_attack(e_unbreak2)
                    else:
                        fragile_unbreak = self._finalize_loser(engine, e_act, fragile_act, wr2, lr2)
                        engine._execute_skill_hits(e_act, wr2)
                        if fragile_unbreak is not None and fragile_unbreak.actor.alive and not engine.check_victory():
                            engine._resolve_unbreakable_attack(fragile_unbreak)
                        if cloak_unbreak is not None and cloak_unbreak.actor.alive and not engine.check_victory():
                            engine._resolve_unbreakable_attack(cloak_unbreak)
                else:
                    # 阶1 / 阶2：敌方攻击命中，随后结算斗篷的不可摧毁（若有）
                    engine._execute_skill_hits(e_act, wr1)
                    if cloak_unbreak is not None and cloak_unbreak.actor.alive and not engine.check_victory():
                        engine._resolve_unbreakable_attack(cloak_unbreak)

                engine._drain_pursuit_queue()
        finally:
            owner.custom_state["_in_forced_clash"] = False

    # ------------------------------------------------------------------
    # 威力修正与「不受威力增减影响」（La Sangre 专用）
    # ------------------------------------------------------------------
    def _on_before_skill_roll_buffs(self, ctx: EventContext) -> None:
        owner = self.owner
        if owner is None or ctx.data.get("actor") is not owner:
            return
        if not is_in_phase2(owner):
            return
        tier = get_progenitor_tier(owner)
        coin_bonus = 2 if tier >= 3 else 1
        for c in ctx.data["roll_state"]["coins"]:
            c.value += coin_bonus

    def _on_before_skill_roll_ignore(self, ctx: EventContext) -> None:
        action: Optional[Action] = ctx.data.get("action")
        skill: Optional[Skill] = ctx.data.get("skill")
        if action is None or skill is None:
            return
        if not action.extra.get("ignore_power_mods"):
            return
        rs = ctx.data["roll_state"]
        rs["base_power"] = floor_val(skill.base_power)
        for idx, c in enumerate(rs["coins"]):
            if idx < len(skill.coins):
                c.value = floor_val(skill.coins[idx].value)

    def _on_after_skill_roll_buffs(self, ctx: EventContext) -> None:
        owner = self.owner
        if owner is None or ctx.data.get("actor") is not owner:
            return
        if not is_in_phase2(owner):
            return

        tier = get_progenitor_tier(owner)
        tier_final_bonus = 3 if tier >= 3 else (2 if tier == 2 else 1)

        consumed_total = get_consumed_bloodfeast(ctx.engine)
        aging_mod = min(3, -8 + (consumed_total // 30))

        ctx.data["roll_state"]["total"] += tier_final_bonus + aging_mod

    def _on_after_skill_roll_ignore(self, ctx: EventContext) -> None:
        action: Optional[Action] = ctx.data.get("action")
        if action is None or not action.extra.get("ignore_power_mods"):
            return
        rs = ctx.data["roll_state"]
        rs["total"] = floor_val(rs["base_power"]) + sum(
            floor_val(val) for (_, _, val) in rs.get("coin_results", [])
        )

    # ------------------------------------------------------------------
    # 拼点胜利、流血触发增血宴、拼点失败减伤、减伤、锁血阈值与受击反挂
    # ------------------------------------------------------------------
    def _on_clash_win(self, ctx: EventContext) -> None:
        owner = self.owner
        w_act: Optional[Action] = ctx.data.get("winner_action")
        if owner is None or w_act is None or w_act.actor is not owner:
            return
        if has_ferris_wheel(owner):
            add_never_ending(ctx.engine, owner, 1)

    def _on_calculate_damage(self, ctx: EventContext) -> None:
        owner = self.owner
        dmg_ctx: DamageContext = ctx.data["damage_context"]
        action: Optional[Action] = ctx.data.get("action")

        # 流血造成伤害或触发时增加等量血宴
        if dmg_ctx.source_type in ("dot_bleed", "dot_bleed_trigger"):
            if not dmg_ctx.extra.get("_bf_bleed_counted") and dmg_ctx.raw_damage > 0:
                dmg_ctx.extra["_bf_bleed_counted"] = True
                add_bloodfeast(
                    ctx.engine,
                    dmg_ctx.raw_damage,
                    reason=f"{dmg_ctx.target.name} 流血触发",
                )

        # 自身所有技能词条：拼点失败时造成的伤害减 50%
        if (
            owner is not None
            and dmg_ctx.attacker is owner
            and not dmg_ctx.is_dot
            and not dmg_ctx.is_bonus_damage
            and action is not None
            and action.actor is owner
            and _is_lost_clash_or_aoe(action)
            and dmg_ctx.damage > 0
        ):
            before = dmg_ctx.damage
            dmg_ctx.mul_percent(50)
            if dmg_ctx.damage != before:
                ctx.engine.log(
                    f"  [拼点失败] {owner.name} 技能伤害减半: {before} -> {dmg_ctx.damage}"
                )

    def _on_before_take_damage_reduce(self, ctx: EventContext) -> None:
        owner = self.owner
        dmg_ctx: DamageContext = ctx.data["damage_context"]
        if owner is None or dmg_ctx.target is not owner or dmg_ctx.cancelled or dmg_ctx.damage <= 0:
            return

        if owner.custom_state.get("threshold_invuln"):
            dmg_ctx.damage = 0
            dmg_ctx.cancelled = True
            return

        # 摩天轮常驻减伤 60%
        if has_ferris_wheel(owner):
            before = dmg_ctx.damage
            dmg_ctx.mul_percent(40)
            if dmg_ctx.damage != before:
                ctx.engine.log(
                    f"  [摩天轮] {owner.name} 常驻减伤 60%: {before} -> {dmg_ctx.damage}"
                )

        # 二阶段始祖之血负面伤害减免
        if is_in_phase2(owner) and dmg_ctx.damage > 0:
            tier = get_progenitor_tier(owner)
            is_bleed_dmg = dmg_ctx.source_type in ("dot_bleed", "dot_bleed_trigger")
            is_debuff_dmg = bool(
                dmg_ctx.is_dot
                or dmg_ctx.source_type.startswith("dot")
                or dmg_ctx.source_type.startswith("debuff")
                or dmg_ctx.extra.get("is_debuff_damage")
            )
            if tier == 1 and is_bleed_dmg:
                before = dmg_ctx.damage
                dmg_ctx.mul_percent(40)
                ctx.engine.log(
                    f"  [始祖之血1] {owner.name} 流血伤害 -60%: {before} -> {dmg_ctx.damage}"
                )
            elif tier == 2 and is_debuff_dmg:
                before = dmg_ctx.damage
                dmg_ctx.mul_percent(40)
                ctx.engine.log(
                    f"  [始祖之血2] {owner.name} 负面伤害 -60%: {before} -> {dmg_ctx.damage}"
                )
            elif tier >= 3 and is_debuff_dmg:
                before = dmg_ctx.damage
                dmg_ctx.mul_percent(10)
                ctx.engine.log(
                    f"  [始祖之血3] {owner.name} 负面伤害 -90%: {before} -> {dmg_ctx.damage}"
                )

        # 硬血派斗篷拼点失败提供的一次性受击减伤
        cloak_dr = int(owner.custom_state.pop("cloak_next_hit_dr", 0))
        if cloak_dr > 0 and dmg_ctx.damage > 0:
            before = dmg_ctx.damage
            dmg_ctx.mul_percent(max(0, 100 - cloak_dr))
            ctx.engine.log(
                f"  [硬血派斗篷] {owner.name} 触发受击减伤 {cloak_dr}%: {before} -> {dmg_ctx.damage}"
            )

    def _on_before_take_damage_threshold(self, ctx: EventContext) -> None:
        owner = self.owner
        engine = ctx.engine
        dmg_ctx: DamageContext = ctx.data["damage_context"]
        if owner is None or dmg_ctx.target is not owner or dmg_ctx.cancelled or dmg_ctx.damage <= 0:
            return
        if not is_in_phase2(owner):
            return

        if owner.custom_state.get("threshold_invuln"):
            dmg_ctx.damage = 0
            dmg_ctx.cancelled = True
            return

        hp_before = owner.hp
        cooldowns: Dict[str, int] = owner.custom_state.setdefault("threshold_cooldowns", {})
        thresholds = [
            ("75%", floor_val(owner.max_hp * 75 / 100)),
            ("50%", floor_val(owner.max_hp * 50 / 100)),
            ("25%", floor_val(owner.max_hp * 25 / 100)),
            ("5%", floor_val(owner.max_hp * 5 / 100)),
        ]
        for key, th_hp in thresholds:
            if engine.global_turn < int(cooldowns.get(key, 0)):
                continue
            if hp_before > th_hp and (hp_before - dmg_ctx.damage) <= th_hp:
                dmg_ctx.damage = hp_before - th_hp
                owner.custom_state["threshold_invuln"] = True
                owner.custom_state["pending_threshold_key"] = key
                engine.log(
                    f"  [堂吉诃德] {owner.name} 触及 {key} 生命阈值（锁定 {th_hp} HP），"
                    f"本回合不再受伤，下回合初将追击【剜除】！"
                )
                break

    def _on_after_take_damage(self, ctx: EventContext) -> None:
        owner = self.owner
        engine = ctx.engine
        dmg_ctx: DamageContext = ctx.data["damage_context"]
        actual_loss = int(ctx.data.get("actual_loss", 0))
        action: Optional[Action] = ctx.data.get("action")

        if dmg_ctx.attacker is not None and dmg_ctx.damage > 0:
            dealt_map: Dict[int, Set[int]] = owner.custom_state.setdefault("damage_dealt_by_turn", {})
            dealt_map.setdefault(engine.global_turn, set()).add(id(dmg_ctx.attacker))
            if action is not None and action.actor is owner:
                action.extra["_total_damage_dealt"] = (
                    int(action.extra.get("_total_damage_dealt", 0)) + dmg_ctx.damage
                )

        # 摩天轮：自身受伤使对方施加造成伤害量层流血
        if (
            owner is not None
            and dmg_ctx.target is owner
            and has_ferris_wheel(owner)
            and actual_loss > 0
            and dmg_ctx.attacker is not None
            and dmg_ctx.attacker is not owner
            and dmg_ctx.attacker.alive
        ):
            engine.apply_status(dmg_ctx.attacker, "流血", actual_loss, source=owner)

    def _on_character_death(self, ctx: EventContext) -> None:
        owner = self.owner
        if owner is not None and ctx.data.get("character") is owner:
            if owner.custom_state.get("threshold_invuln"):
                ctx.cancelled = True


# ==============================================================================
# 角色卡工厂函数（符合 loader.py 规范）
# ==============================================================================

def create_character(team: str = "P1", **kwargs: Any) -> Character:
    char_id = kwargs.pop("char_id", "don_quixote")
    name = kwargs.pop("name", "堂吉诃德")
    action_slots = kwargs.pop("action_slots", 1)
    is_neutral = kwargs.pop("is_neutral", None)

    bgm_tracks = [
        BGMTrack(
            track_id="hero-1-1",
            title="hero-1-1",
            file_path="hero-1-1.wav",
            condition=lambda eng, tr: (
                tr.owner is not None
                and _get_desired_bgm_id(tr.owner) == "hero-1-1"
            ),
        ),
        BGMTrack(
            track_id="hero-1-2",
            title="hero-1-2",
            file_path="hero-1-2.wav",
            condition=lambda eng, tr: (
                tr.owner is not None
                and _get_desired_bgm_id(tr.owner) == "hero-1-2"
            ),
        ),
        BGMTrack(
            track_id="hero-2-1",
            title="hero-2-1",
            file_path="hero-2-1.wav",
            condition=lambda eng, tr: (
                tr.owner is not None
                and _get_desired_bgm_id(tr.owner) == "hero-2-1"
            ),
        ),
        BGMTrack(
            track_id="hero-2-2",
            title="hero-2-2",
            file_path="hero-2-2.wav",
            condition=lambda eng, tr: (
                tr.owner is not None
                and _get_desired_bgm_id(tr.owner) == "hero-2-2"
            ),
        ),
        BGMTrack(
            track_id="hero-3",
            title="hero-3",
            file_path="hero-3.wav",
            condition=lambda eng, tr: (
                tr.owner is not None
                and _get_desired_bgm_id(tr.owner) == "hero-3"
            ),
        ),
    ]

    char = Character(
        char_id=char_id,
        name=name,
        team=team,
        max_hp=1600,
        hp=1600,
        skill_template=[
            (EternalFestivalSkill(), 4),
            (UnendingParadeSkill(), 2),
        ],
        passives=[BloodfiendCorePassive()],
        action_slots=action_slots,
        is_neutral=is_neutral,
        bgm_tracks=bgm_tracks,
        extra_skills=[
            HungerSkill(),
            ImpaleBloodSkill(),
            DesireSkill(),
            BloodfeastTimeSkill(),
            HardbloodCloakSkill(),
            FragileVulnerabilitySkill(),
            ExciseSkill(),
            HardbloodUltimateBallSkill(),
            LaSangreSkill(),
        ],
    )
    return char
