from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from engine import (
    STATUS_CATEGORIES,
    Action,
    BGMTrack,
    Character,
    Coin,
    DamageContext,
    EventContext,
    EventType,
    Passive,
    Skill,
    StatusEffect,
    floor_div,
    floor_mul,
    floor_val,
)
from engine.statuses import BreathStatus

if TYPE_CHECKING:
    from engine import CombatEngine


GRIFFITH_MAX_HP = 5000
APOSTLE_INIT_HP = 300
APOSTLE_MAX_HP = 600
MAX_GRUDGE = 500

# 受【我不惜一切代价都要到达那里】保护、不参与“合并转化为腐蚀”的机制专属状态
_MECHANISM_PROTECTED_STATUSES = frozenset(
    (
        "祭品烙印",
        "怨念",
        "斩龙剑",
        "囊中之物",
        "队友",
        "障碍",
        "恐惧与绝望",
        "落花之情",
        "底力",
        "极力",
        "斩切",
        "虎标弹",
        "猛虎标弹",
        "真红之贝黑莱特",
        "黑暗之翼",
        "救世主",
        "梦想",
        "鹰之团",
        "幻觉",
        "蚀之刻",
        "黑夜",
        "白天",
    )
)

# 使徒命中引爆时会立即结算并伤害使徒的“会造成伤害的负面效果”
_DAMAGING_DEBUFFS = ("烧伤", "流血", "腐蚀", "破裂", "震颤")


def _get_griffith_passive(char: Optional[Character]) -> Optional["GriffithCorePassive"]:
    if char is None:
        return None
    for p in getattr(char, "passives", ()):
        if isinstance(p, GriffithCorePassive):
            return p
    return None


def _is_manual_actor(engine: "CombatEngine", actor: Character) -> bool:
    if actor.ai_selector is not None:
        return False
    sel = engine.manual_selector
    if sel is None:
        return False
    if getattr(sel, "__name__", "") == "p1_manual_p2_ai" and actor.team != "P1":
        return False
    return True


def _get_effective_grudge(char: Character) -> int:
    if char.get_status_stacks("斩龙剑") > 0:
        return MAX_GRUDGE
    return min(MAX_GRUDGE, max(0, char.get_status_stacks("怨念")))


# ==============================================================================
# 专属状态定义
# ==============================================================================

class GriffithBreathStatus(BreathStatus):
    """
    格里菲斯专属【呼吸】（【增益】）：
    配合【渐入佳境】：
      - 连胜 < 2：正常消耗 50%，增伤 +(消耗层数)%
      - 2 <= 连胜 < 5：保留 80%（只消耗 20%），增伤保持 +(原应消耗层数)%
      - 连胜 >= 5：攻击不扣层（0 消耗），依然享受 +(原应消耗层数)% 增伤
    """

    def _on_calc_damage(self, ctx: EventContext) -> None:
        dmg_ctx: DamageContext = ctx.data["damage_context"]
        owner = self.owner
        if dmg_ctx.attacker is not owner or owner is None or not dmg_ctx.allow_breath:
            return
        if self.stacks <= 0 or dmg_ctx.damage <= 0:
            return

        passive = _get_griffith_passive(owner)
        tier = passive.get_momentum_tier() if passive else 0
        base_bonus = 1 if self.stacks == 1 else floor_div(self.stacks, 2)

        if tier >= 2:
            consumed = 0
            remaining = self.stacks
            bonus_pct = base_bonus
        elif tier == 1:
            remaining = floor_mul(self.stacks, 80, 100)
            consumed = self.stacks - remaining
            bonus_pct = max(consumed, base_bonus)
        else:
            consumed = base_bonus
            remaining = self.stacks - consumed
            bonus_pct = consumed

        before_dmg = dmg_ctx.damage
        dmg_ctx.damage = floor_mul(dmg_ctx.damage, 100 + bonus_pct, 100)

        engine: "CombatEngine" = ctx.engine
        if consumed > 0:
            engine.log(
                f"  [呼吸] {owner.name} 消耗 {consumed} 层呼吸（剩余 {remaining}），"
                f"伤害 {before_dmg} -> {dmg_ctx.damage} (+{bonus_pct}%)"
            )
            engine.set_status_stacks(owner, self.name, remaining)
        else:
            engine.log(
                f"  [呼吸·渐入佳境] {owner.name} 不消耗呼吸层数（剩余 {remaining}），"
                f"伤害 {before_dmg} -> {dmg_ctx.damage} (+{bonus_pct}%)"
            )


class EagleTeamStatus(StatusEffect):
    """鹰之团（中性）：拼点胜利+1，每有5层+10%伤害"""

    def __init__(self, stacks: int = 0):
        super().__init__("鹰之团", stacks=max(0, stacks), category="neutral")

    def on_reapply(self, engine: "CombatEngine", add_stacks: int, extra: Dict[str, Any]) -> None:
        self.stacks = max(0, self.stacks + add_stacks)


class TeammateMarkStatus(StatusEffect):
    """队友（中性）：格里菲斯同阵营队友或被征服的敌方标记"""

    def __init__(self, stacks: int = 1):
        super().__init__("队友", stacks=max(1, stacks), category="neutral")

    def on_reapply(self, engine: "CombatEngine", add_stacks: int, extra: Dict[str, Any]) -> None:
        self.stacks = max(1, self.stacks)


class ObstacleMarkStatus(StatusEffect):
    """障碍（中性）：受格里菲斯攻击的伤害 ×1.5"""

    def __init__(self, stacks: int = 1):
        super().__init__("障碍", stacks=max(1, stacks), category="neutral")

    def on_reapply(self, engine: "CombatEngine", add_stacks: int, extra: Dict[str, Any]) -> None:
        self.stacks = max(1, self.stacks)


class BaggedPreyStatus(StatusEffect):
    """囊中之物（中性）：标记已被格里菲斯企图掠夺的技能数量"""

    def __init__(self, stacks: int = 1):
        super().__init__("囊中之物", stacks=max(1, stacks), category="neutral")


class CrimsonBehelitStatus(StatusEffect):
    """真红之贝黑莱特（中性）：蚀之刻到来前不会死亡；若失去则下回合重获"""

    def __init__(self, stacks: int = 1):
        super().__init__("真红之贝黑莱特", stacks=1, category="neutral")

    def on_reapply(self, engine: "CombatEngine", add_stacks: int, extra: Dict[str, Any]) -> None:
        self.stacks = 1


class UglyPastStatus(StatusEffect):
    """丑陋的过往（中性）：3回合后开启蚀之刻"""

    def __init__(self, stacks: int = 3):
        super().__init__("丑陋的过往", stacks=max(1, stacks), category="neutral")

    def on_reapply(self, engine: "CombatEngine", add_stacks: int, extra: Dict[str, Any]) -> None:
        self.stacks = max(1, add_stacks)


class HallucinationStatus(StatusEffect):
    """幻觉（中性）：持续1回合无法行动与被指定，结束后回满血并获得黑暗之翼"""

    def __init__(self, stacks: int = 1):
        super().__init__("幻觉", stacks=max(1, stacks), category="neutral")


class DarkWingsStatus(StatusEffect):
    """黑暗之翼（中性·无法去除）"""

    def __init__(self, stacks: int = 1):
        super().__init__("黑暗之翼", stacks=1, category="neutral")

    def on_reapply(self, engine: "CombatEngine", add_stacks: int, extra: Dict[str, Any]) -> None:
        self.stacks = 1


class EclipseFieldStatus(StatusEffect):
    """蚀之刻（中性场地标记）"""

    def __init__(self, stacks: int = 5):
        super().__init__("蚀之刻", stacks=max(1, stacks), category="neutral")

    def on_reapply(self, engine: "CombatEngine", add_stacks: int, extra: Dict[str, Any]) -> None:
        self.stacks = max(1, add_stacks)


class DragonslayerStatus(StatusEffect):
    """斩龙剑（中性）：拼点时硬币威力+2，视为满层怨念，免疫恐惧与绝望"""

    def __init__(self, stacks: int = 1):
        super().__init__("斩龙剑", stacks=1, category="neutral")

    def on_attach(self, engine: "CombatEngine", owner: Character) -> None:
        super().on_attach(engine, owner)
        self.bind(engine, EventType.BEFORE_SKILL_ROLL, self._on_before_roll, priority=10)

    def on_reapply(self, engine: "CombatEngine", add_stacks: int, extra: Dict[str, Any]) -> None:
        self.stacks = 1

    def _on_before_roll(self, ctx: EventContext) -> None:
        if ctx.data["actor"] is not self.owner or self.stacks <= 0:
            return
        if ctx.data["roll_state"]["action"].extra.get("ignore_power_modifiers"):
            return
        if ctx.data["roll_state"].get("clash_opponent") is not None:
            for c in ctx.data["roll_state"]["coins"]:
                c.value += 2


class FearAndDespairStatus(StatusEffect):
    """恐惧与绝望（中性）：使自身+2麻痹（持有斩龙剑免疫）"""

    def __init__(self, stacks: int = 1):
        super().__init__("恐惧与绝望", stacks=1, category="neutral")

    def on_attach(self, engine: "CombatEngine", owner: Character) -> None:
        super().on_attach(engine, owner)
        self.bind(engine, EventType.TURN_START, self._on_turn_start, priority=20)

    def on_reapply(self, engine: "CombatEngine", add_stacks: int, extra: Dict[str, Any]) -> None:
        self.stacks = 1

    def _on_turn_start(self, ctx: EventContext) -> None:
        owner = self.owner
        if not owner or not owner.alive or owner.get_status_stacks("斩龙剑") > 0:
            return
        ctx.engine.apply_status(owner, "麻痹", 2, source=None)


class SacrificeBrandStatus(StatusEffect):
    """祭品烙印（中性）：黑夜+1虚弱与易损并为使徒回血；死后令格里菲斯每回合+硬币威力"""

    def __init__(self, stacks: int = 1):
        super().__init__("祭品烙印", stacks=1, category="neutral")

    def on_reapply(self, engine: "CombatEngine", add_stacks: int, extra: Dict[str, Any]) -> None:
        self.stacks = 1


class GrudgeStatus(StatusEffect):
    """怨念（负面，上限500，不会为使徒增加数量）"""

    def __init__(self, stacks: int = 1):
        super().__init__("怨念", stacks=min(MAX_GRUDGE, max(0, stacks)), category="debuff")

    def on_reapply(self, engine: "CombatEngine", add_stacks: int, extra: Dict[str, Any]) -> None:
        self.stacks = min(MAX_GRUDGE, max(0, self.stacks + add_stacks))


class SaviorStatus(StatusEffect):
    """「救世主」（中性）：使拼点对象-1硬币威力"""

    def __init__(self, stacks: int = 1):
        super().__init__("救世主", stacks=1, category="neutral")

    def on_reapply(self, engine: "CombatEngine", add_stacks: int, extra: Dict[str, Any]) -> None:
        self.stacks = 1


class DreamStatus(StatusEffect):
    """梦想（中性）：每层使自身最终威力与伤害额外 +0.2 倍（×(1+0.2*层数)）"""

    def __init__(self, stacks: int = 1):
        super().__init__("梦想", stacks=max(0, stacks), category="neutral")

    def on_reapply(self, engine: "CombatEngine", add_stacks: int, extra: Dict[str, Any]) -> None:
        self.stacks = max(0, self.stacks + add_stacks)


class DayNightStatus(StatusEffect):
    """白天与黑夜状态指示"""

    def __init__(self, name: str = "黑夜", stacks: int = 1):
        super().__init__(name, stacks=1, category="neutral")

    def on_reapply(self, engine: "CombatEngine", add_stacks: int, extra: Dict[str, Any]) -> None:
        self.stacks = 1


# ==============================================================================
# 使徒实体与技能（初期300HP，上限600HP，永不死亡）
# ==============================================================================

class ApostleAoESkill(Skill):
    """使徒群攻技能：威力 = 自身血量÷15 - 受击次数×20；命中引爆会造成伤害的负面（目标不扣层，损失量反伤使徒并赋予攻击方怨念）"""

    def __init__(self, fixed_power: int = 20):
        super().__init__(
            skill_id="griffith_apostle_aoe",
            name="使徒扑杀",
            tier="使徒",
            base_power=max(0, fixed_power),
            coins=[],
            target_type="all_enemies",
            clashable=True,
            is_aoe=True,
            description=(
                "使徒的全体敌方群攻技能，基础威力 = 当前血量 ÷ 15（上回合每受到 1 次攻击使本回合威力 -20）。\n"
                "命中目标时立即引爆目标身上的【烧伤】【流血】【腐蚀】【破裂】【震颤】造成等量伤害；目标层数不会减半，原本应减少的一半层数转为伤害扣除使徒自身血量，使徒扣血后赋予该目标等量【怨念】。"
            ),
        )

    def on_hit(self, engine: "CombatEngine", action: Action, target: Character, dmg_ctx: DamageContext) -> None:
        apostle = action.actor
        if not target.alive or not apostle.alive:
            return

        total_self_loss = 0
        for st_name in _DAMAGING_DEBUFFS:
            st_val = target.get_status_stacks(st_name)
            if st_val <= 0 or not target.alive:
                continue
            engine.log(f"  [使徒引爆] {target.name} 触发 {st_val} 层【{st_name}】伤害（自身层数不减少）！")
            engine.apply_damage(
                attacker=apostle,
                target=target,
                raw_damage=st_val,
                source_type="dot_apostle_burst",
                trigger_on_hit_statuses=False,
                allow_breath=False,
            )
            lost_stacks = max(1, st_val - floor_div(st_val, 2))
            total_self_loss += lost_stacks

        if total_self_loss > 0 and apostle.alive:
            before_hp = apostle.hp
            apostle.hp = max(0, apostle.hp - total_self_loss)
            actual_self_loss = before_hp - apostle.hp
            engine.log(
                f"  [使徒反噬] 负面引爆损失量转化：{apostle.name} 扣除 {actual_self_loss} HP "
                f"(HP: {apostle.hp}/{apostle.max_hp})"
            )
            if actual_self_loss > 0 and target.alive:
                engine.apply_status(target, GrudgeStatus(stacks=actual_self_loss), source=apostle)
                engine.log(
                    f"  [怨念滋生] {target.name} 获得 {actual_self_loss} 层【怨念】"
                    f"（当前: {target.get_status_stacks('怨念')}/{MAX_GRUDGE}）"
                )
            engine._check_death(apostle, killer=target)


class ApostlePassive(Passive):
    """使徒专属被动：永不死亡、免疫负面、受击降威、白天减半且不攻击"""

    def __init__(self):
        super().__init__(
            "使徒之躯",
            "• 初始 HP 300，上限 600；无论任何模式均不会死亡（HP 降至 0 以下时锁血至 1 HP）；完全免疫任何【负面状态】。\n"
            "• 每回合使用「自身当前血量 ÷ 15」点数的全体群攻；上回合每受到 1 次攻击，本回合技能点数 -20。\n"
            "• 蚀之刻第 4 回合后每回合 +300 HP；进入【白天】时当前血量减半且无法攻击。\n"
            "• 场上任何非怨念负面效果施加时，使徒当前血量变为「血量 × (1 + 施加层数%)」（至少 +10，上限 600）。",
        )


class ApostleCharacter(Character):
    """召唤出的使徒"""

    def __init__(self, team: str, griffith: Character):
        super().__init__(
            char_id=f"{griffith.char_id}_apostle",
            name="使徒",
            team=team,
            max_hp=APOSTLE_MAX_HP,
            hp=APOSTLE_INIT_HP,
            passives=[ApostlePassive()],
            action_slots=1,
            extra_skills=[ApostleAoESkill(fixed_power=20)],
        )
        self.griffith = griffith
        self.hits_taken_this_turn: int = 0
        self.hits_taken_prev_turn: int = 0
        self.ai_selector = self._select_action

    def compute_power(self) -> int:
        base = floor_div(max(0, self.hp), 15)
        penalty = 20 * self.hits_taken_prev_turn
        return max(0, base - penalty)

    def _select_action(
        self, engine: "CombatEngine", char: Character, slot_idx: int, prev: List[Action]
    ) -> Action:
        enemies = engine.get_enemies(self)
        if not enemies:
            return Action(actor=self, skill=None, targets=[], consume_from_hand=False)
        pwr = self.compute_power()
        sk = ApostleAoESkill(fixed_power=pwr)
        return Action(
            actor=self,
            skill=sk,
            targets=list(enemies),
            consume_from_hand=False,
            clashable=True,
        )


# ==============================================================================
# 格里菲斯技能定义
# ==============================================================================

class GriffithDodgeSkill(Skill):
    """闪避：6+6（被动触发）"""

    def __init__(self, coin_bonus: int = 0):
        super().__init__(
            skill_id="griffith_dodge",
            name="闪避",
            tier="防卫",
            base_power=6,
            coins=[Coin(6 + coin_bonus)],
            target_type="self",
            clashable=False,
            description=(
                "仅被动触发：1 技能拼点失败时扣除「技能相差威力」层【呼吸】转为闪避并将扣除层数加到闪避硬币点数上（呼吸不足时无法触发）。\n"
                "若敌方点数 ≤ 本次闪避点数，使该次攻击完全无效；同回合内一旦用出过闪避，本回合再受到单方面攻击、追击或反击时会自动再次使用 6+6 闪避。"
            ),
        )


class GriffithGuardSkill(Skill):
    """守备：8+8（双方拼点时不受威力增减，被动触发）"""

    def __init__(self):
        super().__init__(
            skill_id="griffith_guard",
            name="守备",
            tier="防卫",
            base_power=8,
            coins=[Coin(8)],
            target_type="self",
            clashable=False,
            description=(
                "仅被动触发（【黑暗之翼】反制 / 队友【援护】）：拼点时双方均不受任何威力增减效果影响。\n"
                "在【黑暗之翼】状态下，格里菲斯拼点失败或受到单方面攻击时会触发守备 8+8 与对手再次拼点（若为 1 技能拼输，则先进行闪避拼点，闪避成功时取消该次守备）。"
            ),
        )


class GriffithSkill1(Skill):
    """一技能：6+3×2"""

    def __init__(self):
        super().__init__(
            skill_id="griffith_s1",
            name="银翼突刺",
            tier=1,
            base_power=6,
            coins=[Coin(3), Coin(3)],
            description=(
                "• 命中目标后自身获得 2 层【呼吸】；拥有【黑暗之翼】后向目标施加 2 层【破裂】（并附带黑暗之翼额外破裂）。\n"
                "• 若拼点失败：检查当前【呼吸】是否 ≥ 双方点数差；若足够则消耗相差威力层数的【呼吸】，转为使用【闪避(6+6)】并将消耗层数增加至闪避硬币点数。"
            ),
        )

    def on_hit(self, engine: "CombatEngine", action: Action, target: Character, dmg_ctx: DamageContext) -> None:
        actor = action.actor
        engine.apply_status(actor, "呼吸", 2, source=actor)
        passive = _get_griffith_passive(actor)
        if passive and passive.has_dark_wings() and target.alive:
            engine.apply_status(target, "破裂", 2, source=actor)


class GriffithSkill2(Skill):
    """二技能：5+3×3"""

    def __init__(self):
        super().__init__(
            skill_id="griffith_s2",
            name="鹰闪乱舞",
            tier=2,
            base_power=5,
            coins=[Coin(3), Coin(3), Coin(3)],
            description=(
                "• 命中目标后自身获得 5 层【呼吸】；拥有【黑暗之翼】后向目标施加 5 层【破裂】。\n"
                "• 本次命中不计入（不触发）破裂伤害，并使目标失去所有剩余【破裂】。\n"
                "• 若目标持有正面状态，将敌方所有正面状态层数扣除 1/3（至少扣 1 层；无正面状态则不扣）。"
            ),
        )

    def on_hit(self, engine: "CombatEngine", action: Action, target: Character, dmg_ctx: DamageContext) -> None:
        actor = action.actor
        engine.apply_status(actor, "呼吸", 5, source=actor)

        if target.alive and target.get_status_stacks("破裂") > 0:
            engine.set_status_stacks(target, "破裂", 0)
            engine.log(f"  [{self.name}] 清空了 {target.name} 身上的全部【破裂】（未计入破裂伤害）")

        if target.alive:
            buffs = [st for st in list(target.statuses.values()) if st.is_buff and st.stacks > 0]
            if buffs:
                for st in buffs:
                    deduct = max(1, floor_div(st.stacks, 3))
                    new_stacks = max(0, st.stacks - deduct)
                    engine.set_status_stacks(target, st.name, new_stacks)
                engine.log(f"  [{self.name}] 削减了 {target.name} 的 1/3 正面状态层数！")


class GriffithSkill3(Skill):
    """三技能：8+3×4"""

    def __init__(self):
        super().__init__(
            skill_id="griffith_s3",
            name="白鹰天翔斩",
            tier=3,
            base_power=8,
            coins=[Coin(3), Coin(3), Coin(3), Coin(3)],
            description=(
                "• 拼点时使敌方基础威力 -2，自身基础威力额外 +「当前【呼吸】÷ 2」。\n"
                "• 掷骰时自身获得 6 层【呼吸】；若拼点胜利，命中后再获得 4 层【呼吸】，且在拥有【黑暗之翼】时向目标施加 4 层【破裂】。"
            ),
        )

    def on_before_roll(self, engine: "CombatEngine", actor: Character, roll_state: Dict[str, Any]) -> None:
        action: Action = roll_state["action"]
        if action.extra.get("ignore_power_modifiers"):
            return
        if not action.extra.get("s3_entry_breath_done"):
            action.extra["s3_entry_breath_done"] = True
            engine.apply_status(actor, "呼吸", 6, source=actor)
        breath = actor.get_status_stacks("呼吸")
        bonus = floor_div(breath, 2)
        if bonus > 0:
            roll_state["base_power"] += bonus

    def on_clash_win(self, engine: "CombatEngine", self_action: Action, opp_action: Action, roll_value: int) -> None:
        self_action.extra["s3_won_clash"] = True

    def on_hit(self, engine: "CombatEngine", action: Action, target: Character, dmg_ctx: DamageContext) -> None:
        actor = action.actor
        if action.extra.get("s3_won_clash"):
            engine.apply_status(actor, "呼吸", 4, source=actor)
            passive = _get_griffith_passive(actor)
            if passive and passive.has_dark_wings() and target.alive:
                engine.apply_status(target, "破裂", 4, source=actor)


class DreamRemnantSkill(Skill):
    """「梦想的…残骸」：20+5+5+5 红币拼点群攻"""

    def __init__(self):
        super().__init__(
            skill_id="griffith_dream_remnant",
            name="「梦想的…残骸」",
            tier="EX",
            base_power=20,
            coins=[
                Coin(5, unbreakable=True),
                Coin(5, unbreakable=True),
                Coin(5, unbreakable=True),
            ],
            unbreakable=True,
            clash_aoe=True,
            description=(
                "• 不可摧毁红币拼点群攻：追加「失去的【鹰之团】层数」点硬币威力，自身获得 20 层【呼吸】。\n"
                "• 命中使目标获得 10 层【腐蚀】，并额外扣除等于「场上使徒当前血量」的真实生命值。\n"
                "• 在【黑暗之翼】下，当自身【呼吸】≥ 20 且目标【破裂】≥ 10 时当前使用的常规技能会转化为本技能；若目标持有【斩龙剑】，自动改为使用【「只有你让我短暂忘记了梦想」】。"
            ),
        )

    def on_before_roll(self, engine: "CombatEngine", actor: Character, roll_state: Dict[str, Any]) -> None:
        action: Action = roll_state["action"]
        if action.extra.get("ignore_power_modifiers"):
            return
        passive = _get_griffith_passive(actor)
        lost_hawk = passive.lost_hawk_stacks if passive else 0
        if lost_hawk > 0:
            for c in roll_state["coins"]:
                c.value += lost_hawk
        if not action.extra.get("remnant_breath_done"):
            action.extra["remnant_breath_done"] = True
            engine.apply_status(actor, "呼吸", 20, source=actor)

    def on_hit(self, engine: "CombatEngine", action: Action, target: Character, dmg_ctx: DamageContext) -> None:
        if not target.alive or dmg_ctx.is_bonus_damage:
            return
        engine.apply_status(target, "腐蚀", 10, source=action.actor)
        passive = _get_griffith_passive(action.actor)
        apostle_hp = (
            passive.apostle.hp
            if (passive and passive.apostle is not None and passive.apostle.alive)
            else 0
        )
        if apostle_hp > 0 and target.alive:
            engine.log(f"  [梦想的…残骸] 映射使徒生命值，对 {target.name} 额外造成 {apostle_hp} 点伤害！")
            engine.apply_bonus_damage(
                attacker=action.actor,
                target=target,
                raw_damage=apostle_hp,
                skill=None,
                action=None,
                source_type="bonus_dream_remnant",
            )


class OnlyYouForgotDreamSkill(Skill):
    """「只有你让我短暂忘记了梦想」：20+3×5 红币，双方威力增减无效"""

    def __init__(self):
        super().__init__(
            skill_id="griffith_only_you",
            name="「只有你让我短暂忘记了梦想」",
            tier="EX",
            base_power=20,
            coins=[Coin(3, unbreakable=True) for _ in range(5)],
            unbreakable=True,
            description=(
                "• 当【「梦想的…残骸」】瞄准持有【斩龙剑】的敌方时自动转化为此技能（5 枚不可摧毁红币）。\n"
                "• 拼点与掷骰期间双方一切威力增减无效；命中后自身获得等于本次伤害层数的【呼吸】。\n"
                "• 累计命中目标 3 次（每次施放 5 枚硬币记为 1 次命中）使目标失去【斩龙剑】；使用后失去自身【梦想】；拼点失败使自身获得 10 层【易损】。"
            ),
        )

    def on_clash_start(self, engine: "CombatEngine", self_action: Action, opp_action: Action) -> None:
        self_action.extra["ignore_power_modifiers"] = True
        opp_action.extra["ignore_power_modifiers"] = True

    def on_before_roll(self, engine: "CombatEngine", actor: Character, roll_state: Dict[str, Any]) -> None:
        roll_state["action"].extra["ignore_power_modifiers"] = True

    def on_clash_lose(self, engine: "CombatEngine", self_action: Action, opp_action: Action, roll_value: int) -> None:
        engine.apply_status(self_action.actor, "易损", 10, source=opp_action.actor)
        engine.log(f"  [只有你让我短暂忘记了梦想] {self_action.actor.name} 拼点失败，自身获得 10 层【易损】！")

    def on_hit(self, engine: "CombatEngine", action: Action, target: Character, dmg_ctx: DamageContext) -> None:
        actor = action.actor
        passive = _get_griffith_passive(actor)
        if passive:
            passive.used_only_you = True

        gain = max(0, floor_val(dmg_ctx.damage))
        if gain > 0 and actor.alive:
            engine.apply_status(actor, "呼吸", gain, source=actor)

        if passive and target.alive and target.get_status_stacks("斩龙剑") > 0:
            tid = id(target)
            cnt = passive.only_you_hit_counts.get(tid, 0) + 1
            passive.only_you_hit_counts[tid] = cnt
            engine.log(f"  [斩龙剑破除] {target.name} 被【只有你让我短暂忘记了梦想】命中 ({cnt}/3)")
            if cnt >= 3:
                engine.remove_status(target, "斩龙剑")
                engine.log(f"  [★ 斩龙剑碎裂 ★] 累计命中 3 次，{target.name} 失去了【斩龙剑】！")
                passive._check_final_skill_unlock(engine)

    def on_attack_end(self, engine: "CombatEngine", action: Action) -> None:
        actor = action.actor
        if actor.get_status_stacks("梦想") > 0:
            engine.set_status_stacks(actor, "梦想", 0)
            engine.log(f"  [梦想消逝] 使用【{self.name}】后，{actor.name} 失去了【梦想】！")


class AtAllCostsSkill(Skill):
    """「我不惜一切代价都要到达那里」：10+5×4 红币群攻"""

    def __init__(self):
        super().__init__(
            skill_id="griffith_at_all_costs",
            name="「我不惜一切代价都要到达那里」",
            tier="EX",
            base_power=10,
            coins=[Coin(5, unbreakable=True) for _ in range(4)],
            target_type="all_enemies",
            unbreakable=True,
            is_aoe=True,
            clashable=True,
            description=(
                "• 解锁条件：拥有 ≥5 层【梦想】，或首次出现全场无敌方持有【斩龙剑】；满足条件后当前/下次使用的技能会直接转换为本技能，且施放完毕前格里菲斯不会死亡。\n"
                "• 不可摧毁红币全体群攻：将自身所有正面状态总层数 ÷ 2（向下取整）加为每枚硬币的威力。\n"
                "• 命中后将敌方身上的全部常规增益与减益状态（保留机制专属标记）合并转化为等层数【腐蚀】，并额外施加 5 层【易损】；使用后清空【梦想】。"
            ),
        )

    def on_before_roll(self, engine: "CombatEngine", actor: Character, roll_state: Dict[str, Any]) -> None:
        if roll_state["action"].extra.get("ignore_power_modifiers"):
            return
        total_buffs = sum(st.stacks for st in actor.statuses.values() if st.is_buff and st.stacks > 0)
        bonus = floor_div(total_buffs, 2)
        if bonus > 0:
            for c in roll_state["coins"]:
                c.value += bonus
            engine.log(f"  [我不惜一切代价] 转化自身正面状态 {total_buffs} 层，每枚硬币威力 +{bonus}！")

    def on_hit(self, engine: "CombatEngine", action: Action, target: Character, dmg_ctx: DamageContext) -> None:
        if not target.alive:
            return
        total_converted = 0
        to_remove: List[str] = []
        for st_name, st_obj in list(target.statuses.items()):
            if st_name in _MECHANISM_PROTECTED_STATUSES:
                continue
            if st_obj.is_buff or st_obj.is_debuff:
                total_converted += max(0, st_obj.stacks)
                to_remove.append(st_name)

        for st_name in to_remove:
            engine.remove_status(target, st_name)

        if total_converted > 0:
            engine.apply_status(target, "腐蚀", total_converted, source=action.actor)
            engine.log(
                f"  [灾厄侵蚀] {target.name} 的全部常规状态（共 {total_converted} 层）转化为 {total_converted} 层【腐蚀】！"
            )
        engine.apply_status(target, "易损", 5, source=action.actor)

    def on_attack_end(self, engine: "CombatEngine", action: Action) -> None:
        actor = action.actor
        passive = _get_griffith_passive(actor)
        if actor.get_status_stacks("梦想") > 0:
            engine.set_status_stacks(actor, "梦想", 0)
        if passive:
            passive.final_skill_immortal = False
            passive.final_skill_used = True
        engine.log(f"  [终末落定] 【{self.name}】施放完毕，清空【梦想】并解除前置免死。")
# ==============================================================================
# 格里菲斯核心被动集合控制器
# ==============================================================================

class GriffithCorePassive(Passive):
    """整合格里菲斯全套战斗、防卫、渐入佳境、野心、队友、蚀之刻、黑暗之翼与梦想机制"""

    def __init__(self):
        super().__init__(
            "白鹰与黑暗之翼",
            "• 顶尖的技术：基础威力 +1；连续两回合与同一对象拼点时，对方再次拼点威力 -2。\n"
            "• 渐入佳境：连胜 2 次起攻击保留 80% 呼吸；连胜 5 次起不扣层且获取呼吸 ×1.5；≥10 层呼吸时所有技能末枚硬币重投 1 次加点；中断后 3 回合无拼胜则重置。\n"
            "• 鹰之团与眼神：拼胜 +1 层（每 5 层伤害 +10%）；上回合伤过格里菲斯的敌人会受【队友】额外 1 技能追击并被标记【障碍】（受格里菲斯伤害 ×1.5）。\n"
            "• 企图获得一切的野心：任意敌方技能单次造成 ≥200 伤或拼赢 5 次则标记【囊中之物】并存储该次数值与效果；己方/队友赢下 3 次后下回合复刻施放，并使敌方下次该技能变为 0+0 白板。\n"
            "• 只要你输了 / 自由之剑 / 丑陋的过往：无队友时从第 2 回合起强制与上回合最高威敌方以 3 技能拼点 3 次夺取【队友】；队友拼赢追击兼替格里菲斯拦截额外攻击，若拼输或拼满 5 轮则触发【丑陋的过往】（HP<5%亦触发），仅剩队友 1v1 时直开【蚀之刻】。\n"
            "• 贝黑莱特 / 蚀之刻 / 黑暗之翼 / 救世主：1v1 开局即处于【黑暗之翼】+【救世主】+10 呼吸+黑夜+使徒，敌方持【祭品烙印】+【斩龙剑】；多人局经 1 回合【幻觉】后进入【黑暗之翼】（最高速、全红币、+呼吸÷3威力、+呼吸同层破裂、仅怨念/斩龙剑可伤拼、守备 8+8 反制），第 4 回合召唤永不死亡的群攻【使徒】，结束发放【斩龙剑】与【救世主】。\n"
            "• 梦想与 EX 技：每 30 层呼吸转化为 1 层【梦想】（每层最终威力与伤害 +0.2 倍）；在【黑暗之翼】下呼吸 ≥20 且目标破裂 ≥10 时，当前技能转为【梦想的…残骸】（目标持斩龙剑时转为【只有你让我短暂忘记了梦想】）；满足 5 梦想或首次无人持斩龙剑时，当前使用的技能直接转换为【我不惜一切代价都要到达那里】。",
        )

        # 渐入佳境（连胜）
        self.win_streak: int = 0
        self.streak_broken: bool = False
        self.turns_without_win: int = 0

        # 顶尖的技术（连续两回合与同一目标拼点）
        self.clashed_targets_this_turn: set[int] = set()
        self.clashed_targets_prev_turn: set[int] = set()
        self.clashed_targets_two_turns: set[int] = set()

        # 鹰之团 & 失去层数（供梦想的残骸用）
        self.lost_hawk_stacks: int = 0

        # 眼神：上回合伤过格里菲斯的敌人
        self.damaged_by_this_turn: List[Character] = []
        self.damaged_by_prev_turn: List[Character] = []

        # 闪避状态
        self.used_dodge_this_turn: bool = False

        # 囊中之物（key = (enemy_id, skill_key)）
        self.ambition_clash_wins_vs_g: Dict[Tuple[int, str], int] = {}
        self.bagged_skills: Dict[Tuple[int, str], Dict[str, Any]] = {}
        self.bagged_win_progress: Dict[Tuple[int, str], int] = {}
        self.pending_stolen_casts: List[Tuple[Skill, Optional[Character], Dict[str, Any]]] = []
        self.blank_next_use: Dict[Tuple[int, str], bool] = {}

        # 只要你输了 & 自由之剑（5轮）
        self.last_turn_max_roll: Dict[int, int] = {}
        self.teammate_clash_rounds: set[int] = set()

        # 阶段与形态状态
        self.is_1v1_start: bool = False
        self.ugly_past_triggered: bool = False
        self.ugly_past_countdown: int = -1
        self.behelit_enabled: bool = True
        self.in_hallucination: bool = False
        self.dark_wings_active: bool = False
        self.savior_active: bool = False

        # 蚀之刻与使徒
        self.eclipse_active: bool = False
        self.eclipse_turns_left: int = 0
        self.eclipse_elapsed_turns: int = 0
        self.eclipse_completed: bool = False
        self.apostle: Optional[ApostleCharacter] = None

        # 昼夜（True=黑夜, False=白天）
        self.is_night: bool = True
        self._just_finished_eclipse_turn: bool = False

        # 祭品烙印死后增益
        self.dead_brand_count: int = 0
        self.brand_coin_power_bonus: int = 0

        # 梦想与 EX 技能状态
        self.only_you_hit_counts: Dict[int, int] = {}
        self.used_only_you: bool = False
        self.zlj_ever_existed: bool = False
        self.final_skill_unlocked: bool = False
        self.final_skill_immortal: bool = False
        self.final_skill_used: bool = False
        self.final_skill_converted: bool = False
        self._no_zlj_triggered_once: bool = False
        self._suppress_rupture_trigger: bool = False

    def get_momentum_tier(self) -> int:
        if self.win_streak >= 5:
            return 2
        if self.win_streak >= 2:
            return 1
        return 0

    def has_dark_wings(self) -> bool:
        return self.dark_wings_active

    def is_active(self, engine, owner: Character) -> bool:
        return True

    def _get_marked_teammates(self, engine: "CombatEngine") -> List[Character]:
        return [
            c
            for c in engine.get_living_characters()
            if c is not self.owner and c is not self.apostle and c.get_status_stacks("队友") > 0
        ]

    def _sync_day_night_badge(self, engine: "CombatEngine") -> None:
        owner = self.owner
        if not owner or not owner.alive:
            return
        if self.eclipse_active:
            for dn in ("白天", "黑夜"):
                if owner.get_status(dn):
                    engine.remove_status(owner, dn)
            return
        want = "黑夜" if self.is_night else "白天"
        other = "白天" if self.is_night else "黑夜"
        if owner.get_status(other):
            engine.remove_status(owner, other)
        if not owner.get_status(want):
            engine.apply_status(owner, DayNightStatus(name=want), source=owner)

    def _convert_breath_to_dreams(self, engine: "CombatEngine") -> None:
        owner = self.owner
        if not owner or not owner.alive:
            return
        breath = owner.get_status_stacks("呼吸")
        if breath >= 30:
            gained = breath // 30
            rem = breath - gained * 30
            engine.set_status_stacks(owner, "呼吸", rem)
            engine.apply_status(owner, DreamStatus(stacks=gained), source=owner)
            engine.log(
                f"  [梦想凝结] {owner.name} 将 {gained * 30} 层【呼吸】转化为 {gained} 层【梦想】"
                f"（当前梦想: {owner.get_status_stacks('梦想')}，剩余呼吸: {rem}）"
            )
            self._check_final_skill_unlock(engine)

    def _check_final_skill_unlock(self, engine: "CombatEngine") -> None:
        owner = self.owner
        if not owner or not owner.alive or self.final_skill_used or self.final_skill_unlocked:
            return
        if not self.dark_wings_active:
            return
        dreams = owner.get_status_stacks("梦想")
        enemies = [e for e in engine.get_enemies(owner) if e.alive and e.hp > 0]
        any_zlj = any(e.get_status_stacks("斩龙剑") > 0 for e in enemies)
        if any_zlj:
            self.zlj_ever_existed = True

        post_eclipse_or_zlj = self.eclipse_completed or self.zlj_ever_existed
        no_zlj_now = post_eclipse_or_zlj and (not any_zlj) and (not self._no_zlj_triggered_once)
        if dreams >= 5 or no_zlj_now:
            if no_zlj_now:
                self._no_zlj_triggered_once = True
            self.final_skill_unlocked = True
            self.final_skill_immortal = True
            reason = "梦想达到 5 层" if dreams >= 5 else "首次场上无人持有【斩龙剑】"
            engine.log(
                f"  [★ 终极觉醒 ★] 满足条件（{reason}），格里菲斯当前/下次使用的技能将转换为"
                f"【「我不惜一切代价都要到达那里」】，施放完毕前不会死亡！"
            )

    def _transform_action_to_at_all_costs(self, engine: "CombatEngine", action: Action) -> bool:
        owner = self.owner
        if not owner or not owner.alive:
            return False
        self._check_final_skill_unlock(engine)
        if not self.final_skill_unlocked or self.final_skill_used or self.final_skill_converted:
            return False
        if action.actor is not owner or action.skill is None or isinstance(action.skill, AtAllCostsSkill):
            return False

        orig_name = action.skill.name
        self.final_skill_converted = True
        action.skill = AtAllCostsSkill()
        action.targets = list(engine.get_enemies(owner))

        i_act = action.extra.pop("intercept_target_action", None)
        if i_act is not None and i_act.extra.get("intercepted_by") is action:
            i_act.extra.pop("intercepted_by", None)
        action.extra.pop("unopposed_skip_actions", None)

        engine.log(
            f"  [★ 终极技能转换 ★] {owner.name} 当前使用的【{orig_name}】直接转换为【「我不惜一切代价都要到达那里」】！"
        )
        return True

    def _trigger_ugly_past(self, engine: "CombatEngine", reason: str) -> None:
        owner = self.owner
        if (
            not owner
            or not owner.alive
            or self.ugly_past_triggered
            or self.eclipse_active
            or self.eclipse_completed
        ):
            return
        self.ugly_past_triggered = True
        self.ugly_past_countdown = 3
        engine.log(f"  [★ 丑陋的过往 ★] ({reason}) {owner.name} 陷入丑陋的过往（3 回合后开启【蚀之刻】）！")
        engine.apply_status(owner, UglyPastStatus(stacks=3), source=owner)
        engine.apply_status(owner, "易损", 20, source=owner)
        engine.apply_status(owner, "虚弱", 20, source=owner)

        for tm in self._get_marked_teammates(engine):
            tm.custom_state["griffith_guard_assist"] = True
            engine.log(f"  [援护激活] {tm.name} 获得【援护(8+8)】！")

    def _start_eclipse(self, engine: "CombatEngine", reason: str = "") -> None:
        owner = self.owner
        if not owner or not owner.alive or self.eclipse_active or self.eclipse_completed:
            return
        self.ugly_past_triggered = True
        self.ugly_past_countdown = -1
        if owner.get_status("丑陋的过往"):
            engine.remove_status(owner, "丑陋的过往")

        self.behelit_enabled = False
        if owner.get_status("真红之贝黑莱特"):
            engine.remove_status(owner, "真红之贝黑莱特")

        self.eclipse_active = True
        self.eclipse_turns_left = 5
        self.eclipse_elapsed_turns = 0
        self._sync_day_night_badge(engine)
        engine.apply_status(owner, EclipseFieldStatus(stacks=5), source=owner)

        self.in_hallucination = True
        hawk_stacks = owner.get_status_stacks("鹰之团")
        if hawk_stacks > 0:
            self.lost_hawk_stacks += hawk_stacks
            engine.remove_status(owner, "鹰之团")
        engine.apply_status(owner, HallucinationStatus(stacks=1), source=owner)

        prefix = f"({reason}) " if reason else ""
        engine.log(
            f"  [★ 蚀之刻降临 ★] {prefix}开启【蚀之刻】（持续 5 回合），白天与黑夜停止生效！"
            f"{owner.name} 进入【幻觉】（1 回合内无法行动与被指定）！"
        )

    def _finish_eclipse(self, engine: "CombatEngine") -> None:
        owner = self.owner
        self.eclipse_active = False
        self.eclipse_turns_left = 0
        self.eclipse_completed = True

        if owner and owner.get_status("蚀之刻"):
            engine.remove_status(owner, "蚀之刻")

        # 方案 B：多人模式蚀之刻结束时清空使徒（不赋予怨念）
        if self.apostle is not None:
            if self.apostle.alive:
                self.apostle.hp = 0
                self.apostle.alive = False
            if self.apostle in engine.characters:
                engine.characters.remove(self.apostle)
            engine.log("  [蚀之刻结束] 场上【使徒】随蚀之刻消散（不赋予怨念）。")
            self.apostle = None

        for tm in self._get_marked_teammates(engine):
            engine.remove_status(tm, "队友")
            tm.custom_state.pop("griffith_guard_assist", None)
            if tm.alive:
                engine.apply_status(tm, DragonslayerStatus(stacks=1), source=owner)
                self.zlj_ever_existed = True
                engine.log(f"  [蚀之刻结束] {tm.name} 失去【队友】标记并获得【斩龙剑】！")

        if owner and owner.alive:
            self.savior_active = True
            engine.apply_status(owner, SaviorStatus(stacks=1), source=owner)
            engine.log(f"  [★ 救世主 ★] 蚀之刻结束，{owner.name} 获得【救世主】（使拼点对象硬币威力 -1）！")

        self.is_night = True
        self._sync_day_night_badge(engine)
        if owner:
            self._check_final_skill_unlock(engine)

    def _summon_apostle(self, engine: "CombatEngine") -> None:
        owner = self.owner
        if not owner or not owner.alive or (self.apostle is not None and self.apostle.alive):
            return
        apostle = ApostleCharacter(team=owner.team, griffith=owner)
        self.apostle = apostle
        engine.add_character(apostle)
        engine.log(f"  [★ 使徒降临 ★] 蚀之刻召唤出 1 名【使徒】（HP: {apostle.hp}/{apostle.max_hp}）！")

        for c in engine.get_living_characters():
            if c is owner or c is apostle or c.team == owner.team:
                continue
            if c.get_status_stacks("斩龙剑") <= 0:
                engine.apply_status(c, FearAndDespairStatus(stacks=1), source=owner)
            engine.apply_status(c, SacrificeBrandStatus(stacks=1), source=owner)
            engine.log(f"  [蚀之刻] {c.name} 被施加【恐惧与绝望】与【祭品烙印】！")

    def _force_roll_dodge(
        self, engine: "CombatEngine", opp_roll: int, diff_bonus: int = 0
    ) -> Tuple[bool, int]:
        owner = self.owner
        assert owner is not None
        dodge_sk = GriffithDodgeSkill(coin_bonus=diff_bonus)
        dodge_act = Action(
            actor=owner,
            skill=dodge_sk,
            targets=[owner],
            consume_from_hand=False,
            clashable=False,
        )
        d_roll = engine.roll_skill(dodge_act)
        self.used_dodge_this_turn = True
        success = d_roll >= opp_roll
        engine.log(
            f"  [闪避] {owner.name} 使用【闪避({dodge_sk.format_formula()})】掷出 {d_roll} "
            f"VS 对手 {opp_roll} -> {'闪避成功（攻击无效）！' if success else '闪避失败！'}"
        )
        return success, d_roll

    def _force_roll_guard_clash(
        self, engine: "CombatEngine", opp_act: Action
    ) -> Tuple[bool, int, int]:
        owner = self.owner
        assert owner is not None and opp_act.skill is not None
        guard_sk = GriffithGuardSkill()
        guard_act = Action(
            actor=owner,
            skill=guard_sk,
            targets=[opp_act.actor],
            consume_from_hand=False,
            clashable=True,
            extra={"ignore_power_modifiers": True},
        )
        opp_clone = Action(
            actor=opp_act.actor,
            skill=opp_act.skill.clone(),
            targets=[owner],
            consume_from_hand=False,
            clashable=True,
            extra={"ignore_power_modifiers": True},
        )
        g_roll = engine.roll_skill(guard_act, clash_opponent=opp_act.actor)
        o_roll = engine.roll_skill(opp_clone, clash_opponent=owner)
        win_or_tie = g_roll >= o_roll
        engine.log(
            f"  [守备反制] {owner.name} 守备(8+8)={g_roll} VS {opp_act.actor.name}[{opp_act.skill.name}]={o_roll} "
            f"(双方无威力增减) -> {'格挡成功！' if win_or_tie else '格挡失利！'}"
        )
        return win_or_tie, g_roll, o_roll

    def _pick_reselect_target(self, engine: "CombatEngine", extra_skill: Skill) -> Optional[Character]:
        owner = self.owner
        assert owner is not None
        enemies = engine.get_enemies(owner)
        if not enemies:
            return None
        non_teammates = [e for e in enemies if e.get_status_stacks("队友") <= 0]
        pool = non_teammates if non_teammates else enemies
        if len(pool) == 1:
            return pool[0]
        if _is_manual_actor(engine, owner):
            print(f"  [自由之剑] 请为 {owner.name} 的额外【{extra_skill.name}】选择攻击目标：")
            for idx, tgt in enumerate(pool):
                print(f"    {idx}: {tgt.name} (HP:{tgt.hp}/{tgt.max_hp})")
            while True:
                raw = input("  请输入目标编号: ").strip()
                if raw.isdigit() and 0 <= int(raw) < len(pool):
                    return pool[int(raw)]
                print("  输入无效，请重新输入。")
        return engine.rng.choice(pool)

    def _run_lose_equals_mine_duels(self, engine: "CombatEngine") -> None:
        owner = self.owner
        if not owner or not owner.alive:
            return
        enemies = [e for e in engine.get_enemies(owner) if e.alive and e is not self.apostle]
        if not enemies:
            return

        target_enemy = max(enemies, key=lambda e: self.last_turn_max_roll.get(id(e), 0))
        e_skill_proto = self._pick_enemy_best_skill(target_enemy)
        if e_skill_proto is None:
            return

        engine.log(
            f"  [★ 只要你输了，你就是我的人 ★] {owner.name} 无队友，强制与上回合最高威的 "
            f"{target_enemy.name} 进行 3 次额外【白鹰天翔斩】拼点（不扣入血量）！"
        )
        g_wins = 0
        e_wins = 0
        for round_i in range(1, 4):
            if not owner.alive or not target_enemy.alive:
                break
            g_act = Action(
                actor=owner,
                skill=GriffithSkill3(),
                targets=[target_enemy],
                consume_from_hand=False,
                clashable=True,
                extra={"no_hp_damage": True, "duel_recruit": True},
            )
            e_act = Action(
                actor=target_enemy,
                skill=e_skill_proto.clone(),
                targets=[owner],
                consume_from_hand=False,
                clashable=True,
                extra={"no_hp_damage": True, "duel_recruit": True},
            )
            r_g = engine.roll_skill(g_act, clash_opponent=target_enemy)
            r_e = engine.roll_skill(e_act, clash_opponent=owner)
            if r_g > r_e:
                g_wins += 1
                engine.log(f"    第 {round_i}/3 次拼点：{owner.name}({r_g}) 胜 {target_enemy.name}({r_e})")
            elif r_e > r_g:
                e_wins += 1
                engine.log(f"    第 {round_i}/3 次拼点：{target_enemy.name}({r_e}) 胜 {owner.name}({r_g})")
            else:
                engine.log(f"    第 {round_i}/3 次拼点：平局 ({r_g})")

        if g_wins > e_wins and target_enemy.alive:
            engine.apply_status(target_enemy, TeammateMarkStatus(stacks=1), source=owner)
            engine.log(
                f"  [只要你输了，你就是我的人] {owner.name} 以 {g_wins}:{e_wins} 胜出，"
                f"{target_enemy.name} 被标记为【队友】！"
            )
        else:
            engine.log(
                f"  [只要你输了，你就是我的人] 拼点结果 {g_wins}:{e_wins}，未能将 {target_enemy.name} 标记为队友。"
            )

    @staticmethod
    def _pick_enemy_best_skill(enemy: Character) -> Optional[Skill]:
        best: Optional[Skill] = None
        best_score = -1
        for proto, _ in list(enemy.skill_template) + [(s, 1) for s in enemy.available_skills]:
            if not proto.clashable or proto.target_type == "self":
                continue
            sc = floor_val(proto.base_power) + sum(max(0, floor_val(c.value)) for c in proto.coins)
            if sc > best_score:
                best_score = sc
                best = proto
        return best

    # ------------------------------------------------------------------
    # 事件注册
    # ------------------------------------------------------------------
    def on_register(self, engine: "CombatEngine", owner: Character) -> None:
        super().on_register(engine, owner)

        self.bind(engine, EventType.GAME_START, self._on_game_start, priority=0)
        self.bind(engine, EventType.TURN_START, self._on_turn_start, priority=0)
        self.bind(engine, EventType.TURN_END, self._on_turn_end, priority=90)
        self.bind(engine, EventType.SELECTION_ORDER, self._on_selection_order, priority=50)

        self.bind(engine, EventType.BEFORE_SELECT_ACTION, self._on_before_select, priority=0)
        self.bind(engine, EventType.AFTER_SELECT_ACTION, self._on_after_select, priority=0)

        self.bind(engine, EventType.BEFORE_SKILL_ROLL, self._on_before_roll, priority=30)
        self.bind(engine, EventType.AFTER_SKILL_ROLL, self._on_after_roll, priority=30)

        self.bind(engine, EventType.CLASH_START, self._on_clash_start_intercept, priority=999998)
        self.bind(engine, EventType.CLASH_WIN, self._on_clash_win, priority=10)
        self.bind(engine, EventType.CLASH_LOSE, self._on_clash_lose, priority=10)
        self.bind(engine, EventType.CLASH_CANCEL_99, self._on_clash_cancel, priority=10)

        self.bind(engine, EventType.UNOPPOSED_ATTACK_START, self._on_unopposed_start, priority=50)
        self.bind(engine, EventType.AOE_START, self._on_aoe_start, priority=50)

        self.bind(engine, EventType.CALCULATE_DAMAGE, self._on_calc_damage, priority=25)
        self.bind(engine, EventType.BEFORE_TAKE_DAMAGE, self._on_before_take_damage, priority=5)
        self.bind(engine, EventType.AFTER_TAKE_DAMAGE, self._on_after_take_damage_early, priority=5)
        self.bind(engine, EventType.AFTER_TAKE_DAMAGE, self._on_after_take_damage, priority=30)

        self.bind(engine, EventType.STATUS_APPLY, self._on_status_apply, priority=-10)
        self.bind(engine, EventType.STATUS_REMOVE, self._on_status_remove, priority=10)
        self.bind(engine, EventType.CHARACTER_DEATH, self._on_character_death, priority=-45)
        self.bind(engine, EventType.CHARACTER_DEATH, self._on_death_confirmed, priority=50)

    # ------------------------------------------------------------------
    # 开局 / 回合起止 / 速度
    # ------------------------------------------------------------------
    def _on_game_start(self, ctx: EventContext) -> None:
        engine = ctx.engine
        owner = self.owner
        if not owner or not owner.alive:
            return

        allies = [c for c in engine.get_allies(owner, include_self=False) if not isinstance(c, ApostleCharacter)]
        enemies = [c for c in engine.get_enemies(owner) if not isinstance(c, ApostleCharacter)]

        for ally in allies:
            engine.apply_status(ally, TeammateMarkStatus(stacks=1), source=owner)
            engine.log(f"  [队友] {ally.name} 获得【队友】标记！")

        engine.apply_status(owner, EagleTeamStatus(stacks=0), source=owner)

        if len(enemies) == 1 and len(allies) == 0:
            self.is_1v1_start = True
            self.eclipse_completed = True
            self.behelit_enabled = False
            self.dark_wings_active = True
            self.savior_active = True
            self.zlj_ever_existed = True
            self.is_night = True

            engine.apply_status(owner, DarkWingsStatus(stacks=1), source=owner)
            engine.apply_status(owner, SaviorStatus(stacks=1), source=owner)
            engine.apply_status(owner, "呼吸", 10, source=owner)
            self._sync_day_night_badge(engine)

            enemy = enemies[0]
            engine.apply_status(enemy, SacrificeBrandStatus(stacks=1), source=owner)
            engine.apply_status(enemy, DragonslayerStatus(stacks=1), source=owner)

            apostle = ApostleCharacter(team=owner.team, griffith=owner)
            self.apostle = apostle
            engine.add_character(apostle)

            engine.log(
                f"  [★ 1v1宿命开局 ★] 检测到单挑局面，{owner.name} 直接进入【黑暗之翼】【救世主】并获得 10 层【呼吸】（默认黑夜），"
                f"召唤【使徒】(HP:{apostle.hp}/{apostle.max_hp})；{enemy.name} 获得【祭品烙印】与【斩龙剑】！"
            )
        else:
            self.behelit_enabled = True
            self.is_night = True
            engine.apply_status(owner, CrimsonBehelitStatus(stacks=1), source=owner)
            self._sync_day_night_badge(engine)

    def _on_selection_order(self, ctx: EventContext) -> None:
        owner = self.owner
        if not owner or not owner.alive or not self.dark_wings_active:
            return
        engine = ctx.engine
        max_spd = max(engine._turn_speeds.values(), default=1)
        engine._turn_speeds[id(owner)] = max_spd + 1
        order: List[Tuple[Character, int]] = ctx.data["order"]
        others = [item for item in order if item[0] is not owner]
        mine = [item for item in order if item[0] is owner]
        ctx.data["order"] = others + mine

    def _on_turn_start(self, ctx: EventContext) -> None:
        engine = ctx.engine
        owner = self.owner
        if not owner or not owner.alive:
            return

        self.used_dodge_this_turn = False
        self.clashed_targets_this_turn.clear()

        if self.behelit_enabled and not owner.get_status("真红之贝黑莱特"):
            engine.apply_status(owner, CrimsonBehelitStatus(stacks=1), source=owner)
            engine.log(f"  [真红之贝黑莱特] 命运重现，{owner.name} 重新获得【真红之贝黑莱特】！")

        if not self.eclipse_active:
            if engine.global_turn > 1 and not self._just_finished_eclipse_turn:
                self.is_night = not self.is_night
            self._just_finished_eclipse_turn = False
            self._sync_day_night_badge(engine)
            engine.log(f"  [昼夜交替] 当前战场时间：{'黑夜' if self.is_night else '白天'}")

            if not self.is_night and self.apostle is not None and self.apostle.alive:
                before_hp = self.apostle.hp
                self.apostle.hp = max(1, floor_div(self.apostle.hp, 2))
                engine.log(
                    f"  [白天·使徒衰弱] 白天降临，{self.apostle.name} 本回合不攻击且血量减半：{before_hp} -> {self.apostle.hp}"
                )

            if self.is_night:
                for c in engine.get_living_characters():
                    if c.get_status_stacks("祭品烙印") > 0:
                        engine.apply_status(c, "虚弱", 1, source=owner)
                        engine.apply_status(c, "易损", 1, source=owner)
                        if self.apostle is not None and self.apostle.alive:
                            grudge = _get_effective_grudge(c)
                            if grudge > 0:
                                old_hp = self.apostle.hp
                                self.apostle.hp = min(self.apostle.max_hp, self.apostle.hp + grudge)
                                if self.apostle.hp > old_hp:
                                    engine.log(
                                        f"  [祭品烙印] 黑夜中 {c.name} 的怨念滋养使徒：+{self.apostle.hp - old_hp} HP ({self.apostle.hp}/{self.apostle.max_hp})"
                                    )

        if self.in_hallucination:
            self.in_hallucination = False
            if owner.get_status("幻觉"):
                engine.remove_status(owner, "幻觉")
            owner.hp = owner.max_hp
            self.dark_wings_active = True
            engine.apply_status(owner, DarkWingsStatus(stacks=1), source=owner)
            engine.log(f"  [★ 黑暗之翼 ★] {owner.name} 脱离幻觉，回复至满血 ({owner.hp}/{owner.max_hp}) 并获得【黑暗之翼】！")

        if self.eclipse_active:
            self.eclipse_elapsed_turns += 1
            if self.eclipse_elapsed_turns == 4:
                self._summon_apostle(engine)
            elif self.eclipse_elapsed_turns > 4 and self.apostle is not None and self.apostle.alive:
                old_hp = self.apostle.hp
                self.apostle.hp = min(self.apostle.max_hp, self.apostle.hp + 300)
                engine.log(
                    f"  [蚀之刻·使徒滋长] {self.apostle.name} 回复 {self.apostle.hp - old_hp} HP ({self.apostle.hp}/{self.apostle.max_hp})"
                )

            if self.eclipse_turns_left == 1 and not getattr(self, "_eclipse_remnant_fired", False):
                self._eclipse_remnant_fired = True
                self._convert_breath_to_dreams(engine)
                enemies = engine.get_enemies(owner)
                if enemies:
                    engine.log(f"  [如果我后悔了，道歉了一切就白费了] 蚀之刻结束前一回合，自动释放【「梦想的…残骸」】！")
                    engine.enqueue_action(
                        Action(
                            actor=owner,
                            skill=DreamRemnantSkill(),
                            targets=[enemies[0]],
                            consume_from_hand=False,
                            is_pursuit=True,
                            clashable=True,
                        ),
                        front=True,
                    )

        if not self.is_1v1_start and not self.eclipse_active and not self.eclipse_completed:
            living_allies = engine.get_allies(owner, include_self=False)
            living_enemies = [e for e in engine.get_enemies(owner) if e is not self.apostle]
            if (
                len(living_allies) == 0
                and len(living_enemies) == 1
                and living_enemies[0].get_status_stacks("队友") > 0
            ):
                self._start_eclipse(engine, reason="仅剩格里菲斯与【队友】1v1")

        if (
            self.ugly_past_triggered
            and not self.eclipse_active
            and not self.eclipse_completed
            and self.ugly_past_countdown > 0
        ):
            engine.log(f"  [丑陋的过往] 距离开启【蚀之刻】还剩 {self.ugly_past_countdown} 回合")

        if self.damaged_by_prev_turn:
            teammates = self._get_marked_teammates(engine)
            culprits = [c for c in self.damaged_by_prev_turn if c.alive and c.team != owner.team]
            self.damaged_by_prev_turn = []
            if teammates and culprits:
                pursuer = teammates[0]
                s1_proto = next((proto for proto, _ in pursuer.skill_template if proto.tier == 1), None)
                if s1_proto is None and pursuer.skill_template:
                    s1_proto = pursuer.skill_template[0][0]
                for culprit in culprits:
                    engine.apply_status(culprit, ObstacleMarkStatus(stacks=1), source=owner)
                    engine.log(f"  [那如同鹰一样的眼神] {culprit.name} 被标记为【障碍】（受格里菲斯伤害 ×1.5）！")
                    if s1_proto is not None and culprit is not pursuer and pursuer.alive:
                        engine.log(f"  [鹰眼追击] {pursuer.name} 使用额外 1 技能【{s1_proto.name}】追击 {culprit.name}！")
                        engine.enqueue_action(
                            Action(
                                actor=pursuer,
                                skill=s1_proto.clone(),
                                targets=[culprit],
                                consume_from_hand=False,
                                is_pursuit=True,
                                clashable=False,
                            ),
                            front=True,
                        )

        if (
            not self.is_1v1_start
            and not self.in_hallucination
            and not self.dark_wings_active
            and not self.eclipse_active
            and not self.eclipse_completed
            and engine.global_turn >= 2
            and not self._get_marked_teammates(engine)
        ):
            self._run_lose_equals_mine_duels(engine)

        if self.pending_stolen_casts and not self.in_hallucination:
            casts = list(self.pending_stolen_casts)
            self.pending_stolen_casts.clear()
            for stolen_sk, orig_owner, snap in casts:
                enemies = engine.get_enemies(owner)
                if not enemies:
                    continue
                tgt = orig_owner if (orig_owner and orig_owner.alive) else enemies[0]
                engine.log(
                    f"  [★ 囊中之物复刻 ★] {owner.name} 施放偷取的技能【{stolen_sk.name}】攻击 {tgt.name}！"
                )
                engine.enqueue_action(
                    Action(
                        actor=owner,
                        skill=stolen_sk,
                        targets=[tgt] if not stolen_sk.is_aoe else list(enemies),
                        consume_from_hand=False,
                        is_pursuit=True,
                        clashable=False,
                        extra={"stolen_snapshot": snap},
                    ),
                    front=True,
                )

        self._check_final_skill_unlock(engine)

    def _on_turn_end(self, ctx: EventContext) -> None:
        engine = ctx.engine
        owner = self.owner
        if not owner:
            return

        self.clashed_targets_two_turns = self.clashed_targets_prev_turn & self.clashed_targets_this_turn
        self.clashed_targets_prev_turn = set(self.clashed_targets_this_turn)
        self.damaged_by_prev_turn = list(self.damaged_by_this_turn)
        self.damaged_by_this_turn.clear()
        self.last_turn_max_roll.clear()

        if self.apostle is not None:
            self.apostle.hits_taken_prev_turn = self.apostle.hits_taken_this_turn
            self.apostle.hits_taken_this_turn = 0

        if not owner.alive:
            if self.apostle and self.apostle.alive:
                self.apostle.hp = 0
                self.apostle.alive = False
            return

        if self.streak_broken:
            self.turns_without_win += 1
            if self.turns_without_win >= 3:
                self.win_streak = 0
                self.streak_broken = False
                self.turns_without_win = 0
                engine.log(f"  [渐入佳境重置] {owner.name} 连续 3 回合未取得拼点胜利，连胜效果重置！")

        self._convert_breath_to_dreams(engine)

        if (
            self.ugly_past_triggered
            and not self.eclipse_active
            and not self.eclipse_completed
            and self.ugly_past_countdown > 0
        ):
            self.ugly_past_countdown -= 1
            engine.set_status_stacks(owner, "丑陋的过往", self.ugly_past_countdown)
            if self.ugly_past_countdown == 0:
                self._start_eclipse(engine, reason="丑陋的过往后经过 3 回合")
                return

        if self.eclipse_active:
            self.eclipse_turns_left -= 1
            engine.set_status_stacks(owner, "蚀之刻", self.eclipse_turns_left)
            if self.eclipse_turns_left <= 0:
                self._just_finished_eclipse_turn = True
                self._finish_eclipse(engine)

        self._check_final_skill_unlock(engine)

    # ------------------------------------------------------------------
    # 选技前/后：幻觉禁止行动、红币赋予、白板转化、梦想与终极技能转换
    # ------------------------------------------------------------------
    def _on_before_select(self, ctx: EventContext) -> None:
        engine = ctx.engine
        char: Character = ctx.data["character"]
        owner = self.owner
        if not owner:
            return

        if char is self.apostle and not self.is_night and not self.eclipse_active:
            ctx.cancelled = True
            return

        if char is owner and self.in_hallucination:
            engine.log(f"  [幻觉] {owner.name} 处于幻觉之中，本回合无法行动！")
            ctx.cancelled = True
            return

        if char is not owner:
            return

        if self.dark_wings_active:
            for sk in owner.available_skills:
                sk.unbreakable = True

    def _on_after_select(self, ctx: EventContext) -> None:
        engine = ctx.engine
        action: Action = ctx.data["action"]
        owner = self.owner
        if not owner or action.skill is None:
            return

        if action.actor.team != owner.team:
            skey = action.skill.skill_id or action.skill.name
            b_key = (id(action.actor), skey)
            if self.blank_next_use.pop(b_key, False):
                orig = action.skill
                action.skill = Skill(
                    skill_id=orig.skill_id,
                    name=f"{orig.name}[被夺]",
                    tier=orig.tier,
                    base_power=0,
                    coins=[],
                    target_type=orig.target_type,
                    clashable=orig.clashable,
                    description="受【企图获得一切的野心】影响，本次已转化为 0+0 的无机制技能。",
                )
                engine.log(f"  [囊中之物失效] {action.actor.name} 本次使用的【{orig.name}】转化为 0+0 无机制技能！")
            return

        if action.actor is not owner:
            return

        if self.dark_wings_active:
            action.skill.unbreakable = True

        # 最高优先级：满足终极条件时，目前使用的技能直接转换为「我不惜一切代价都要到达那里」
        if self._transform_action_to_at_all_costs(engine, action):
            return

        # 方式 2：黑暗之翼下自身呼吸 ≥20 且目标破裂 ≥10 时，当前常规技能转为「梦想的…残骸」
        if (
            self.dark_wings_active
            and not isinstance(action.skill, (DreamRemnantSkill, OnlyYouForgotDreamSkill, AtAllCostsSkill))
            and owner.get_status_stacks("呼吸") >= 20
            and any(t.alive and t.get_status_stacks("破裂") >= 10 for t in action.targets)
        ):
            action.skill = DreamRemnantSkill()
            if not action.targets:
                enemies = engine.get_enemies(owner)
                if enemies:
                    action.targets = [enemies[0]]
            engine.log(
                f"  [梦想的…残骸] 自身呼吸 ≥20 且目标破裂 ≥10，当前技能转为【「梦想的…残骸」】！"
            )

        # 若「梦想的…残骸」瞄准或场上存在持有【斩龙剑】的敌方，改为使用「只有你让我短暂忘记了梦想」
        if isinstance(action.skill, DreamRemnantSkill) and not action.extra.get("bypass_zlj_redirect"):
            zlj_targets = [
                e for e in engine.get_enemies(owner) if e.alive and e.get_status_stacks("斩龙剑") > 0
            ]
            if zlj_targets:
                preferred = next((t for t in action.targets if t in zlj_targets), zlj_targets[0])
                action.skill = OnlyYouForgotDreamSkill()
                action.targets = [preferred]
                engine.log(
                    f"  [宿命对决] 目标持有【斩龙剑】，【「梦想的…残骸」】改为使用【「只有你让我短暂忘记了梦想」】 -> {preferred.name}！"
                )

    # ------------------------------------------------------------------
    # 掷骰前后加成
    # ------------------------------------------------------------------
    def _on_before_roll(self, ctx: EventContext) -> None:
        actor: Character = ctx.data["actor"]
        roll_state: Dict[str, Any] = ctx.data["roll_state"]
        action: Action = roll_state["action"]
        owner = self.owner
        if not owner or not owner.alive:
            return

        if action.extra.get("ignore_power_modifiers"):
            return

        snap = action.extra.get("stolen_snapshot")
        if snap and actor is owner:
            roll_state["base_power"] = snap["base_power"]
            roll_state["coins"] = [c.clone() for c in snap["coins"]]

        if actor is owner:
            roll_state["base_power"] += 1

            if self.brand_coin_power_bonus > 0:
                for c in roll_state["coins"]:
                    c.value += self.brand_coin_power_bonus

            if self.dark_wings_active:
                breath = owner.get_status_stacks("呼吸")
                b_bonus = floor_div(breath, 3)
                if b_bonus > 0:
                    roll_state["base_power"] += b_bonus
                for c in roll_state["coins"]:
                    c.unbreakable = True

            return

        opp = roll_state.get("clash_opponent")
        if opp is owner and actor.team != owner.team:
            if self.savior_active:
                for c in roll_state["coins"]:
                    c.value = max(0, c.value - 1) if c.value >= 0 else (c.value - 1)

            opp_act = None
            for sel in ctx.engine.current_turn_selections:
                if sel.actor is owner and not sel.cancelled:
                    opp_act = sel
                    break
            if isinstance(getattr(opp_act, "skill", None), GriffithSkill3) or action.extra.get("vs_griffith_s3"):
                roll_state["base_power"] -= 2

            if id(actor) in self.clashed_targets_two_turns:
                roll_state["base_power"] -= 2

    def _on_after_roll(self, ctx: EventContext) -> None:
        engine = ctx.engine
        actor: Character = ctx.data["actor"]
        roll_state: Dict[str, Any] = ctx.data["roll_state"]
        action: Action = roll_state["action"]
        owner = self.owner
        if not owner or not owner.alive:
            return

        if "_pre_rolled_value" in action.extra:
            roll_state["total"] = action.extra.pop("_pre_rolled_value")
            return

        if actor.team != owner.team and not action.extra.get("duel_recruit"):
            cur_max = self.last_turn_max_roll.get(id(actor), 0)
            if roll_state["total"] > cur_max:
                self.last_turn_max_roll[id(actor)] = floor_val(roll_state["total"])

        if action.extra.get("ignore_power_modifiers"):
            return

        if actor is owner:
            if (
                owner.get_status_stacks("呼吸") >= 10
                and roll_state.get("coin_results")
                and not action.extra.get("breath10_rerolled")
                and not isinstance(action.skill, (GriffithDodgeSkill, GriffithGuardSkill))
            ):
                action.extra["breath10_rerolled"] = True
                last_coin, _, _ = roll_state["coin_results"][-1]
                triggered = engine.rng.random() < last_coin.probability
                val = floor_val(last_coin.value) if triggered else 0
                roll_state["total"] = floor_val(roll_state["total"] + val)
                face = f"正面({val:+d})" if triggered else "反面(+0)"
                engine.log(
                    f"    [呼吸≥10重投] {owner.name} 末枚硬币重投 -> {face} (当前:{roll_state['total']})"
                )

            dreams = owner.get_status_stacks("梦想")
            if dreams > 0 and not isinstance(action.skill, (GriffithDodgeSkill, GriffithGuardSkill)):
                before_tot = roll_state["total"]
                roll_state["total"] = floor_mul(before_tot, 10 + 2 * dreams, 10)
                if roll_state["total"] != before_tot:
                    engine.log(
                        f"  [梦想] {owner.name} ({dreams}层) 最终威力 ×{1 + 0.2 * dreams:.1f}: {before_tot} -> {roll_state['total']}"
                    )
            return

        if self.dark_wings_active and actor.team != owner.team:
            targeting_g = (
                roll_state.get("clash_opponent") is owner
                or owner in action.targets
            )
            if targeting_g:
                eff_g = _get_effective_grudge(actor)
                if eff_g < MAX_GRUDGE:
                    before_tot = roll_state["total"]
                    roll_state["total"] = floor_mul(before_tot, eff_g, MAX_GRUDGE)
                    engine.log(
                        f"  [怨念削弱] {actor.name} 有效怨念 {eff_g}/500，威力降至 {floor_div(eff_g, 5)}%: {before_tot} -> {roll_state['total']}"
                    )

    # ------------------------------------------------------------------
    # 拼点全流程接管
    # ------------------------------------------------------------------
    def _on_clash_start_intercept(self, ctx: EventContext) -> None:
        owner = self.owner
        if not owner or not owner.alive:
            return
        act1: Action = ctx.data["action1"]
        act2: Action = ctx.data["action2"]
        if owner not in (act1.actor, act2.actor):
            return
        if not act1.actor.alive or not act2.actor.alive:
            return

        engine = ctx.engine
        ctx.cancelled = True

        opp_act = act2 if act1.actor is owner else act1
        g_act = act1 if act1.actor is owner else act2
        if opp_act.actor is not owner:
            self.clashed_targets_this_turn.add(id(opp_act.actor))

        if self.in_hallucination:
            engine.log(f"  [幻觉] {owner.name} 处于幻觉中，取消本次拼点！")
            act1.cancelled = True
            act2.cancelled = True
            return

        self._transform_action_to_at_all_costs(engine, g_act)

        if self.dark_wings_active and opp_act.actor.team != owner.team:
            eff_grudge = _get_effective_grudge(opp_act.actor)
            if eff_grudge <= 0:
                engine.log(
                    f"  [黑暗之翼] {opp_act.actor.name} 无【怨念】与【斩龙剑】，无法正常拼点摧毁 {owner.name} 技能！"
                )
                g_roll = engine.roll_skill(g_act)
                engine._execute_skill_hits(g_act, g_roll)
                if opp_act.actor.alive and owner.alive and not engine.check_victory():
                    self._force_roll_guard_clash(engine, opp_act)
                    opp_act.cancelled = True
                return

        if isinstance(g_act.skill, GriffithSkill3):
            opp_act.extra["vs_griffith_s3"] = True

        tie_count = 0
        winner_act: Optional[Action] = None
        loser_act: Optional[Action] = None
        win_roll = 0
        lose_roll = 0

        while True:
            r1 = engine.roll_skill(act1, clash_opponent=act2.actor)
            r2 = engine.roll_skill(act2, clash_opponent=act1.actor)
            clash_ctx = engine.events.emit(
                EventType.CLASH_ROLL, engine, action1=act1, action2=act2, roll1=r1, roll2=r2
            )
            r1 = floor_val(clash_ctx.data["roll1"])
            r2 = floor_val(clash_ctx.data["roll2"])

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
                engine.events.emit(
                    EventType.CLASH_TIE, engine, action1=act1, action2=act2, roll=r1, tie_count=tie_count
                )
                if tie_count >= engine.max_clash_ties:
                    engine.log(
                        f"  [平局取消] 连续 {engine.max_clash_ties} 次平局（点数 {r1}），直接取消双方技能！"
                    )
                    act1.cancelled = True
                    act2.cancelled = True
                    engine.events.emit(EventType.CLASH_CANCEL_99, engine, action1=act1, action2=act2)
                    return

        assert winner_act is not None and loser_act is not None
        assert winner_act.skill is not None and loser_act.skill is not None

        loser_act.skill.on_clash_lose(engine, loser_act, winner_act, lose_roll)
        winner_act.skill.on_clash_win(engine, winner_act, loser_act, win_roll)

        if loser_act.actor is owner:
            dodged = False
            guard_blocked = False

            if isinstance(loser_act.skill, GriffithSkill1):
                diff = max(0, win_roll - lose_roll)
                breath = owner.get_status_stacks("呼吸")
                if diff > 0 and breath >= diff:
                    engine.consume_status(owner, "呼吸", diff)
                    engine.log(
                        f"  [银翼突刺·转闪避] {owner.name} 拼输相差 {diff} 点，消耗 {diff} 层【呼吸】转为【闪避】！"
                    )
                    dodged, _ = self._force_roll_dodge(engine, win_roll, diff_bonus=diff)
                elif diff == 0:
                    dodged, _ = self._force_roll_dodge(engine, win_roll, diff_bonus=0)
                else:
                    engine.log(
                        f"  [呼吸不足] {owner.name} 当前呼吸 {breath} < 相差威力 {diff}，无法转为闪避！"
                    )

            if self.dark_wings_active and not dodged:
                guard_blocked, _, _ = self._force_roll_guard_clash(engine, winner_act)

            if self.dark_wings_active:
                loser_act.extra["force_unbreakable"] = True
            unbreakable_act = engine._build_unbreakable_action(winner_act, loser_act, from_aoe=False)
            destroyed = unbreakable_act is None

            if destroyed:
                loser_act.cancelled = True
                engine.log(
                    f"  [拼点结果] {winner_act.actor.name}({win_roll}) 胜出！ {owner.name}({lose_roll}) 技能被摧毁"
                )
            else:
                assert unbreakable_act is not None and unbreakable_act.skill is not None
                loser_act.extra["action_resolved"] = True
                engine.log(
                    f"  [拼点结果] {winner_act.actor.name}({win_roll}) 胜出！ {owner.name}({lose_roll}) 触发【不可摧毁】，保留为 [{unbreakable_act.skill.format_formula()}]"
                )

            engine.events.emit(
                EventType.CLASH_LOSE,
                engine,
                winner_action=winner_act,
                loser_action=loser_act,
                roll=lose_roll,
                destroyed=destroyed,
                unbreakable_action=unbreakable_act,
            )
            engine.events.emit(
                EventType.CLASH_WIN,
                engine,
                winner_action=winner_act,
                loser_action=loser_act,
                roll=win_roll,
            )

            if not dodged and not guard_blocked:
                engine._execute_skill_hits(winner_act, win_roll)
            else:
                winner_act.extra["action_resolved"] = True

            if unbreakable_act is not None and unbreakable_act.actor.alive and not engine.check_victory():
                engine._resolve_unbreakable_attack(unbreakable_act)
            return

        unbreakable_act = engine._build_unbreakable_action(winner_act, loser_act, from_aoe=False)
        destroyed = unbreakable_act is None
        if destroyed:
            loser_act.cancelled = True
            engine.log(
                f"  [拼点结果] {winner_act.actor.name}({win_roll}) 胜出！ {loser_act.actor.name}({lose_roll}) 技能被摧毁"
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
            assert unbreakable_act is not None and unbreakable_act.skill is not None
            loser_act.extra["action_resolved"] = True
            engine.log(
                f"  [拼点结果] {winner_act.actor.name}({win_roll}) 胜出！ {loser_act.actor.name}({lose_roll}) 触发【不可摧毁】，保留为 [{unbreakable_act.skill.format_formula()}]"
            )
            engine.events.emit(
                EventType.CLASH_LOSE,
                engine,
                winner_action=winner_act,
                loser_action=loser_act,
                roll=lose_roll,
                destroyed=False,
                unbreakable_action=unbreakable_act,
            )

        engine.events.emit(
            EventType.CLASH_WIN,
            engine,
            winner_action=winner_act,
            loser_action=loser_act,
            roll=win_roll,
        )

        engine._execute_skill_hits(winner_act, win_roll)

        if unbreakable_act is not None and unbreakable_act.actor.alive and not engine.check_victory():
            engine._resolve_unbreakable_attack(unbreakable_act)

    # ------------------------------------------------------------------
    # 拼点胜负后续
    # ------------------------------------------------------------------
    def _on_clash_win(self, ctx: EventContext) -> None:
        engine = ctx.engine
        owner = self.owner
        if not owner or not owner.alive:
            return
        win_act: Action = ctx.data["winner_action"]
        lose_act: Action = ctx.data["loser_action"]
        winner = win_act.actor
        loser = lose_act.actor

        if winner is owner:
            self.streak_broken = False
            self.turns_without_win = 0
            self.win_streak += 1
            if self.win_streak in (2, 5):
                engine.log(f"  [渐入佳境] {owner.name} 连胜 {self.win_streak} 次，渐入佳境进阶！")

            if not self.in_hallucination and not self.dark_wings_active:
                engine.apply_status(owner, EagleTeamStatus(stacks=1), source=owner)

            if lose_act.skill:
                skey = lose_act.skill.skill_id or lose_act.skill.name
                b_key = (id(loser), skey)
                if b_key in self.bagged_skills:
                    self._advance_bagged_win(engine, b_key, loser)

            if loser.get_status_stacks("队友") > 0 and not self.in_hallucination and not self.dark_wings_active:
                self.teammate_clash_rounds.add(engine.round_num)
                if len(self.teammate_clash_rounds) >= 5:
                    self._trigger_ugly_past(engine, reason="与【队友】拼点累计达 5 轮")
                elif win_act.skill and not win_act.extra.get("free_sword_extra"):
                    extra_sk = win_act.skill.clone()
                    new_tgt = self._pick_reselect_target(engine, extra_sk)
                    if new_tgt is not None and new_tgt.alive:
                        engine.log(
                            f"  [自由之剑] {owner.name} 拼胜【队友】{loser.name}，追加使用【{extra_sk.name}】攻击 {new_tgt.name}！"
                        )
                        engine.enqueue_action(
                            Action(
                                actor=owner,
                                skill=extra_sk,
                                targets=[new_tgt],
                                consume_from_hand=False,
                                is_pursuit=True,
                                clashable=False,
                                extra={"free_sword_extra": True},
                            ),
                            front=True,
                        )
                        if loser.alive and new_tgt is not loser:
                            tm_sk = self._get_char_turn_skill(engine, loser)
                            if tm_sk is not None:
                                engine.log(
                                    f"  [自由之剑] 【队友】{loser.name} 同步使用额外【{tm_sk.name}】与目标 {new_tgt.name} 拼点！"
                                )
                                tm_act = Action(
                                    actor=loser,
                                    skill=tm_sk.clone(),
                                    targets=[new_tgt],
                                    consume_from_hand=False,
                                    clashable=True,
                                    extra={"free_sword_extra": True},
                                )
                                tgt_sk = self._pick_enemy_best_skill(new_tgt)
                                if tgt_sk is not None:
                                    tgt_act = Action(
                                        actor=new_tgt,
                                        skill=tgt_sk.clone(),
                                        targets=[loser],
                                        consume_from_hand=False,
                                        clashable=True,
                                    )
                                    engine._resolve_clash(tm_act, tgt_act)
                                else:
                                    engine.enqueue_action(tm_act, front=True)
            return

        if winner.get_status_stacks("队友") > 0 and lose_act.skill:
            skey = lose_act.skill.skill_id or lose_act.skill.name
            b_key = (id(loser), skey)
            if b_key in self.bagged_skills:
                self._advance_bagged_win(engine, b_key, loser)

        if loser is owner and winner.team != owner.team:
            if self.win_streak > 0:
                self.streak_broken = True
                self.turns_without_win = 0

            if win_act.skill:
                skey = win_act.skill.skill_id or win_act.skill.name
                w_key = (id(winner), skey)
                cnt = self.ambition_clash_wins_vs_g.get(w_key, 0) + 1
                self.ambition_clash_wins_vs_g[w_key] = cnt
                if cnt >= 5 and w_key not in self.bagged_skills:
                    self._mark_bagged_prey(engine, winner, win_act, roll=ctx.data["roll"])

            if winner.get_status_stacks("队友") > 0 and not self.in_hallucination and not self.dark_wings_active:
                self.teammate_clash_rounds.add(engine.round_num)
                self._trigger_ugly_past(engine, reason=f"与【队友】{winner.name} 拼点失败")

    def _on_clash_lose(self, ctx: EventContext) -> None:
        pass

    def _on_clash_cancel(self, ctx: EventContext) -> None:
        owner = self.owner
        if not owner:
            return
        act1: Action = ctx.data["action1"]
        act2: Action = ctx.data["action2"]
        if owner in (act1.actor, act2.actor) and self.win_streak > 0:
            self.streak_broken = True
            self.turns_without_win = 0

    def _get_char_turn_skill(self, engine: "CombatEngine", char: Character) -> Optional[Skill]:
        for act in reversed(engine.current_turn_selections):
            if act.actor is char and act.skill is not None:
                return act.skill
        return self._pick_enemy_best_skill(char)

    def _mark_bagged_prey(
        self, engine: "CombatEngine", enemy: Character, enemy_act: Action, roll: Optional[int] = None
    ) -> None:
        assert enemy_act.skill is not None
        sk = enemy_act.skill
        skey = sk.skill_id or sk.name
        b_key = (id(enemy), skey)
        if b_key in self.bagged_skills:
            return
        cloned = sk.clone()
        snap = {
            "base_power": cloned.base_power,
            "coins": [c.clone() for c in cloned.coins],
        }
        self.bagged_skills[b_key] = {"skill": cloned, "enemy": enemy, "snapshot": snap}
        self.bagged_win_progress[b_key] = 0
        engine.apply_status(enemy, BaggedPreyStatus(stacks=1), source=self.owner)
        engine.log(
            f"  [★ 企图获得一切的野心 ★] {enemy.name} 的【{sk.name}】被标记为【囊中之物】，并储存其数值与效果！"
        )

    def _advance_bagged_win(
        self, engine: "CombatEngine", b_key: Tuple[int, str], enemy: Character
    ) -> None:
        cur = self.bagged_win_progress.get(b_key, 0) + 1
        self.bagged_win_progress[b_key] = cur
        info = self.bagged_skills[b_key]
        sk_name = info["skill"].name
        engine.log(f"  [囊中之物进度] 击败带有囊中之物的【{sk_name}】 ({cur}/3)")
        if cur >= 3:
            self.bagged_skills.pop(b_key, None)
            self.bagged_win_progress.pop(b_key, None)
            self.blank_next_use[b_key] = True
            if enemy.alive and enemy.get_status_stacks("囊中之物") > 0:
                engine.set_status_stacks(enemy, "囊中之物", enemy.get_status_stacks("囊中之物") - 1)
            self.pending_stolen_casts.append((info["skill"].clone(), enemy, info["snapshot"]))
            engine.log(
                f"  [★ 囊中之物夺取成功 ★] 格里菲斯将在下回合复刻使用【{sk_name}】，"
                f"且 {enemy.name} 下次使用该技能时将变为 0+0 无机制技能！"
            )

    # ------------------------------------------------------------------
    # 单方面攻击 / 追击 / 反击拦截
    # ------------------------------------------------------------------
    def _on_unopposed_start(self, ctx: EventContext) -> None:
        engine = ctx.engine
        owner = self.owner
        act: Action = ctx.data["action"]
        if not owner or not owner.alive or act.skill is None:
            return

        if act.actor is owner:
            self._transform_action_to_at_all_costs(engine, act)
            return

        if act.actor.team != owner.team and not act.extra.get("_assisted_intercept"):
            for tgt in list(act.targets):
                if tgt.get_status_stacks("队友") > 0 and tgt.custom_state.get("griffith_guard_assist") and tgt.alive:
                    act.extra["_assisted_intercept"] = True
                    self._trigger_guard_assist(engine, tgt, act)
                    if act.cancelled:
                        return

        if owner not in act.targets:
            return

        if self.in_hallucination:
            act.cancelled = True
            act.extra["_griffith_negated"] = True
            engine.log(f"  [幻觉] {owner.name} 不可被指定，取消 {act.actor.name} 的进攻！")
            return

        is_extra_atk = bool(act.is_pursuit or act.is_unbreakable_attack or act.extra.get("is_counter"))
        if is_extra_atk and not act.extra.get("_teammate_intercepted") and not self.in_hallucination and not self.dark_wings_active:
            teammates = self._get_marked_teammates(engine)
            for tm in teammates:
                if tm is not act.actor and tm.alive:
                    act.extra["_teammate_intercepted"] = True
                    engine.log(
                        f"  [自由之剑·替挡] 【队友】{tm.name} 替 {owner.name} 拦截了 {act.actor.name} 的额外攻击！"
                    )
                    self._trigger_guard_assist(engine, tm, act, redirect_to=tm)
                    return

        if self.used_dodge_this_turn:
            incoming_roll = engine.roll_skill(act)
            dodged, _ = self._force_roll_dodge(engine, incoming_roll, diff_bonus=0)
            if dodged:
                act.cancelled = True
                act.extra["_griffith_negated"] = True
                return
            act.extra["_pre_rolled_value"] = incoming_roll

        if self.dark_wings_active:
            blocked, _, _ = self._force_roll_guard_clash(engine, act)
            if blocked:
                act.cancelled = True
                act.extra["_griffith_negated"] = True

    def _on_aoe_start(self, ctx: EventContext) -> None:
        owner = self.owner
        act: Action = ctx.data["action"]
        if not owner or not owner.alive:
            return
        if act.actor is owner:
            self._transform_action_to_at_all_costs(ctx.engine, act)
            return
        if self.in_hallucination and act.actor.team != owner.team:
            if owner in act.targets:
                act.targets.remove(owner)

    def _trigger_guard_assist(
        self,
        engine: "CombatEngine",
        protector: Character,
        incoming_act: Action,
        redirect_to: Optional[Character] = None,
    ) -> None:
        if incoming_act.skill is None:
            return
        guard_act = Action(
            actor=protector,
            skill=GriffithGuardSkill(),
            targets=[incoming_act.actor],
            consume_from_hand=False,
            clashable=True,
            extra={"ignore_power_modifiers": True},
        )
        opp_clone = Action(
            actor=incoming_act.actor,
            skill=incoming_act.skill.clone(),
            targets=[protector],
            consume_from_hand=False,
            clashable=True,
            extra={"ignore_power_modifiers": True},
        )
        g_r = engine.roll_skill(guard_act, clash_opponent=incoming_act.actor)
        o_r = engine.roll_skill(opp_clone, clash_opponent=protector)
        engine.log(f"  [援护拦截] {protector.name}(8+8)={g_r} VS {incoming_act.actor.name}={o_r}")
        if g_r >= o_r:
            incoming_act.cancelled = True
            incoming_act.extra["_griffith_negated"] = True
            engine.log(f"  [援护成功] {protector.name} 成功拦截该次攻击！")
        elif redirect_to is not None:
            incoming_act.targets = [redirect_to]
            engine.log(f"  [援护承伤] 拦截未敌过，由 {redirect_to.name} 承受该次攻击！")

    # ------------------------------------------------------------------
    # 伤害计算 / 免伤 / 怨念 / 2技能抑制破裂 / 囊中之物200伤
    # ------------------------------------------------------------------
    def _on_calc_damage(self, ctx: EventContext) -> None:
        dmg_ctx: DamageContext = ctx.data["damage_context"]
        owner = self.owner
        if not owner or not owner.alive:
            return

        if dmg_ctx.is_dot or dmg_ctx.is_bonus_damage or dmg_ctx.source_type.startswith("dot_"):
            return

        if dmg_ctx.attacker is owner and dmg_ctx.damage > 0:
            if not self.in_hallucination and not self.dark_wings_active:
                hawk = owner.get_status_stacks("鹰之团")
                if hawk >= 5:
                    pct = 100 + (hawk // 5) * 10
                    dmg_ctx.mul_percent(pct)

            if dmg_ctx.target.get_status_stacks("障碍") > 0:
                dmg_ctx.mul_percent(150)
                ctx.engine.log(f"  [障碍] {dmg_ctx.target.name} 受到格里菲斯伤害 ×1.5 -> {dmg_ctx.damage}")

            dreams = owner.get_status_stacks("梦想")
            if dreams > 0:
                dmg_ctx.mul_ratio(10 + 2 * dreams, 10)

        if (
            dmg_ctx.target is owner
            and self.dark_wings_active
            and dmg_ctx.attacker is not None
            and dmg_ctx.attacker.team != owner.team
        ):
            eff_g = _get_effective_grudge(dmg_ctx.attacker)
            if eff_g <= 0:
                dmg_ctx.damage = 0
                dmg_ctx.cancelled = True
                return
            if eff_g < MAX_GRUDGE:
                dmg_ctx.mul_ratio(eff_g, MAX_GRUDGE)

    def _on_before_take_damage(self, ctx: EventContext) -> None:
        dmg_ctx: DamageContext = ctx.data["damage_context"]
        owner = self.owner
        if not owner:
            return

        action: Optional[Action] = ctx.data.get("action")
        if action and (action.extra.get("no_hp_damage") or action.extra.get("_griffith_negated")):
            dmg_ctx.cancelled = True
            return

        if (
            dmg_ctx.attacker is owner
            and isinstance(dmg_ctx.skill, GriffithSkill2)
            and dmg_ctx.target.get_status_stacks("破裂") > 0
        ):
            self._suppress_rupture_trigger = True

        if dmg_ctx.target is not owner:
            return

        if self.in_hallucination:
            dmg_ctx.cancelled = True
            return

        if self.dark_wings_active:
            if dmg_ctx.attacker is None:
                dmg_ctx.cancelled = True
                return
            if dmg_ctx.attacker.team != owner.team and _get_effective_grudge(dmg_ctx.attacker) <= 0:
                dmg_ctx.damage = 0
                dmg_ctx.cancelled = True
                ctx.engine.log(f"  [黑暗之翼] {dmg_ctx.attacker.name} 无怨念与斩龙剑，无法对 {owner.name} 造成伤害！")

    def _on_after_take_damage_early(self, ctx: EventContext) -> None:
        dmg_ctx: DamageContext = ctx.data["damage_context"]
        if self._suppress_rupture_trigger:
            self._suppress_rupture_trigger = False
            if dmg_ctx.target.alive and dmg_ctx.target.get_status_stacks("破裂") > 0:
                ctx.engine.set_status_stacks(dmg_ctx.target, "破裂", 0)

    def _on_after_take_damage(self, ctx: EventContext) -> None:
        engine = ctx.engine
        dmg_ctx: DamageContext = ctx.data["damage_context"]
        actual_loss: int = ctx.data["actual_loss"]
        owner = self.owner
        if not owner:
            return

        if (
            dmg_ctx.attacker is owner
            and dmg_ctx.target is not owner
            and dmg_ctx.trigger_on_hit_statuses
            and self.dark_wings_active
            and dmg_ctx.target.alive
            and not isinstance(dmg_ctx.skill, GriffithSkill2)
        ):
            breath = owner.get_status_stacks("呼吸")
            if breath > 0:
                engine.apply_status(dmg_ctx.target, "破裂", breath, source=owner)

        if (
            self.apostle is not None
            and dmg_ctx.target is self.apostle
            and dmg_ctx.skill is not None
            and actual_loss > 0
        ):
            self.apostle.hits_taken_this_turn += 1
            engine.log(f"  [使徒受击] {self.apostle.name} 受击，下回合技能点数将 -20！")

        if dmg_ctx.target is owner and actual_loss > 0:
            if dmg_ctx.attacker and dmg_ctx.attacker.team != owner.team:
                if dmg_ctx.attacker not in self.damaged_by_this_turn:
                    self.damaged_by_this_turn.append(dmg_ctx.attacker)

                if actual_loss >= 200 and dmg_ctx.skill is not None:
                    skey = dmg_ctx.skill.skill_id or dmg_ctx.skill.name
                    b_key = (id(dmg_ctx.attacker), skey)
                    if b_key not in self.bagged_skills:
                        act = ctx.data.get("action")
                        if act is not None:
                            self._mark_bagged_prey(engine, dmg_ctx.attacker, act)

            if (
                not self.ugly_past_triggered
                and not self.eclipse_active
                and not self.eclipse_completed
                and owner.hp < floor_mul(owner.max_hp, 5, 100)
            ):
                self._trigger_ugly_past(engine, reason="生命低于 5%")

    # ------------------------------------------------------------------
    # 状态应用与移除钩子
    # ------------------------------------------------------------------
    def _on_status_apply(self, ctx: EventContext) -> None:
        owner = self.owner
        if not owner:
            return
        target: Character = ctx.data["target"]
        status_name: str = ctx.data["status_name"]
        status_obj: Optional[StatusEffect] = ctx.data.get("status_obj")
        extra = ctx.data.get("extra")
        extra_cat = extra.get("category") if extra else None

        is_debuff = (
            (status_obj.is_debuff if status_obj is not None else False)
            or (STATUS_CATEGORIES.get(status_name) == "debuff")
            or (extra_cat == "debuff")
        )

        if self.apostle is not None and target is self.apostle and is_debuff:
            ctx.cancelled = True
            return

        if status_name == "恐惧与绝望" and target.get_status_stacks("斩龙剑") > 0:
            ctx.cancelled = True
            return

        if target is owner and status_name == "呼吸":
            if status_obj is None and owner.get_status("呼吸") is None:
                ctx.data["status_obj"] = GriffithBreathStatus(stacks=ctx.data["stacks"])
            if self.get_momentum_tier() >= 2:
                ctx.data["stacks"] = floor_mul(ctx.data["stacks"], 15, 10)

        if (
            self.apostle is not None
            and self.apostle.alive
            and is_debuff
            and status_name != "怨念"
            and target is not self.apostle
        ):
            stacks = max(0, floor_val(ctx.data["stacks"]))
            if stacks > 0:
                old_hp = self.apostle.hp
                mult_hp = floor_mul(old_hp, 100 + stacks, 100)
                new_hp = min(self.apostle.max_hp, max(old_hp + 10, mult_hp))
                if new_hp > old_hp:
                    self.apostle.hp = new_hp
                    ctx.engine.log(
                        f"  [使徒吸收] 负面【{status_name}】({stacks}层) 施加，{self.apostle.name} 血量提升: {old_hp} -> {new_hp}"
                    )

    def _on_status_remove(self, ctx: EventContext) -> None:
        owner = self.owner
        target: Character = ctx.data["target"]
        st: StatusEffect = ctx.data["status"]
        if target is not owner:
            return
        if st.name == "黑暗之翼" and self.dark_wings_active:
            owner.statuses["黑暗之翼"] = st

    # ------------------------------------------------------------------
    # 锁血（真红之贝黑莱特 / 终极技能前免死 / 使徒不死）与确认死亡处理
    # ------------------------------------------------------------------
    def _on_character_death(self, ctx: EventContext) -> None:
        engine = ctx.engine
        char: Character = ctx.data["character"]
        dmg_ctx: Optional[DamageContext] = ctx.data.get("damage_context")
        owner = self.owner
        if not owner:
            return

        if self.apostle is not None and char is self.apostle and char.hp <= 0:
            self.apostle.hp = 1
            ctx.cancelled = True
            engine.log(f"  [使徒不灭] {self.apostle.name} 不会死亡，锁血至 1 HP！")
            return

        if char is owner and char.hp <= 0:
            if dmg_ctx and dmg_ctx.extra.get("ignore_death_immunity"):
                return
            if self.behelit_enabled and not self.eclipse_active and not self.eclipse_completed:
                owner.hp = 1
                ctx.cancelled = True
                engine.log(f"  [真红之贝黑莱特] 蚀之刻到来前命运庇护，{owner.name} 锁血至 1 HP！")
                if not self.ugly_past_triggered:
                    self._trigger_ugly_past(engine, reason="触发濒死锁血")
                return
            if self.final_skill_immortal and not self.final_skill_used:
                owner.hp = 1
                ctx.cancelled = True
                engine.log(
                    f"  [我不惜一切代价都要到达那里] 未施放出终极技能前，{owner.name} 不会死亡（锁血 1 HP）！"
                )
                return

    def _on_death_confirmed(self, ctx: EventContext) -> None:
        engine = ctx.engine
        char: Character = ctx.data["character"]
        owner = self.owner
        if not owner or ctx.cancelled or char.hp > 0:
            return

        if char is owner:
            if self.apostle is not None and self.apostle.alive:
                self.apostle.hp = 0
                self.apostle.alive = False
                engine.log(f"  [使徒消散] {owner.name} 阵亡，【使徒】随之退场！")
            return

        if char is not owner and char.get_status_stacks("祭品烙印") > 0:
            self.dead_brand_count += 1
            add_bonus = self.dead_brand_count
            self.brand_coin_power_bonus += add_bonus
            engine.log(
                f"  [祭品烙印·献祭] 持有祭品烙印的 {char.name} 阵亡！{owner.name} 每回合硬币威力 +{add_bonus}（当前总 +{self.brand_coin_power_bonus}）！"
            )

        if char.team != owner.team and char.get_status_stacks("斩龙剑") > 0:
            self._check_final_skill_unlock(engine)


# ==============================================================================
# 角色卡入口工厂函数
# ==============================================================================

def create_character(team: str = "P1", **kwargs: Any) -> Character:
    char = Character(
        char_id=f"griffith_{team}",
        name="格里菲斯",
        team=team,
        max_hp=GRIFFITH_MAX_HP,
        passives=[GriffithCorePassive()],
        custom_state={
            "portrait": "griffith.png",
        },
        extra_skills=[
            GriffithDodgeSkill(),
            GriffithGuardSkill(),
            DreamRemnantSkill(),
            OnlyYouForgotDreamSkill(),
            AtAllCostsSkill(),
        ],
    )
    char.set_standard_skills(
        GriffithSkill1(),
        GriffithSkill2(),
        GriffithSkill3(),
    )
    return char
