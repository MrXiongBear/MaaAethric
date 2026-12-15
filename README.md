# MaaAethric v1.3.0 · 活动纪念碑与本地副本

### 自动打本地副本

在 720×1280 竖屏中站到麦若普斯的纪念碑公会附近，关闭游戏的「浓缩状态」。双击 `MaaAethric.vbs`，从主控台下拉框选择「自动打本地副本」，点击「开始挂机」。默认玩法仍是 12 层活动纪念碑。

程序打开「显示副本」，检查并尝试免费切换「御夫座-贝奥武夫 / 强袭者」，进出公会绑定复活点。请预先解锁职业并保留现有技能栏和小魔力药水。结束后保留游戏内的图层、职业和复活点。只巡查公会周边已召唤的私人目标，跳过冷却，不购买物品或使用召唤卷轴。

在副本战斗中先开启欧坦尼护盾，按当前技能用狂暴 III 逐回合压血。已有 1 血时跳过压血。流血、中毒等持续掉血状态优先喝小魔力药水。低血默认采取保护，可能高于 1 血。勾选「本次允许压血时战败一次」后可继续压血直至战败，复活后换目标。战败会使原目标冷却，任何策略都不能保证存活。

每次巡查最多 8 场、2 次战败、40 分钟、100 瓶药，每场最多 160 回合。识别不明时停止并保留 `logs/smoke/raid/unknown.png`。本次统计在 `state/local_raid.json`，与纪念碑分开。

> **v1.2.0（2026-12-15）** 战败后确认返回大地图再跳过当前碑。遇到无法识别的结算页会停机，现场图保存在 `logs/smoke/unknown_modal.png`。

> **v1.1.5（2026-12-14）** 修正领完宝箱后重复选箱、同一石台误点后漏打镇守者、退塔确认和继续旅程按钮偏移。离线自检使用独立状态和失败截图。只想实机验证一轮时可用 `start.cmd --one-round`，冷却结束切到第 2 轮时会自动停止。

基于 **MaaFramework v6.0.0（Pipeline JSON + Python Custom Recognition/Action）** 构建的《Hero of Aethric》活动纪念碑全自动无人值守挂机系统。

> **v1.1.4（2026-12-13）**：修 v1.1.3 实机跑出来的「弹窗动画抢跑」——`ClickMonumentFloatingTag` 的 `post_delay` 只有 300ms，弹窗顶部「大纪念碑」刚画出来就触发了进门动作，下半截活动卡与「长按进入」还没渲染，去掉盲点后首帧扫不到就判失败（索尔、狄蜜特各连栽两次）。现在进门动作先等弹窗内容就绪（最多 2.5s，每 0.35s 重截一帧，命中下卡文案/「默认模式」/「长按进入」/粉色按钮/「继续」任一即算就绪，再稳 0.25s 才定位），超时才放弃并落盘 `live_modal_locate_failed.png` + 打印该帧 OCR 全文。详见 [CHANGELOG.md](CHANGELOG.md)。
>
> **v1.1.3（2026-12-13）**：修实机抓到的「以斯拉误进 `房间 1 OF 13` → 退塔失败 → 整夜空转」连环 Bug。① 进门双选项改按 OCR 命中的下卡文案定位、其次用「长按进入」按钮实时 `y` 反推，不再硬点固定 `880`；② 退塔弹窗模板漏检时补 OCR 兜底点「确认」，并修正确认框被误判成 `monument_complete`；③ 退塔连试 3 次仍失败即保存现场截图并安全停机；④ 抽屉冷却补上「小时」解析。
>
> **v1.1.2（2026-12-13）**：修实机 v1.1.1 第 5 层日志抓到的「不可信帧吞掉击杀账」Bug——拒帧时 `kills_since_sync` 被清零，基准怪数冻在首帧最大值，6 只怪全清完还要在 P2↔P3 横跳 26 秒才触发仲裁；同时让连续递减帧的基准跟进收敛，并堵住封边后格级兜底继续往回跳。
>
> **v1.1.1（2026-12-12）**：修实机 v1.1 暴露的 1 个必现崩溃（Phase 2 模式校验 `NameError`）、2 个核心逻辑 Bug（「有怪却判定 0 绿边残留」死循环、楼层护栏被单帧误读锁死）与 2 个桌面客户端体验问题（切后台被判「本地服务已断开」、日志坐标噪音刷屏）。
>
> **v1.1（2026-12-12）**：在 v1.0.1 稳定基线上新增**桌面客户端**。双击 `MaaAethric.vbs` 弹出 MAA 风格暗色窗口，四碑状态、倒计时、启停、参数与实时日志都在界面里；核心探索/战斗/进碑逻辑与 v1.0.1 一致。
>
> 命令行/无人值守仍然走原来的入口：`start.cmd`（默认启用：左侧抽屉直达切碑 · 小地图石台 BFS 清怪 · 战后及时核图 · 长按进战 3 次熔断 · 阵亡跳过 · `Ctrl+C`/`STOP.txt` 优雅退出）。

### 绿色便携版（免装 Python）

发布包在 `dist\MaaAethric_v1.3.0_win64.zip`，完整解压后双击 `MaaAethric.vbs` 打开桌面客户端。包内自带精简 Python 3.12 运行时与 OCR 模型。

```bat
:: 解压后目录里直接跑（不需要装 Python / 不需要 pip install）
start.cmd                 :: 无人值守挂机（命令行）
start.cmd --test-all      :: 全部离线单测与桌面自检
start.cmd --test-raid     :: 只回放本地副本
start.cmd --list-modes    :: 看有哪些玩法模式
```

### 桌面客户端（v1.3.0）

双击根目录的 **`MaaAethric.vbs`**：

- 不弹黑框 CMD（用 `runtime\pythonw.exe` 起后端），直接弹出约 1020×700 的独立桌面窗口（Edge `--app` 模式，无地址栏）；
- 顶部可切换**主控台、参数设置、关于**三个页面。
- 主控台右上角可以开始或停止挂机。点击“…”可单碑测试、运行自检或强制终止。日志选择“全部”可查看近期详细输出，点击文件夹图标可查看完整日志文件。
- 参数设置：ADB 地址、自动探测、MuMu 极速截图、模拟器序号、技能关键词、宝箱优先级、默认模式，保存**只写 `config/user.json`**；
- 切后台/最小化不会误判断开：Edge app 窗口带禁用后台节流的启动参数，后端按「窗口标题可枚举 / 浏览器进程存活 / 页面心跳新鲜」三重判活；**bot 挂机中绝不因为心跳抖动自杀**；
- 关窗即收工：窗口关闭（或 `pagehide` 后心跳真空并被连续确认）后端自动优雅停机，**不会残留 `python.exe`**；万一窗口先没了、bot 还在跑，会等这一轮 bot 正常收尾后再退出，重开一次 `MaaAethric.vbs` 就能把窗口接回来；
- 后端只绑随机空闲端口 `127.0.0.1:<port>`，并带单实例锁，误双击第二次只会把已有窗口叫到前面。

命令行等价入口：`python gui\server.py`（加 `--no-browser` 只起服务不开窗）。

可写数据（`logs\`、`state\`、`config\user.json`）由程序在解压目录内自动创建；升级发布包时整目录覆盖不会动 `config\user.json`。架构、各文件职责、新增模式要动哪些文件见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)，版本变化见 [CHANGELOG.md](CHANGELOG.md)。

---

## 一、目录结构

```text
MaaAethric\
├── config.json                     # 集中配置文件（ADB端口/冷却/召唤物阈值/宝箱优先级等，UTF-8无BOM）
├── main.py                         # 命令行入口、主循环和受控运行
├── tests/                          # 回放、自检调度与回归断言
├── start.cmd                       # Windows 一键启动脚本（纯 ASCII + CRLF + 无 BOM）
├── MaaAethric.vbs                  # 桌面客户端启动器（pythonw 静默起 gui/server.py，双击无黑框）
├── gui/                            # 桌面客户端薄壳（纯标准库，不 import cv2/maa）
│   ├── server.py                   # 本地 HTTP 服务 + 子进程托管 + 心跳看门狗 + 单实例锁
│   ├── static/                     # 暗色前端（index.html / app.js / style.css）
│   └── test_gui.py                 # --test-gui 自检（接口/配置隔离/启停/关窗清理）
├── README.md                       # 中文使用与微调说明文档
├── custom/                         # Python 自定义识别器与动作核心模块
│   ├── __init__.py
│   ├── state_manager.py            # 1小时独立冷却计时器 & 轮次四路不重复持久化（UTF-8无BOM）
│   ├── vision_utils.py             # 召唤物红条计数/十字键亮暗/小地图绿边怪/宝箱4级优先级算法
│   ├── floor_navigator.py          # 普通层(2~11层)房间连通拓扑记忆图与 BFS/DFS 遍历器
│   ├── maa_custom.py               # MaaFramework CustomRecognition / CustomAction 注册中心
│   ├── engine.py                   # 引擎、设备、启动检查和中断
│   ├── runtime.py                  # 运行上下文与输入工具
│   ├── screen_state.py             # 画面识别、楼层校验和退塔
│   ├── overworld.py                # 世界地图、抽屉、日常活动与冷却
│   ├── monument_entry.py           # 进门选卡、长按与计时
│   ├── combat.py                   # 战斗与胜负结算
│   ├── floor_explore.py            # 石台探索、宝箱、头目和通关
│   └── mock_controller.py          # 离线实机截图单元测试控制器
├── resource/                       # MaaFramework 标准资源包
│   ├── pipeline/
│   │   ├── overworld.json          # 大地图跑图开4碑 & 日常活动槽位进入任务流
│   │   ├── floor.json              # 纪念碑 1~12 层选路/清怪/选箱/头目/战斗总控任务流
│   │   └── unit_tests.json         # 单模块自动化测试专用 Pipeline 节点
│   ├── image/                      # 实机截取的 720p 无损模板素材（世界地图4碑/方向键/按钮）
│   └── model/ocr/                  # MaaCommonAssets ppocr_v4 zh_cn 本地离线 OCR 模型
├── state/                          # 运行时持久化状态（支持中断重启无缝恢复）
│   ├── monument_timers.json        # 4座纪念碑各自独立的 opened_at 时间戳
│   └── round_state.json            # 本轮开启/通关/翻车记录与 used_paths 四路去重记录
└── logs/                           # MaaFramework 运行日志与实机验收截图 (logs/smoke/)
```

---

## 二、快速启动与单模块测试

### 1. 游戏与模拟器准备
1. 启动 **MuMu 12**（简体中文界面，竖屏分辨率如 `720x1280` 或 `1080x1920`，脚本自动按 MaaFramework `720p` 短边标准缩放）。
2. 游戏内切好**召唤师**（穿戴减冷却饰品，战斗技能面板**第二排左侧**放置 **`堡垒 III`**），角色停留在 **`麦若普斯`** 大地图区域（确保背包有足够 `骷髅钥匙`）。

### 2. 一键启动无人值守挂机
直接双击运行 `start.cmd`，或在终端执行：
```bat
start.cmd
```
脚本会自动通过 `MuMuManager.exe adb -v all` / `adb devices` 探测 MuMu 12 端口（优先 `127.0.0.1:16384`）并启动 7 阶段全自动循环。按 `Ctrl + C` 可随时安全停止，进度实时保存在 `state/` 中。

### 3. 单模块测试与实机探测命令
```bat
:: 1. 测试召唤师战斗：左半区独立红血条计数（剔除玩家三血条）、<3 逃跑重随、>=3 点堡垒 III、胜利继续
start.cmd --test-combat

:: 2. 测试普通层：十字方向键亮暗检测、怪物标签过滤（跳过地面金宝箱）、小地图绿边怪残怪校验与拓扑 BFS
start.cmd --test-floor

:: 3. 测试过层三选一宝箱（砥砺前行）：钥匙 > 欧币 > 材料 > 中间兜底 4 级优先级选择
start.cmd --test-chest

:: 4. 测试第 12 层最终头目：直走向上(↑)、点击最终头目、长按进入战斗、离开纪念碑及无 BOM 状态持久化
start.cmd --test-boss

:: 5. 一次性运行全部四大单模块单元测试
start.cmd --test-all

:: 5.1 单独运行 P0 回归：通用「长按进入战斗」确认页 / 任意楼层进塔 / ScreenGuard 不静默退出
start.cmd --test-confirm

:: 6. 连接当前运行中的 MuMu 12 探测 ADB 端口、分辨率并执行实时画面自检与 OCR 校验
start.cmd --probe-live

:: 7. 重置本轮 round_state.json 后从 Phase 1 全新启动
start.cmd --reset-state

:: 8. 受控单步实机验证（不进死循环：在房间内则断点接管单步；在大地图则只开指定纪念碑并离开回大地图后即刻退出）
start.cmd --open-once 以斯拉纪念碑

:: 9. 桌面客户端薄壳自检（接口契约 / 配置隔离 / 子进程启停 / 关窗无心跳自动清理）
start.cmd --test-gui
```

> **紧急优雅停机**：运行中按 `Ctrl + C`（0.2 秒非阻塞即时响应），或在程序目录新建空文件 `STOP.txt` 即可通知 MaaFramework 立即中断当前动作并安全保存状态退出。

---

## 三、配置项与微调指南 (`config.json`)

所有参数均集中在 `config.json`（修改后保存为 **UTF-8 无 BOM**）：

| 配置路径 | 默认值 | 说明与微调建议 |
| :--- | :--- | :--- |
| `adb.adb_path` | MuMu 自带 `adb.exe` | 若更换模拟器安装路径可修改此处 |
| `adb.mumu_manager_path` | MuMu `MuMuManager.exe` | 用于启动时自动执行 `MuMuManager.exe adb -v all` 获取动态端口 |
| `adb.address` | `"127.0.0.1:16384"` | 默认回退端口；若多开固定端口可将 `auto_detect` 设为 `false` |
| `monument.cooldown_seconds` | `3600` | 单座纪念碑独立冷却秒数（1 小时 = `3600` 秒）；若装备变化可按需调整 |
| `monument.open_long_press_ms` | `1650` | 开启纪念碑 `长按进入` 及地图 `旅行至此` 的长按毫秒数（低于 `1600` 实测偶发不被识别，别往下调） |
| `monument.boss_long_press_ms` | `1650` | 第 12 层头目确认页 `长按进入战斗` 的长按毫秒数 |
| `combat.min_summons` | `3` | 开局左半区召唤物独立红血条下限；`< 3` 自动点左下角 `逃跑` 重进重随 |
| `combat.max_rerolls` | `15` | 同一怪物最大连续逃跑重随次数上限，达到上限后强制开打防止极端死循环 |
| `combat.skill_keyword` | `"堡垒"` | 战斗主力点击技能 OCR 关键词；若更换技能可改为对应技能名 |
| `combat.skill_fallback_roi` | `[108, 1020, 150, 95]` | 当 OCR 未检出技能名时的第二排左侧按钮兜底点击区域 |
| `exploration.pickup_ground_chest` | `false` | 普通层地面普通金宝箱拾取预留开关（默认 `false` 跳过 `宝箱` 标签提速） |
| `exploration.chest_ui_settle_ms` | `950` | 点击 `开启之门` 后的强制防跳过等待时间（毫秒，需 `>= 800`） |
| `exploration.chest_priority` | `["钥匙", "欧币", "材料"]` | `砥砺前行` 三选一宝箱匹配优先级，均未命中时自动选择**中间宝箱** |

---

## 四、常见问题与进阶微调

1. **每月轮换新活动时需要改代码吗？**
   - **不需要**。阶段 1 双选项界面采用**固定下方第 2 张活动卡片坐标 `(408, 780)`** 定位，完全不依赖当月活动英文/中文标题；层内清怪基于黑底白框标签排除法 + 小地图亮绿描边（`G > 170, G-R > 80, G-B > 80`）通用检测。
2. **中断重启或重新开始新一轮**：
   - 脚本重启后会自动读取 `state/monument_timers.json` 与 `state/round_state.json` 恢复当前阶段与本轮已选过的四条之路（`used_paths`）。
   - 若手动打完或希望强制重置本轮进度（保留冷却计时器），只需删除 `state/round_state.json` 后重启 `start.cmd`。
3. **安全保护设计**：
   - 在 `日常活动` 槽位界面，代码与 ROI 均对点击横坐标施加了 **`x >= 525` 物理硬断言**，从根本上杜绝误触左侧红色 `移除`（`x ≈ 375~508`）按钮。
   - **长按进战熔断**（v1.0）：连续 `3` 次长按后技能栏仍未就绪即中止长按，`8s → 16s → 32s → 60s` 递进抑制「长按进入战斗」识别，交回房间重扫标签/重定位；画面已是战斗指令面板时直接跳过补按。旧版曾在同一点位连按 42 次白等 103s。
   - **单座 / 单层挂钟熔断**：`--clear-once` 单座 35 分钟上限；单层步数上限见 `config.json` 的 `exploration.max_floor_steps`。
