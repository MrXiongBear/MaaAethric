# CHANGELOG

## v1.5.10-fix1 — 2026-12-19（本地修复）

- **修复者**：`Antigravity`（模型：`Gemini Helium`）
- **问题现象**：第 4 轮「瓦肯纪念碑 · 房间 3 OF 13」（`regular_monument_mixed`，`"monsters": "event"`）连续 3 次触发 5 分钟无进展超时（09:57:18 → 10:02:18 → 10:08:06 → 10:13:50），两次自动重启 MuMu 后仍在 `P1 ↔ P2` 间无限横跳并最终停机。
- **根本原因**：
  1. `white_guardians()` 虽正确识别出 `P0` / `P3` 两只堵门守卫，但 `P1` 拱门前的火盆使 `regular_arch_large` 模板以 `0.737` 分误命中为 `open_gates=[(158, 822)]`，压制了 `required_guard` 逻辑，导致小地图持续判定 `目标怪=0@[]` 并跳过打怪标签扫描。
  2. `FloorNavigator.sync_from_minimap_graph()` 每次重开小地图都清空 `gate_searched_platforms`，造成刚验证“P1 无门”的记忆立即丢失，重新锁定唯一带 `has_arch_hint` 的 `P1`。
  3. 搜门巡检在 `P1 ↔ P2` 往返时被「6 帧回弹」误判为未确认位移（回弹差 `0.002 ~ 0.029`），反复强制重开小地图形成闭环死锁。
- **修复方式**：
  1. **支持按坐标排除已被实机证伪的假空门**（不依赖特定火盆颜色阈值）：在 [vision_utils.py](custom/vision_utils.py) 的 `extract_minimap_platform_graph()` / `parse_minimap_navigation()` 中新增可选参数 `excluded_open_gates`，并在返回值中补充 `blocked_gates`；排除假空门后若 `open_gates` 为空且 `blocked_gates` 非空，自动回退既有 `required_guard` 逻辑清剿堵门守卫。
  2. **跨开图保留已搜无门石台并建立假空门证伪状态机**：在 [floor_navigator.py](custom/floor_navigator.py) 中不再于 `sync_from_minimap_graph()` 清空 `gate_searched_platforms`，改为按石台质心（`<=45px`）迁移；新增 `rejected_open_gates`、`last_open_gates`、`last_blocked_gates`、`open_gate_platform_points`、`gate_miss_counts` 及 `record_open_gate_miss()` / `try_reject_false_open_gates()`。
  3. **OCR 二次复核 + 避免搜门阶段 6 帧回弹误判**：在 [floor_explore.py](custom/floor_explore.py) 的 `_stable_minimap_parse()` 和 `target_info()` 中透传 `excluded_open_gates`；候选空门台首帧未见「开启之门」时先等 `0.35s` 复核 OCR（防止单帧漏读误拉黑真门），仍无门且全部候选空门均已证伪时剔除假空门并立即重开小地图切换清剿堵门守卫；仅在非搜门阶段启用 6 帧历史非逆向回弹比对。
- **改动文件清单**：
  - `custom/vision_utils.py`
  - `custom/floor_navigator.py`
  - `custom/floor_explore.py`
  - `tests/regular.py`
  - `resource/samples/regular/vulcan3_brazier_arch.png`（固化自 `logs/smoke/live_floor_03_platform_graph.png`）
  - `CHANGELOG.md`

## v1.5.10 — 2026-12-18

- 系统 Edge 因缺少组件清单而报错 14001 时，自动核对相同版本的 EdgeCore 打开桌面客户端，不改动系统浏览器。
- 本地副本不限场时，阵亡确认回图后继续找其他目标，取消每两次战败固定休整 15 分钟。整轮没有可打目标时最多等 60 秒再查，每只怪的冷却单独保留。有限场数仍有两败停机保护。
- 站在普通纪念碑门口也可切回本地副本。先核对大地图、碑名和入口，再确认免费旅行到纪念碑公会，抵达后开启「显示副本」并检查职业。

## v1.5.9 — 2026-12-17

- 纪念碑跑图前自动关闭「显示副本」，启动本地副本时自动开启。核对复选框后只在需要时切换，不修改其他图层。
- 开启副本后若怪物火焰影响地名识别，单独放大顶部文字复核麦若普斯。
- 以斯拉纪念碑优先选择石门左上方空地，落点随地图缩放和平移调整，保留原有备用点和底部按钮保护。

## v1.5.8 — 2026-12-17

- 纪念碑进战时，连续三次长按未生效且绿色按钮上的黄色进度条和整个画面完全静止，原有熔断结束后最多再暂停长按 150 秒。画面变化时恢复识别，其他画面识别和无进展计时照常运行。

## v1.5.7 — 2026-12-17

- 修复本地副本中暗行者、护盾回合数均消失后误报状态文字收起的问题。增加玩家状态列底部相邻两行属性核对，仍先处理掉血状态。

## v1.5.6 — 2026-12-17

- 读进度时遇到 Windows 短暂占用，纪念碑、本地副本和托管进度会在原子替换前有限重试。若一直无法写入，保留原文件并明确报错。
- 本地副本重启后直接回到地图时，把未看到结算的场次标为中断。保留进场次数、暂避原目标 15 分钟，不计入胜负，下一场仍能单独核对续打。

## v1.5.5 — 2026-12-17

- 修复厄运期间连续使用小蓝瓶时的误停。普通碑和本地副本会同时核对玩家的异常状态倒计时和护盾回合数，避免双方血量暂时不变时把正常战斗当成卡死。
- 保留连续四次无进展的停药保护。漏读回合数、敌方文字和战报动画都不能单独解除保护。

## v1.5.4 — 2026-12-17

- 普通碑也会在玩家有掉血状态时先用小魔力药水。指令未亮时等待，物品栏须同时确认药名和图标，连续四次用药没有进展时停止消耗。
- 本地副本能从未生效的贝奥武夫免费转换页重新准备。切换前再次确认目标与费用，第一次点击无效时最多再试一次。
- 从本地副本切回普通碑时，处理职业列表上方突发的世界副本完成通知。确认切回召唤师并核对专精后才继续。

## v1.5.3 — 2026-12-17

- 普通碑排除半圆起点砖纹造成的假门，等小地图淡入后再核图。修复角色遮挡橙色守卫时误判宝箱的问题。
- 本地副本在麦若普斯增加五个巡查落点，保留原有两侧和公会步行路线。无响应地块复核后跳过，仍需核对免费旅行目的地与私人副本标记。

## v1.5.2 — 2026-12-16

- 本地副本把「狂暴 III」放在最后一个强化位。1 血也能开，无需先补满护盾，续打不重复施放。流血、中毒、厄运等危险状态仍优先处理。

## v1.5.1 — 2026-12-16

- 普通碑中两个石台外形相似、移动后位置不明时，先开小地图核对站位。怪物遮住头像时，用脚部和衣摆交叉定位，减少来回走。
- 本地副本续打同一场战斗或自动重启恢复任务时，保留进场位置和各区冷却时间。重新绑定公会后按入口位置校准，避免阵亡后反复点冷却目标。
- 本地副本胜利回图时，如果顶部奖励横幅遮住城名文字，改用城名图像配合侧栏、底栏和图层核对地图，再处理通知。

## v1.5.0 — 2026-12-16

- 新增 13 层普通纪念碑，默认全部打，也可以只打活动怪。记录两种纪念碑各自的路线和次数，进门核对卡片，末层按实际模式计数。
- 没有活动怪且出口全被挡住时，只打一个必须击败的门卫。排除地面金箱的白边，空图先原地复核再移动。
- 三选一认到华丽宝箱时优先。标题和高亮随弹窗位置同步调整。
- 本地副本正常血量作战，默认不限制小蓝瓶总量，保留指定上限、重复用药和单场回合保护。修复怪名多出尾部短横时无法续打及覆盖战斗记录。

## v1.4.4 — 2026-12-16

- 按当前血量战斗，不再主动施放狂暴。修复麦若普斯之门的奖励遮挡、公会地图聚焦偏移和模拟器启动期间的临时离线。
- 本地副本从公会西侧、东侧到周边依次巡查。大地图只用于定位，确认目的地为麦若普斯后才旅行，到达后核对私人副本详情。另一片高难区域未接入。
- 两侧独立记录冷却，区分同名怪和只露半身的目标。主控台显示本次副本所在方向。
- 厄运加入持续掉血保护。状态文字叠在一起时再次比对角色侧图标。

## v1.4.3 — 2026-12-16

- 本地副本自动收起已到账的每日奖励，公会不在地图视野内时通过地点列表定位。识别公会浮标遮挡城名的画面。
- 复活后通过公会入口或地形校正地图偏移，避免将同一只冷却怪当作新目标。
- 主控台显示战败休整、等待新怪和冷却的剩余时间。临时验收任务可以单独收紧用药上限。

## v1.4.2 — 2026-12-16

- 纪念碑抽屉跳转后自动复核地图缩放。找不到目标时重新定位，取消固定空地落点，保留原匹配门槛和寻路熔断。
- 本地副本修复冷却等待报错，分开处理同名怪的位置。补查状态栏文字，辨别掉盾与持续掉血，处理遮挡地图的世界副本奖励。
- 同一副本暂停后重开时核对目标，保留技能、回合和药水计数。桌面端显示护盾与同名怪战绩，升级时保留正在运行的旧窗口。

## v1.4.1 — 2026-12-15

- 按顶部职业分类双向翻页，确认目标页后向下查找御夫座和对应专精，兼容专精换行及职业成功动画。
- 地图漏读公会时使用实机标签定位，核实公会大厅和旅行按钮后才出发。可从上次停留的职业列表、大地图重新启动。

## v1.4.0 — 2026-12-15

- 纪念碑可设置总座数或完整轮数，本地副本 0 场持续巡查。有限任务正常完成可自动关闭游戏和当前模拟器。
- 可设置无进展重启时间，排除冷却和计划内等待，最多重启两次。恢复时保留进场计数、路线和消耗保护，单独核对日常槽位有效期。
- 开碑前检查指定召唤师和世界副本奖励，读取详情刷新时间。修复苦难装备结算页按钮被遮挡和战败回图加载时误停。

## v1.3.1 — 2026-12-15

- 主控台可选纪念碑、逐碑指定路线、分别设置本地副本和纪念碑的总进场次数。
- 本地副本按地图位置避开冷却中的怪，巡查结束仍有冷却目标时等待到期再查，保留时长及战败保护。

## v1.3.0 — 2026-12-15

- 新增独立玩法「自动打本地副本」。首页根据玩法切换进度，默认保留活动纪念碑。
- 自动检查地图图层、目标职业和公会复活点。只在私人本地副本详情中长按。巡查一圈或触发保护后结束。
- 按玩家状态选择小魔力药水。识别不明时保存现场并停机。压血到战败须手动勾选，仅当前任务有效。

## v1.2.0 — 2026-12-15

- 识别「于房间 N 落败」和连续两次战败结算。返回大地图后才跳过当前碑。跨日奖励单独识别。
- 弹窗按标题和按钮文字定位，画面未就绪时限时复查。陌生结算页超时后保留截图和识别文字，停止操作。
- 减少小地图、战斗和选箱时的固定等待，同一帧共享结算识别结果。保留两帧清层、长按时长、末层校验和退塔熔断。
- 将画面、地图、入碑、战斗和探索拆分维护。离线回放移入 tests 目录。

## v1.1.6 — 2026-12-14

- 主控台将四座碑的路线、开启时间、冷却和通关次数放在同一张表里。当前碑高亮，识别到楼层后显示在标题里。
- 日志默认精简，点“全部”可查看原始记录。单碑测试、自检和强制终止移到右上角的“…”菜单。
- 设置分为挂机偏好和模拟器连接，宝箱优先级支持中文逗号和顿号。挂机逻辑不变。

## v1.1.5 — 2026-12-14

- 选箱前、重试前和确认前重新判断画面，出现战利品就停止点箱。
- 把误点记录限定在当前石台和坐标附近，优先识别镇守者。开图连续失败或探索超限时检查退塔结果，退出失败则保存现场并停止。
- 跟随退塔确认与继续旅程按钮的位置点击。抽屉寻路也可通过文字识别旅行按钮。冷却时间只取本行碑名下方的数字。
- 通关要求层数符合当前模式且确实达到末层，同一碑同一轮只计一次。增加单轮实机运行选项 `--one-round`。
- 抽屉倒计时与真实开启时间分开保存。塔内重启时沿用仍有效的当前碑名和已选路线，识别到普通模式先退出。
- 将离线测试与真实计时、配置、停机文件和故障截图隔离。

## v1.1.4 — 2026-12-13

v1.1.3 实机跑出来的**弹窗动画抢跑**：索尔、狄蜜特各连栽两次，肉眼确认碑可进、弹窗刚出来就被判失败。

```
20:30:30 [Travel] 自动寻路已精准停稳在 索尔纪念碑！
20:30:31 [OpenMonument] 定位不到下方活动卡（无活动卡文案、无「长按进入」、也无「继续」），不再盲点固定坐标，放弃本次开启。
```

### 根因
`overworld.json` 里 `ClickMonumentFloatingTag` 的 `post_delay` 只有 300ms、`SelectEventCardAndLongPress` 的 `pre_delay` 是 0：弹窗顶部「大纪念碑」刚画出来就触发了 `SelectEventCardAndOpenAct.run()`，此时下半截活动卡与粉色「长按进入」还没渲染。v1.1.3 删掉盲点 880 之后，首帧扫不到元素就直接放弃，整条链路不到 1 秒（同一秒内连打两条放弃日志）。

### 修复
- **弹窗内容就绪等待（`SelectEventCardAndOpenAct._await_modal_ready`）**：进门动作开头先等弹窗渲染，最多 `2.5s`、每 `0.35s` 重截一帧；只要当前帧命中任一项即算就绪——(a) 下卡活动文案（`SCRUUG`/`FROSTFALLEN`/`CHAPTER`）或「默认模式」，(b)「长按进入」文案或粉色「长按进入」按钮，(c) 单卡「继续」按钮——就绪后再稳 `0.25s` 才正式定位下卡。只有标题「大纪念碑」**不算**就绪。
- **超时诊断**：等满 2.5s 仍无可用元素才放弃，放弃前把最后一帧落盘到 `logs/smoke/live_modal_locate_failed.png` 并打印该帧全部 OCR 文本（以后游戏若换新文案，一眼就能看出是什么）。仍然不盲点固定坐标。
- **pipeline 延迟（`resource/pipeline/overworld.json`）**：`SelectEventCardAndLongPress` 的 `pre_delay` 由 `0` 调到 `400`ms，减少无意义的首帧空轮询。
- **退塔确认框实机复核**：v1.1.3 的 OCR 兜底在 20:31:14 经实战验证——`leave_confirm_yes.png` 实机只有 **0.26** 分（模板对版式绑得太死），OCR 一次点中 `(497, 706)` 成功退出 13 层。本轮不改逻辑，仅留档：模板分数低不等于画面不同，确认按钮位置以 OCR 为准。

### 新增单测（`main.py --test-013`）
- `[8]` 弹窗动画竞态：喂入「空白帧 → 仅标题帧 → 完整双卡面板 → 完整双卡面板」，断言动作不抢跑、等到第 3 帧完整面板后才点下卡（落点 `(408, 825)`）。
- `[9]` 半截弹窗超时：只有标题的半截面板喂满 2.5s，断言放弃、落盘 `live_modal_locate_failed.png`，且绝不盲点写死的 `880`。
- `[10]` 结算图上 `ChestPriorityReco` 必须返回 None、0 次误选箱；`[11]` 结算弹窗 OCR 点中底部「继续」；`[12]` 普通砥砺前行画面仍正常选箱。

### 修复（问题 3：2 层停机却被标成「已通关」）
**根因**：`floor.json` 的 `HandleMonumentComplete` 只按 ROI `[180, 650, 360, 180]`（y 650~830）里出现「离开纪念碑」就命中——那正好是通关页按钮的位置，于是任何带这几个字的画面（退塔二次确认框、结算页残影）都会走进 `mark_monument_completed()`；而旧 `mark_monument_completed()` 对层数没有任何校验，写进去就是「已通关 1」。
- `HandleMonumentComplete` 的识别改为通关页独有标题「纪念碑攻略完成」（ROI `y 370~500`），退塔确认框不再命中。
- `mark_monument_completed(floor_num, total_floors)` 加严格护栏：**已知总层数且当前层没到最后一层就拒绝写入**并打印拒绝原因；中途停机/失败/超时退出本来就不调用它，现在即便被误调用也写不进去。
- `LeaveCompletedMonumentAct` 自己 OCR 定位「离开纪念碑」按钮，并用通关页顶部的「房间 12 OF 12」与 hub 楼层上下文互相印证后再标记。
- `state/round_state.json` 里那条错误的「瓦肯已通关」不用手工清：下次点「开始挂机」时 `begin_session()` 会重置本轮进度。

### 新增（需求 4：每次挂机从第 1 轮重新计轮）
- `StateManager.begin_session()`：bot 进程启动即调用，`session_round` 归 1、本次会话通关次数清零，**冷却计时器 `monument_timers.json` 一动不动**（重启不丢真实冷却）。
- `start_new_round()` 改为保留 `session_clear_counts` / `total_clear_counts`，只把 `session_round` +1。
- GUI 进度栏「第 N 轮」改用 `session_round`，长跑的 `round_id` 仍保留在状态里供日志追溯。

### 新增（需求 5：每座纪念碑通关次数）
- `round_state.json` 新增 `session_clear_counts`（本次挂机内每座碑通关次数，每次点「开始挂机」清零）与 `total_clear_counts`（跨会话累计，仅在真正通关时 +1）。
- GUI 四张碑卡片底部显示「本次 X 次 · 累计 Y 次」，`/api/status` 的 `monuments[]` 同步返回 `session_clears` / `total_clears`，`round` 里新增 `session_round`。

### 新增单测（`main.py --test-013`，续）
- `[13]` 状态护栏：2/12 层拒绝标已通关、12/12 才 +1 次；`start_new_round()` 换轮不清本次/累计计数且 `session_round` +1；`begin_session()` 轮次归 1、本次计数清零、累计与冷却保留。
- `[14]` 通关页判定：真正的通关页命中并记 1 次、点中「离开纪念碑」；退塔二次确认框不命中；测试结束还原真实状态。

### 变更
- 版本号 1.1.3 → 1.1.4（`gui/server.py`、`scripts/build_release.py` 默认值、`start.cmd`、`MaaAethric.vbs`、`README.md`、`docs/ARCHITECTURE.md`）。

### 验收
- 开发树 `python main.py --test-all`：15 组全绿（14 个套件 + GUI 薄壳 69 项），退出码 0。
- **发布包中文路径验收**：`dist/MaaAethric_v1.1.4_win64.zip` 解压到 `E:\验收中文路径\MaaAethric_v1.1.4\`，包内 `.\start.cmd --list-modes` 与 `.\start.cmd --test-all` 均退出码 0。

## v1.1.3 — 2026-12-13

实机抓到一个连环 Bug：以斯拉误进 `房间 1 OF 13` 后退塔失败，Phase 7 又反复重开同一座碑，整夜空转。日志把因果链拍得很清楚——**进错 13 层 → 退塔没点掉二次确认 → 退塔失败没人管**。顺带修掉抽屉冷却忽略「小时」的解析 bug，并对 `resource/image/` 做了一次全量模板体检。

### 修复
- **双选项下卡偏进 13 层普通模式（`SelectEventCardAndOpenAct._compute_lower_card_center`）**：实机同款面板对比，瓦肯的「长按进入」在 `y=978`、以斯拉在 `y=1062`（面板整体低 84px），旧的固定回退点 `(408, 880)` 在以斯拉上刚好压进上卡「大纪念碑·以默认模式进入」，直接把人送进 13 层。现在只认实景证据：① OCR 命中下卡文案（`SCRUUG` / `FROSTFALLEN` / `CHAPTER`，只认全大写卡名，排除卡内小写正文，多行命中取最下面那行）；② 用当前画面「长按进入」按钮的实时 `y` 向上反推 130px；③ 「默认模式」锚点下方确有文字时才取最近一行 +40px；④ 全都不成立就把画面按单卡「大纪念碑」面板处理走「继续」，连「继续」都没有则关掉弹窗判失败——写死的 `880` 已删除。
- **退塔弹窗没点「确认」（`exit_monument_room`）**：实机连点 3 次左上「离开」全失败——「离开纪念碑」确认框其实已经弹出，但 `leave_confirm_yes.png` 对版式绑得太死没命中，循环只会反复点被弹窗遮住的 `(53,148)`。模板未命中时改走 OCR 兜底（`find_leave_confirm_click_point`）：直接找画面上的「确认 / 确定」按钮点下去，排除「取消 / 否 / 返回」，且要求画面带「离开纪念碑 / 确定要离开」标题，避免在通关结算页乱点。
- **确认框被误判成通关页（`classify_screen_state`）**：旧实现只看「离开纪念碑」字样，把退塔弹窗判成 `monument_room:monument_complete`，`ScreenGuard` 于是把它当成「已在关卡内」交回断点续打，退塔永远退不出去。新增 `monument_room:leave_confirm` 分支并让它先于通关页判定（通关页没有确认/取消按钮，不受影响）。
- **退塔失败仍落 Phase 7 空转（`main.py`）**：旧调用方全部忽略 `exit_monument_room` 的返回值，退塔失败照样进 Phase 7，冷却一到又开同一座碑。新增 `exit_monument_room_or_abort()`：连试 3 次仍在关卡内就落盘 `logs/smoke/leave_room_failed.png`、把原因写进 `hub.fatal_reason`，Phase 1 开塔后、Phase 2-6 的 ModeCheck/卡死熔断/已失败碑处、以及主循环顶部检测到即带原因安全停机。
- **抽屉冷却忽略「小时」（`parse_drawer_cd_minutes`）**：正则只写了 `(\d+)\s*分`，`1 小时 50 分钟` 被算成 50 分钟（`sync_remaining_from_game` 跟着写错），`1 小时 1 分钟` 被截成 1 分钟误判就绪，`2 小时` 整点连「分」字都没有直接返回 `None` 也当就绪。现在小时与分钟分别解析再相加；抽屉行改由 `collect_drawer_cd` 收集该行附近所有「含时/分且带数字」的 OCR 文本、按 x 拼接后统一解析，兼容整框、拆框与整点冷却。

### 新增单测（`main.py --test-013`）
- 冷却解析：`1分钟->1(就绪) / 45->45 / 1小时50分钟->110 / 1小时1分钟->61(冷却) / 2小时->120(冷却)`；抽屉拆框 `「1 小时」+「50 分钟」->110`、整点 `2 小时->120`、跨行冷却不误取。
- 下卡文案判定：卡内小写正文 `Scruug has filled this monument` 不命中、全大写卡名命中、多行取最下。
- 用实机面板样本 `live_modal_card_selected.png` 与人造「整体下移 84px」变体跑完整 `SelectEventCardAndLongPress`：基准面板点中下卡标题 `y≈826`、下移后跟到 `y≈910`，两处都不再落回写死的 `880`。
- 退塔确认框：构造「模板漏检但 OCR 可读」的画面（确认按钮挪出模板 ROI，实测模板分 0.06），断言点完 `(53,148)` 后点了 OCR 找到的「确认」并成功退回大地图；`classify_screen_state` 判成 `monument_room:leave_confirm` 而非 `monument_complete`。
- 退塔熔断：连试仍留在关卡内时 `exit_monument_room_or_abort` 返回 `False`、写入 `hub.fatal_reason`、落盘现场截图。

### 变更
- 版本号 1.1.2 → 1.1.3（`gui/server.py`、`scripts/build_release.py` 默认值、`start.cmd`、`MaaAethric.vbs`、`README.md`、`docs/ARCHITECTURE.md`）。
- `SelectEventCardAndOpenAct.run` 的调试截图 `logs/smoke/live_modal_card_selected.png` 改为只在实机（`hub.is_live`）落盘：离线单测喂的是固定样本，写回 `logs/smoke/` 会把样本本身覆盖成房间图（实测覆盖过一次）。
- `resource/samples/` 补入 `wrong_mode_entered.png`（13 层误进现场）与 `live_modal_card_selected.png`（以斯拉进门双选项面板），单测样本 37 → 39 张。这两张原来只在 `logs/smoke/`（不入包），发布包里跑 `--test-all` 会 `FileNotFoundError` 直接红。

### 模板体检（游戏更新后）
用更新后的现场图（`logs/smoke/` 今日实机图 + 现从 MuMu `127.0.0.1:16384` 截的大地图 `scene_overworld` / 世界地图 `scene_worldmap`）对 `resource/image/*.png` 逐张跑多尺度（1.0 / 0.5 / 0.75 / 1.25 / 1.5）匹配：

| 模板 | 对应场景 | 最高分 | 判定 |
| --- | --- | --- | --- |
| `btn_close_x.png` | `live_modal_card_selected.png` | 0.996 | 正常 |
| `btn_leave_room.png` | `live_floor_11_platform_graph.png` | 0.967 | 正常 |
| `btn_map_locate.png` | `scene_worldmap.png` | 1.000 | 正常 |
| `btn_minimap.png` | `live_room1_entered.png` | 0.903 | 正常 |
| `btn_world_map.png` | `scene_overworld.png` | 0.970 | 正常 |
| `dpad_up.png` | `live_room1_entered.png` | 0.995 | 正常 |
| `dpad_down.png` | `live_room1_entered.png` | 0.992 | 正常 |
| `dpad_left.png` | `live_room1_entered.png` | 0.948 | 正常 |
| `dpad_right.png` | `live_room1_entered.png` | 0.927 | 正常 |
| `leave_confirm_yes.png` | `sample_leave_confirm.png` | 1.000 | 正常 |
| `map_ezra.png` | `scene_worldmap.png` | 0.889 | 正常 |
| `minimap_close_x.png` | `live_minimap_nav.png` | 0.924 | 正常 |
| `minimap_player.png` | `live_minimap_nav.png` | 0.857 | 正常 |
| `btn_resume_journey.png` | — | 0.707（参考） | 未测：寻路未暂停，「继续旅程」不出现 |
| `btn_travel_here.png` | — | 0.337（参考） | 未测：世界地图未选中图钉，「旅行至此」不出现 |
| `map_vulcan.png` | — | 0.349（参考） | 未测：只露半截在图外，需平移世界地图 |
| `map_thor.png` | — | 0.385（参考） | 未测：不在当前视野 |
| `map_demeter.png` | — | 0.534（参考） | 未测：不在当前视野 |

结论：**13 张正常、0 张掉分**，其余 5 张是「当前画面里没有这个元素」而非模板漂移，**一律不重裁**（`map_ezra` 同族 0.889 说明这批 map 模板是同一游戏版本截的，另外三张只是没出现在视野里）。

### 验收
- 开发树 `python main.py --test-all`：15 组全绿（14 个套件 + GUI 薄壳 69 项），退出码 0。
- **发布包中文路径验收**：`dist/MaaAethric_v1.1.3_win64.zip` 解压到 `E:\验收中文路径\MaaAethric_v1.1.3\`（1996 个文件），包内 `.\start.cmd --list-modes` 退出码 0、`.\start.cmd --test-all` 同样 15 组全绿 / GUI 69 项 0 失败 / 无 Traceback，退出码 0。
- 实机以斯拉面板：下卡定位改按 OCR 卡名 + 「长按进入」实时 `y` 反推，不再进 13 层；退塔确认框模板漏检时由 OCR 点「确认」成功退回大地图（离线用实机图复现该画面并断言）。

## v1.1.2 — 2026-12-13

实机 v1.1.1 第 5 层日志抓到的最后一截横跳：6 只怪其实全打完了，脚本还在 P2↔P3 之间跳了 8 次、白烧 26 秒才触发仲裁。根因是击杀账本被拒帧吞掉，改动全部落在 `custom/floor_navigator.py`，主循环逻辑未变。

### 修复
- **拒帧吞掉击杀计数（`sync_from_minimap_graph`）**：旧实现无论本帧是否采信都执行 `kills_since_sync = 0`。实机 00:25:09 首帧记下 6 只；00:25:25 打完第 1 只开图只扫到 2 只被判脏帧后，击杀账被清零、`prev_monster_total` 继续冻在 6，之后每杀一只「本轮已击杀」永远只剩 1。等 6 只全清完（00:26:55），真正的 0 绿边帧被自己的账本拒掉，卡在 P2↔P3 横跳 8 步（26 秒）直到 `zero_frames >= 2` 仲裁才放行进门。现在只有采信本帧（刷新了 `prev_monster_total`）才清零击杀账，拒帧时按实际击杀累计保留，并在日志里打印保留值。
- **参考怪数不收敛（`sync_from_minimap_graph`）**：新增逐帧递减跟踪（`last_reported_total` / `decrease_streak`）。连续 2 帧小地图都报「非零且一致下降」（实机 6→4→3→2→1→0 那种逐帧递减）时按可信收敛处理，让 `prev_monster_total` 跟进，不再永远冻在首帧最大值。
- **封边后格级兜底继续往回跳（`record_hop` / `next_platform_move`）**：检测到石台乒乓 P2↔P3 时，除了格子级封锁（跨帧保留，6s TTL）同时写台号级 `blocked_platform_edges`，并置 `pingpong_verify_pending` 请求主循环立刻开一次小地图核对；`next_platform_move` 的兜底步进原来只查台号级，现在统一走 `_edge_is_blocked`（台号级 ∪ 格子级），封完边不会再沿反方向兜底连跳 5 次。`custom/maa_custom.py` 的 `_need_relocalize()`、`run()` 与 `_relocalize_minimap()` 已接入该请求（开图核对后一次性消费）。

### 新增单测（`main.py --test-004`）
- `[11]` 扩写：乒乓判定同时写台号级+格子级；`pingpong_verify_pending` 请求一次性消费；封边后兜底（BFS 无路）不再返回被封的 `right`；只剩格子级封锁（模拟 `sync` 清空台号级后的真实状态）时兜底同样避开。
- `[14]` 新增：6 只怪 → 打完 1 只只扫到 2 只（脏帧，击杀账必须保留）→ 其余 5 只陆续清完（累计 6 杀）→ 首帧 0 绿边必须直接采信（旧实现被拒）；以及 6→4→3 连续递减时 `prev_monster_total` 跟进收敛。
- **GUI 自检可重复性（`gui/test_gui.py` + `gui/server.py`）**：自检拉起的后端原来按标题含 `MaaAethric` 枚举窗口判活，桌面上同时开着用户自己的 GUI（例如还在挂 v1.1.1 那一轮）时会把它当成「自己的窗口还在」，`浏览器进程退出后 20 秒内后端自动退出` 与 `后端退出码为 0` 两项必红（v1.1.1 的 HEAD 上同样必红）。现在自检子进程带独立的 `MAA_GUI_WINDOW_NEEDLE` 探针，生产默认值仍是 `MaaAethric`，行为不变。

### 变更
- 版本号 1.1.1 → 1.1.2（`gui/server.py`、`scripts/build_release.py` 默认值、`start.cmd`、`MaaAethric.vbs`、`README.md`、`docs/ARCHITECTURE.md`）。

### 验收
- `python main.py --test-all`：14 组全绿（含 GUI 薄壳 69 项），退出码 0。
- 产出 `dist/MaaAethric_v1.1.2_win64.zip`（含包内运行时 `import cv2, numpy, maa` 自检）。

## v1.1.1 — 2026-12-12

实机 v1.1 日志抓到的 1 个必现崩溃 + 2 个核心逻辑 Bug + 2 个 GUI 体验问题，全部补了离线单测。

### 修复
- **Phase 2 模式校验必现崩溃（`main.py`）**：模块级 `from custom.maa_custom import (...)` 漏了 `is_wrong_monument_mode`，实机 23:22:35 在 Phase 2 槽位校验处直接 `NameError` 退出。补齐导入，并把「main 模块级必须可见该名字」写进 `--test-008`；pyflakes 全项目 undefined name 归零。
- **有怪却判定「0 绿边怪残留」死循环（`custom/floor_navigator.py`）**：`sync_from_minimap_graph()` 只在连续 2 帧零怪时把 `minimap_verified_clear` 置 True，却从不复位；一次瞬时 0 怪之后，即使小地图扫出 5 只怪，BFS 仍带着旧标记直奔还不存在的「开启之门」。实机 70 帧同时打印「绿边怪=5@[0,1,2,4,5]」与「小地图已确认 0 绿边怪残留」，在 P2↔P3 之间撞墙 5 分钟。现在本帧扫到活怪即撤销清层标记、切回清怪（`--test-004 [13]`）。
- **楼层护栏被单帧误读/跨碑残留锁死（`custom/maa_custom.py`）**：单调递增护栏原来只要读数变大就采信——某一帧把「房间 3 OF 12」读成 11 后已知层被抬到 11，之后所有正常的 3 都被当成「回退」拒掉（日志 282 行「楼层号回退…保持第 11 层」）。现在向上跳 ≥3 层要连续 2 帧同值且持续 0.8s 才采信；反方向低读数要连续 3 帧同值且 1.5s 才认回退（1 层仍由「之路」证据兜底）；退塔/开新碑统一走 `forget_floor_context()` 清楼层记忆（`--test-008 [3][3c]`）。
- **切后台/最小化被判「本地服务已断开」（`gui/`）**：Edge app 窗口加 `--disable-background-timer-throttling` / `--disable-renderer-backgrounding` / `--disable-backgrounding-occluded-windows`；取消 6 秒无心跳自杀，改成「bot 在跑绝不退出 + 窗口还在（标题可枚举）/ 浏览器进程还活 / 心跳新鲜」三重判活，三者都消失并连续确认 3 秒才收尾；`pagehide`/`beforeunload` 用 `sendBeacon('/api/shutdown?src=unload')` 只记提示（按 F5 刷新不会把服务端关掉）。
- **GUI 日志刷屏（`gui/server.py`）**：前端日志缓冲过滤 MaaFramework 底层坐标噪音（`after convert, x_point:`、`x: .., y: .., width: .., height: ..` 设备行、`nemu_connect`、`connect not same day`、`product: MuMuPlayer`）；`logs/gui-YYYYMMDD.log` 仍全量落盘，`seq` 保持单调，前端增量拉取不受影响（GUI 自检 69 项）。

### 变更
- 版本号 1.1 → 1.1.1（`gui/server.py`、`VERSION.txt`、`scripts/build_release.py` 默认值）。
- `start.cmd` 注释与 `MaaAethric.vbs` 抬头同步到 v1.1.1。

### 验收
- `python main.py --test-all`：14 组全绿（含 GUI 薄壳 69 项），退出码 0。
- pyflakes 全项目 undefined name = 0。
- 实机 Edge app 窗口：启动 25s 后窗口标题 `MaaAethric v1.1.1` 可枚举、心跳 2s 一条；关窗 10s 内后端退出、无锁残留、无 `STOP.txt`；「Edge 启动器把活移交给已开窗口」场景不再误判断开。

## v1.1 — 2026-12-12

新增 MAA 风格桌面客户端。**核心逻辑零改动**：`custom/` 与 `main.py` 的 7 阶段主循环一行没动，只加了一个 `--test-gui` 参数和它的入口函数。

### 新增
- **桌面客户端薄壳**（`gui/`，纯标准库，不 import `cv2` / `maa`）：本地 HTTP 服务绑随机空闲端口 `127.0.0.1:0`，用 Edge `--app` 拉无地址栏独立窗口（1020×700），没有 Edge 时回落默认浏览器。
- **`MaaAethric.vbs`**：用 `runtime\pythonw.exe` 静默启动后端，双击不闪黑框；`start.cmd` 保持原样作为命令行入口。
- **主控台**：四碑状态卡片（就绪 / 冷却倒计时 / 已通关 / 本轮跳过，数据直接读 `state/monument_timers.json` 与 `state/round_state.json`）、本轮进度、开始挂机 / 优雅停止 / 强制终止、单碑测试（`--open-once`）、运行自检（`--test-all`）、实时彩色日志面板。
- **参数设置页**：ADB 地址、自动探测、MuMu 极速截图、模拟器序号、技能关键词、宝箱优先级、默认模式；保存走白名单校验后**原子写 `config/user.json`**，`config.json` 与 `config/modes/*.json` 字节不变（自检里用 SHA-256 核对）。
- **关于 / 架构页**：版本、当前模式、运行时路径、一键打开 README / 架构文档 / 配置目录 / 日志目录；三个预留模式（`regular_monument_mixed` / `tower` / `wrb`）在模式下拉框里置灰展示。
- **防孤儿进程**：前端每 2 秒心跳，窗口关掉后 6 秒无心跳 → 写 `STOP.txt` 等子进程安全退出（超 8 秒强杀）→ 后端退出；`STOP.txt` 由后端创建也由后端删除，不留残留。
- **单实例锁** `state/gui.lock`：第二次误双击不会起第二个服务抢同一个模拟器，只会把已有窗口叫到前面。
- **`--test-gui` 自检**（接入 `--test-all`）：30 项断言覆盖 `/api/ping|status|modes|config|logs`、配置隔离、子进程启动/收日志/优雅停止/强杀、关窗无心跳自动清理且无残留进程。
- 打包：`scripts/build_release.py` 白名单与 `check_required_files()` 纳入 `gui/` 与 `MaaAethric.vbs`，产出 `dist/MaaAethric_v1.1_win64.zip`，体积与 v1.0.1 基本持平。

## v1.0.1 — 2026-12-12

封板前的体检修复，7 处全部有单测覆盖（新增 `--test-012`），不改已实机验证过的探索/战斗逻辑。

### 修复
- **零进展轮次判定用错**（`main.py`）：原来只要「有一座碑在冷却」就把空转计数清零，而 Phase 7 又是「有一座就绪就立刻开新一轮」——一旦出现「A 在冷却 + B 就绪却一直开不进去（落败 / 13 层残留）」，就会 0 间隔无限空转、3 轮停机护栏永远不触发。改为「四碑全部在冷却」才算正常等待（`classify_empty_round`）。
- **中文路径下模板全部失效**：`cv2.imread` / `cv2.imwrite` 遇到中文路径会静默返回 `None`，便携包解压到 `桌面`、`下载`、`D:\游戏\...` 时模板匹配会全军覆没。新增 `imread_utf8` / `imwrite_utf8`，替换全项目 24 处直接调用。
- **模式配置压不过 config.json**（`custom/modes.py`）：`monument_order` / `four_paths` / `cooldown_seconds` 原来用 `setdefault` 合并，新模式 JSON 永远被老配置压住；改为模式值覆盖，并允许 `config/user.json` 的 `mode_id` 切换模式。
- **层数校验单向**：`is_wrong_monument_mode` 原为 `tot > expected`，13 层模式误进 12 层拦不住；改为 `tot != expected`（层数读不出来时放行）。
- **同名函数重复定义**：`has_leave_room_button` 有两份实现，后者静默覆盖前者且丢掉 `threshold` 参数；合并为唯一版本（默认 0.72，与历史行为一致）。

### 变更
- `config.json` 的 `adb.adb_path` / `mumu_manager_path` 默认留空，改由 `resolve_adb_tools()` 自动探测（MaaFramework 设备探测 → MuMuManager 同目录 adb → PATH）；本机特殊路径写进不进包的 `config/user.json`（已加进 `.gitignore`）。
- `state/monument_timers.json`、`state/round_state.json` 改 `.tmp` + `os.replace()` 原子写盘，避免断电留下半截 JSON 丢整轮进度。
- 发布 zip 增加顶层目录 `MaaAethric_v1.0.1_win64/`；打包时校验 `runtime/python3*.dll` 存在。
- 清理 `resource/image/` 里 6 张零引用模板（`map_icon_ezra` / `map_portal` / `orig_1x_map_*` 4 张）；`dpad_*.png` 虽无字面引用但被 `f"dpad_{direction}.png"` 动态加载，**保留**（现 19 张模板）。
- `start.cmd` 注释改为纯 ASCII（此前经 ASCII 转换后中文变成 `????`）。

## v1.0 — 2026-12-12

首个可安心挂机的稳定版。相对早期 0.x 脚本，主要变化：

### 新增能力
- **左侧地点抽屉直达切碑**：点碑名 → 世界地图瞬间飞到碑前 → 石门下方「旅行至此」，取代原来的 8×12 栅格盲扫（四座碑实测一次到位：瓦肯 1.000 / 索尔 0.997 / 狄蜜特 0.960 / 以斯拉 0.871）。
- **小地图石台连通图 BFS 寻路**：以 6~8 块离散石台为拓扑节点做最短跳转，支持受阻边动态封锁与 6 帧回弹撤销。
- **战后及时核图**：清完最后一只怪后若视野内无怪标签、且剩余目标就在本台或相邻台，直接开小地图核对；首帧已是 0 绿边怪时就地补第 2 帧确认清层，不再原地横跳 8 步。
- **长按进战熔断**：连续 3 次长按后技能栏仍未就绪即中止长按，按 8s → 16s → 32s → 60s 递进抑制「长按进入战斗」识别并退回房间重扫；画面已是战斗指令面板时直接跳过补按。
- **13 层普通模式拦截（ModeCheck）**：进图后发现层数多于活动模式即退塔判失败，避免在普通纪念碑里空转；日常槽位与断点续打两条入口同样拦截。
- **模式解耦**：玩法参数搬到 `config/modes/<mode_id>.json`，`main.py --mode <id>` 选择，默认 `event_monument_12f`。
- **绿色便携打包**：`scripts/build_release.py` 产出带精简 Python 运行时的 `dist/MaaAethric_v1.0_win64.zip`。

### 修复
- 清怪后原地横跳：相邻两帧「绿边怪=2」→「绿边怪=0」被误判清层导致的漏怪/乱走。
- 「房间 11」标题被游戏渲染成 `II`、13 层渲染成 `I3` 导致的楼层误读与状态机空转。
- 门前浮窗判定把右侧日常活动挂件上的碑名当成自己的门牌（站在 A 碑门口却判成已到 B 碑门前）。
- 以斯拉寻路落点偏低时「点击进入」浮窗落在识别 ROI 外，导致到门口扫不到标签。
- 单卡「大纪念碑 + 刷新剩余时间 + 继续」面板被当成空白处，对着空气连按两次长按。
- 抽屉报「冷却 N 分钟」后仍去跑 8×12 栅格扫描，白烧 2~4 分钟；现在直接放弃并把冷却剩余回写本地计时器。
- 四碑同时冷却时防空转护栏 100 秒内自杀；现在走 Phase 7 正常等待。
- Phase 1 遇到冷却中的碑会把整轮卡住空等 25 分钟；现在本轮跳过。
- Phase 7 只盯第一座碑的冷却，其它碑就绪也不动；现在任意一座到期即开新轮。

### 变更
- 所有路径改为基于运行根目录 `BASE_DIR` 相对定位，整目录搬迁/换机器可直接运行。
- 单元测试样本图改为随包提供（`resource/samples/`），不再依赖开发机的 `F:\UserData\Pictures\Screenshots`。
- `config/user.json` 作为用户覆盖层，升级发布包不会覆盖。

### 已知限制
- 只在 12 层活动纪念碑模式（`event_monument_12f`）上做过实机验收；普通纪念碑（13 层，混怪）玩法未实现，`regular_monument_mixed` / `tower` / `wrb` 仅保留扩展位。
- 脚本不会自动喝药回血：角色血量见底时会一直打一直死（阵亡跳过会生效，但清不动层）。
- 混怪模式下小地图绿边判据不适用，需要新模式自带 `clear_policy`。
