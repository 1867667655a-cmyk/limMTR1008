改了events
改了models
改了combot

怎么把技能变成红币： 单枚红币（混合白币+红币）：给对应硬币加 unbreakable=True，例如 [Coin(4), Coin(5, unbreakable=True)]。拼输后白币碎掉，只保留红币并强制变为 +1。 全技能红币（所有硬币都不会完全碎掉）：给技能本身加 unbreakable=True。拼输后所有硬币保留并强制变为 +1。 怎么叠加群攻： 普通敌方群攻：target_type="all_enemies" 无差别群攻：target_type="all_others"（或 indiscriminate=True） 拼点群攻：clash_aoe=True（若要同时无差别，再加 indiscriminate=True）

v2改了main，models，combot：打队友
改了__init__.py 和 statuses.py加了麻痹
加了gui.py 改了main and combot
改了gui新加了立绘方法：        custom_state={
                  "portrait": "sukuna.png",}
改了bgm.py、combat.py、__init__.py、gui.py 空格键暂停 选错技能后右键快捷撤回 选完技能之后按空格开始拼点
改了phantom_blade.py（补全衍生追击技登记）其他是models.py，gui新增技能介绍与被动介绍
2026年12月15号  更改了选人页面，并且添加了设置按钮  改了gui
新增处理动画的文件sprites.py，改了GUI，改了combot，event 
图片名称：
idle.png（待机）
Move.png（靠近）
clash.png（拼点对峙）
windup.png（起手）
attack.png（攻击）
dmg.png（受击）
retire.png（阵亡）
改了GUI和sprites.py 12月25日 12月27日+1（把雷横也改了）
 新加 stage_director.py （运镜，动作），battle_runtime.py（gui的战斗引擎）改了gui 新文件skill_card_renderer
