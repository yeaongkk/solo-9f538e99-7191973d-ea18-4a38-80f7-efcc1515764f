"""批量发送（1～10000 帧）测试：内核等价性 + 历史上限 + API 校验。

运行：
    python3 -I tests/test_batch.py
"""

import os
import sys
from dataclasses import asdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sim.engine as eng  # noqa: E402
from sim.engine import Network, FrameRecord, BATCH_MAX_FRAMES  # noqa: E402
from server import create_app  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def norm_frame(d):
    d = dict(d)
    d.pop("id", None)
    d.pop("started_at", None)
    return d


def mac_tables_dump(net):
    return {
        sw: {mac: asdict(e) for mac, e in table.items()}
        for sw, table in net.mac_tables.items()
    }


def assert_equivalent(label, net_batch, net_single):
    """批量臂与逐帧臂的最终状态必须逐项一致（两臂准备步骤相同）。"""
    check(f"[{label}] 已发总数两臂一致",
          net_batch.total_sent == net_single.total_sent,
          f"batch={net_batch.total_sent} single={net_single.total_sent}")
    check(f"[{label}] 送达总数两臂一致",
          net_batch.total_delivered == net_single.total_delivered,
          f"batch={net_batch.total_delivered} single={net_single.total_delivered}")
    check(f"[{label}] 各线 flood/unicast/total 计数一致",
          net_batch.link_stats == net_single.link_stats,
          f"{net_batch.link_stats} vs {net_single.link_stats}")
    check(f"[{label}] MAC 表（端口/首次帧号/最近帧号/学习次数/命中次数）一致",
          mac_tables_dump(net_batch) == mac_tables_dump(net_single),
          f"{mac_tables_dump(net_batch)} vs {mac_tables_dump(net_single)}")
    fb = [norm_frame(f.to_dict()) for f in net_batch.frames]
    fs = [norm_frame(f.to_dict()) for f in net_single.frames]
    check(f"[{label}] 留存帧数量一致（历史上限）", len(fb) == len(fs), f"{len(fb)} vs {len(fs)}")
    check(f"[{label}] 留存帧逐字段一致（含帧号/事件/counter_after/回执/路径）",
          fb == fs, "帧明细存在差异")
    seqs_b = [f.seq for f in net_batch.frames]
    seqs_s = [f.seq for f in net_single.frames]
    if seqs_b:
        check(f"[{label}] 留存帧号序列一致且连续",
              seqs_b == seqs_s and seqs_b == list(range(seqs_b[0], seqs_b[-1] + 1)),
              f"{seqs_b[:3]}...{seqs_b[-3:]} vs {seqs_s[:3]}...{seqs_s[-3:]}")


def run_scenario(label, setup, src, dst, n):
    """两个全新 Network，执行相同准备，再分别批量/逐帧发 n 帧。"""
    net_b = Network()
    net_s = Network()
    setup(net_b)
    setup(net_s)
    rep = net_b.send_batch(src, dst, n)
    for _ in range(n):
        net_s.send_frame(src, dst)
    assert_equivalent(label, net_b, net_s)
    return net_b, net_s, rep


def setup_fresh(net):
    pass


def setup_learn_and_cut(net):
    for s, d in [("H1", "H3"), ("H3", "H1"), ("H3", "H5"), ("H5", "H3")]:
        net.send_frame(s, d)
    net.toggle_link("L12", False)


def setup_converged_unicast(net):
    for s, d in [("H1", "H3"), ("H3", "H1"), ("H3", "H5"), ("H5", "H3")]:
        net.send_frame(s, d)
    net.toggle_link("L12", False)
    net.send_frame("H5", "H3")
    net.send_frame("H1", "H3")
    net.send_frame("H3", "H5")


def setup_partition(net):
    net.toggle_link("L12", False)
    net.toggle_link("L13", False)
    setup_frame_count = 0


def test_batch_equivalence_matrix():
    print("[1] 批量 vs 逐帧：连通空表泛洪（N=500，超过历史上限）")
    run_scenario("连通-空表泛洪 H1→H3", setup_fresh, "H1", "H3", 500)

    print("[2] 批量 vs 逐帧：断线改道后的同对反复帧（N=120，含 stale-hit/重学计数）")
    net_b, net_s, rep = run_scenario("断线-stale 批 H5→H3", setup_learn_and_cut, "H5", "H3", 120)
    s3_h3 = net_b.mac_tables["SW3"]["AA:BB:CC:00:00:03"]
    check("SW3 的 H3 表项在 H5→H3 批量中始终不被源学习刷新（仍指 L13、首学帧=3）",
          s3_h3.port == "L13" and s3_h3.learned_frame == 3 and s3_h3.last_frame == 3 and s3_h3.learn_count == 1,
          asdict(s3_h3))
    s2_h3 = net_b.mac_tables["SW2"]["AA:BB:CC:00:00:03"]
    check("SW2 的 H3 命中次数随批量精确累加到 121（准备期 F4 命中 1 + 120）",
          s2_h3.hits == 121, f"hits={s2_h3.hits}")
    s2_h5 = net_b.mac_tables["SW2"]["AA:BB:CC:00:00:05"]
    check("SW2 的 H5 被批量首帧经 L23 刷新后 learn_count=121、last_frame=124",
          s2_h5.port == "L23" and s2_h5.learn_count == 121 and s2_h5.last_frame == 124,
          asdict(s2_h5))
    check("该批每帧泛洪 {L13:1,L23:1}，汇总增量正确",
          rep.flood_link_copies == {"L13": 120, "L23": 120} and rep.unicast_link_copies == {},
          rep.to_dict())
    check("该批 120 帧全部送达", rep.delivered == 120 and rep.undelivered == 0)

    print("[3] 批量 vs 逐帧：收敛后纯单播长批（N=300，命中/学习计数）")
    run_scenario("收敛-单播 H3→H5", setup_converged_unicast, "H3", "H5", 300)

    print("[4] 批量 vs 逐帧：双拔分区跨分量（N=200，全部不可达）")
    net_b, _, rep = run_scenario("分区-跨分量 H1→H3", setup_partition, "H1", "H3", 200)
    check("分区跨分量批量送达 0、未送达 200", rep.delivered == 0 and rep.undelivered == 200, rep.to_dict())
    check("分区跨分量批量无任何互联线副本", rep.flood_link_copies == {} and rep.unicast_link_copies == {},
          rep.to_dict())
    check("SW1 仍把 H2 作为副本接收者（同分量泛洪到接入主机）",
          any(r["host_id"] == "H2" and r["received_copy"] for f in net_b.frames for r in f.to_dict()["receipts"]),
          "未在留存帧中找到 H2 副本")

    print("[5] 批量 vs 逐帧：分区内同分量通信（N=250，L23 泛洪）")
    _, _, rep = run_scenario("分区-分量内 H3→H5", setup_partition, "H3", "H5", 250)
    check("分区分量内 H3→H5 全部送达且 L23 泛洪增量=250",
          rep.delivered == 250 and rep.flood_link_copies == {"L23": 250}, rep.to_dict())


def test_validation_and_default():
    print("[6] 参数校验与默认值")
    net = Network()
    for bad in [0, -1, BATCH_MAX_FRAMES + 1, 1.5, "10", True, False, None]:
        try:
            net.send_batch("H1", "H3", bad)
            check(f"非法 count={bad!r} 抛错", False, "未抛异常")
        except (ValueError, TypeError):
            check(f"非法 count={bad!r} 被拒绝", True)
    try:
        net.send_batch("H9", "H1", 3)
        check("未知主机 KeyError", False)
    except KeyError:
        check("未知主机 KeyError", True)
    try:
        net.send_batch("H1", "H1", 3)
        check("源目相同 ValueError", False)
    except ValueError:
        check("源目相同 ValueError", True)
    rep = net.send_batch("H1", "H3", 1)
    check("count=1 返回批量汇总且帧号为 1", rep.requested == 1 and rep.seq_start == 1 and rep.seq_end == 1
          and rep.full_detail_frames == 1, rep.to_dict())
    check("count=1 与单帧 API 等价（L12/L13 各 1 泛洪）",
          rep.flood_link_copies == {"L12": 1, "L13": 1}, rep.flood_link_copies)


def test_history_cap_and_detail_bound():
    print("[7] 历史上限 200 与明细生成次数有界（长批 10000）")
    net = Network()
    for s, d in [("H1", "H3"), ("H3", "H1"), ("H3", "H5"), ("H5", "H3")]:
        net.send_frame(s, d)
    net.toggle_link("L12", False)
    net.send_frame("H5", "H3")
    net.send_frame("H1", "H3")
    net.send_frame("H3", "H5")

    created = 0
    orig_cls = eng.FrameRecord

    class CountedFrameRecord(orig_cls):
        def __init__(self, *args, **kwargs):
            nonlocal created
            created += 1
            super().__init__(*args, **kwargs)

    eng.FrameRecord = CountedFrameRecord
    try:
        rep = net.send_batch("H3", "H5", 10000)
    finally:
        eng.FrameRecord = orig_cls

    check("长批执行 10000 帧", rep.executed == 10000 and rep.delivered == 10000, rep.to_dict())
    check("长批 L23 单播增量恰好 10000（实际转发次数）",
          rep.unicast_link_copies == {"L23": 10000}, rep.unicast_link_copies)
    check("结束后 deque 恰留 200 帧", len(net.frames) == 200, len(net.frames))
    seqs = [f.seq for f in net.frames]
    check("留存帧恰为最后 200 帧且帧号连续",
          seqs == list(range(rep.seq_end - 199, rep.seq_end + 1)),
          f"first={seqs[0]} last={seqs[-1]} rep_end={rep.seq_end}")
    check("本批构造的完整 FrameRecord 数 ≤ 200（不随淘汰帧增长）",
          created == 200, f"created={created}")
    last = net.frames[-1]
    for ev in last.events:
        if ev.get("type") == "egress_link":
            lid = ev["link"]
            check(f"末帧 {lid} 跳后累计计数 == 最终链路计数",
                  ev["counter_after"] == net.link_stats[lid],
                  f"event={ev['counter_after']} final={net.link_stats[lid]}")
    check("长批内核耗时在可接受范围（< 10s）", rep.elapsed_ms < 10000, f"{rep.elapsed_ms} ms")


def test_api_batch_route():
    print("[8] Flask 路由 /api/frames/batch 与双应用 HTTP 等价")
    net_b = Network()
    net_s = Network()
    app_b = create_app(net_b)
    app_s = create_app(net_s)
    cb = app_b.test_client()
    cs = app_s.test_client()

    r = cb.post("/api/frames/batch", json={"src": "H1", "dst": "H3", "count": 100})
    data = r.get_json()
    check("批量路由 200 且含 batch/state", r.status_code == 200 and data["ok"] is True
          and "batch" in data and "state" in data, r.status_code)
    check("批量响应汇总正确",
          data["batch"]["requested"] == 100 and data["batch"]["delivered"] == 100
          and data["batch"]["flood_link_copies"] == {"L12": 100, "L13": 100},
          data["batch"])

    # 对照臂：同样全新状态下逐帧走原 API
    for _ in range(100):
        rs = cs.post("/api/frames", json={"src": "H1", "dst": "H3"})
        assert rs.status_code == 200

    sb = cb.get("/api/state?frame_limit=200").get_json()
    ss = cs.get("/api/state?frame_limit=200").get_json()
    check("HTTP 双臂最终链路计数一致", sb["links"] == ss["links"] or
          [(l["id"], l["stats"]) for l in sb["links"]] == [(l["id"], l["stats"]) for l in ss["links"]])
    check("HTTP 双臂 MAC 表一致",
          [(sw["id"], sorted((e["mac"], e["port"], e["learned_frame"], e["last_frame"], e["hits"], e["learn_count"])
                             for e in sw["mac_entries"])) for sw in sb["switches"]]
          == [(sw["id"], sorted((e["mac"], e["port"], e["learned_frame"], e["last_frame"], e["hits"], e["learn_count"])
                             for e in sw["mac_entries"])) for sw in ss["switches"]])
    check("frame_limit=200 返回 200 条（N=100 时为 100）", len(sb["frames"]) == 100, len(sb["frames"]))
    sd = cb.get("/api/state").get_json()
    check("默认快照仍只返回最近 60 帧", len(sd["frames"]) == 60, len(sd["frames"]))
    check("快照携带 history_limit=200", sd.get("history_limit") == 200, sd.get("history_limit"))

    # 校验错误路径
    r = cb.post("/api/frames/batch", json={"src": "H1", "dst": "H3", "count": 0})
    check("count=0 → 400", r.status_code == 400, r.status_code)
    r = cb.post("/api/frames/batch", json={"src": "H1", "dst": "H3", "count": 10001})
    check("count=10001 → 400", r.status_code == 400, r.status_code)
    r = cb.post("/api/frames/batch", json={"src": "H1", "dst": "H3", "count": "abc"})
    check("count 非整数 → 400", r.status_code == 400, r.status_code)
    r = cb.post("/api/frames/batch", json={"src": "H1"})
    check("缺 dst → 400", r.status_code == 400, r.status_code)
    r = cb.post("/api/frames/batch", json={"src": "H9", "dst": "H1", "count": 2})
    check("未知主机 → 404", r.status_code == 404, r.status_code)
    r = cb.post("/api/frames/batch", json={"src": "H1", "dst": "H1", "count": 2})
    check("源目相同 → 400", r.status_code == 400, r.status_code)
    r = cb.post("/api/frames/batch", json={"src": "H2", "dst": "H6"})
    check("省略 count 时默认 1 帧", r.status_code == 200 and r.get_json()["batch"]["requested"] == 1, r.status_code)

    # 原单帧 API 结构未变
    r = cb.post("/api/frames", json={"src": "H2", "dst": "H6"})
    d = r.get_json()
    check("原 /api/frames 仍返回 frame+state 且帧对象含 events",
          r.status_code == 200 and "frame" in d and "events" in d["frame"] and "state" in d, r.status_code)


def main():
    test_batch_equivalence_matrix()
    test_validation_and_default()
    test_history_cap_and_detail_bound()
    test_api_batch_route()
    print(f"\n批量测试结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
