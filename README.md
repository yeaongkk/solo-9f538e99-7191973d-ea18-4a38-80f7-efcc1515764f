# 单 VLAN 环网断链改道演练台（Flask）

机房试断一条上联，观察首帧能否改道、备用线会多转多少泛洪帧。
本项目用 Flask 做了一个可交互的单 VLAN 演练：

- 内置 **3 台交换机成环**（S1–S2–S3），每台接 **2 台主机**（共 6 台）；
- **固定根桥 S1**，按链路成本（均为 1）做 STP 式选举得到转发树：
  初始树 `{L12, L13}`，`L23` 在 S3 端阻塞（备用线，不转数据）；
- 网页可**拔插任意一条互联线**、选择源/目的主机发帧；
- **同一对主机可批量反复发帧**：发送区“每批帧数”填 1～10000（默认 1，走原单帧 API）；
  一批按**批开始时的拓扑**在引擎单次加锁内连续执行，中途不穿插其他演练操作；
  送达数、各线泛洪/单播计数、MAC 表（含首次/最近学址帧号、学习与命中次数）
  与同状态下逐帧发送**逐项一致**（连通、换树改道、断线分区均已对照）；
  帧历史上限仍是最近 200 帧，留存帧可展开路径与逐跳详情，帧号与每跳后的
  链路累计计数对得上；超过上限后只有尾部 ≤200 帧生成完整明细，明细生成次数
  不随被淘汰的重复帧数增长；
- 交换机**按入端口学习源 MAC**；目的命中**有效**表项则**单播**，
  未命中或表项随换树而过期则**只沿当前转发树泛洪**；
- 每个主机对同一帧**最多收一次**（树无环 + 副本去重守卫）；
- 换树后发往仍连通主机的**首帧一定送达**——即使旧表项所指端口
  仍是转发端口（内核把“端口仍在树上但已不是通往目的的首跳”的表项
  判为失效，按未命中泛洪改道，随后由源 MAC 学习重建）；
- 可**清空全部 MAC 表**，也可**只删失效项**；
- 页面逐帧展示**转发路径、逐跳决策轨迹、各主机收帧结果**，
  以及**每条互联线的泛洪/单播帧数**；
- 提供 `docker-compose.yml` 一键启动。

> 核对记录与实测数据见 [`REPORT.md`](./REPORT.md)；
> 自动化端到端核对脚本见 [`scripts/verify_drill.py`](./scripts/verify_drill.py)，
> 最近一次实测证据在 [`verification/drill_transcript.md`](./verification/drill_transcript.md)。

## 拓扑

```
                 H1 (…0001)        H2 (…0002)
                    \               /
                     \             /
                      +---- S1 ----+      固定根桥 (Bridge ID …04:01)
                     /      |      \
                  L12/       |       \L13
                   /         |         \
          H3 -- S2 ---------+--------- S3 -- H5
          H4      \   L23(环回备用)   /      H6
                   \_________________/
```

| 链路 | 端点 | 成本 | 初始角色 | 初始是否在转发树 |
|---|---|---:|---|---|
| L12 | S1↔S2 | 1 | S1 指定 / S2 根端口 | 是 |
| L13 | S1↔S3 | 1 | S1 指定 / S3 根端口 | 是 |
| L23 | S2↔S3 | 1 | S2 指定 / **S3 阻塞** | 否（备用） |

拔下 L12 后树重算为 `{L13, L23}`：S2 经 L23→S3→L13 回根，
L23 由阻塞转为树边。拔下 L13 对称；拔下 L23（本就阻塞）树不变。

## 快速启动（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000 （端口可用 DRILL_PORT=8080 docker compose up 覆盖）
```

容器内用 gunicorn 单 worker + 4 线程运行（演练状态在进程内存单例中），
带 `/healthz` 健康检查。停止：`docker compose down`。

## 本地直接运行（无 Docker 时）

```bash
python3 -m pip install -r requirements.txt
python3 server.py            # 监听 0.0.0.0:8000
# 或：python3 -m gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 4 server:app
```

打开 <http://127.0.0.1:8000>。

## 推荐核对顺序（页面“引导”区同样列出）

1. **先学地址**：依次发 `H1→H3`、`H3→H1`、`H3→H5`、`H5→H3`。
   注意 S3 会经旧树路径 L13 学到 H3（表项 `H3 → L13`）。
2. **断线**：拔下 `L12`，确认树变 `{L13,L23}`，MAC 面板中
   `S3 的 H3→L13` 标记为**失效**，原因写明“L13 仍可转发但新首跳为 L23”。
3. **路径未变**：发 `H1→H5` —— 仍走 L13 单播，L23 泛洪计数不增。
4. **需要改道**：发 `H5→H3`（关键首帧）—— 旧表项指向仍转发的 L13，
   内核判失效后沿新树泛洪，经 **L23** 送达 H3（目标只收 1 次）；
   再发 `H1→H3`（经 L13+L23 泛洪）、`H3→H5`（重新学习后经 L23 单播）。
   两次改道首帧让备用线 **L23 多转 2 个泛洪帧**。
   随后把“每批帧数”设为 100～10000 对同一对主机批量重发（断线态的
   `H5→H3`、收敛后的 `H3→H5`，或双拔 L12/L13 分区时的 `H1→H3`），
   批量汇总与右侧计数/MAC 表应与逐帧发送完全一致；可运行
   `python3 -I scripts/verify_batch.py --base http://127.0.0.1:8000` 自动对照。
5. **表项维护**：点“只删失效项”（删掉 SW1 的 `H3→L12` 等），
   再“清空 MAC 表”，发 `H2→H6` 观察空表泛洪与重新学习。
6. **接回**：恢复 L12，树回到 `{L12,L13}`；发 `H3→H5`（恢复树泛洪）、
   `H5→H3`（恢复后 L13+L12 单播）。

也可以一条命令自动完成上述核对（需要先启动服务）：

```bash
python3 -I scripts/verify_drill.py            # 默认 http://127.0.0.1:8000
# DRILL_BASE_URL=http://127.0.0.1:8000 python3 -I scripts/verify_drill.py
```

脚本输出 54 项断言的通过情况，并把证据写到
`verification/drill_result.json` 与 `verification/drill_transcript.md`。

批量发送的等价性与长批转发次数另有专门核对脚本（进程内双实例对照 +
可选 live HTTP 双臂对照，共 116 项检查）：

```bash
python3 -I scripts/verify_batch.py                          # 内核对照 + 10000 帧长批
python3 -I scripts/verify_batch.py --base http://127.0.0.1:8000   # 追加 live HTTP 对照
```

证据写到 `verification/batch_result.json` 与 `verification/batch_transcript.md`。

## HTTP API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 演练台页面 |
| GET | `/healthz` | 健康检查 |
| GET | `/api/state` | 完整快照：拓扑/链路角色与计数/各交换机 MAC 表/最近帧/概览；可选 `?frame_limit=N`（1～200，默认 60） |
| POST | `/api/links/<lid>/toggle` | 拔插链路；body 可选 `{"up": false}` 显式指定 |
| POST | `/api/frames` | **原单帧 API（保持不变）**：发帧 `{"src":"H1","dst":"H3"}`，返回帧明细 + 最新快照 |
| POST | `/api/frames/batch` | 批量发帧 `{"src":"H1","dst":"H3","count":100}`，`count` 为 1～10000 整数（缺省 1）；返回 `batch` 本批汇总（帧号区间/送达/未送达/各线增量/完整明细帧数/耗时）+ 最新快照 |
| POST | `/api/mac/clear` | 清空 MAC 表；body 可选 `{"switch":"SW1"}` 只清一台 |
| POST | `/api/mac/prune` | 只删除当前失效表项，返回被删清单 |
| POST | `/api/reset` | 重置：链路全在线、表/计数/历史清空 |

批量接口语义：整批在引擎内单次持有状态锁连续执行，拓扑取批开始时状态，
期间其他写操作排队（前端在批量期间禁用拔插/清表/重置）；每一帧都走与
`/api/frames` 相同的转发状态机，故与同状态逐帧发送严格等价。帧历史仍为
最近 200 帧：批量中仅最后 `min(count,200)` 帧生成完整逐跳明细并入历史，
其余帧只更新状态与计数；响应快照默认仍给最近 60 帧（需要全部 200 条留存
明细时用 `?frame_limit=200`）。

帧记录关键字段：`events`（逐跳事件）、`receipts`（每个主机的副本/接受结果）、
`routes`（被目的接受的路径链）、`traversed_links`（经过的链路与 flood/unicast 类型）、
`flood_link_copies` / `unicast_link_copies`（按链路的副本计数）、
`delivered` / `accept_count`。

## 内核语义说明（与真实网络的对应）

- 树计算是 STP 的教学化实现：固定根 + Dijkstra 根路径成本 + 根端口/指定端口
  选举（成本平手比 Bridge ID），阻塞端口不收转数据帧，泛洪只走树边。
- MAC 学习与交换机一致：任何数据帧从哪个端口进入，就把源 MAC 记到该端口
  （刷新覆盖、计数）。
- **失效判定**：表项端口断开/被阻塞/不在当前树上，或该端口不再是当前树中
  到目的主机所在交换机的第一跳，即标记 `stale`。这模拟了 STP 拓扑变化后
  MAC 老化/TC 刷新所要解决的问题；本演练选择**保留旧表项并显式标失效**，
  让“首帧改道”在页面上可观察，同时提供手动剪枝/清空。
- 泛洪出口 = 本机所有转发端口（含主机接入端口）除入端口；树无环，
  内核另设 `(交换机,入端口)` 去重与主机收帧集合守卫，保证每帧每主机至多一次。
- 极端操作（同时拔两条线造成分区）下，跨分量主机判为不可达，
  分量内部仍成树泛洪，不会误送达。

## 测试

```bash
python3 -I tests/test_engine.py   # 内核不变量：树选举/陷阱序列/255 项断言/120 帧随机压测/分区
python3 tests/test_api.py         # Flask 路由与错误处理（需安装 Flask）
python3 tests/test_batch.py       # 批量等价性/校验/历史上限/明细有界/路由（78 项，需 Flask）
python3 -I scripts/verify_batch.py --base http://127.0.0.1:8000  # 批量端到端对照（116 项）
```

## 目录结构

```
server.py               # Flask 应用与 JSON API（gunicorn 入口 server:app）
sim/
  topology.py           # 交换机/主机/链路/成本等内置拓扑
  tree.py               # 固定根 + 成本的转发树（STP 式选举）
  engine.py             # 网络状态、MAC 学习、逐跳转发、帧记录、计数
templates/index.html    # 单页演练台结构（含 SVG 拓扑）
static/styles.css       # 样式
static/app.js           # 前端渲染与交互（原生 JS，无构建/无 CDN 依赖）
scripts/verify_drill.py # HTTP 端到端核对脚本，产出 verification/ 证据
scripts/verify_batch.py # 批量 vs 逐帧对照 + 长批转发次数核对，产出 batch_* 证据
tests/                  # 内核测试、API 测试、批量测试
Dockerfile / docker-compose.yml / requirements.txt
REPORT.md               # 做成 / 实测 / 待补 核对报告
verification/           # 最近一次自动核对的 JSON + Markdown 证据（含 batch_*）
```
