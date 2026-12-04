"""双盘镜像（RAID-1 演练）核心引擎。

- 数据保存在本地镜像文件中，按 ``BLOCK_SIZE = 4096`` 字节整块读写
  （``os.pread`` / ``os.pwrite``，以 4 KiB 为单位寻址）。
- 主盘 A 始终是权威数据源；替换盘 B 可模拟掉线、原盘接回、换空盘。
- 状态机：
  * ``HEALTHY``          双盘在线，写入两盘都落盘后才确认
  * ``DEGRADED``         B 离线，A 照常读写，写入块记入 dirty 集合
  * ``REBUILDING``       B 在线，后台线程按块重建，期间 A 照常读写
  * ``PRIMARY_OFFLINE``  A 离线（仅可从 HEALTHY 进入），只读，数据从 B 读回
- 原盘接回：只重建 dirty（未同步）块；换空盘：从头全量重建。
- 重建期间被改写的块通过块代次（generation）校验自动重拷，保证 B 最终
  与 A 完全一致。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from collections import deque

BLOCK_SIZE = 4096

ST_HEALTHY = "HEALTHY"
ST_DEGRADED = "DEGRADED"
ST_REBUILDING = "REBUILDING"
ST_PRIMARY_OFFLINE = "PRIMARY_OFFLINE"

log = logging.getLogger("mirror")


class DiskError(Exception):
    """业务规则冲突（状态不允许、盘身份不符等），映射为 HTTP 409。"""


class DiskImage:
    """一块由本地镜像文件 + 元数据 sidecar 模拟的磁盘。"""

    def __init__(self, image_path: str, meta_path: str):
        self.image_path = image_path
        self.meta_path = meta_path
        self.fd: int | None = None
        self.disk_id: str | None = None
        self.size_blocks = 0

    @classmethod
    def create(cls, image_path: str, meta_path: str, size_blocks: int) -> "DiskImage":
        """创建一块全新空盘（稀疏镜像 + 新盘身份）。"""
        with open(image_path, "wb") as f:
            f.truncate(size_blocks * BLOCK_SIZE)
        disk_id = uuid.uuid4().hex
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({"disk_id": disk_id, "size_blocks": size_blocks}, f)
        disk = cls(image_path, meta_path)
        disk.open()
        return disk

    def open(self) -> None:
        if self.fd is not None:
            return
        with open(self.meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        self.disk_id = meta["disk_id"]
        self.size_blocks = meta["size_blocks"]
        self.fd = os.open(self.image_path, os.O_RDWR)

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    @property
    def online(self) -> bool:
        return self.fd is not None

    def read_block(self, idx: int) -> bytes:
        return os.pread(self.fd, BLOCK_SIZE, idx * BLOCK_SIZE)

    def write_block(self, idx: int, data: bytes) -> None:
        assert len(data) == BLOCK_SIZE
        os.pwrite(self.fd, data, idx * BLOCK_SIZE)
        os.fsync(self.fd)


class MirrorManager:
    def __init__(self, data_dir: str, num_blocks: int = 128, rebuild_delay: float = 0.02):
        self.data_dir = data_dir
        self.num_blocks = num_blocks
        self.rebuild_delay = rebuild_delay

        self.path_a_img = os.path.join(data_dir, "disk_a.img")
        self.path_a_meta = os.path.join(data_dir, "disk_a.meta.json")
        self.path_b_img = os.path.join(data_dir, "disk_b.img")
        self.path_b_meta = os.path.join(data_dir, "disk_b.meta.json")

        self.lock = threading.RLock()
        # 每块一把 I/O 锁：重建只阻塞正在拷贝的那一块，其它块主盘照常读写
        self.block_locks = [threading.Lock() for _ in range(num_blocks)]
        self.gen = [0] * num_blocks          # 块代次，每次写入 +1
        self.disk_a: DiskImage | None = None
        self.disk_b: DiskImage | None = None
        self.expected_b_id: str | None = None
        self.expected_a_id: str | None = None

        self.state = ST_HEALTHY
        self.dirty: set[int] = set()         # DEGRADED 期间待同步的块
        self.pending: set[int] = set()       # 重建中待拷贝的块
        self.inflight: set[int] = set()      # 重建线程正在拷贝的块
        self.full_mode = False
        self.rebuild_total = 0
        self.rebuild_seq = 0                 # 重建代次，掉线即作废旧线程
        self.worker: threading.Thread | None = None
        self._last_pct = -1

        self.events: deque[dict] = deque(maxlen=300)

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    def _event(self, msg: str, level: str = "info") -> None:
        self.events.appendleft({"ts": time.time(), "level": level, "msg": msg})
        log.info("[%s] %s", self.state, msg)

    def initialize(self) -> None:
        os.makedirs(self.data_dir, exist_ok=True)
        with self.lock:
            if os.path.exists(self.path_a_img) and os.path.exists(self.path_b_img):
                # 演练进程重启：两盘文件都在，直接以双盘在线方式打开
                self.disk_a = DiskImage(self.path_a_img, self.path_a_meta)
                self.disk_b = DiskImage(self.path_b_img, self.path_b_meta)
                self.disk_a.open()
                self.disk_b.open()
                self.expected_a_id = self.disk_a.disk_id
                self.expected_b_id = self.disk_b.disk_id
                self.state = ST_HEALTHY
                self._event("检测到已有镜像文件，双盘以 HEALTHY 状态挂载")
            else:
                self._create_fresh_pair()
                self._event("初始化：创建两块全新空盘，进入 HEALTHY 双盘镜像")

    def _create_fresh_pair(self) -> None:
        self.disk_a = DiskImage.create(self.path_a_img, self.path_a_meta, self.num_blocks)
        self.disk_b = DiskImage.create(self.path_b_img, self.path_b_meta, self.num_blocks)
        self.expected_a_id = self.disk_a.disk_id
        self.expected_b_id = self.disk_b.disk_id
        self.state = ST_HEALTHY
        self.dirty.clear()
        self.pending.clear()
        self.inflight.clear()
        self.gen = [0] * self.num_blocks
        self.rebuild_seq += 1
        self.full_mode = False
        self.rebuild_total = 0

    def reset(self) -> None:
        """清空全部数据，回到两块全新空盘的 HEALTHY 状态。"""
        with self.lock:
            self.rebuild_seq += 1  # 让可能存在的旧重建线程退出
            os.makedirs(self.data_dir, exist_ok=True)
            for disk in (self.disk_a, self.disk_b):
                if disk is not None:
                    disk.close()
            for p in (self.path_a_img, self.path_a_meta, self.path_b_img, self.path_b_meta):
                if os.path.exists(p):
                    os.remove(p)
            self._create_fresh_pair()
            self._event("已重置演练环境：两块盘重新初始化为空盘")

    # ------------------------------------------------------------------ #
    # 整块读写
    # ------------------------------------------------------------------ #
    def write_block(self, idx: int, data: bytes) -> dict:
        if not (0 <= idx < self.num_blocks):
            raise DiskError(f"块号越界：{idx}（范围 0..{self.num_blocks - 1}）")
        if len(data) != BLOCK_SIZE:
            raise DiskError(f"必须按 {BLOCK_SIZE} 字节整块写入，收到 {len(data)} 字节")
        with self.lock:
            if self.state == ST_PRIMARY_OFFLINE:
                raise DiskError("主盘 A 已离线，当前为只读状态，不能写入")
        block_lock = self.block_locks[idx]
        with block_lock:
            # 1) 主盘 A 先写，A 是权威数据源
            self.disk_a.write_block(idx, data)
            with self.lock:
                self.gen[idx] += 1
                b_written = False
                if self.state == ST_HEALTHY:
                    # 2a) 双盘镜像：两盘都写成才确认
                    try:
                        self.disk_b.write_block(idx, data)
                        b_written = True
                    except OSError:
                        self._mark_b_offline_locked(idx)
                elif self.state == ST_REBUILDING:
                    # 2b) 重建中：顺手把新数据也写到 B，省一次回拷；
                    #     若该块正在被重建线程拷贝，线程会凭代次复查并重排
                    try:
                        self.disk_b.write_block(idx, data)
                        b_written = True
                        if idx not in self.inflight:
                            self.pending.discard(idx)
                    except OSError:
                        self._mark_b_offline_locked(idx)
                elif self.state == ST_DEGRADED:
                    # 2c) B 离线：只确认 A，并标记该块待同步
                    self.dirty.add(idx)
                return {
                    "index": idx,
                    "written_to": ["A"] + (["B"] if b_written else []),
                    "generation": self.gen[idx],
                    "state": self.state,
                }

    def read_block(self, idx: int, disk: str = "logical") -> bytes:
        if not (0 <= idx < self.num_blocks):
            raise DiskError(f"块号越界：{idx}")
        with self.lock:
            if disk == "logical":
                if self.state == ST_PRIMARY_OFFLINE:
                    target = self.disk_b  # 主盘离线，从替换盘读回
                else:
                    target = self.disk_a
            elif disk == "a":
                if not self.disk_a.online:
                    raise DiskError("主盘 A 当前离线")
                target = self.disk_a
            elif disk == "b":
                if not self.disk_b.online:
                    raise DiskError("替换盘 B 当前离线")
                target = self.disk_b
            else:
                raise DiskError("disk 取值必须是 logical / a / b")
            return target.read_block(idx)

    # ------------------------------------------------------------------ #
    # 盘位操作：掉线 / 接回 / 换空盘
    # ------------------------------------------------------------------ #
    def _mark_b_offline_locked(self, idx: int | None = None) -> None:
        """B 盘 I/O 失败时的内部降级路径。"""
        if self.disk_b.online:
            self.disk_b.close()
        if self.state == ST_REBUILDING:
            self.rebuild_seq += 1
            # 未完成的块全部转回 dirty，原盘接回后只补这些
            self.dirty |= self.pending | self.inflight
            self.pending.clear()
            self.inflight.clear()
        if idx is not None:
            self.dirty.add(idx)
        self.state = ST_DEGRADED
        self._event("替换盘 B 写入失败，已降级为 DEGRADED", "warn")

    def detach_b(self) -> dict:
        """模拟替换盘 B 掉线（重建中掉线也允许，主盘 A 不受影响）。"""
        with self.lock:
            if not self.disk_b.online:
                raise DiskError("替换盘 B 已经处于离线状态")
            self.disk_b.close()
            if self.state == ST_REBUILDING:
                self.rebuild_seq += 1
                self.dirty |= self.pending | self.inflight
                self.pending.clear()
                self.inflight.clear()
                self._event("重建中替换盘 B 掉线，重建暂停，未同步块已保留", "warn")
            elif self.state == ST_HEALTHY:
                self._event("替换盘 B 掉线，主盘 A 继续单独提供读写")
            self.state = ST_DEGRADED
            return self.status()

    def attach_b(self, mode: str) -> dict:
        """接回 B 盘。mode='same' 原盘接回（部分重建）；'empty' 换空盘（全量重建）。"""
        if mode not in ("same", "empty"):
            raise DiskError("mode 必须是 same（原盘接回）或 empty（换空盘）")
        with self.lock:
            if self.disk_b.online:
                raise DiskError("替换盘 B 已在线，无需接盘")
            if self.state != ST_DEGRADED:
                raise DiskError(f"当前状态 {self.state} 不允许接 B 盘")

            if mode == "same":
                if not (os.path.exists(self.path_b_img) and os.path.exists(self.path_b_meta)):
                    raise DiskError("找不到原 B 盘镜像文件，无法原盘接回，请改用换空盘")
                self.disk_b.open()
                if self.disk_b.disk_id != self.expected_b_id:
                    wrong_id = self.disk_b.disk_id
                    self.disk_b.close()  # 身份不符，立即下线避免占用 fd
                    raise DiskError(
                        f"盘身份不符（期望 {self.expected_b_id[:8]}…，实际 {wrong_id[:8]}…），"
                        "这不是原来那块盘；确认要换盘请使用「换空盘」执行全量重建"
                    )
                self.pending = set(self.dirty)
                self.full_mode = False
                self._event(
                    f"原替换盘接回（盘身份匹配），启动部分重建，待同步 {len(self.pending)} 块"
                )
            else:
                # 换空盘：覆盖镜像文件并分配新盘身份，从头重建
                self.disk_b = DiskImage.create(
                    self.path_b_img, self.path_b_meta, self.num_blocks
                )
                self.expected_b_id = self.disk_b.disk_id
                self.pending = set(range(self.num_blocks))
                self.full_mode = True
                self._event("换上一块全新空盘（新盘身份），启动全量重建")

            self.dirty.clear()
            self.inflight.clear()
            self.rebuild_total = len(self.pending)
            self._last_pct = -1
            self.state = ST_REBUILDING
            self.rebuild_seq += 1
            seq = self.rebuild_seq
            self.worker = threading.Thread(
                target=self._rebuild_worker, args=(seq,), name="rebuild", daemon=True
            )
            self.worker.start()
            return self.status()

    def detach_a(self) -> dict:
        """模拟主盘 A 离线（仅双盘镜像 HEALTHY 时允许）。"""
        with self.lock:
            if not self.disk_a.online:
                raise DiskError("主盘 A 已经离线")
            if self.state != ST_HEALTHY:
                raise DiskError(f"当前状态 {self.state}，仅 HEALTHY 双盘镜像时可模拟主盘离线")
            self.disk_a.close()
            self.state = ST_PRIMARY_OFFLINE
            self._event("主盘 A 离线，系统只读，数据从替换盘 B 读回", "warn")
            return self.status()

    def attach_a(self) -> dict:
        """主盘 A 原盘接回（离线期间无写入，数据未变化，直接恢复镜像）。"""
        with self.lock:
            if self.disk_a.online:
                raise DiskError("主盘 A 已在线")
            if self.state != ST_PRIMARY_OFFLINE:
                raise DiskError("仅 PRIMARY_OFFLINE 状态可接回主盘")
            self.disk_a.open()
            if self.disk_a.disk_id != self.expected_a_id:
                self.disk_a.close()
                raise DiskError("主盘盘身份不符，演练仅支持原盘接回")
            self.state = ST_HEALTHY
            self._event("主盘 A 原盘接回，双盘镜像恢复")
            return self.status()

    # ------------------------------------------------------------------ #
    # 后台重建
    # ------------------------------------------------------------------ #
    def _rebuild_worker(self, seq: int) -> None:
        while True:
            with self.lock:
                if self.state != ST_REBUILDING or seq != self.rebuild_seq:
                    return  # 已被掉线/重置作废
                if not self.pending:
                    if self.inflight:
                        wait = True
                        idx = -1
                        g0 = -1
                    else:
                        self.state = ST_HEALTHY
                        self.full_mode = False
                        self.rebuild_total = 0
                        self._event("重建追平，双盘镜像恢复：此后新写入需两盘都落盘才确认")
                        return
                else:
                    idx = min(self.pending)  # 按块号顺序，进度可预测
                    self.pending.discard(idx)
                    self.inflight.add(idx)
                    g0 = self.gen[idx]
                    wait = False
            if wait:
                time.sleep(0.05)
                continue

            block_lock = self.block_locks[idx]
            try:
                with block_lock:
                    data = self.disk_a.read_block(idx)
                    # 模拟重建耗时：只持有该块的锁，其它块照常读写
                    time.sleep(self.rebuild_delay)
                    with self.lock:
                        if self.state != ST_REBUILDING or seq != self.rebuild_seq:
                            return
                        if self.gen[idx] != g0:
                            # 拷贝期间该块又被改写，重排到队尾重拷
                            self.inflight.discard(idx)
                            self.pending.add(idx)
                            self._event(f"块 {idx} 重建期间被改写，重新排队拷贝", "info")
                            continue
                    self.disk_b.write_block(idx, data)
                    with self.lock:
                        self.inflight.discard(idx)
                        if self.gen[idx] != g0:  # 防御性复查（块锁保护下通常不会发生）
                            self.pending.add(idx)
                        else:
                            self._log_progress_locked()
            except OSError as exc:
                log.exception("rebuild io error")
                with self.lock:
                    if seq == self.rebuild_seq and self.state == ST_REBUILDING:
                        self._mark_b_offline_locked()
                        self._event(f"重建 I/O 错误，B 盘下线：{exc}", "error")
                return

    def _log_progress_locked(self) -> None:
        if self.rebuild_total == 0:
            return
        done = self.rebuild_total - len(self.pending) - len(self.inflight)
        pct = int(done * 100 / self.rebuild_total)
        bucket = pct // 10 * 10
        if bucket > self._last_pct and bucket > 0:
            self._last_pct = bucket
            self._event(f"重建进度 {pct}%（{done}/{self.rebuild_total} 块）")

    # ------------------------------------------------------------------ #
    # 观测接口
    # ------------------------------------------------------------------ #
    def status(self) -> dict:
        with self.lock:
            rebuild = None
            if self.state == ST_REBUILDING:
                remaining = len(self.pending) + len(self.inflight)
                done = self.rebuild_total - remaining
                rebuild = {
                    "active": True,
                    "full_mode": self.full_mode,
                    "total": self.rebuild_total,
                    "done": max(done, 0),
                    "remaining": remaining,
                    "inflight": sorted(self.inflight),
                    "percent": round(done * 100 / self.rebuild_total, 1) if self.rebuild_total else 100.0,
                }
            return {
                "state": self.state,
                "block_size": BLOCK_SIZE,
                "num_blocks": self.num_blocks,
                "rebuild_delay": self.rebuild_delay,
                "disks": {
                    "a": {"online": self.disk_a.online, "disk_id": self.disk_a.disk_id},
                    "b": {
                        "online": self.disk_b.online,
                        "disk_id": self.disk_b.disk_id,
                        "expected_disk_id": self.expected_b_id,
                    },
                },
                "degraded": {"dirty_blocks": len(self.dirty), "dirty_list": sorted(self.dirty)},
                "rebuild": rebuild,
            }

    def verify(self) -> dict:
        """逐块比对 A、B 物理数据，返回不一致块清单。"""
        with self.lock:
            if not (self.disk_a.online and self.disk_b.online):
                raise DiskError("需要两块盘都在线才能比对")
            mismatches = []
            for idx in range(self.num_blocks):
                if self.disk_a.read_block(idx) != self.disk_b.read_block(idx):
                    mismatches.append(idx)
            return {
                "compared": self.num_blocks,
                "mismatch_count": len(mismatches),
                "mismatches": mismatches[:64],
                "truncated": len(mismatches) > 64,
            }

    def overview(self) -> list[dict]:
        """紧凑块视图：每块在两块盘上的 CRC、非零长度与预览，供网页表格渲染。"""
        import zlib

        with self.lock:
            rows = []
            for idx in range(self.num_blocks):
                row = {"index": idx}
                for name, disk in (("a", self.disk_a), ("b", self.disk_b)):
                    if disk.online:
                        raw = disk.read_block(idx)
                        nonzero = len(raw.rstrip(b"\x00"))
                        preview = raw[:32].hex()
                        row[name] = {
                            "crc": zlib.crc32(raw) & 0xFFFFFFFF,
                            "nonzero_length": nonzero,
                            "preview_hex": preview,
                        }
                    else:
                        row[name] = None
                rows.append(row)
            return rows
