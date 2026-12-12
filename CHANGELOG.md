# CHANGELOG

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
