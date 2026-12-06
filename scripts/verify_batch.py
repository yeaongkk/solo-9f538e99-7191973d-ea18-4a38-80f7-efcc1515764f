#!/usr/bin/env python3
"""批量发送（1～10000 帧）交付前核对脚本。

两部分核对：

A. 进程内内核对照（默认始终执行，仅用标准库 + sim 包）：
   对每个场景建两个全新 Network，执行完全相同的准备操作，
   臂 B 用 ``Network.send_batch`` 一次发 N 帧，臂 S 逐帧调 ``send_frame`` N 次，
   逐项对照：送达数、各线 flood/unicast/total 计数、MAC 表全部字段
   （端口、learned_frame、last_frame、learn_count、hits）、历史 deque 中
   留存帧的完整 to_dict（帧号、逐跳事件、counter_after、回执、路径）。
   覆盖：连通空表泛洪（N=500 超上限）、断 L12 后 stale 陷阱同对反复
   （N=120）、收敛后纯单播（N=300）、双拔分区跨分量（N=200）、
   分区内通信（N=250），以及两个 10000 帧长批（泛洪型/单播型）：
   核对长批实际转发次数、留存帧号与跳后累计计数，并统计批量构造的
   FrameRecord 数（必须 ≤ 200，不随被淘汰帧数增长）。

B. 可选 live HTTP 双臂对照（``--base URL``）：
   对正在运行的演练服务（本地 server.py / gunicorn 或 Docker Compose），
   每个场景各跑一次“reset+相同准备+批量”和“reset+相同准备+逐帧”，
   对照 ``/api/state?frame_limit=200`` 快照，并对 10000 帧长批核对
   部署端点的实际转发计数与参数校验。

仅用标准库，可用 ``python3 -I scripts/verify_batch.py`` 运行；
加 ``--base`` 时同样用 ``-I`` 即可（HTTP 部分走 urllib）。
证据写入 ``verification/batch_result.json`` 与 ``verification/batch_transcript.md``。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import sim.engine as eng  # noqa: E402
from sim.engine import Network, FrameRecord  # noqa: E402

OUT_DIR = ROOT / "verification"


# ---------------------------------------------------------------------------
# 记录器
# ---------------------------------------------------------------------------


class Recorder:
    def __init__(self) -> None:
        self.checks: List[Dict[str, Any]] = []
        self.scenarios: List[Dict[str, Any]] = []
        self.current_phase = ""

    def phase(self, name: str) -> None:
        self.current_phase = name
        print(f"\n===== {name} =====")

    def check(self, name: str, cond: bool, detail: str = "") -> bool:
        rec = {"phase": self.current_phase, "name": name, "ok": bool(cond), "detail": detail}
        self.checks.append(rec)
        mark = "PASS" if cond else "FAIL"
        print(f"  [{mark}] {name}" + (f" — {detail}" if (not cond and detail) else ""))
        return bool(cond)

    def scenario(self, info: Dict[str, Any]) -> None:
        self.scenarios.append(info)
        print(f"  场景记录: {json.dumps(info, ensure_ascii=False)}")

    @property
    def failed(self) -> int:
        return sum(1 for c in self.checks if not c["ok"])


# ---------------------------------------------------------------------------
# 对照工具
# ---------------------------------------------------------------------------


def norm_frame(d: Dict[str, Any]) -> Dict[str, Any]:
    d = dict(d)
    d.pop("id", None)
    d.pop("started_at", None)
    return d


def mac_dump(net: Network) -> Dict[str, Dict[str, Dict[str, Any]]]:
    return {sw: {mac: asdict(e) for mac, e in table.items()} for sw, table in net.mac_tables.items()}


def compare_arms(r: Recorder, label: str, nb: Network, ns: Network) -> None:
    r.check(f"[{label}] 已发帧总数两臂相同", nb.total_sent == ns.total_sent,
            f"batch={nb.total_sent} single={ns.total_sent}")
    r.check(f"[{label}] 送达总数两臂相同", nb.total_delivered == ns.total_delivered,
            f"batch={nb.total_delivered} single={ns.total_delivered}")
    r.check(f"[{label}] 各线 flood/unicast/total 累计计数相同",
            nb.link_stats == ns.link_stats,
            f"batch={nb.link_stats} single={ns.link_stats}")
    r.check(f"[{label}] MAC 表全字段相同（含首学/最近帧号、learn/hit 次数）",
            mac_dump(nb) == mac_dump(ns),
            f"batch={json.dumps(mac_dump(nb), ensure_ascii=False)[:400]} "
            f"single={json.dumps(mac_dump(ns), ensure_ascii=False)[:400]}")
    fb = [norm_frame(f.to_dict()) for f in nb.frames]
    fs = [norm_frame(f.to_dict()) for f in ns.frames]
    r.check(f"[{label}] 留存帧数相同（历史上限 200）", len(fb) == len(fs), f"{len(fb)} vs {len(fs)}")
    r.check(f"[{label}] 留存帧完整明细逐字段相同（事件/帧号/counter_after/回执/路径）",
            fb == fs, "批量臂与逐帧臂留存记录不一致")
    seqs_b = [f.seq for f in nb.frames]
    seqs_s = [f.seq for f in ns.frames]
    if seqs_b:
        r.check(f"[{label}] 留存帧号序列相同且连续",
                seqs_b == seqs_s and seqs_b == list(range(seqs_b[0], seqs_b[-1] + 1)),
                f"batch={seqs_b[:2]}..{seqs_b[-2:]} single={seqs_s[:2]}..{seqs_s[-2:]}")


@contextmanager
def count_frame_records():
    """临时把 engine.FrameRecord 换成计数子类，统计批量构造的完整明细数。"""
    created = 0
    orig = eng.FrameRecord

    class Counted(orig):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            nonlocal created
            created += 1
            super().__init__(*args, **kwargs)

    eng.FrameRecord = Counted  # type: ignore[assignment]
    try:
        yield lambda: created
    finally:
        eng.FrameRecord = orig


# ---------------------------------------------------------------------------
# 准备脚本（内核与 HTTP 共用同一语义）
# ---------------------------------------------------------------------------


def setup_fresh(net: Network) -> None:
    return None


def setup_learn_cut(net: Network) -> None:
    for s, d in [("H1", "H3"), ("H3", "H1"), ("H3", "H5"), ("H5", "H3")]:
        net.send_frame(s, d)
    net.toggle_link("L12", False)


def setup_converged(net: Network) -> None:
    for s, d in [("H1", "H3"), ("H3", "H1"), ("H3", "H5"), ("H5", "H3")]:
        net.send_frame(s, d)
    net.toggle_link("L12", False)
    net.send_frame("H5", "H3")
    net.send_frame("H1", "H3")
    net.send_frame("H3", "H5")


def setup_partition(net: Network) -> None:
    net.toggle_link("L12", False)
    net.toggle_link("L13", False)


KERNEL_SCENARIOS = [
    {
        "name": "连通-初始树空表同对反复 H1→H3 ×500（超历史上限）",
        "setup": setup_fresh, "src": "H1", "dst": "H3", "n": 500,
        "expect_flood": {"L12": 500, "L13": 500}, "expect_uni": {},
        "expect_delivered": 500,
    },
    {
        "name": "连通-断 L12 后 stale 陷阱同对 H5→H3 ×120",
        "setup": setup_learn_cut, "src": "H5", "dst": "H3", "n": 120,
        "expect_flood": {"L13": 120, "L23": 120}, "expect_uni": {},
        "expect_delivered": 120,
    },
    {
        "name": "连通-改道收敛后纯单播 H3→H5 ×300",
        "setup": setup_converged, "src": "H3", "dst": "H5", "n": 300,
        "expect_flood": {}, "expect_uni": {"L23": 300},
        "expect_delivered": 300,
    },
    {
        "name": "分区-双拔 L12/L13 跨分量 H1→H3 ×200（不可达）",
        "setup": setup_partition, "src": "H1", "dst": "H3", "n": 200,
        "expect_flood": {}, "expect_uni": {},
        "expect_delivered": 0,
    },
    {
        "name": "分区-分量内 H3→H5 ×250（经 L23 泛洪）",
        "setup": setup_partition, "src": "H3", "dst": "H5", "n": 250,
        "expect_flood": {"L23": 250}, "expect_uni": {},
        "expect_delivered": 250,
    },
]


def kernel_suite(r: Recorder) -> Dict[str, Any]:
    r.phase("A1. 进程内批量 vs 逐帧对照矩阵（连通 / 改道 / 分区）")
    long_metrics: List[Dict[str, Any]] = []

    for sc in KERNEL_SCENARIOS:
        label = sc["name"]
        nb, ns = Network(), Network()
        sc["setup"](nb)
        sc["setup"](ns)
        with count_frame_records() as created:
            rep = nb.send_batch(sc["src"], sc["dst"], sc["n"])
            batch_records_created = created()
        for _ in range(sc["n"]):
            ns.send_frame(sc["src"], sc["dst"])
        compare_arms(r, label, nb, ns)
        r.check(f"[{label}] 批量汇总送达数={sc['expect_delivered']}",
                rep.delivered == sc["expect_delivered"] and rep.undelivered == sc["n"] - sc["expect_delivered"],
                rep.to_dict())
        r.check(f"[{label}] 批量本批泛洪增量符合预期 {sc['expect_flood']}",
                rep.flood_link_copies == sc["expect_flood"], f"got {rep.flood_link_copies}")
        r.check(f"[{label}] 批量本批单播增量符合预期 {sc['expect_uni']}",
                rep.unicast_link_copies == sc["expect_uni"], f"got {rep.unicast_link_copies}")
        r.check(f"[{label}] 本批完整明细数=min(N,200)={min(sc['n'], 200)} 且 FrameRecord 构造数相同",
                rep.full_detail_frames == min(sc["n"], 200) and batch_records_created == min(sc["n"], 200),
                f"detail={rep.full_detail_frames} created={batch_records_created}")
        r.scenario({
            "name": label, "n": sc["n"], "seq_start": rep.seq_start, "seq_end": rep.seq_end,
            "delivered": rep.delivered, "undelivered": rep.undelivered,
            "flood_delta": rep.flood_link_copies, "unicast_delta": rep.unicast_link_copies,
            "detail_frames": rep.full_detail_frames, "elapsed_ms": rep.elapsed_ms,
        })

    r.phase("A2. 长批 10000 帧：实际转发次数 / 历史上限 / 明细有界")

    # 长批 1：新鲜状态同对泛洪 H1→H3 ×10000（每帧 L12+L13 各 1 泛洪副本）
    nb, ns = Network(), Network()
    with count_frame_records() as created:
        t0 = time.perf_counter()
        rep_f = nb.send_batch("H1", "H3", 10000)
        wall_f = (time.perf_counter() - t0) * 1000
        created_f = created()
    for _ in range(10000):
        ns.send_frame("H1", "H3")
    compare_arms(r, "长批泛洪 H1→H3×10000", nb, ns)
    r.check("长批泛洪实际转发：L12 泛洪=10000、L13 泛洪=10000、L23=0（跨链路副本共 20000）",
            nb.link_stats["L12"]["flood"] == 10000 and nb.link_stats["L13"]["flood"] == 10000
            and nb.link_stats["L23"]["flood"] == 0, str(nb.link_stats))
    r.check("长批泛洪汇总增量与累计一致",
            rep_f.flood_link_copies == {"L12": 10000, "L13": 10000} and rep_f.delivered == 10000,
            rep_f.to_dict())
    r.check("长批泛洪后 deque 恰留 200 帧且为最后 200 帧号",
            len(nb.frames) == 200
            and [f.seq for f in nb.frames] == list(range(rep_f.seq_end - 199, rep_f.seq_end + 1)),
            f"len={len(nb.frames)} end={rep_f.seq_end}")
    r.check("长批泛洪构造的完整 FrameRecord 恰为 200（不随 9800 淘汰帧增长）",
            created_f == 200, f"created={created_f}")
    r.check("长批泛洪内核耗时 < 5000ms", rep_f.elapsed_ms < 5000, f"{rep_f.elapsed_ms}ms / wall {wall_f:.1f}ms")
    long_metrics.append({"kind": "flood-H1-H3", "n": 10000, "elapsed_ms": rep_f.elapsed_ms,
                         "wall_ms": round(wall_f, 1), "records_created": created_f,
                         "link_stats": nb.link_stats})

    # 长批 2：改道收敛后纯单播 H3→H5 ×10000（每帧仅 L23 一个单播副本）
    nb2, ns2 = Network(), Network()
    setup_converged(nb2)
    setup_converged(ns2)
    with count_frame_records() as created:
        t0 = time.perf_counter()
        rep_u = nb2.send_batch("H3", "H5", 10000)
        wall_u = (time.perf_counter() - t0) * 1000
        created_u = created()
    for _ in range(10000):
        ns2.send_frame("H3", "H5")
    compare_arms(r, "长批单播 H3→H5×10000（收敛态）", nb2, ns2)
    # 准备阶段已含 1 个 L23 单播（F9），故累计 L23 unicast = 10001
    r.check("长批单播实际转发：本批 L23 单播增量=10000，累计 L23 unicast=10001",
            rep_u.unicast_link_copies == {"L23": 10000}
            and nb2.link_stats["L23"]["unicast"] == 10001,
            f"rep={rep_u.unicast_link_copies} stats={nb2.link_stats['L23']}")
    r.check("长批单播送达 10000、MAC 命中累计正确（SW2/SW3 的 H5 表项各 +10000 命中）",
            rep_u.delivered == 10000
            and nb2.mac_tables["SW2"]["AA:BB:CC:00:00:05"].hits == 10001
            and nb2.mac_tables["SW3"]["AA:BB:CC:00:00:05"].hits == 10001,
            f"SW2 H5 hits={nb2.mac_tables['SW2']['AA:BB:CC:00:00:05'].hits}")
    r.check("长批单播后 SW3 的 H3 表项最近学址帧号=批末帧号、learn_count 精确"
            "（F3 首学 1 次 + 准备段 F9 改道重学 1 次 + 长批 10000 次刷新 = 10002）",
            nb2.mac_tables["SW3"]["AA:BB:CC:00:00:03"].last_frame == rep_u.seq_end
            and nb2.mac_tables["SW3"]["AA:BB:CC:00:00:03"].learn_count == 10002,
            str(asdict(nb2.mac_tables["SW3"]["AA:BB:CC:00:00:03"])))
    r.check("长批单播构造的完整 FrameRecord 恰为 200", created_u == 200, f"created={created_u}")
    last_rec = nb2.frames[-1]
    aligned = True
    bad = []
    for ev in last_rec.events:
        if ev.get("type") == "egress_link":
            if ev["counter_after"] != nb2.link_stats[ev["link"]]:
                aligned = False
                bad.append((ev["link"], ev["counter_after"], nb2.link_stats[ev["link"]]))
    r.check("末保留帧每跳后 counter_after 与最终链路累计计数对得上", aligned, str(bad))
    # 再抽查中间保留帧（倒数第 100 条）的 counter_after 单调且不超过最终值
    mid = nb2.frames[-100]
    mid_ok = all(
        ev["counter_after"][k] <= nb2.link_stats[ev["link"]][k]
        for ev in mid.events if ev.get("type") == "egress_link"
        for k in ("flood", "unicast", "total")
    )
    r.check("倒数第 100 个留存帧的跳后计数不超过最终累计", mid_ok)
    r.check("长批单播内核耗时 < 5000ms", rep_u.elapsed_ms < 5000, f"{rep_u.elapsed_ms}ms / wall {wall_u:.1f}ms")
    long_metrics.append({"kind": "unicast-H3-H5", "n": 10000, "elapsed_ms": rep_u.elapsed_ms,
                         "wall_ms": round(wall_u, 1), "records_created": created_u,
                         "link_stats": nb2.link_stats})

    return {"long_batches": long_metrics}


# ---------------------------------------------------------------------------
# Live HTTP 对照
# ---------------------------------------------------------------------------


class HttpClient:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body: Optional[Dict[str, Any]] = None,
             timeout: float = 30.0) -> Any:
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")
            raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {detail}") from None
        except urllib.error.URLError as e:
            raise RuntimeError(f"无法连接 {self.base}：{e.reason}") from None

    def state200(self) -> Dict[str, Any]:
        return self.call("GET", "/api/state?frame_limit=200")

    def reset(self) -> Dict[str, Any]:
        return self.call("POST", "/api/reset", {})["state"]

    def send(self, src: str, dst: str) -> Dict[str, Any]:
        return self.call("POST", "/api/frames", {"src": src, "dst": dst}, timeout=30)

    def batch(self, src: str, dst: str, n: int, timeout: float = 120.0) -> Dict[str, Any]:
        return self.call("POST", "/api/frames/batch", {"src": src, "dst": dst, "count": n}, timeout=timeout)

    def toggle(self, lid: str, up: bool) -> None:
        self.call("POST", f"/api/links/{lid}/toggle", {"up": up})


LIVE_SCENARIOS = [
    {"name": "HTTP-连通空表 H1→H3 ×200", "pair": ("H1", "H3"), "n": 200, "partition": False, "cut": None},
    {"name": "HTTP-断 L12 stale H5→H3 ×120", "pair": ("H5", "H3"), "n": 120, "partition": False, "cut": "L12"},
    {"name": "HTTP-分区跨分量 H1→H3 ×120", "pair": ("H1", "H3"), "n": 120, "partition": True, "cut": None},
    {"name": "HTTP-分区分量内 H3→H5 ×200", "pair": ("H3", "H5"), "n": 200, "partition": True, "cut": None},
]


def http_arm(c: HttpClient, sc: Dict[str, Any], arm: str) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]], Dict[str, Any]]:
    c.reset()
    if sc["partition"]:
        c.toggle("L12", False)
        c.toggle("L13", False)
    elif sc["cut"]:
        for s, d in [("H1", "H3"), ("H3", "H1"), ("H3", "H5"), ("H5", "H3")]:
            c.send(s, d)
        c.toggle(sc["cut"], False)
    pre = c.state200()
    src, dst = sc["pair"]
    batch_info: Optional[Dict[str, Any]] = None
    if arm == "batch":
        data = c.batch(src, dst, sc["n"])
        batch_info = data["batch"]
        post = c.state200()
    else:
        for _ in range(sc["n"]):
            c.send(src, dst)
        post = c.state200()
    return pre, batch_info, post


def state_fingerprint(s: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "tree_links": s["tree_links"],
        "stats": s["stats"],
        "links": [{"id": l["id"], "up": l["up"], "in_tree": l["in_tree"],
                   "roles": l["roles"], "stats": l["stats"]} for l in s["links"]],
        "mac": sorted(
            (sw["id"], e["mac"], e["port"], e["status"], e["learned_frame"],
             e["last_frame"], e["hits"], e["learn_count"])
            for sw in s["switches"] for e in sw["mac_entries"]
        ),
        "frames": [norm_frame(f) for f in s["frames"]],
    }


def live_suite(r: Recorder, base: str) -> Dict[str, Any]:
    r.phase(f"B. Live HTTP 双臂对照（{base}）")
    c = HttpClient(base)
    health = c.call("GET", "/healthz")
    r.check("live /healthz 正常", health.get("ok") is True, str(health))

    # 参数校验（部署端点）
    for bad, code in [(0, 400), (10001, 400)]:
        try:
            c.batch("H1", "H3", bad)
            r.check(f"live count={bad} 返回 {code}", False, "未拒绝")
        except RuntimeError as e:
            r.check(f"live count={bad} 返回 {code}", f"HTTP {code}" in str(e), str(e))
    try:
        c.call("POST", "/api/frames/batch", {"src": "H1", "dst": "H1", "count": 3})
        r.check("live 源目相同返回 400", False)
    except RuntimeError as e:
        r.check("live 源目相同返回 400", "HTTP 400" in str(e), str(e))

    live_records: List[Dict[str, Any]] = []
    for sc in LIVE_SCENARIOS:
        label = sc["name"]
        pre_b, batch_info, post_b = http_arm(c, sc, "batch")
        pre_s, _, post_s = http_arm(c, sc, "single")
        fb, fs = state_fingerprint(post_b), state_fingerprint(post_s)
        r.check(f"[{label}] 树/链路状态一致", fb["tree_links"] == fs["tree_links"] and fb["links"] == fs["links"],
                f"{fb['tree_links']} vs {fs['tree_links']}")
        r.check(f"[{label}] 概览计数一致", fb["stats"] == fs["stats"],
                f"{fb['stats']} vs {fs['stats']}")
        r.check(f"[{label}] MAC 表指纹一致（帧号/次数）", fb["mac"] == fs["mac"],
                f"{json.dumps(fb['mac'], ensure_ascii=False)[:500]} vs {json.dumps(fs['mac'], ensure_ascii=False)[:500]}")
        r.check(f"[{label}] 快照留存帧完整明细一致（含 counter_after）",
                fb["frames"] == fs["frames"], "HTTP 双臂帧明细不一致")
        if batch_info is not None:
            pre_stats = {l["id"]: l["stats"] for l in pre_b["links"]}
            post_stats = {l["id"]: l["stats"] for l in post_b["links"]}
            exp_f = {lid: post_stats[lid]["flood"] - pre_stats[lid]["flood"]
                     for lid in pre_stats if post_stats[lid]["flood"] - pre_stats[lid]["flood"]}
            exp_u = {lid: post_stats[lid]["unicast"] - pre_stats[lid]["unicast"]
                     for lid in pre_stats if post_stats[lid]["unicast"] - pre_stats[lid]["unicast"]}
            r.check(f"[{label}] 批量汇总增量 == 快照前后计数差",
                    batch_info["flood_link_copies"] == exp_f
                    and batch_info["unicast_link_copies"] == exp_u,
                    f"batch={batch_info['flood_link_copies']}/{batch_info['unicast_link_copies']} "
                    f"state_delta={exp_f}/{exp_u}")
            r.check(f"[{label}] 批量送达数 == 概览送达增量",
                    batch_info["delivered"] == post_b["stats"]["frames_delivered"] - pre_b["stats"]["frames_delivered"],
                    f"batch={batch_info['delivered']} delta="
                    f"{post_b['stats']['frames_delivered'] - pre_b['stats']['frames_delivered']}")
            live_records.append({"name": label, "batch": batch_info})

    # Live 长批 10000（收敛单播）：只跑批量臂，核对部署端点实际转发次数
    r.phase("B2. Live 长批 10000 帧实际转发次数（部署服务）")
    c.reset()
    for s, d in [("H1", "H3"), ("H3", "H1"), ("H3", "H5"), ("H5", "H3")]:
        c.send(s, d)
    c.toggle("L12", False)
    c.send("H5", "H3")
    c.send("H1", "H3")
    c.send("H3", "H5")
    pre = c.state200()
    t0 = time.perf_counter()
    data = c.batch("H3", "H5", 10000, timeout=120)
    wall = (time.perf_counter() - t0) * 1000
    b = data["batch"]
    post = c.state200()
    l23 = next(l for l in post["links"] if l["id"] == "L23")
    pre_l23u = next(l for l in pre["links"] if l["id"] == "L23")["stats"]["unicast"]
    r.check("live 长批响应 ok 且 requested=10000", data.get("ok") is True and b["requested"] == 10000, str(b))
    r.check("live 长批送达 10000", b["delivered"] == 10000 and b["undelivered"] == 0, str(b))
    r.check("live 长批实际转发：L23 单播增量 10000，累计 10001",
            b["unicast_link_copies"] == {"L23": 10000}
            and l23["stats"]["unicast"] - pre_l23u == 10000
            and l23["stats"]["unicast"] == 10001,
            f"batch={b['unicast_link_copies']} final={l23['stats']['unicast']} pre={pre_l23u}")
    r.check("live 长批后快照保留 200 条完整帧（frame_limit=200）", len(post["frames"]) == 200,
            f"len={len(post['frames'])}")
    seqs = [f["seq"] for f in post["frames"]]  # 最新在前
    r.check("live 留存帧号为批末连续 200 个（最新在前）",
            seqs == list(range(b["seq_end"], b["seq_end"] - 200, -1)),
            f"first={seqs[0]} last={seqs[-1]} end={b['seq_end']}")
    newest = post["frames"][0]
    ok_align = all(ev["counter_after"] == l23["stats"]
                   for ev in newest["events"] if ev.get("type") == "egress_link" and ev["link"] == "L23")
    r.check("live 最新帧 L23 跳后累计计数与最终计数一致", ok_align, "counter_after 对不上")
    r.check("live 长批 HTTP 往返（含 200 帧快照序列化）< 15s", wall < 15000, f"wall={wall:.0f}ms kernel={b['elapsed_ms']}ms")
    live_records.append({"name": "HTTP-长批单播 H3→H5 ×10000", "batch": b, "wall_ms": round(wall, 1)})

    # 收尾：重置回初始现场，方便页面查看
    c.reset()
    return {"live_scenarios": live_records, "long_wall_ms": round(wall, 1)}


# ---------------------------------------------------------------------------
# 证据落盘
# ---------------------------------------------------------------------------


def render_markdown(result: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append("# 批量发送（1～10000 帧）核对实测记录\n")
    lines.append(f"- 生成时间：{result['generated_at']}")
    lines.append(f"- 核对方式：{result['mode']}")
    if result.get("base_url"):
        lines.append(f"- Live 服务：`{result['base_url']}`")
    s = result["summary"]
    lines.append(f"- 结果：**{s['passed']} 通过 / {s['failed']} 失败**（共 {s['total']} 项）\n")
    cur = ""
    for chk in result["checks"]:
        if chk["phase"] != cur:
            cur = chk["phase"]
            lines.append(f"\n## {cur}\n")
        mark = "✅" if chk["ok"] else "❌"
        lines.append(f"- {mark} {chk['name']}" + (f"（{chk['detail']}）" if (not chk["ok"] and chk["detail"]) else ""))
    lines.append("\n## 场景汇总\n")
    lines.append("| 场景 | N | 帧号区间 | 送达 | 未送达 | 本批泛洪增量 | 本批单播增量 | 明细帧数 | 内核ms |")
    lines.append("|---|---:|---|---:|---:|---|---|---:|---:|")
    for sc in result.get("scenarios", []):
        lines.append(
            f"| {sc['name']} | {sc['n']} | #{sc['seq_start']}–#{sc['seq_end']} | "
            f"{sc['delivered']} | {sc['undelivered']} | {json.dumps(sc['flood_delta'], ensure_ascii=False)} | "
            f"{json.dumps(sc['unicast_delta'], ensure_ascii=False)} | {sc['detail_frames']} | {sc['elapsed_ms']} |"
        )
    for lm in result.get("long_batches", []):
        lines.append(f"\n**长批 {lm['kind']} ×{lm['n']}**：内核 {lm['elapsed_ms']} ms（墙钟 {lm['wall_ms']} ms），"
                     f"构造完整 FrameRecord {lm['records_created']} 个；结束计数 "
                     f"`{json.dumps(lm['link_stats'], ensure_ascii=False)}`")
    if result.get("live"):
        lines.append("\n## Live HTTP 场景\n")
        for rec in result["live"].get("live_scenarios", []):
            b = rec["batch"]
            extra = f"，墙钟 {rec['wall_ms']} ms" if "wall_ms" in rec else ""
            lines.append(f"- {rec['name']}：帧号 #{b['seq_start']}–#{b['seq_end']}，"
                         f"送达 {b['delivered']}/未送达 {b['undelivered']}，"
                         f"泛洪 {json.dumps(b['flood_link_copies'], ensure_ascii=False)}，"
                         f"单播 {json.dumps(b['unicast_link_copies'], ensure_ascii=False)}，"
                         f"内核 {b['elapsed_ms']} ms{extra}")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="批量发送等价性与长批转发次数核对")
    ap.add_argument("--base", default=os.environ.get("DRILL_BASE_URL"),
                    help="运行中的演练服务地址；提供后追加 live HTTP 双臂对照")
    args = ap.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    r = Recorder()
    extra: Dict[str, Any] = {}
    try:
        extra.update(kernel_suite(r))
        if args.base:
            extra["live"] = live_suite(r, args.base)
    except RuntimeError as e:
        print(f"\n[ERROR] {e}", file=sys.stderr)
        return 2

    passed = sum(1 for c in r.checks if c["ok"])
    failed = len(r.checks) - passed
    result = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "mode": "in-process kernel dual-arm" + (" + live HTTP dual-arm" if args.base else ""),
        "base_url": args.base or None,
        "python": sys.version.split()[0],
        "summary": {"total": len(r.checks), "passed": passed, "failed": failed},
        "checks": r.checks,
        "scenarios": r.scenarios,
        **extra,
    }
    (OUT_DIR / "batch_result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    (OUT_DIR / "batch_transcript.md").write_text(render_markdown(result), encoding="utf-8")
    print(f"\n批量核对完成：{passed} 通过 / {failed} 失败")
    print(f"证据已写入: {OUT_DIR / 'batch_result.json'}")
    print(f"           {OUT_DIR / 'batch_transcript.md'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
