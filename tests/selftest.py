"""双盘镜像演练台 —— API 端到端自测。

用法（本地）：
    .venv/bin/python tests/selftest.py
用法（Docker Compose 内）：
    docker compose exec mirror-drill python tests/selftest.py

覆盖验收点：
  1. 4 KiB 整块读写与确认语义（HEALTHY 两盘都写才确认）
  2. 重建中改写块：后台重建必须追上已确认写入（含复制后又改写的块）
  3. 原盘接回：只补未同步块（部分重建）
  4. 换空盘：从头全量重建
  5. 追平恢复镜像后的写入读回，两盘逐块一致
  6. 模拟主盘离线：从替换盘 B 读回全部数据
"""
from __future__ import annotations

import os
import sys
import time

import requests

BASE = os.environ.get("MIRROR_BASE_URL", "http://127.0.0.1:8000")
BLOCK_SIZE = 4096

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")


def api(method: str, path: str, **kwargs) -> requests.Response:
    resp = requests.request(method, f"{BASE}{path}", timeout=15, **kwargs)
    if resp.status_code >= 400:
        raise AssertionError(f"{method} {path} -> {resp.status_code}: {resp.text}")
    return resp


def status() -> dict:
    return api("GET", "/api/status").json()


def wait_state(target: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = status()
        if last["state"] == target:
            return last
        time.sleep(0.1)
    raise AssertionError(f"等待状态 {target} 超时，当前 {last['state']}")


def put_text(idx: int, text: str) -> dict:
    return api("PUT", f"/api/blocks/{idx}", json={"data": text, "encoding": "utf8"}).json()


def put_b64(idx: int, raw: bytes) -> dict:
    import base64

    return api(
        "PUT", f"/api/blocks/{idx}",
        json={"data": base64.b64encode(raw).decode(), "encoding": "base64"},
    ).json()


def read_block(idx: int, disk: str = "logical") -> bytes:
    import base64

    r = api("GET", f"/api/blocks/{idx}?disk={disk}").json()
    return base64.b64decode(r["base64"])


def verify_clean() -> dict:
    r = api("GET", "/api/verify").json()
    check("逐块物理比对 A/B 完全一致", r["mismatch_count"] == 0,
          f"不一致块={r['mismatches'][:10]}")
    return r


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def main() -> int:
    section("0. 重置环境，确认初始双盘镜像")
    s = api("POST", "/api/reset").json()
    check("初始状态 HEALTHY", s["state"] == "HEALTHY", s["state"])
    check("两盘均在线", s["disks"]["a"]["online"] and s["disks"]["b"]["online"])
    check("块大小为 4096 字节", s["block_size"] == BLOCK_SIZE)
    check("每盘 128 块", s["num_blocks"] == 128)

    section("1. HEALTHY 下整块写入：两盘都落盘才确认，且可从两盘读回")
    r = put_text(3, "baseline-block-3")
    check("确认写入目标含 A 和 B", r["written_to"] == ["A", "B"], str(r["written_to"]))
    check("块代次为 1", r["generation"] == 1)
    check("从 A 物理读回内容一致", read_block(3, "a").rstrip(b"\x00") == b"baseline-block-3")
    check("从 B 物理读回内容一致", read_block(3, "b").rstrip(b"\x00") == b"baseline-block-3")
    full_block = bytes(((i * 37 + 11) & 0xFF) for i in range(BLOCK_SIZE))
    put_b64(4, full_block)
    check("正好 4096 字节的整块写入可完整读回", read_block(4, "logical") == full_block)
    try:
        put_b64(5, b"x" * (BLOCK_SIZE + 1))
        check("超过 4 KiB 的写入被拒绝", False)
    except AssertionError:
        check("超过 4 KiB 的写入被拒绝", True)

    section("2. 替换盘掉线：主盘照常读写，写入被记为待同步")
    s = api("POST", "/api/disks/b/detach").json()
    check("B 掉线后状态 DEGRADED", s["state"] == "DEGRADED")
    check("A 仍在线", s["disks"]["a"]["online"] and not s["disks"]["b"]["online"])
    r = put_text(10, "write-while-degraded-10")
    check("降级写入只确认 A", r["written_to"] == ["A"], str(r["written_to"]))
    s = status()
    check("块 10 进入待同步集合", 10 in s["degraded"]["dirty_list"], str(s["degraded"]))
    put_text(11, "write-while-degraded-11")
    s = status()
    check("多个写入均被追踪", set([10, 11]).issubset(set(s["degraded"]["dirty_list"])))
    check("降级期间逻辑读仍可用（读 A）",
          read_block(10).rstrip(b"\x00") == b"write-while-degraded-10")

    section("3. 原盘接回 → 部分重建；重建中改写块，重建必须追平")
    put_text(12, "write-while-degraded-12")  # 加宽重建窗口：共 3 个 dirty 块
    s = api("POST", "/api/disks/b/attach", json={"mode": "same"}).json()
    check("进入 REBUILDING", s["state"] == "REBUILDING")
    check("部分重建模式（只补未同步块）", s["rebuild"]["full_mode"] is False)
    check("待重建块数 = 掉线期间 dirty 数",
          s["rebuild"]["total"] == 3, str(s["rebuild"]))

    # 在重建窗口内连续改写：既改写待重建块，也覆盖多个轮次
    rewrites = {}
    deadline = time.time() + 3
    i = 0
    saw_rebuilding = False
    while time.time() < deadline:
        st = status()
        if st["state"] != "REBUILDING":
            break
        saw_rebuilding = True
        idx = 10 + (i % 2)
        payload = f"rewrite-{idx}-v{i}"
        r = put_text(idx, payload)
        rewrites[idx] = payload.encode()
        check("重建中写入仍立即确认到 A", "A" in r["written_to"])
        i += 1
        time.sleep(0.01)
    check("确实观察到了重建进行中的窗口", saw_rebuilding)
    check("重建期间发生过多次改写", i >= 3, f"改写次数={i}")
    s = wait_state("HEALTHY")
    check("重建追平后恢复 HEALTHY", s["state"] == "HEALTHY")
    for idx, payload in rewrites.items():
        check(f"块 {idx} 最终内容是最后一次改写（B 追上已确认写入）",
              read_block(idx, "b") == payload + b"\x00" * (BLOCK_SIZE - len(payload)),
              f"期望 {payload!r}")
    verify_clean()

    section("4. 再次掉线 + 原盘接回：仍只补未同步块（部分重建）")
    api("POST", "/api/disks/b/detach")
    put_text(20, "second-degraded-write")
    s = api("POST", "/api/disks/b/attach", json={"mode": "same"}).json()
    check("第二次接回仍是部分重建", s["rebuild"]["full_mode"] is False)
    check("只重建 1 个未同步块", s["rebuild"]["total"] == 1, str(s["rebuild"]))
    wait_state("HEALTHY")
    check("接回后 B 读回新写入",
          read_block(20, "b").rstrip(b"\x00") == b"second-degraded-write")
    verify_clean()

    section("5. 换空盘：新盘身份，从头全量重建并追平")
    old_b_id = status()["disks"]["b"]["disk_id"]
    api("POST", "/api/disks/b/detach")
    put_text(30, "write-before-empty-replacement")
    s = api("POST", "/api/disks/b/attach", json={"mode": "empty"}).json()
    check("换空盘进入 REBUILDING", s["state"] == "REBUILDING")
    check("全量重建模式", s["rebuild"]["full_mode"] is True)
    check("全量重建块数 = 全盘块数", s["rebuild"]["total"] == s["num_blocks"],
          str(s["rebuild"]))
    check("空盘获得了新盘身份",
          s["disks"]["b"]["disk_id"] != old_b_id)
    # 全量重建期间再改写，检验全量场景下的代次复查同样生效
    seen_rebuild = False
    payload_v2 = None
    for _ in range(200):
        st = status()
        if st["state"] != "REBUILDING":
            break
        seen_rebuild = True
        payload_v2 = f"empty-rebuild-rewrite-{_}"
        put_text(30, payload_v2)
        time.sleep(0.02)
    check("全量重建期间发生了改写", seen_rebuild and payload_v2 is not None)
    wait_state("HEALTHY")
    check("空盘重建后 B 内容为最终版本",
          read_block(30, "b").rstrip(b"\x00") == payload_v2.encode())
    verify_clean()
    # 插入一块身份不符的外来盘：原盘接回应被拒绝，且 B 保持离线
    api("POST", "/api/disks/b/detach")
    api("POST", "/api/test/inject-foreign-b")
    try:
        api("POST", "/api/disks/b/attach", json={"mode": "same"})
        check("外来盘以「原盘接回」会因身份不符被拒绝", False)
    except AssertionError:
        check("外来盘以「原盘接回」会因身份不符被拒绝", True)
    check("身份不符后 B 仍保持离线", status()["disks"]["b"]["online"] is False)
    api("POST", "/api/disks/b/attach", json={"mode": "empty"})
    wait_state("HEALTHY")

    section("6. 恢复镜像后的新写入：两盘都写成才确认并可读回")
    r = put_text(40, "post-recovery-write")
    check("HEALTHY 写入确认目标为 A+B", r["written_to"] == ["A", "B"])
    check("A 读回", read_block(40, "a").rstrip(b"\x00") == b"post-recovery-write")
    check("B 读回", read_block(40, "b").rstrip(b"\x00") == b"post-recovery-write")
    verify_clean()

    section("7. 模拟主盘离线：只读，从替换盘 B 读回全部数据")
    api("POST", "/api/disks/a/detach")
    s = wait_state("PRIMARY_OFFLINE")
    check("状态 PRIMARY_OFFLINE", s["state"] == "PRIMARY_OFFLINE")
    check("A 离线、B 在线", not s["disks"]["a"]["online"] and s["disks"]["b"]["online"])
    check("逻辑读自动切到 B，块 40 数据可读回",
          read_block(40).rstrip(b"\x00") == b"post-recovery-write")
    check("块 3 历史数据也能从 B 读回",
          read_block(3).rstrip(b"\x00") == b"baseline-block-3")
    check("4 KiB 整块数据从 B 完整读回", read_block(4) == full_block)
    try:
        put_text(41, "should-be-rejected")
        check("主盘离线时写入被拒绝（只读）", False)
    except AssertionError:
        check("主盘离线时写入被拒绝（只读）", True)
    s = api("POST", "/api/disks/a/attach").json()
    check("主盘接回恢复 HEALTHY", s["state"] == "HEALTHY")
    verify_clean()

    print(f"\n{'='*56}\n自测结果：{PASS} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
