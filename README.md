# 双盘镜像替换演练台（Flask + Docker Compose）

值班员演练用的 RAID-1 双盘镜像模拟器：主盘 A 在替换盘 B 故障后继续提供读写，
接回 B 盘后后台重建追平，恢复双盘镜像；随后还可模拟主盘离线、从替换盘读回数据。

- 数据保存在**本地镜像文件**中（`disk_a.img` / `disk_b.img`，各带一个盘身份 sidecar）
- 网页所有读写按 **4 KiB 整块**进行（`os.pread` / `os.pwrite`，4096 字节寻址）
- 可模拟：替换盘**掉线 / 原盘接回 / 换空盘**、主盘离线与接回
- 页面实时显示重建进度与「还差多少块」
- 后台重建必须追上所有已确认写入，包括**复制后又被改写的块**（块代次复查 + 自动重拷）

## 一、启动（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

镜像文件保存在 compose 卷 `mirror-data`（容器内 `/data`），容器重建后演练数据仍在。
环境变量可调：`MIRROR_NUM_BLOCKS`（默认 128 块/盘，即 512 KiB/盘）、
`MIRROR_REBUILD_DELAY`（每块重建耗时秒数，默认 0.02，便于观察进度）。

本地无 Docker 时的等价运行方式：

```bash
python3 -m venv .venv && .venv/bin/python -m pip install -r requirements.txt
MIRROR_DATA_DIR=./data .venv/bin/python -m app.server
```

## 二、状态机与写入确认语义

| 状态 | 含义 | 写入行为 |
| --- | --- | --- |
| `HEALTHY` | 双盘在线镜像 | A、B **两盘都落盘后才确认**（A 先写，B 后写） |
| `DEGRADED` | B 离线 | 只写 A 即确认，块号记入 dirty 待同步集合，主盘读写不受影响 |
| `REBUILDING` | B 在线、后台重建中 | 仍立即确认 A；新数据顺带写 B，正在拷贝的块若被改写则凭代次重排重拷 |
| `PRIMARY_OFFLINE` | A 离线（仅 HEALTHY 可进入） | 只读，逻辑读自动从 B 返回 |

接盘规则：

- **原盘接回**：校验盘身份（meta sidecar 中的 disk_id），只重建 dirty 集合中的未同步块（部分重建）
- **换空盘**：分配新盘身份、覆盖镜像文件，**从头全量重建**全部块
- 插入身份不符的外来盘时「原盘接回」返回 409，B 保持离线

重建期间每个块各有一把锁：重建只阻塞正在拷贝的那一块，其它块主盘照常读写。

## 三、建议演练流程（页面按钮）

1. 在块浏览器选块写入文本，观察 A/B 两盘 CRC 一致、确认信息为「两盘均落盘」
2. 点「替换盘 B 掉线」→ 继续写几个块，页面显示待同步块列表
3. 点「B 原盘接回」→ 观察部分重建进度（只补未同步块）；重建进行中继续改写块，
   事件日志出现「重建期间被改写，重新排队拷贝」，追平后自动回到 HEALTHY
4. 再次掉线后点「B 换空盘」→ 观察全量重建（128/128 块）与新盘身份
5. HEALTHY 下写入新块并从 A、B 分别读回核对
6. 点「主盘 A 离线」→ 写入被拒（只读），逻辑读全部从 B 返回；接回 A 后恢复镜像

## 四、API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/status` | 状态、盘在线情况、dirty 列表、重建进度（含 remaining） |
| GET | `/api/blocks` | 全部块的 CRC32 / 有效字节预览 |
| GET | `/api/blocks/<i>?disk=logical\|a\|b` | 读整块（hex/base64/utf8） |
| PUT | `/api/blocks/<i>` | 4 KiB 整块写入（utf8 自动零填充或 base64） |
| POST | `/api/disks/b/detach` `/attach` `{mode:same\|empty}` | B 掉线 / 接回 |
| POST | `/api/disks/a/detach` `/attach` | 主盘离线 / 接回 |
| GET | `/api/verify` | 逐块物理比对 A、B |
| GET | `/api/events` | 事件日志 |
| POST | `/api/reset` | 清空重建为两块新空盘 |
| POST | `/api/test/inject-foreign-b` | 演练辅助：给离线 B 注入外来盘身份 |

## 五、自测

```bash
# 服务启动后（Docker 场景把 URL 换成 http://localhost:8000）
MIRROR_BASE_URL=http://127.0.0.1:8000 .venv/bin/python tests/selftest.py
```

脚本通过 HTTP API 端到端驱动，覆盖：重建中改写追平、两种接盘方式、
恢复镜像后的写入读回、主盘离线从 B 读回等 53 项断言。

## 六、已知余项

- 本仓库交付 Dockerfile 与 docker-compose.yml；开发沙箱内无 Docker 守护进程，
  容器构建与 `docker compose up` 未在本机实际执行，等价路径已用 venv 实测通过
- 为演练工具，单进程多线程实现，未做多进程/多副本水平扩展
- 镜像文件大小与块数固定（建盘时确定），不支持在线扩容
