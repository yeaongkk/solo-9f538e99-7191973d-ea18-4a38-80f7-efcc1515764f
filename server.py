"""Flask 单 VLAN 环网断链改道演练台。

启动：
    python3 server.py                # 本地直跑（默认 0.0.0.0:8000）
    docker compose up --build        # 容器方式（见 docker-compose.yml）

API：
    GET  /api/state                 完整快照（拓扑/树/MAC 表/帧记录/计数）；
                                    可选 ?frame_limit=N（1~200，默认 60）
    POST /api/links/<lid>/toggle    拔插互联线，body 可选 {"up": true|false}
    POST /api/frames                发单帧 {"src": "H1", "dst": "H3"}（原 API，语义不变）
    POST /api/frames/batch          批量发帧 {"src","dst","count":1~10000}（count 默认 1）
    POST /api/mac/clear             清空 MAC 表，body 可选 {"switch": "SW1"}
    POST /api/mac/prune             只删除失效表项
    POST /api/reset                 重置整个演练
    GET  /healthz                   健康检查
"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional

from flask import Flask, jsonify, render_template, request

from sim.engine import Network, BATCH_MIN_FRAMES, BATCH_MAX_FRAMES

# 单进程单例：gunicorn 以 1 worker + 多线程运行，保证演练状态一致。
network = Network()


def create_app(drill: Optional[Network] = None) -> Flask:
    """构造 Flask 应用。

    ``drill`` 可注入独立的 Network 实例（测试/双实例对照用）；
    缺省使用进程内单例 ``network``（gunicorn 单 worker 下即演练现场）。
    """
    net = drill if drill is not None else network
    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )
    # Flask 3：JSON 直接输出中文（不转 \uXXXX）
    app.json.ensure_ascii = False

    @app.get("/")
    def index() -> str:
        return render_template("index.html")

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True, "service": "vlan-ring-drill", "status": "running"})

    @app.get("/api/state")
    def api_state():
        frame_limit = request.args.get("frame_limit", default=60, type=int)
        if frame_limit is None:
            frame_limit = 60
        return jsonify(net.snapshot(frame_limit=frame_limit))

    @app.post("/api/links/<link_id>/toggle")
    def api_toggle_link(link_id: str):
        body: Dict[str, Any] = request.get_json(silent=True) or {}
        up = body.get("up")
        try:
            result = net.toggle_link(link_id, up)
        except KeyError:
            return jsonify({"error": f"未知互联线 {link_id}"}), 404
        return jsonify({"ok": True, "action": result, "state": net.snapshot()})

    @app.post("/api/frames")
    def api_send_frame():
        """原单帧 API：请求/响应结构保持不变。"""
        body = request.get_json(silent=True) or {}
        src = body.get("src")
        dst = body.get("dst")
        if not src or not dst:
            return jsonify({"error": "需要提供 src 与 dst 主机 id"}), 400
        try:
            rec = net.send_frame(str(src), str(dst))
        except KeyError as e:
            return jsonify({"error": f"未知主机 {e.args[0]}"}), 404
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        return jsonify({"ok": True, "frame": rec.to_dict(), "state": net.snapshot()})

    @app.post("/api/frames/batch")
    def api_send_batch():
        """批量发帧：{"src":"H1","dst":"H3","count":100}。

        count 为 1～10000 的整数（缺省 1）。整批在引擎内单次加锁连续执行，
        语义与同状态下逐帧调用 /api/frames 完全一致；响应含本批汇总与
        最新快照（帧历史上限仍为 200）。
        """
        body = request.get_json(silent=True) or {}
        src = body.get("src")
        dst = body.get("dst")
        if not src or not dst:
            return jsonify({"error": "需要提供 src 与 dst 主机 id"}), 400
        count = body.get("count", 1)
        if isinstance(count, bool) or not isinstance(count, int):
            return jsonify({"error": "count 必须是 1～10000 的整数"}), 400
        if not (BATCH_MIN_FRAMES <= count <= BATCH_MAX_FRAMES):
            return jsonify(
                {"error": f"批量帧数 count 必须在 {BATCH_MIN_FRAMES}～{BATCH_MAX_FRAMES} 之间"}
            ), 400
        try:
            batch = net.send_batch(str(src), str(dst), count)
        except KeyError as e:
            return jsonify({"error": f"未知主机 {e.args[0]}"}), 404
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        return jsonify({
            "ok": True,
            "batch": batch.to_dict(),
            "state": net.snapshot(),
        })

    @app.post("/api/mac/clear")
    def api_mac_clear():
        body = request.get_json(silent=True) or {}
        switch = body.get("switch")
        try:
            result = net.clear_mac(str(switch) if switch else None)
        except KeyError:
            return jsonify({"error": f"未知交换机 {switch}"}), 404
        return jsonify({"ok": True, "action": result, "state": net.snapshot()})

    @app.post("/api/mac/prune")
    def api_mac_prune():
        result = net.prune_stale()
        return jsonify({"ok": True, "action": result, "state": net.snapshot()})

    @app.post("/api/reset")
    def api_reset():
        net.reset()
        return jsonify({"ok": True, "state": net.snapshot()})

    return app


app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False)
