import re
import traceback
from pathlib import Path
from typing import Dict, List, Tuple

from engine import (
    Action,
    Character,
    CombatEngine,
    InteractiveRollHandler,
    load_character_from_file,
    load_characters_from_dir,
)


def parse_battle_size(raw: str) -> Tuple[int, int, int]:
    s = raw.strip()
    if s.isdigit():
        n = int(s)
        if n > 0:
            return n, n, 0
    m3 = re.fullmatch(r"(\d+)\s*[vVxX×:\s]\s*(\d+)\s*[vVxX×:\s]\s*(\d+)", s)
    if m3:
        n1, n2, n3 = int(m3.group(1)), int(m3.group(2)), int(m3.group(3))
        if n1 >= 0 and n2 >= 0 and n3 >= 0 and (n1 + n2 + n3) >= 2:
            return n1, n2, n3
    m2 = re.fullmatch(r"(\d+)\s*[vVxX×:\s]\s*(\d+)", s)
    if m2:
        n1, n2 = int(m2.group(1)), int(m2.group(2))
        if n1 >= 0 and n2 >= 0 and (n1 + n2) >= 1:
            return n1, n2, -1  # -1 表示待询问额外中立单位数量
    raise ValueError("格式无效，请输入正整数（如 1、3）或人数（如 2v3、1v1v1、0v0v2）")


def prompt_battle_size() -> Tuple[int, int, int]:
    while True:
        raw = input(
            "请输入几人作战（如 1 表示 1v1，2v3 表示 P1 2人 vs P2 3人，1v1v1 表示含1名中立单位）: "
        )
        try:
            n1, n2, n_neutral = parse_battle_size(raw)
            if n_neutral == -1:
                extra = input("请输入额外入场的中立单位数量 (直接回车默认 0): ").strip()
                n_neutral = int(extra) if extra.isdigit() else 0
            if (n1 + n2 + n_neutral) < 2:
                print("  [错误] 至少需要 2 名单位才能开战！")
                continue
            neutral_desc = f" vs 中立({n_neutral}人)" if n_neutral > 0 else ""
            print(f"已确认作战规模：P1({n1}人) VS P2({n2}人){neutral_desc}\n")
            return n1, n2, n_neutral
        except ValueError as e:
            print(f"  [错误] {e}")


def prompt_roster(n1: int, n2: int, n_neutral: int, char_dir: Path) -> List[Character]:
    available = load_characters_from_dir(char_dir)
    print(f"当前目录 ({char_dir.name}/) 扫描到的角色卡文件:")
    if available:
        for path, _ in available:
            print(f"  - {path.name}")
    else:
        print("  （暂无文件，你也可以直接输入其他路径的 .py 文件）")
    print()

    roster: List[Character] = []
    name_counts: Dict[str, int] = {}

    def _input_team(team: str, count: int, is_neutral: bool = False) -> None:
        label = "中立" if is_neutral else team
        for idx in range(1, count + 1):
            while True:
                fname = input(f"请输入 {label} 第 {idx} 位入场角色卡文件名: ").strip()
                if not fname:
                    continue
                try:
                    load_kwargs = {"is_neutral": True} if is_neutral else {}
                    char = load_character_from_file(
                        fname, team=team, search_dir=char_dir, **load_kwargs
                    )
                    char.char_id = f"{char.char_id}_{label}_{idx}"
                    base_name = char.name
                    name_counts[base_name] = name_counts.get(base_name, 0) + 1
                    roster.append(char)
                    tag = "中立" if char.is_neutral else char.team
                    ctrl_info = " [不可操控]" if getattr(char, "is_uncontrollable", False) else ""
                    print(f"  -> 已入场: [{tag}]{ctrl_info} {char.name} (HP: {char.hp}/{char.max_hp})")
                    break
                except Exception as e:
                    print(f"  [加载失败] {e}")
                    traceback.print_exc(limit=1)

    _input_team("P1", n1, is_neutral=False)
    _input_team("P2", n2, is_neutral=False)
    if n_neutral > 0:
        _input_team("中立", n_neutral, is_neutral=True)

    seen_counter: Dict[str, int] = {}
    for c in roster:
        if name_counts[c.name] > 1:
            seen_counter[c.name] = seen_counter.get(c.name, 0) + 1
            tag = "中立" if c.is_neutral else c.team
            c.name = f"{c.name}#{seen_counter[c.name]}({tag})"

    return roster


def cli_manual_selector(
    engine: CombatEngine,
    char: Character,
    slot_idx: int,
    previous_selections: List[Action],
) -> Action:
    """文本交互选技：支持多行动槽独立技能库、中立单位、选择攻击队友、速度拦截与多槽位二选一拼点"""
    usable = [
        sk
        for sk in char.get_usable_skills(engine, slot_idx=slot_idx)
        if sk.is_aoe or sk.clash_aoe or engine.get_selectable_targets(char, sk, for_ai=False)
    ]

    team_tag = "中立" if char.is_neutral else char.team
    slot_label = f"槽位 {slot_idx + 1}/{max(1, char.action_slots)}"
    hand_desc = (
        "∞"
        if getattr(char, "infinite_skills", False)
        else str(len(char.get_slot_skills(slot_idx)))
    )
    print(
        f"\n>>> 轮到 [{team_tag}] {char.name} "
        f"(速度:{engine.get_speed(char)} | HP:{char.hp}/{char.max_hp} {engine.format_hp_percent(char)}) 选择技能 "
        f"({slot_label} | 本槽余牌:{hand_desc} | 自动投掷: {'开启' if engine.auto_roll else '关闭'}):"
    )
    if previous_selections:
        print("  [本回合已选情报]")
        for act in previous_selections:
            if act.skill:
                s_name = f"{act.skill.name}({act.skill.format_formula()})"
            elif act.extra.get("skipped") or getattr(act.actor, "is_uncontrollable", False):
                s_name = "不使用技能(待机)"
            else:
                s_name = "无技能(挨打)"

            tgts = ",".join(
                f"{t.name}[队友]"
                if engine.is_ally(act.actor, t, include_self=False)
                else (f"{t.name}[中立]" if t.is_neutral else t.name)
                for t in act.targets
            ) or "-"
            a_slot_idx = act.extra.get("_slot_idx", 0)
            a_slot = (
                f"[槽位{a_slot_idx + 1}]"
                if (act.actor.action_slots > 1 or a_slot_idx > 0)
                else ""
            )
            tag = ""
            if act.extra.get("intercepted_by"):
                tag = " [已被拦截]"
            elif act.extra.get("clash_reserved_by"):
                tag = " [已被锁定拼点]"
            actor_team = "中立" if act.actor.is_neutral else act.actor.team
            print(
                f"    - [{actor_team}] {act.actor.name}{a_slot}"
                f"(速度:{engine.get_speed(act.actor)} | {engine.format_hp_percent(act.actor)}): "
                f"{s_name} -> {tgts}{tag}"
            )

    if char.statuses:
        st_str = ", ".join(f"{k}:{v.stacks}" for k, v in char.statuses.items())
        print(f"  [自身状态] {st_str}")

    if not usable:
        if getattr(char, "allow_skip_action", False):
            print("  当前无可用技能，本回合该槽位不使用任何技能（待机）。")
            return Action.skip(char, reason="无可用技能")
        print("  当前无可用技能，本回合该槽位只能挨打。")
        return Action(actor=char, skill=None, targets=[], consume_from_hand=False)

    print("  [可用技能]")
    for idx, sk in enumerate(usable):
        print(f"    {idx}: {sk.name} [阶:{sk.tier}] ({sk.format_formula()})")

    can_skip = bool(getattr(char, "allow_skip_action", False))
    prompt_text = (
        "  请输入技能编号 (输入 s 跳过不使用技能，输入 a 可随时切换自动投掷): "
        if can_skip
        else "  请输入技能编号 (输入 a 可随时切换自动投掷): "
    )

    while True:
        raw = input(prompt_text).strip().lower()
        if raw in ("a", "auto", "t"):
            state = engine.toggle_auto_roll()
            print(f"  [系统] 自动投掷已{'开启' if state else '关闭'}！")
            continue
        if can_skip and raw in ("s", "skip", "pass"):
            return Action.skip(char)
        if raw.isdigit() and 0 <= int(raw) < len(usable):
            chosen_skill = usable[int(raw)]
            break
        print("  输入无效，请重新输入。")

    candidates = engine.get_selectable_targets(char, chosen_skill, for_ai=False)

    def _pick_single_target(prompt_title: str, pool: List[Character]) -> List[Character]:
        if not pool:
            return []
        if len(pool) == 1:
            return [pool[0]]
        print(f"  [{prompt_title}]")
        for idx, tgt in enumerate(pool):
            if tgt is char:
                side = "自身"
            elif tgt.is_neutral:
                side = "中立/敌方"
            elif engine.is_ally(char, tgt, include_self=False):
                side = "友方/队友"
            else:
                side = "敌方"
            st = ", ".join(f"{k}:{v.stacks}" for k, v in tgt.statuses.items())
            st_info = f" | 状态: {st}" if st else ""
            slot_info = f" | 槽位:{tgt.action_slots}" if tgt.action_slots > 1 else ""
            print(
                f"    {idx}: [{side}] {tgt.name} "
                f"(速度:{engine.get_speed(tgt)}{slot_info} | HP:{tgt.hp}/{tgt.max_hp} {engine.format_hp_percent(tgt)}{st_info})"
            )
        while True:
            traw = input("  请输入目标编号 (输入 a 可切换自动投掷): ").strip().lower()
            if traw in ("a", "auto", "t"):
                state = engine.toggle_auto_roll()
                print(f"  [系统] 自动投掷已{'开启' if state else '关闭'}！")
                continue
            if traw.isdigit() and 0 <= int(traw) < len(pool):
                return [pool[int(traw)]]
            print("  输入无效，请重新输入。")

    if chosen_skill.clash_aoe:
        hint = "无差别群攻（敌人+队友）" if chosen_skill.indiscriminate else "群攻（全体敌人）"
        print(f"  [提示] 该技能为拼点群攻，请选择 1 名目标进行拼点，胜出后将直接释放{hint}！")
        targets = _pick_single_target("选择拼点目标", candidates)
    elif chosen_skill.is_aoe:
        targets = list(candidates)
    elif chosen_skill.target_type == "self":
        targets = [char]
    else:
        targets = _pick_single_target("选择目标", candidates)

    act = Action(
        actor=char,
        skill=chosen_skill,
        targets=targets,
        consume_from_hand=not getattr(char, "infinite_skills", False),
    )

    if len(targets) == 1:
        tgt = targets[0]
        interceptables = engine.get_interceptable_actions(
            char, chosen_skill, tgt, previous_selections
        )
        if interceptables:
            print(
                f"  [速度压制] {char.name}(速度:{engine.get_speed(char)}) 比 "
                f"{tgt.name}(速度:{engine.get_speed(tgt)}) 更快，请选择攻击方式："
            )
            print(f"    0: 单方面攻击（不改变 {tgt.name} 的原攻击对象，直接发动单方面攻击）")
            for i, s_act in enumerate(interceptables, start=1):
                orig = ",".join(t.name for t in s_act.targets) or "-"
                s_slot_idx = s_act.extra.get("_slot_idx", 0)
                s_slot = (
                    f"[槽位{s_slot_idx + 1}]"
                    if (s_act.actor.action_slots > 1 or s_slot_idx > 0)
                    else ""
                )
                assert s_act.skill is not None
                print(
                    f"    {i}: 拦截拼点 -> 拦截 {s_slot}【{s_act.skill.name}({s_act.skill.format_formula()})】"
                    f"（原目标: {orig} -> 改为与你拼点）"
                )
            while True:
                iraw = input("  请输入编号 (输入 a 可切换自动投掷): ").strip().lower()
                if iraw in ("a", "auto", "t"):
                    state = engine.toggle_auto_roll()
                    print(f"  [系统] 自动投掷已{'开启' if state else '关闭'}！")
                    continue
                if iraw.isdigit() and 0 <= int(iraw) <= len(interceptables):
                    idx_pick = int(iraw)
                    chosen_intercept = None if idx_pick == 0 else interceptables[idx_pick - 1]
                    engine.configure_interception(act, chosen_intercept, interceptables)
                    break
                print("  输入无效，请重新输入。")
        else:
            clash_cands = engine.get_clashable_target_actions(
                char, chosen_skill, tgt, previous_selections
            )
            if len(clash_cands) >= 2:
                print(
                    f"  [多行动槽拼点] {tgt.name} 有多个可拼点行动槽，请选择与之拼点的槽位："
                )
                for i, c_act in enumerate(clash_cands, start=1):
                    orig = ",".join(t.name for t in c_act.targets) or "-"
                    c_slot = f"[槽位{c_act.extra.get('_slot_idx', 0) + 1}]"
                    assert c_act.skill is not None
                    print(
                        f"    {i}: 与 {c_slot}【{c_act.skill.name}({c_act.skill.format_formula()})】"
                        f"（目标: {orig}）拼点"
                    )
                while True:
                    craw = input("  请输入编号 (输入 a 可切换自动投掷): ").strip().lower()
                    if craw in ("a", "auto", "t"):
                        state = engine.toggle_auto_roll()
                        print(f"  [系统] 自动投掷已{'开启' if state else '关闭'}！")
                        continue
                    if craw.isdigit() and 1 <= int(craw) <= len(clash_cands):
                        engine.configure_clash_target(act, clash_cands[int(craw) - 1])
                        break
                    print("  输入无效，请重新输入。")

    return act


def main() -> None:
    print("=== 回合制拼点对战引擎 ===")
    char_dir = Path(__file__).parent / "characters"

    n1, n2, n_neutral = prompt_battle_size()
    roster = prompt_roster(n1, n2, n_neutral, char_dir)

    print("\n选择操控方式:")
    print("  1: 全员手动输入（可操控的 P1、P2 与中立单位由控制台手动选技，不可操控角色按固定逻辑行动）")
    print("  2: P1 手动，P2 与中立单位自动AI（不可操控角色按固定逻辑行动）")
    print("  3: 全员自动AI推演（不可操控角色按固定逻辑行动）")
    mode = input("请输入模式编号 (默认 1): ").strip() or "1"

    auto_choice = input("是否开启【自动投掷】？(y 开启 / n 关闭手动逐枚按空格揭晓，默认 n): ").strip().lower()
    initial_auto = auto_choice in ("y", "yes", "1", "是")
    print("提示：战斗中随时可按 [A]（投掷时）或输入 [a]（选技时）开启/关闭自动投掷；选目标时可直接选择 [友方/队友] 进行攻击！\n")

    roll_handler = InteractiveRollHandler(auto_delay=0.18)
    engine = CombatEngine(
        characters=roster,
        auto_roll=initial_auto,
        roll_handler=roll_handler,
    )

    if mode == "1":
        engine.manual_selector = cli_manual_selector
    elif mode == "2":
        def p1_manual_others_ai(eng, char, slot_idx, prev):
            if (
                not getattr(char, "is_uncontrollable", False)
                and not char.is_neutral
                and char.team == "P1"
            ):
                return cli_manual_selector(eng, char, slot_idx, prev)
            return eng._default_ai_select(char, slot_idx, prev)
        engine.manual_selector = p1_manual_others_ai

    engine.run_game()


if __name__ == "__main__":
    main()
