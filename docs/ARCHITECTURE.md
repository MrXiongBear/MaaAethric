# MaaAethric 架构说明（v1.1.4 · 模式 `event_monument_12f`）

这份文档写给**要改代码、加模式、或打包发布的人**：讲清每个文件管什么、功能落在哪个函数、关键阈值为什么是那个数。
当前版本 **v1.1.4**（2026-12-13），默认模式 `event_monument_12f` = 12 层活动纪念碑（全活动怪）。
v1.1 加了一层**桌面客户端薄壳**（`gui/` + `MaaAethric.vbs`）；v1.1.1 修实机日志抓到的 1 个 Phase 2 `NameError`、2 个核心逻辑 Bug（清层标记不复位、楼层护栏被单帧误读锁死）与 2 个 GUI 体验问题；v1.1.2 修 `FloorNavigator` 的击杀账本与乒乓封边后的格级兜底反弹；v1.1.3 修进门下卡定位（不再硬点固定 880）、退塔确认框 OCR 兜底、退塔失败熔断停机与抽屉小时级冷却解析；v1.1.4 给进门动作加「弹窗内容就绪等待」，堵掉动画未播完就被抢跑判失败的竞态，见「十、013 桌面客户端」与 [CHANGELOG.md](../CHANGELOG.md)。
011 已把「玩法模式」从底座里解耦出去：`custom/modes.py` + `config/modes/*.json` + `main.py --mode/--list-modes`，并补齐 `resource/samples/`（单测样本随包）、`config/user.example.json`（用户覆盖层）、`scripts/build_release.py`（绿色便携打包）、`docs/`（本文件）。
技术上分两层：**MaaFramework 6.0.0 的 Pipeline JSON 负责「认哪个节点、按什么顺序」**，**Python Custom Recognition/Action 负责「看什么、怎么点」**；所有路径经 `BASE_DIR`（= `main.py` 所在目录）相对定位，整目录搬走也能跑。

## 一、目录 / 文件职责一览

「谁读谁写」一列的 R=读、W=写；状态列里「已有」= v1.0 已在用，「011」= 本次新增或改造。

| 路径 | 职责 | 谁读谁写 | 状态 |
|---|---|---|---|
| `main.py` | 唯一入口：解析 CLI、建 MaaFramework 引擎、跑 7 阶段无人值守主循环、13 组离线单测、`--open-once/--clear-once` 受控验收 | R `config.json`+`config/modes/`+`config/user.json`+`resource/`；W `state/`、`logs/` | 已有（011 加 `--mode/--list-modes`） |
| `start.cmd` | Windows 启动器：`cd` 到自身目录、`PYTHONUTF8=1`、优先包内 `runtime\python.exe` → 回落本机 `.venv`/`python`，把参数原样转给 `main.py`；无参时结束 `pause` | R 无；W 无 | 已有 |
| `config.json` | 公共底座参数：ADB 端口/路径、战斗（召唤物/技能）、探索（步数与开图熔断）、交互抖动、纪念碑兜底值 | 只读（`load_config()`） | 已有 |
| `config/modes/event_monument_12f.json` | 模式配置：`mode_id`/`display_name`/`expected_floors=12`/`entry_card=event_lower`/`clear_policy=minimap_green_monsters`/`monument_order`/`four_paths`/`cooldown_seconds`/`drawer_entry` | 只读（`custom/modes.py:load_mode`） | 011 新增 |
| `config/user.json` | 用户覆盖层：只覆盖 `adb`/`combat`/`exploration`/`interaction`/`monument` 等，升级整目录覆盖时不碰它 | 运行期可 W，启动时 R（`load_user_override`） | 011 新增（缺失即空覆盖；包内提供 user.example.json） |
| `custom/modes.py` | 模式注册表：列模式、按 id 加载、必填键与取值校验（`expected_floors` 1~50、`entry_card` 必须在已知集合）、合并、一行摘要。合并顺序：`config.json` 先，模式里的 `monument_order`/`four_paths`/`cooldown_seconds` 只在 `config.json` 缺键时用 `setdefault` 补（**老配置优先**），最后由 `user.json` 深合并覆盖 | R 模式文件；W 无 | 011 新增 |
| `custom/maa_custom.py` | 底座核心：`RuntimeHub` 状态中心 + 10 个 CustomRecognition + 14 个 CustomAction + `register_all_custom_components` 注册表 | R `resource/image` 模板；W `logs/smoke/` 调试图 | 已有 |
| `custom/vision_utils.py` | 纯视觉算法（不依赖 Maa）：720p 归一、OCR 结果工具之外的方向键亮暗、绿边怪检测、小地图石台图、背景位移校验、宝箱优先级、玩家模板匹配 | 无状态，纯函数 | 已有 |
| `custom/floor_navigator.py` | 单层石台连通图：跨帧权威定位、四向邻接、BFS 最短路、受阻边封锁（含 6s TTL）、乒乓检测、残怪队列扣减 | 内存状态（由 `ExploreNormalFloorAct` 驱动） | 已有 |
| `custom/state_manager.py` | 落盘持久化：`state/monument_timers.json`（每碑 opened_at）与 `state/round_state.json`（阶段/已开/已通关/翻车/四路去重/当前碑） | R/W `state/` | 已有 |
| `custom/mock_controller.py` | 离线 `CustomController`：喂 720p 截图、捕获 click/swipe/long_press/touch 事件，单测不碰实机 | 内存 | 已有 |
| `resource/pipeline/overworld.json` | 大地图流程 7 节点：`OpenSingleMonument`→`ClickMonumentFloatingTag`→`SelectEventCardAndLongPress`→`ConfirmEnteredRoomAndLeave`；`EnterDailyActivitySlot`→`OpenDailyActivityModal`→`ClickDailyGreenContinue` | 框架读 | 已有 |
| `resource/pipeline/floor.json` | 层内总控 13 节点：`ClearActiveMonument` 扇出到 12 个 `Handle*`（通关/阵亡/胜利/重随/战斗/长按确认/房间完成/选箱/头目确认/第 1 层选路/第 12 层头目/普通层探索） | 框架读 | 已有 |
| `resource/pipeline/unit_tests.json` | 单测专用 15 节点（`TestCombatSingleStep`、`TestPressToFightConfirm`、`TestSelectEventCard`、`TestEntryRoomAnyFloor` …） | 框架读（仅 `--test-*`） | 已有 |
| `resource/image/` | 19 个 720p 模板：世界地图 4 碑 + 1× 备份 + 方向键 4 + 关闭 X / 离开 / 小地图玩家 / 确认框 / 旅行至此 / 继续旅程等 | R（`hub.templates_dir`） | 已有 |
| `resource/model/ocr/` | 本地离线 OCR：`det.onnx`(4.7 MB) + `rec.onnx`(10.8 MB) + `keys.txt`，`resource.post_bundle` 时装载 | 框架读 | 已有 |
| `resource/samples/` | 单测用 720p 实机截图，发布包自带；`main.py:SAMPLE_DIRS` 按「samples → logs/smoke → F: 原截图目录」顺序回落 | R 只读 | 011 新增（37 张，发布包自带；仍保留后两级回落） |
| `state/` | 运行期持久化（`monument_timers.json`、`round_state.json`），中断重启靠它续打 | R/W（`StateManager`） | 运行时自动创建（**release 包不含**） |
| `logs/` | 运行日志与验收截图：`maafw.log`（框架写）+ `logs/smoke/*.png`（`save_image_unicode` 写） | W 只写 | 运行时自动创建（**release 包不含**） |
| `docs/` | 架构与使用文档（本文件） | 只读 | 011 新增 |
| `scripts/build_release.py` | 打包：`dist/MaaAethric_v1.0_win64.zip`，含 `runtime/`（精简 Python 3.12 + cv2/numpy/maa/strenum）、`resource/`、`config/`、`docs/`、`start.cmd`、`README.md`、`CHANGELOG.md`，排除 `logs/ state/ screenshots/ __pycache__/ .git/` | W `dist/` | 011 新增（已可用，`--no-runtime` 可打瘦包） |

## 二、当前已实现功能清单

| 功能 | 实现位置 | 关键阈值 / 说明 |
|---|---|---|
| 7 阶段无人值守主循环 | `main.py:run_unattended_loop` | Phase 1 开 4 碑 → Phase 2 日常槽位 → Phase 3~6 清怪/选箱/头目/离开 → Phase 7 冷却监控 → 新一轮 |
| 开机画面自检与断点续打 | `main.py:inspect_live_screen`、`custom/maa_custom.py:classify_screen_state` | 分 `overworld/combat/monument_room/daily_modal/other_modal`；已在关卡内直接接 Phase 2 |
| 左侧地点抽屉直达切碑 | `TravelToMonumentAct._jump_via_drawer` / `_find_drawer_row` | 抽屉 ROI `(0,40,360,1140)`；展开点 `(28,700)`；关抽屉 `(360,1195)` |
| 世界地图模板匹配 + 各碑偏移落点 | `match_map_template`、`MONUMENT_MAP_META`、`_click_pin_after_drawer_jump` | 偏移 瓦肯(264,190)/以斯拉(-60,-60)/索尔(310,184)/狄蜜特(81,195)；匹配阈值 0.84 |
| 面板变体兜底（双卡 / 单卡 / 无浮窗） | `SelectEventCardAndOpenAct.run`、`find_resume_button`、`_monument_entry_cards_open` | 双卡点下方活动卡；单卡「大纪念碑…继续」点「继续」；寻路终点在门内直接接选卡 |
| 小地图石台连通图 BFS 寻路 | `custom/vision_utils.py:extract_minimap_platform_graph`、`custom/floor_navigator.py:replan_platform_bfs` | 台面积≥3000 px；宽颈≥225 px、邻接重叠≥18 px、最大间隙 95 px；BFS 走 4 向邻接 |
| 绿边活动怪残留检测 | `detect_minimap_green_monsters` | 绿判据 `G>170 且 G-R>80 且 G-B>80`；28×28 膨胀 + 面积≥220；同怪碎片聚类 60 px |
| 清层三源确认（防漏怪） | `FloorNavigator.sync_from_minimap_graph` | 需连续 2 帧可信零绿边 + 怪点队列清空；脏帧拒收，必要时仲裁放行 |
| 战后及时核图（消横跳） | `ExploreNormalFloorAct._should_verify_after_battle` / `_post_battle_verify` | 视野无怪标签且目标在当前/相邻台 → 直接开图；首帧 0 怪就地补第 2 帧 |
| 长按进战 3 次熔断 | `PressToFightConfirmAct.run`、`PressToFightReco.analyze` | 连续 3 次未就绪即中止；抑制 8→16→32→60 s；已在战斗面板则 0 次补按 |
| 13 层普通模式拦截（ModeCheck） | `RecordTimerAndLeaveAct.run`、`is_wrong_monument_mode`、`main.py` Phase 2 两处 | 进图后 `总层数 > expected_floors` 即退塔判失败；单卡「继续」续上残留局也拦 |
| 阵亡跳过 | `CombatDefeatSkipAct.run` | 标记该碑本轮跳过 → 点阵亡页 → 退塔回大地图，绝不无限重进 |
| 卡死 / 空转 / 步数三道熔断 | `main.py`（`fast_return_streak`、`empty_round_streak`）、`ExploreNormalFloorAct._handle_step_overflow` | 连续 6 次 <60 s 空转退塔；连续 3 轮无进展停机；单层步数 240 上限先小地图终检 |
| 优雅退出 | `RuntimeHub.should_stop`、`check_stop_signal` | `Ctrl+C`（0.2 s 响应）或根目录 `STOP.txt`；退出前落 `state/` |
| 独立冷却计时器 + 抽屉回写 | `StateManager.record_monument_opened` / `sync_remaining_from_game` | 每碑 3600 s；抽屉显示的剩余分钟回写本地，消除本地/服务器漂移 |
| 四路不重复 | `ChooseUniquePathAct.run`、`StateManager.pick_unused_path` | `used_paths` 落 `round_state.json`，一轮内不重复同一之路 |
| 选箱 4 级优先级 | `ChestPriorityReco` + `select_best_chest`、`SelectAndOpenChestAct` | 钥匙 > 欧币 > 材料 > 中间兜底；点门前强制静置 950 ms 防跳过 |
| 第 12 层最终头目 | `BossFloorStepAct` | 不打开小地图，直走 `↑` → 点「最终头目」→ 长按 1650 ms |
| 战斗循环（打堡垒） | `SummonCountReco`、`CombatCastFortressAct` | 默认不数召唤物（`enable_summon_check=false`）；技能 OCR「堡垒」，首回合缓存按钮坐标 |
| 点击 / 长按 / 步间抖动 | `configure_interaction_jitter`、`install_click_jitter`、`jitter_offset` | 点击 ±6 px（避开底部圆钮）、长按 ±120 ms、步间 20~80 ms；离线单测恒不抖 |

## 三、以后新增一个模式（混怪 / 爬塔 / WRB）要动哪几个文件

原则：**底座不认识任何具体玩法**；模式差异只允许落在模式配置里，必要时再加「模式专属动作模块」。

| 要动的文件 | 做什么 | 是否必需 |
|---|---|---|
| `config/modes/<mode_id>.json` | 新建模式配置：`mode_id`（必须与文件名一致）、`display_name`、`expected_floors`、`entry_card`（取值集合含 `event_lower`/`default_upper`，**当前只有 `event_lower` 有行为实现**，`hub.entry_card` 已接入但还没有分支消费）、`clear_policy`（同样只声明，行为仍走小地图绿边清怪）、`monument_order`、`four_paths`、`cooldown_seconds`、`drawer_entry` | 必需 |
| `custom/modes.py` | 若新模式的 `entry_card` / `clear_policy` 取值是新的，把它加进 `KNOWN_ENTRY_CARDS` 等已知集合与校验（只改常量与校验，不改合并逻辑） | 视情况 |
| `custom/<新模块>.py` | 新模式专属识别/动作（例如混怪模式的「多波次清怪判据」、爬塔的「层数递增」）；写完在 `custom/maa_custom.py:register_all_custom_components` 的 `recognitions`/`actions` 字典登记 | 视情况 |
| `resource/pipeline/<新流程>.json` | 流程与 12 层活动碑不同（新节点、新扇出顺序）时才加；`main.py` 里按模式选入口任务名 | 视情况 |
| `main.py` | 只有「流程入口不同」时才加分支（如按 `hub.mode_id` 选 `ClearActiveMonument` 还是 `<NewMode>Step`）；参数校验一律放 `custom/modes.py` | 视情况 |
| `resource/samples/` | 新模式的实机截图样本，单测要用 | 视情况 |
| `docs/ARCHITECTURE.md` | 更新本文的目录表、功能表、阈值表 | 必需 |

**硬约束：新增模式不得改动 `event_monument_12f` 的任何代码路径。**
判定标准（PR 自查）：不带 `--mode` 启动时，`expected_floors/entry_card/clear_policy/monument_order/four_paths/cooldown_seconds` 与 v1.0 完全一致；`start.cmd --test-all` 12 组仍全绿；新模式只新增文件/新增分支，不修改既有函数体。
另外 `config/user.json` 只允许用户覆盖公共段（`adb/combat/exploration/interaction/monument`），**不允许**塞模式语义字段，否则升级会与 `config/modes/` 打架。

## 四、关键阈值与实测由来

| 阈值 | 数值 | 为什么是这个数（出处） |
|---|---|---|
| 绿边同怪碎片聚类半径 `MINIMAP_MONSTER_MERGE_PX` | 60 px | 009 实测（`logs/smoke/009/measure_greendots2.py`）：同怪碎片间距 35.6/37.6/37.7/44.4 px，两只真怪最近 116.4/144.0/148.5/171.1 px。45 px 会漏合 48.5 px 那一对（该帧多报 1 只怪），60 落在两者之间且组质心最多漂 22 px 仍有 34 px 余量 |
| 清层确认 `zero_parse_streak` | ≥2 帧 | 单帧不可信：实测相邻两帧出现「绿边怪 2@[4,5]」→「0@[]」，按单帧判清层会漏怪直接点门 |
| 抽屉假冷却 `DRAWER_READY_MAX_CD_MIN` | 2 分钟 | 游戏冷却到点后列表仍常驻显示「1 分钟」；所以 0/1 分钟都算就绪，≥2 分钟才算真冷却 |
| 世界地图底部避让 `PIN_CLICK_Y_MAX` / `PIN_LEFT_ZONE_*` | 1040 / x<270、y≤1160 | 底部只有中下 X(≈359,1195) 与右下 ◇(≈559,1197) 两个圆按钮不可点（半径 95 px），左下方是空地图可点到边 |
| 长按进战熔断 `PRESS_TO_FIGHT_MAX_NOT_READY` | 3 次 | 009 run2 第 5 层连按 42 次、每次白等 2.45 s 共 103 s 全浪费；3 次约 7 s 内能确定「这次没进去」 |
| 熔断抑制时长 `PRESS_TO_FIGHT_SUPPRESS_SEC` | 8→16→32→60 s | 递进是为了既给慢加载留余地，又不至于卡在同一个确认页无限连按 |
| 楼层标题容错 `parse_room_floor` | `II→11`、`I3→13`、`O→0` 等 | 13 层碑把 11 画成 `II`、13 画成 `I3`，旧 OCR 读成「房间 1 OF 12」后状态机原地空转两小时（008） |
| 玩家头像阈值 `MINIMAP_PLAYER_MIN_SCORE` | 0.45 | 实机房间 11 出现 score=0.495 的低光/缩放偏差；非小地图画面先由 `is_minimap_open()` 拦截，低阈值不会在房间/大地图误报 |
| 单层步数上限 / 预警 | 240 / 45 步 | `config.json:exploration`；实测正常层 6~16 步，240 是「寻路彻底失效」的兜底，触发后先小地图终检再决定过层或退塔 |
| 开图无进展 / 单层开图硬上限 | 6 次 / 40 次 | 连续 6 次开图既无击杀也无有效位移才是卡死信号（总数只兜底），杜绝 153 次空转那种死循环 |
| 卡死熔断 `fast_return_streak` | 连续 6 次 <60 s | 13 层碑变体里楼层号识别不稳时 `ClearActiveMonument` 会快速返回而不推进，靠它强制退塔 |
| 防空转停机 `empty_round_streak` | 连续 3 轮 | 只在「四碑都就绪却打不出去」时累计；四碑全在冷却走 Phase 7 正常等待，不自杀 |
| 世界地图多尺度 `MAP_MATCH_SCALES` | 1.0/0.5/0.75/1.25/1.5，阈值 0.84 | 游戏冷启动后地图渲染是旧基准整 2.0 倍（scale 2.00 处 0.905，2.05 掉到 0.733 → 整数倍渲染）；整倍缩放用最近邻，偏移按命中尺度等比缩放 |
| 长按毫秒数 | 1650 ms（开碑/进战同款） | 低于 1600 ms 实测偶发不被识别；抖动 ±120 ms 后仍保底 1530 ms |
| 选箱静置 `chest_ui_settle_ms` | 950 ms | 点「开启之门」后界面淡入未完成时点击会被跳过，950 ms 是实测稳定值（下限 800） |
| 交互抖动 | ±6 px / ±120 ms / 20~80 ms | 按钮安全范围内随机偏移且不越界；离线单测恒不抖，保证可复现 |
| 受阻边封锁 TTL `BLOCK_TTL` | 6 s | 方向键在镜头平移/面板淡入时会瞬时判暗，永久封锁会把唯一通路锁死（实测 BFS 从第一帧就无路） |

## 五、运行期数据流（一次「单步闭环」到底发生什么）

启动链：`start.cmd` → `main.py:main` → `load_config(--mode)`（`config.json` → 模式 json → `user.json` 深合并）→ `build_maa_engine`
（`Tasker.set_log_dir(logs/)`、建 `RuntimeHub`、`register_all_custom_components`、`resource.post_bundle(resource/)` 装 Pipeline 与 OCR 模型、连 ADB）
→ `inspect_live_screen` 开机自检 → `run_unattended_loop`。

单步闭环 `ExploreNormalFloorAct.run`（房间 2~11 的每一「步」都走这一遍，顺序固定）：

1. 有「离开纪念碑」二次确认框就先点「确认」；
2. 步数熔断：到 240 步先落诊断图 + 小地图终检，再由「门口可见就过层 / 否则退塔」收尾；
3. 卡顿护栏：连续无新格子先重定位，再无效就熔断；
4. 需要重定位时打开整层小地图 → 连采几帧取台数最多的一帧 → 关图 → `FloorNavigator.sync_from_minimap_graph` 重建石台图并跑 BFS；
5. 扫当前视野的怪标签：命中就点标签进战，进战成功后在内存队列里扣掉该台的 1 只怪；
6. **战后及时核图**：视野没有合法怪标签且剩余目标在当前/相邻台 → 直接开图核对；首帧 0 怪就地补第 2 帧；
7. 读左下十字键亮暗 → `next_platform_move` 给方向 → 点一步 → 用背景位移 + 最近 6 帧比对判「真位移 / 撞墙 / 幻影回弹」，真位移才推进台号；
8. 已确认 0 残怪 → 找「开启之门」点掉过层；当前台没有门就沿 BFS 换台再找。

每层结束 `sync_floor` 打一行 `[FloorSummary]`（步数 / 小地图定位次数 / 用时 / 分项等待），这是性能回归的主要数据源。

## 六、状态文件与不变量

`state/monument_timers.json`（`StateManager` 写，UTF-8 无 BOM）：

| 键 | 含义 |
|---|---|
| `cooldown_seconds` | 每碑独立冷却秒数（默认 3600） |
| `monuments.<碑名>.opened_at` / `.opened_iso` | 确认进图（房间 1 OF 12）的时刻；抽屉显示的剩余分钟会经 `sync_remaining_from_game` 回写 |

`state/round_state.json`：

| 键 | 含义 |
|---|---|
| `round_id` / `phase` / `updated_at` | 轮次号、当前阶段（`opening`/`clearing`/`cooldown`）、落盘时间 |
| `opened_monuments` / `completed_monuments` / `failed_monuments` | 本轮已开 / 已通关 / 翻车跳过（翻车的碑本轮不再重进） |
| `used_paths` / `monument_path_map` | 四路去重与本轮每碑走过的之路 |
| `current_monument` | 当前正在打的碑，阵亡与计时器都靠它定位 |

改代码时必须守住的不变量：

1. **Pipeline 节点名 ↔ 注册名严格一致**：`resource/pipeline/*.json` 里的 `custom_recognition` / `custom_action` 必须在 `register_all_custom_components` 的字典里，否则 `post_bundle` 阶段直接抛错不启动。
2. **所有路径走 `BASE_DIR`**：新增读写一律 `BASE_DIR / ...`，不要写 `E:\` 绝对路径，否则发布包搬目录就废。
3. **离线单测不产生实机副作用**：`hub.is_live=False` 时抖动归零、`wait_*` 立即返回、不写 `logs/smoke`；单测只许用 `resource/samples/` 与 `logs/smoke` 的历史样本。
4. **写盘一律无 BOM UTF-8**：`state/` 由 `save_json_utf8_nobom` 写，手工改完也要保持，否则 `load_json_utf8` 的容错会掩盖问题。
5. **不在底座里写具体碑名/层数**：碑名清单、层数、四路、冷却秒数只能来自模式配置；`MONUMENT_MAP_META` 只允许放「世界地图视觉标定」这类与玩法无关的常量。
6. **任何「等待」都要可中断**：实机等待一律用 `hub.sleep` / `interruptible_sleep`，别用 `time.sleep` 长睡，否则 `Ctrl+C` 与 `STOP.txt` 会失效。

## 七、常见改动索引

| 想改什么 | 改哪里 |
|---|---|
| 换模拟器端口 / 关掉 MuMu EmulatorExtras | `config.json:adb`（`user.json` 也可覆盖） |
| 换主力技能（不止「堡垒」） | `config.json:combat.skill_keyword` + `skill_fallback_roi` |
| 调清怪节奏（步数/开图熔断） | `config.json:exploration` |
| 调点击抖动幅度 | `config.json:interaction` |
| 加一座新纪念碑（同模式换皮） | `config/modes/<mode>.json:monument_order` + `resource/image/map_*.png` + `custom/maa_custom.py:MONUMENT_MAP_META` 的模板名与偏移 |
| 改进门选哪张卡 | 模式 json 的 `entry_card`；取值集合与校验在 `custom/modes.py:KNOWN_ENTRY_CARDS` |
| 改小地图识别灵敏度 | `custom/vision_utils.py` 顶部常量（面积/颈宽/间隙/聚类半径） |
| 改寻路策略（BFS 换 DFS、加权重） | `custom/floor_navigator.py:bfs_shortest_path` / `_choose_target_platform_set` |
| 加一条新 Pipeline 分支 | `resource/pipeline/*.json` 加节点 + `custom/maa_custom.py` 注册 + `main.py` 里挂进 `next` 扇出 |

## 八、性能与验收基线（v1.0 实测）

| 指标 | 数值 | 出处 |
|---|---|---|
| 单层耗时（房间 2~11） | 76~80 s/层（008 基线 94~102 s） | `logs/smoke/010/rotation_run6/run7_summary.json` |
| 整体层均（含第 1/12 层） | 68.9 s（run6）/ 73.2 s（run7） | 同上 |
| 单座 1→12 层完整通关 | 15.3 / 18.2 分钟（含进碑） | `logs/smoke/009/report_009.md` |
| 单测 | `start.cmd --test-all` → 12 组、EXIT=0 | `logs/smoke/010/testall_final.log` |
| 已知硬阻塞 | 角色血量见底时会一直打一直死（脚本不自动喝药） | `logs/smoke/010/hp_check.png` |

## 九、012 体检修复（v1.0.1）

| 修复 | 位置 | 要点 |
|---|---|---|
| 零进展轮次判定 | `main.py:classify_empty_round` | 必须「四碑全在冷却」才算正常等待；任一碑就绪却打不出去要计入空转，否则 0 间隔满速空转 |
| 中文路径安全 IO | `custom/vision_utils.py:imread_utf8 / imwrite_utf8` | 全项目禁止直接 `cv2.imread/imwrite`（中文路径静默返回 None），统一走这两个封装 |
| 模式合并优先级 | `custom/modes.py:apply_mode` | 顺序 `config.json → config/modes/<id>.json → config/user.json`，模式值**覆盖**而非 setdefault；`user.json` 可切 `mode_id` |
| 层数双向校验 | `custom/maa_custom.py:is_wrong_monument_mode` | `tot != expected`（层数未知放行），防止 13 层模式误进 12 层拦不住 |
| 同名函数去重 | `custom/maa_custom.py:has_leave_room_button` | 历史上两份定义后者覆盖前者，合并为一个带 `threshold=0.72` 的版本 |
| 机器路径清理 | `config.json` / `main.py:resolve_adb_tools` | adb 路径默认留空走自动探测，本机路径写进不进包的 `config/user.json` |
| 打包与落盘加固 | `scripts/build_release.py` / `custom/state_manager.py` | zip 带顶层目录、校验 `runtime/python3*.dll`、状态 JSON 用 `.tmp` + `os.replace()` 原子写 |

## 十、013 桌面客户端（v1.1）

**定位：纯薄壳。** 它不属于自动化链路，删掉 `gui/` 与 `MaaAethric.vbs` 后 `start.cmd` 行为与 v1.0.1 完全一致；反过来它也不 import `cv2` / `maa`，不知道任何战斗或寻路细节。

| 路径 | 职责 | 依赖 |
|---|---|---|
| `MaaAethric.vbs` | 双击入口：`cd` 到自身目录，用 `runtime\pythonw.exe`（回落 `.venv` / PATH）**隐藏窗口**启动 `gui\server.py` | Windows Script Host |
| `gui/server.py` | 本地 HTTP 服务（`127.0.0.1:0` 随机端口）+ `ChildRunner` 子进程托管 + 心跳看门狗 + 单实例锁 + Edge `--app` 开窗 | 仅标准库 |
| `gui/static/index.html` `app.js` `style.css` | 暗色单页前端：主控台 / 参数设置 / 关于·架构 | 无构建步骤，原生 JS |
| `gui/test_gui.py` | `--test-gui` 自检（69 项断言） | 标准库 + 替身子进程 / 替身浏览器 |

### 10.1 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/ping` `/api/status` `/api/modes` `/api/config` `/api/logs?since=N` | 只读：状态、模式目录、有效配置、增量日志（环形缓冲 3000 行，落盘 `logs/gui-YYYYMMDD.log`） |
| POST | `/api/heartbeat` | 前端每 2 秒一次；心跳只用于「窗口是否还在」的判活，不再单独触发停机 |
| POST | `/api/shutdown?src=unload` | `pagehide`/`beforeunload` 的 `sendBeacon`：只记提示，等心跳真空 + 窗口消失才收尾（F5 刷新不会关服务端）；不带 `src` 的 `/api/shutdown` 是显式退出 |
| POST | `/api/start` `{mode}` | `python -u main.py --mode <id>`，stdout/stderr 合并进日志缓冲 |
| POST | `/api/stop` `/api/kill` | 优雅停止（写 `STOP.txt`，超 8 秒强杀）/ 立即强杀（`taskkill /F /T`） |
| POST | `/api/action/open-once` `{monument}` / `/api/action/test-all` | 单碑测试 / 运行自检，同样走子进程与日志管道 |
| POST | `/api/config` | 白名单校验后**原子写 `config/user.json`**；`config.json` 与 `config/modes/*.json` 只读，自检用 SHA-256 核对字节不变 |

### 10.2 生命周期与不变量

1. **单任务**：`ChildRunner` 同一时刻只允许一个子进程，避免两个主循环抢同一个模拟器。
2. **无窗启动**：子进程用 `CREATE_NO_WINDOW` + `STARTF_USESHOWWINDOW(SW_HIDE)`，pythonw 后端不会再为它弹黑框。
3. **无孤儿（v1.1.1 重写）**：看门狗三重判活——bot 子进程在跑时**绝不退出**；窗口标题 `MaaAethric*` 可枚举（`EnumWindows`）或浏览器进程还活或页面心跳 < 6 秒都算窗口还在；三者都消失并连续确认 3 秒才收尾（写 `STOP.txt`，`RuntimeHub.should_stop` 每 0.2 秒轮询 → 等 8 秒 → 强杀 → 删 `STOP.txt`）。启动有 12 秒宽限，防 Edge 启动器把活移交给已开窗口后自己退出被误判；`--test-gui` 用替身子进程与替身浏览器覆盖「心跳停摆不误杀」「浏览器进程退出后收尾」两条路径。
   后台节流：`open_app_window()` 给 Edge 加 `--disable-background-timer-throttling` / `--disable-renderer-backgrounding` / `--disable-backgrounding-occluded-windows`，最小化后心跳仍按 2 秒走。
   日志：`append_log()` 落盘全量，仅前端缓冲过滤 `after convert, x_point:` / `x: .., y: .., width: .., height: ..` / `nemu_connect` / `connect not same day` / `product: MuMuPlayer` 五类噪音。
4. **单实例**：`state/gui.lock` 记 `pid + port`；再次双击时若锁里的 pid 存活且端口 `/api/ping` 可达，只把已有窗口叫到前面，不起第二个服务。
5. **不动核心**：GUI 只读 `state/` 与 `config*`，唯一写操作是 `config/user.json`（外加自家 `state/gui.lock` 与 `logs/gui-*.log`）。

### 10.3 自检与验收

```bat
start.cmd --test-gui     :: 69 项：接口契约 / 配置隔离 / 启停 / 强杀 / 噪音过滤 / 心跳停摆不误杀 / 浏览器退出收尾
start.cmd --test-all     :: 含 GUI 薄壳自检（客户端发起的 --test-all 会自动跳过本轮防止递归）
```

界面验收走真实窗口截图，不看产物断言：主控台（四碑卡片 + 本轮进度 + 实时日志）与参数设置页各一张。
