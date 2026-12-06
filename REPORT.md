# 环网断链改道演练 · 核对报告

- 日期：2026-12-05
- 任务：Flask 单 VLAN 演练——三台成环交换机各接两台主机，固定根桥 + 链路成本选转发树；网页拔插互联线、选源目发帧；按入端口学习 MAC，命中单播、未命中沿树泛洪；每帧每主机最多收一次；换树后首帧必须送达（含旧表项端口仍可转发的情形）；支持清空 MAC 表 / 只删失效项；页面展示逐帧路径、收帧结果与各互联线泛洪帧数；Docker Compose 启动。
- 结论：**功能全部做成；四层自动化核对共 364 项断言/检查全部通过**（内核 255 + API 23 + HTTP 端到端 54 + 浏览器 DOM 交互 32），规定的“学习→断线→未变→改道→维护→接回”序列已实测跑通并落盘证据。**唯一未在本沙箱执行的是 `docker compose build/up`**（环境无 Docker 守护进程且无 root），已用同款 gunicorn 命令本地验证入口。

---

## 一、做成的事项（交付内容与需求对照）

| 需求 | 实现 | 位置 |
|---|---|---|
| Flask 单 VLAN 演练台 | Flask 3 应用，JSON API + 单页控制台，原生 JS/SVG/CSS，无外部 CDN/构建依赖 | `server.py`、`templates/index.html`、`static/` |
| 三台成环交换机、每台两台主机 | S1/S2/S3 环；H1–H6 分别双挂 S1/S2/S3；MAC 为内置地址 | `sim/topology.py` |
| 固定根桥 + 链路成本选转发树 | 根固定 SW1；Dijkstra 根路径成本 + 根端口/指定端口选举（平手比 Bridge ID），阻塞端口不入树 | `sim/tree.py` |
| 网页拔插一条互联线 | SVG 点线、链路表按钮、链路卡片按钮三处入口；`POST /api/links/<id>/toggle`，可显式 `{"up": bool}` | `static/app.js`、`server.py` |
| 选源/目的主机发帧 | 下拉框 + 拓扑点选（源/目模式自动切换）；`POST /api/frames` | 同上 |
| 按入端口学习源 MAC | 每台交换机对每个入帧执行学习/刷新（端口覆盖、计数），轨迹逐帧可见 | `sim/engine.py` `learn()` |
| 命中目的单播、未命中只沿树泛洪 | 有效命中→仅出 learned port；未命中/失效→除入端口外所有树转发端口（含主机口）泛洪 | `sim/engine.py` `arrive()` |
| 每帧目标最多收一次 | 树无环 + `(交换机,入端口)` 处理守卫 + 主机收帧集合去重；120 帧随机拔线压测无重复 | `sim/engine.py`、`tests/test_engine.py` |
| 换树后首帧送达，即使旧表项端口仍可转发 | 换树后按新树实时判定表项失效：端口断/阻塞/不在树，**或端口虽在树上但已不是到目的主机所在交换机的首跳**；失效命中按未命中泛洪改道，源 MAC 学习随即重建正确表项。旧表项保留并标 `stale`，不偷删 | `sim/engine.py` `entry_staleness()` |
| 清空 MAC 表 / 只删失效项 | `POST /api/mac/clear`（可按交换机）、`POST /api/mac/prune`（返回删除清单）；页面两个按钮 + MAC 表面板有效/失效徽标与原因 | `server.py`、`static/app.js` |
| 页面显示每帧路径与收帧结果 | 帧卡片：送达徽标、目的收次、路径链（按泛洪/单播着色）、每主机接受/丢弃/重复状态、逐跳事件轨迹（学习/查表/泛洪/出口/收帧） | `templates/index.html`、`static/app.js` |
| 各互联线泛洪帧数 | 每条链路累计 `flood/unicast/total`；SVG 徽章、右侧统计表、链路控制卡三处展示；每帧另给按链路的副本计数 | `sim/engine.py`、页面 |
| Docker Compose 启动 | `Dockerfile`（python:3.12-slim + gunicorn 单 worker/4 线程 + healthcheck）、`docker-compose.yml`（端口 `${DRILL_PORT:-8000}:8000`、健康检查）、`.dockerignore` | 根目录 |
| 核对并写明结果 | `scripts/verify_drill.py` 一键 HTTP 核对；证据 `verification/`；本报告 | `scripts/`、`verification/` |

### 关键设计：为什么“旧表项端口仍可转发”也不会卡住首帧

初始树 `{L12,L13}`、`L23` 在 S3 阻塞。学习阶段 `H3→H5` 的帧绕根走
`S2-L12-S1-L13-S3`，于是 **S3 学到 `H3 → L13`**。拔下 L12 后新树为
`{L13,L23}`：S3 的 L13 仍是根端口、仍可转发，但 S3 到 H3（挂 S2）的新首跳
已是 **L23**。若按朴素“命中即单播”，`H5→H3` 会从 L13 送到 S1，而 S1 的
`H3→L12` 旧项指向已断的 L12，帧在 S1 泛洪无出口而失败——正是题目要求
防住的情形。本内核把这类表项判为 `stale`（页面 MAC 表显示完整原因），
首帧在 S3 即按未命中沿新树泛洪，经 L23 送达 H3；回源帧 `H3→H5` 又把
S3 的 H3 表项刷新为 L23，之后恢复纯单播。这对应真实 STP 拓扑变化触发
MAC 老化/TC 刷新所要达成的收敛效果，而演练选择保留旧项、显式标失效，
让过程可观察、可手动剪枝。

---

## 二、实测了什么（全部为本次实际执行）

### 2.1 环境

- 沙箱：Linux，Python 3.11.2（初始无 Flask/pip，已用 get-pip 引导 pip 并
  `pip install --user flask==3.1.3`；另装 pyyaml、gunicorn 用于核对）；
  Node v22.23.4（`node --check` 与 jsdom 冒烟）。
- **无 `docker`/`podman` 二进制、无 sudo/root**，故容器构建运行无法在本机执行
  （见待补第 1 条）。

### 2.2 四层自动化核对结果

| 层 | 命令 | 结果 |
|---|---|---|
| 内核不变量 | `python3 -I tests/test_engine.py` | **255 通过 / 0 失败**：初始树角色、学习+断 L12 全序列、关键 stale 陷阱、MAC 剪枝/清空、接回恢复、120 帧随机拔线压测（每帧每主机至多一次）、双线上拔分区不误送达 |
| Flask 路由 | `python3 tests/test_api.py` | **23 通过 / 0 失败**：页面/静态/健康、快照结构、发帧、400/404 校验、拔插、MAC 维护、重置 |
|  live HTTP 端到端 | 启动 `python3 server.py`（:8000）后 `python3 -I scripts/verify_drill.py` | **54 通过 / 0 失败，退出码 0**；证据 `verification/drill_result.json`、`verification/drill_transcript.md`、`verification/run_console.log` |
| 真实前端执行 | jsdom 加载 :8001 真实页面并模拟点击（发帧/点主机/点 SVG 线/表格按钮/剪枝/清空/重置） | **32 项检查全部通过，浏览器侧 0 未捕获错误**（脚本在 `/tmp/ui-smoke/smoke.mjs`，不计入交付目录） |
| 容器入口验证 | `python3 -m gunicorn --bind 127.0.0.1:8002 --workers 1 --threads 4 server:app`（与 Dockerfile CMD 同款） | `/healthz` 200、`POST /api/frames` 送达、`GET /` 200；YAML 经 PyYAML 解析通过 |

前端 jsdom 核对实际抓到并修复了 **2 个真实缺陷**：
1. JS 链路状态键 `block` 与 CSS/SVG 类名 `state-blocked` 不一致，导致阻塞线
   不会套用灰色虚线样式、重渲染时旧类名残留——已统一为 `blocked`
   （`static/app.js`、`static/styles.css`）；
2. 修复键名后发现徽章文案三元判断仍写死旧键 `block`，会把阻塞线徽章误显示为
   “已断开”——已一并修正。修复后冒烟全绿。

### 2.3 规定演练序列的实测数据（最近一次 54 项核对，13 帧全部送达）

初始：树 `{L12,L13}`；L23 角色 `SW2:DESIGNATED / SW3:BLOCKING`，
L23 泛洪计数 0。

| 阶段 | 帧/操作 | 实测结果 |
|---|---|---|
| 学地址 | F1 H1→H3 | 首帧空表整树泛洪，L12、L13 各 1 泛洪副本，H3 收 1 次 |
| | F2 H3→H1 | 学到 H3 入口后单播 L12 送达 |
| | F3 H3→H5 | 泛洪经 L12→S1→L13→S3；**S3 学到 `H3→L13`（旧绕根路径）** |
| | F4 H5→H3 | 单播 L13+L12 回程；三台表各 3 条 |
| 断线 | 拔 L12 | 树重算为 `{L13,L23}`；`tree_changed=true`；保留 4 条旧项并标失效；其中 **SW3 `H3→L13` 失效原因含“新首跳已变为 L23”“L13 仍可转发”**，且 L13 角色仍为 SW3 的 ROOT |
| 路径未变 | F5 H1→H5 | **纯单播 `{L13:1}`**，路径 `H1→S1→L13→S3→H5`；L23 泛洪增量 0 |
| | F6 H5→H1 | 反向同样纯单播 L13 |
| 需要改道 | F7 H5→H3（陷阱首帧） | **送达、H3 仅收 1 次**；S3 出现 `stale-hit→泛洪` 事件；路径 `H5→S3→L23→S2→H3`；本帧泛洪副本 `{L13:1, L23:1}`（整树扇出）；**L23 泛洪 +1** |
| | F8 H1→H3 | 送达 1 次；路径 `S1-L13-S3-L23-S2-H3`；泛洪 `{L13:1,L23:1}`；**L23 累计泛洪增量 = 2** |
| | F9 H3→H5 | 重新学习后**纯单播 `{L23:1}`**；S3 的 H3 表项刷新为 L23（有效）、S2 的 H5 为 L23；L23 泛洪计数不增（仍 2） |
| 表项维护 | “只删失效项” | 删除 1 条（SW1 `H3→L12`），剪枝后全局限失效数 0 |
| | “清空 MAC 表” | 删除 8 条，三表全空 |
| | F10 H2→H6 | 空表沿新树泛洪 `{L13:1,L23:1}` 送达，MAC 表重新学到 ≥3 条 |
| 接回 | 恢复 L12 | 树恢复 `{L12,L13}`；SW2 的 `H2→L23` 被标失效（L23 在 SW2 端仍为 DESIGNATED 转发口、S3 端阻塞） |
| | F11 H3→H5 | 接回后首帧沿恢复树泛洪 `{L12:1,L13:1}`（不走 L23），送达 1 次 |
| | F12 H5→H3 | 再学后单播 `{L13:1,L12:1}`，路径恢复绕根 |
| | F13 H1→H3 | 经 L12 直接单播 `{L12:1}` |

**“备用线多转多少泛洪帧”的直接答案**：题目指定的两次改道试发
（F7 `H5→H3`、F8 `H1→H3`）各在备用线 **L23** 上产生 **1 个泛洪帧副本**，
合计 **多转 2 个泛洪帧**；随后 F9 回源已转为 L23 单播，不再增加泛洪计数。
若把阶段 5 清空表后的 F10（此时 L12 仍断）也算上，L23 累计泛洪为 3
（F7/F8/F10）；本次脚本结束时各线累计计数：

| 链路 | 泛洪帧 | 单播帧 | 总帧 | 结束状态 |
|---|---:|---:|---:|---|
| L12 | 3 | 4 | 7 | 在线·树边（S1 指定/S2 根端口） |
| L13 | 6 | 4 | 10 | 在线·树边（S1 指定/S3 根端口） |
| L23 | 3 | 1 | 4 | 在线但阻塞（S2 指定/**S3 阻塞**） |

13 帧全部 `delivered=true, accept_count=1`，无重复收帧。完整逐帧轨迹见
`verification/drill_transcript.md` 与 `drill_result.json`。

### 2.4 复现方式

```bash
# 终端 A：启动服务（本沙箱已用 python3 server.py 在 :8000 运行最终代码）
python3 -m pip install -r requirements.txt
python3 server.py
# 终端 B：
python3 -I tests/test_engine.py
python3 tests/test_api.py
python3 -I scripts/verify_drill.py        # 产出 verification/ 证据
# 容器方式（待有 Docker 的环境）：
docker compose up --build                 # 然后 python3 -I scripts/verify_drill.py --base http://localhost:8000
```

---

## 三、待补 / 局限（如实列出）

1. **Docker Compose 未在本沙箱实际构建运行**：环境没有 `docker` 命令/守护进程，
   也没有 sudo。已完成：compose YAML 解析校验、Dockerfile 逐行核对、
   用 requirements 中同款 gunicorn 命令在本机验证 WSGI 入口与 API 正常。
   待在带 Docker 的环境执行 `docker compose up --build` 并跑核对脚本确认
   镜像内依赖安装与端口/健康检查（这是唯一未闭环的启动方式验证）。
2. **未做真实浏览器人工目视**：前端已用 jsdom 真实加载并驱动 34 项交互检查、
   无 JS 错误，且据此修了 2 个样式/文案缺陷；但 SVG 动画、配色与布局
   建议在 Chrome/Firefox 打开 <http://127.0.0.1:8000> 人工过一眼。
3. **收敛时序被即时化**：树在拔线后立即重算（教学演练聚焦“首帧能否改道、
   备用线泛洪量”），未建模真实 STP 的 BPDU/Forward Delay（约 30–50 s）
   与 MAC 老化计时器；MAC 表也没有自动 aging，靠学习刷新与手动
   剪枝/清空管理（失效状态每次按当前树实时计算）。
4. **拓扑参数为内置常量**：链路成本、根桥、主机位置在 `sim/topology.py`
   固定（题目只要求拔插一条互联线）；页面暂不支持改成本/增删链路。
   `tree.py` 已按成本选举，后续可加成本编辑来演示“成本改变树”。
5. **L13 断链的专项 HTTP 脚本未单独编写**：对称场景由 `test_engine.py`
   的初始角色断言、固定序列与 120 帧随机拔线压测覆盖（随机序列会拔 L13/L23）；
   如需，可把 `verify_drill.py` 参数化链路 id 再补一条 L13 叙事证据。
6. **状态为进程内存单例**：已在 Dockerfile/compose 固定 gunicorn
   `--workers 1 --threads 4` 保证一致；若未来水平扩多实例，需把状态外置。
7. **尚未 git 提交**：按约定未主动 commit；工作区包含全部源码、测试、
   脚本与 `verification/` 证据，`git status` 可见新文件，需要时可再提交。

## 四、当前现场

- 主验证服务在本沙箱以 `python3 server.py` 运行于 `http://127.0.0.1:8000`
  （最终一次 54 项核对后的状态：13 帧历史、最终树 `{L12,L13}`、各线计数
  与本报告 2.3 节一致），可直接打开页面查看；停止可按端口找进程
  （`pgrep -af server.py` 后 `kill <pid>`）。
- 重置页面状态可用页面“重置演练”按钮或 `POST /api/reset`。
- 若在具备 Docker 的机器上复核：`docker compose up --build` 后，
  宿主机执行 `python3 -I scripts/verify_drill.py --base http://localhost:8000`
  应同样得到 54/54。

---

## 五、批量发送增补（2026-12-06）

任务：值班员要用同一对主机反复发帧核对学址与链路计数。要求演练页支持一次
1～10000 帧、默认 1 帧、原单帧 API 照旧；一批按开始时拓扑连续执行、不穿插
其他操作；送达数/各线泛洪与单播计数/MAC 表（含首次与最近学址帧号、学习与
命中次数）与同状态逐帧发送完全一致，连通与断线分区都要成立；沿用 200 帧
历史上限，留存帧可展开路径与逐跳详情且帧号/跳后累计计数对得上；超过上限后
完整逐跳明细生成次数不随被淘汰重复帧数增长；用 Docker Compose 启动；交付前
做批量↔逐帧对照与长批实际转发次数核对并写明结果。

**结论：需求全部实现并核对通过——新增批量测试 78 项、批量端到端核对 116 项
（进程内双实例对照 81 + live HTTP 双臂 35）、jsdom 真实页面交互 34 项，
另原有内核 255 项与 HTTP 54 项回归全部保持通过；两个 10000 帧长批的实际
转发次数、MAC 帧号/次数与 200 帧历史边界均实测一致。唯一仍未闭环的是
本沙箱无 Docker 运行时（见 5.4 待补第 1 条），已用 Compose v2 解析校验 +
Dockerfile 同款 gunicorn 命令实跑全部 live 核对作为等效验证。**

### 5.1 实现内容

| 需求 | 实现 | 位置 |
|---|---|---|
| 页面一次发 1～10000 帧、默认 1 | 发送区新增“每批帧数”数字输入（`min=1 max=10000 step=1 value=1`），按钮文案随帧数变为“批量发送 N 帧”，支持回车提交；非法值（0、10001、小数、非整数）前端 toast 拒绝并高亮，不发请求 | `templates/index.html`、`static/app.js`、`static/styles.css` |
| 原单帧 API 照旧 | `POST /api/frames` 的请求/响应结构与语义一字未改；帧数=1 时前端仍调它并保持“自动展开该帧”的原体验；`tests/test_api.py` 23 项回归全绿 | `server.py` `api_send_frame` |
| 新批量 API | `POST /api/frames/batch`，body `{"src","dst","count"}`（count 缺省 1，严格整数且 1～10000，否则 400；未知主机 404；源目相同 400）；响应含 `batch` 汇总（`seq_start/seq_end/delivered/undelivered/flood_link_copies/unicast_link_copies/full_detail_frames/history_limit/elapsed_ms`）+ 最新快照 | `server.py`、`sim/engine.py` `BatchResult/send_batch` |
| 按批开始时拓扑连续执行、不穿插 | `send_batch` 在**单次** `with self._lock`（RLock）内跑完 N 帧；拔插/清表/剪枝/重置/快照都要取同一把锁，故批内树与链路状态冻结，并发请求只在批结束后拿到锁；前端批量期间给 `body.busy` 并在链路/清表/剪枝/重置入口加守卫与禁用样式 | `sim/engine.py`、`static/app.js` |
| 与逐帧发送严格等价 | 把原 `send_frame` 的整套转发闭包重构为 `_run_frame(src,dst,*,trace)`：单帧路径 `trace=True`（行为与事件内容不变）；批量每一帧都调用同一状态机完成学习/刷新、查表命中或失效泛洪、`hits/learn_count/last_frame` 更新、链路计数与送达判定，帧序号在同一 `frame_seq` 连续分配。批量结束后的计数/MAC/帧号与“同状态逐帧 N 次”逐项相同 | `sim/engine.py` |
| 历史上限与明细有界 | 历史仍是 `deque(maxlen=200)`。批量把前 `N-min(N,200)` 帧以 `trace=False` 执行（完整转发状态转移但不构造 FrameRecord/事件/回执、不入 deque），尾部 `min(N,200)` 帧以 `trace=True` 生成完整明细并入历史——恰为逐帧发送后 deque 应留下的最后 200 帧（含批前历史竞争的情形）。实测批量构造的完整 `FrameRecord` 数恒等于 `min(N,200)`，10000 帧批只构造 200 个 | `sim/engine.py` `send_batch/_run_frame` |
| 留存帧可展开、帧号与跳后累计对得上 | 留存记录仍走原 `FrameRecord.to_dict()`，每个 `egress_link` 事件的 `counter_after` 是该跳后的 `dict(stats)`；静默前缀帧已把计数推进到对应帧号，故尾部明细的 `counter_after` 与逐帧记录逐字段一致（对照脚本对全部留存帧做归一化全字段相等比较，并额外断言末帧/倒数第 100 帧计数） | `sim/engine.py`、`scripts/verify_batch.py` |
| 页面批量结果核对 | 发送卡新增批量结果横幅：帧号区间、送达/未送达、完整明细帧数与历史上限、内核耗时、L12/L13/L23 本批泛洪/单播增量；toast 同内容摘要；批后自动展开并滚动到批末帧；帧列表仍只渲染快照最近 60 帧（`/api/state?frame_limit=200` 可取全部 200 条留存明细） | `static/app.js` `renderBatchResult`、`templates/index.html` |
| 可测试性 | `create_app(drill=None)` 支持注入独立 `Network` 做双应用 HTTP 对照；`/api/state` 支持 `?frame_limit=`（钳制 1～200），快照新增 `history_limit` 字段 | `server.py`、`sim/engine.py` |
| 自动化核对 | 新增 `tests/test_batch.py`（78 项，可直接 `python3 tests/test_batch.py`）与 `scripts/verify_batch.py`（116 项，纯标准库、支持 `--base` live 对照，产出 `verification/batch_result.json`、`batch_transcript.md`）；README 同步 API/测试/核对顺序说明 | `tests/`、`scripts/`、`README.md` |

### 5.2 实测结果（均为本次实际执行）

环境：沙箱 Linux，Python 3.11.2（系统无 pip/Flask，已引导 pip 并
`pip install --user -r requirements.txt pyyaml`，Flask 3.1.3 / gunicorn 23.0.0
与 `requirements.txt` 钉版一致）；Node v22.23.4 + jsdom 24.1.3（装在
`/tmp/ui-npm`，冒烟脚本在 `/tmp/ui-script`，不计入交付目录）。

**回归（改动后重跑）**

| 核对 | 命令 | 结果 |
|---|---|---|
| 内核不变量 | `python3 -I tests/test_engine.py` | **255 通过 / 0 失败** |
| Flask 路由 | `python3 tests/test_api.py` | **23 通过 / 0 失败** |
| 批量测试 | `python3 tests/test_batch.py` | **78 通过 / 0 失败** |
| 原端到端 54 项 | gunicorn（Dockerfile 同款 CMD）跑 `python3 -I scripts/verify_drill.py` | **54/0，退出码 0**；最终计数与基线证据完全相同：L12 泛洪3/单播4/总7，L13 6/4/10，L23 3/1/4 |
| 批量核对 | `python3 -I scripts/verify_batch.py --base http://127.0.0.1:8000` | **116 通过 / 0 失败**，证据 `verification/batch_result.json`、`batch_transcript.md` |
| 真实 DOM 交互 | jsdom 加载真实 `index.html`+`app.js`，fetch 打真实 :8000，驱动点击/输入 | **34 通过 / 0 未捕获错误** |

**批量↔逐帧对照矩阵（进程内双 `Network`，准备步骤完全相同；两臂最终
链路计数、MAC 全字段、deque 留存帧完整 JSON（去掉随机 id/时间戳）逐项相等）**

| 场景 | N | 帧号区间 | 送达/未送达 | 本批链路增量 | 完整明细 | 内核耗时（两次实测） |
|---|---:|---|---|---|---:|---:|
| 连通·初始树空表 H1→H3 | 500 | #1–#500 | 500 / 0 | L12 泛洪 +500、L13 泛洪 +500 | 200 | ≈17 ms（16.8/17.6） |
| 连通·断 L12 后 stale 陷阱 H5→H3 | 120 | #5–#124 | 120 / 0 | L13 泛洪 +120、L23 泛洪 +120 | 120 | ≈7.3 ms |
| 连通·改道收敛后纯单播 H3→H5 | 300 | #8–#307 | 300 / 0 | L23 单播 +300 | 200 | ≈18 ms（18.1/18.4） |
| 分区·双拔 L12+L13 跨分量 H1→H3 | 200 | #1–#200 | 0 / 200 | 无任何互联线副本；H2 仍收同分量副本 | 200 | ≈3.4 ms |
| 分区·分量内 H3→H5（SW2-SW3-L23） | 250 | #1–#250 | 250 / 0 | L23 泛洪 +250 | 200 | ≈7 ms（7.0/7.5） |

关键 MAC 计数（批量臂实测，且与逐帧臂一致）：断线 stale 批 H5→H3×120 后，
SW2 的 `H5` 表项被批首帧经 L23 覆盖刷新，`learn_count=121`（准备期 F4 首学
1 次 + 120 次）、`last_frame=124`；SW2 的 `H3` 接入表项 `hits=121`
（准备期 F4 命中 1 + 批内每帧命中 120）；SW3 的 `H3→L13` 旧项因 H3 未在批中
作为源发帧而保持 `learned_frame=3/last_frame=3/learn_count=1`，每帧仍走
stale-hit 泛洪——与题述“核对学址”语义吻合。

**长批实际转发次数与历史边界（10000 帧）**

- 泛洪型（全新状态 H1→H3×10000，同对方向下 H3 MAC 始终学不到，每帧稳定
  泛洪）：实测 **L12 泛洪=10000、L13 泛洪=10000、L23=0，跨交换机链路副本
  共 20000**；`BatchResult` 增量 `{L12:10000,L13:10000}`、送达 10000；
  结束 deque 恰 200 帧，帧号恰为 #9801–#10000；用计数子类探针统计本批
  构造的完整 `FrameRecord` **恰为 200**（9800 个被淘汰帧只走轻量状态转移）；
  内核约 0.22 s（两次实测 219/224 ms）。
- 单播型（先跑学习 4 帧 + 断 L12 + F7/F8/F9 收敛序列，再 H3→H5×10000）：
  本批 **L23 单播增量恰为 10000**，累计 L23 unicast=10001（含准备段 F9）；
  送达 10000；SW2/SW3 的 `H5` 命中数均为 10001（F9 各命中 1 + 长批 10000）；
  SW3 的 `H3` 表项 `port=L23、learned_frame=3、last_frame=10007、
  learn_count=10002`（F3 首学 + F9 改道重学 + 长批 10000 刷新）；
  留存 #9808–#10007 共 200 帧，末帧每个 `egress_link.counter_after` 与最终
  链路计数逐键相等，倒数第 100 帧的跳后计数不超过最终值；完整 FrameRecord
  构造数=200；内核约 0.11–0.13 s（两次实测 114/117 ms）。
- Live 部署端点长批（gunicorn :8000，含默认 60 帧快照序列化的 HTTP 往返）：
  墙钟约 0.12–0.14 s（两次实测 118.5/140.1 ms，内核 111.5/132.1 ms，
  沙箱负载有波动），返回 `count=10000/delivered=10000`、
  `unicast_link_copies={L23:10000}`；`?frame_limit=200` 取回 200 条完整帧，
  帧号序列为 #10007 倒序至 #9808，最新帧 L23 跳后计数与最终计数一致。

**Live HTTP 双臂对照**：对运行中的 gunicorn 服务，四个场景各跑
“reset+相同准备+一次批量”与“reset+相同准备+N 次原 `/api/frames`”两臂，
对照 `?frame_limit=200` 快照的树/链路角色与计数、概览 stats、MAC 指纹
（8 元组含帧号/次数）、留存帧完整归一化明细——**全部相同**；批量汇总增量
与快照前后计数差、送达增量也全部对上；`count=0/10001/源目相同` 均返回 400。

**前端 jsdom 冒烟要点**：默认值与按钮文案联动；100 帧点击后横幅与 toast
正确、列表 60 张卡片、最新 `#100` 自动展开且含 >10 条逐跳事件与 L12/L13
路径芯片；非法值三次拦截且不产生请求（`#statSent` 保持 100）；改回 1 帧走
原 API 得到 `#101`、横幅隐藏；表格按钮拔 L12 后树徽章变 `{L13 + L23}`、
L12 行计数 `101/0/101`（批量 100 与单帧 #101 均为同方向空表泛洪）；
重置归零且树复原；全程 0 个 window error / unhandled rejection。

### 5.3 Docker Compose 核对

- 本沙箱**没有** `docker`/`docker-compose`/`podman` 二进制、没有
  `/var/run/docker.sock`，非 root（uid 1000，无 sudo）；在沙箱外重试仍无
  运行时；`unshare -Urn` 被主机拒绝（Operation not permitted），
  `/etc/subuid` 虽有映射但无 `newuidmap/slirp4netns/rootlesskit`，
  故 rootless Docker 也不可行——**无法在本环境实际执行
  `docker compose up --build`**（与 2026-12-05 报告待补第 1 条相同的环境
  限制，本次已进一步穷尽探测）。
- 已做的等效/静态核对：用官方 Compose v2.32.4 静态二进制执行
  `docker-compose -f docker-compose.yml config`，文件解析与插值通过，
  服务/构建上下文/端口/健康检查/重启策略渲染正确；`DRILL_PORT=8080`
  覆盖时发布端口正确变为 8080。
- 用 Dockerfile 中**逐字相同的启动命令**
  `python3 -m gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 4 --timeout 30 server:app`
  （加 `--chdir /workspace`）在本机启动并通过 `/healthz`，上述 54+116 项
  live 核对与 34 项 DOM 冒烟全部针对该进程完成；`requirements.txt` 钉版
  依赖在 Python 3.11 干净用户环境安装成功（镜像基础为 python:3.12-slim，
  所用语法/API 均兼容 3.12）。

### 5.4 待补 / 局限（更新）

1. **Docker Compose 实际构建启动仍待有 Docker 的环境闭环**：请在 Docker
   主机执行 `docker compose up --build`，然后
   `python3 -I scripts/verify_drill.py --base http://localhost:8000`（应 54/54）
   与 `python3 -I scripts/verify_batch.py --base http://localhost:8000`
   （应 116/0）；可用 `DRILL_PORT=8080 docker compose up` 改端口。
   本沙箱已用 Compose 解析 + 同款 gunicorn 入口 + 全量 live 核对等效覆盖。
2. **未做真实浏览器目视**：jsdom 已覆盖 DOM 行为/事件/渲染且零 JS 错误，
   但 SVG 高亮动画、批量横幅配色与窄屏布局建议在 Chrome/Firefox 打开
   `http://localhost:8000` 人工过一眼。
3. 批量为**单请求同步执行**（10000 帧内核约 0.1～0.2 s、含快照 HTTP 往返
   约 0.12 s），未做流式进度条；超大批次（上限 10000）在 gunicorn 30 s
   timeout 内余量充足。若未来把上限调大或加重事件负载，可再加 SSE/分块。
4. 批量期间前端禁用了其他演练操作入口，服务端锁也保证串行；但 5 s 轮询
   的 `/api/state` 是只读请求，会在锁上排队到批结束后返回，属预期。
5. 其余既有局限不变：STP 收敛即时化、MAC 无自动 aging、拓扑内置常量、
   进程内存单例（compose 固定 1 worker/4 线程）、尚未 git 提交。

### 5.5 当前现场（2026-12-06）

- 最终代码已在本沙箱以 Dockerfile 同款 gunicorn 命令运行于
  `http://127.0.0.1:8000`（master pid 378 / worker pid 380，日志
  `/tmp/gunicorn-drill.log`），核对脚本结尾已 `POST /api/reset`，页面为
  初始干净状态，可直接打开体验批量发送。
- 证据：`verification/drill_result.json`、`verification/drill_transcript.md`、
  `verification/run_console.log`（54 项回归，本次重跑刷新）；
  `verification/batch_result.json`、`verification/batch_transcript.md`（116 项
  批量核对）。
- 停服务：`pkill -f 'gunicorn.*server:app'`。
