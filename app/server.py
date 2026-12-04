"""Flask 演练页面：双盘镜像替换演练的 REST API 与静态页。"""
from __future__ import annotations

import base64
import os

from flask import Flask, jsonify, request, send_from_directory

from .mirror import BLOCK_SIZE, DiskError, MirrorManager

DATA_DIR = os.environ.get("MIRROR_DATA_DIR", "/data")
NUM_BLOCKS = int(os.environ.get("MIRROR_NUM_BLOCKS", "128"))
REBUILD_DELAY = float(os.environ.get("MIRROR_REBUILD_DELAY", "0.02"))

app = Flask(__name__, static_folder="static", static_url_path="")
mgr = MirrorManager(DATA_DIR, num_blocks=NUM_BLOCKS, rebuild_delay=REBUILD_DELAY)
mgr.initialize()


def _decode_payload(raw: bytes, encoding: str) -> bytes:
    if encoding == "base64":
        try:
            return base64.b64decode(raw, validate=True)
        except Exception as exc:  # noqa: BLE001
            raise DiskError(f"base64 解码失败：{exc}") from exc
    if encoding == "utf8":
        return raw
    raise DiskError("encoding 必须是 base64 或 utf8")


@app.errorhandler(DiskError)
def handle_disk_error(exc: DiskError):
    return jsonify({"error": str(exc)}), 409


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/status")
def api_status():
    return jsonify(mgr.status())


@app.get("/api/blocks")
def api_blocks():
    return jsonify({"block_size": BLOCK_SIZE, "blocks": mgr.overview()})


@app.get("/api/blocks/<int:idx>")
def api_get_block(idx: int):
    disk = request.args.get("disk", "logical")
    encoding = request.args.get("encoding", "base64")
    raw = mgr.read_block(idx, disk=disk)
    return jsonify(
        {
            "index": idx,
            "disk": disk,
            "size": len(raw),
            "hex": raw.hex(),
            "base64": base64.b64encode(raw).decode(),
            "utf8": raw.rstrip(b"\x00").decode("utf-8", errors="replace"),
        }
    )


@app.put("/api/blocks/<int:idx>")
def api_put_block(idx: int):
    body = request.get_json(force=True, silent=True) or {}
    encoding = body.get("encoding", "utf8")
    raw = _decode_payload(body.get("data", "").encode("utf-8"), encoding)
    if len(raw) > BLOCK_SIZE:
        raise DiskError(f"数据超过一个块：{len(raw)} > {BLOCK_SIZE} 字节")
    payload = raw + b"\x00" * (BLOCK_SIZE - len(raw))  # 短数据零填充到整 4 KiB
    result = mgr.write_block(idx, payload)
    return jsonify(result)


@app.post("/api/disks/b/detach")
def api_detach_b():
    return jsonify(mgr.detach_b())


@app.post("/api/disks/b/attach")
def api_attach_b():
    mode = (request.get_json(force=True, silent=True) or {}).get("mode", "same")
    return jsonify(mgr.attach_b(mode))


@app.post("/api/disks/a/detach")
def api_detach_a():
    return jsonify(mgr.detach_a())


@app.post("/api/disks/a/attach")
def api_attach_a():
    return jsonify(mgr.attach_a())


@app.get("/api/verify")
def api_verify():
    return jsonify(mgr.verify())


@app.post("/api/reset")
def api_reset():
    mgr.reset()
    return jsonify(mgr.status())


@app.post("/api/test/inject-foreign-b")
def api_inject_foreign_b():
    """演练辅助：把离线 B 盘的盘身份改成外来 ID，模拟插入一块不属于本机的盘。"""
    import json as _json
    import uuid as _uuid

    if mgr.disk_b.online:
        raise DiskError("请先让替换盘 B 掉线，再注入外来盘身份")
    meta = {"disk_id": _uuid.uuid4().hex, "size_blocks": mgr.num_blocks}
    with open(mgr.path_b_meta, "w", encoding="utf-8") as f:
        _json.dump(meta, f)
    return jsonify({"injected_disk_id": meta["disk_id"], "expected_disk_id": mgr.expected_b_id})


@app.get("/api/events")
def api_events():
    return jsonify(list(mgr.events))


if __name__ == "__main__":
    # 单进程 + 多线程：状态机与重建线程都在进程内，切勿开多 worker
    port = int(os.environ.get("MIRROR_PORT", "8000"))
    app.run(host="0.0.0.0", port=port, threaded=True)
