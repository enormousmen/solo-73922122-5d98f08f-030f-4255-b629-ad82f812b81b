// 双盘镜像演练台前端逻辑
const $ = (id) => document.getElementById(id);
let pollTimer = null;
let lastStatus = null;

async function api(path, options = {}) {
  const resp = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const body = await resp.json();
  if (!resp.ok) throw new Error(body.error || `HTTP ${resp.status}`);
  return body;
}

function toast(msg, isError = false) {
  const el = $("toast");
  el.textContent = msg;
  el.className = `toast${isError ? " error" : ""}`;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.add("hidden"), 4000);
}

async function call(path, options) {
  try {
    const r = await api(path, options);
    await refresh();
    return r;
  } catch (e) {
    toast(e.message, true);
  }
}

// --------------------------------------------------------------------- //
// 状态渲染
// --------------------------------------------------------------------- //
function renderStatus(s) {
  lastStatus = s;
  const badge = $("state-badge");
  badge.textContent = s.state;
  badge.className = `badge ${s.state}`;

  const chipA = $("disk-a-chip");
  chipA.innerHTML = `<span class="dot ${s.disks.a.online ? "on" : "off"}"></span>主盘 A ${s.disks.a.disk_id.slice(0, 8)}… ${s.disks.a.online ? "在线" : "离线"}`;
  const chipB = $("disk-b-chip");
  chipB.innerHTML = `<span class="dot ${s.disks.b.online ? "on" : "off"}"></span>替换盘 B ${s.disks.b.online ? s.disks.b.disk_id.slice(0, 8) + "… " : ""}${s.disks.b.online ? "在线" : "离线"}`;
  $("meta-chip").textContent = `${s.num_blocks} 块 × ${s.block_size} B = ${(s.num_blocks * s.block_size / 1024).toFixed(0)} KiB / 盘 · 重建每块 ${s.rebuild_delay}s`;

  // 重建进度
  const box = $("rebuild-box");
  if (s.rebuild && s.rebuild.active) {
    box.classList.remove("hidden");
    $("rebuild-title").textContent = s.rebuild.full_mode ? "全量重建中（换空盘，从头复制）" : "部分重建中（原盘接回，只补未同步块）";
    $("rebuild-count").textContent = `还差 ${s.rebuild.remaining} 块`;
    $("progress-bar").style.width = `${s.rebuild.percent}%`;
    $("rebuild-detail").textContent =
      `已完成 ${s.rebuild.done}/${s.rebuild.total} 块（${s.rebuild.percent}%），正在拷贝块 ${s.rebuild.inflight.join(", ") || "-"}；重建期间主盘 A 可继续读写`;
  } else {
    box.classList.add("hidden");
  }

  const dirty = s.degraded.dirty_list;
  $("dirty-box").textContent = s.state === "DEGRADED"
    ? `B 离线待同步块（${dirty.length} 个）：${dirty.length ? dirty.join(", ") : "无（掉线期间尚无新写入）"}`
    : "";

  // 按钮可用性
  const bOnline = s.disks.b.online;
  const aOnline = s.disks.a.online;
  $("btn-detach-b").disabled = !bOnline;
  $("btn-attach-same").disabled = bOnline || s.state !== "DEGRADED";
  $("btn-attach-empty").disabled = bOnline || s.state !== "DEGRADED";
  $("btn-detach-a").disabled = !aOnline || s.state !== "HEALTHY";
  $("btn-attach-a").disabled = aOnline || s.state !== "PRIMARY_OFFLINE";
  $("btn-write").disabled = s.state === "PRIMARY_OFFLINE";
}

function crcHex(n) {
  return n == null ? "" : "0x" + n.toString(16).padStart(8, "0");
}

async function renderBlocks() {
  const data = await api("/api/blocks");
  const dirty = new Set((lastStatus?.degraded?.dirty_list) || []);
  const tbody = $("block-table").querySelector("tbody");
  tbody.innerHTML = "";
  for (const row of data.blocks) {
    const tr = document.createElement("tr");
    const cellA = row.a
      ? `<td class="mono">${crcHex(row.a.crc)} / ${row.a.nonzero_length} B${dirty.has(row.index) ? '<span class="dirty-tag">待同步</span>' : ""}</td>`
      : `<td class="offline-cell">离线</td>`;
    const cellB = row.b
      ? `<td class="mono">${crcHex(row.b.crc)} / ${row.b.nonzero_length} B</td>`
      : `<td class="offline-cell">离线</td>`;
    let match;
    if (!row.a || !row.b) match = `<span class="offline-cell">-</span>`;
    else match = row.a.crc === row.b.crc ? `<span class="match-yes">一致</span>` : `<span class="match-no">不一致</span>`;
    tr.innerHTML = `<td class="mono">${row.index}</td>${cellA}${cellB}<td>${match}</td>
      <td><button class="btn" data-idx="${row.index}">编辑</button></td>`;
    tbody.appendChild(tr);
  }
  tbody.querySelectorAll("button[data-idx]").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("edit-index").value = btn.dataset.idx;
      readBlock();
    });
  });
}

async function renderEvents() {
  const events = await api("/api/events");
  const ul = $("event-log");
  ul.innerHTML = "";
  for (const e of events) {
    const li = document.createElement("li");
    li.className = e.level;
    const t = new Date(e.ts * 1000).toLocaleTimeString("zh-CN", { hour12: false });
    li.innerHTML = `<span class="t">${t}</span><span class="msg"></span>`;
    li.querySelector(".msg").textContent = e.msg;
    ul.appendChild(li);
  }
}

let refreshChain = Promise.resolve();
async function refresh() {
  // 串行化刷新，避免慢响应互相覆盖
  refreshChain = refreshChain.then(async () => {
    try {
      const s = await api("/api/status");
      renderStatus(s);
      await renderBlocks();
      await renderEvents();
    } catch (e) {
      console.error(e);
    }
  });
  return refreshChain;
}

// --------------------------------------------------------------------- //
// 块读写
// --------------------------------------------------------------------- //
async function readBlock() {
  const idx = Number($("edit-index").value);
  try {
    const r = await api(`/api/blocks/${idx}?disk=${$("edit-disk").value}`);
    $("edit-data").value = r.utf8;
    const bytes = r.hex.match(/.{1,2}/g).slice(0, 128).join(" ");
    $("edit-hex").textContent = bytes + (r.size > 128 ? " …" : "");
  } catch (e) {
    toast(e.message, true);
  }
}

async function writeBlock() {
  const idx = Number($("edit-index").value);
  const encoding = $("edit-encoding").value;
  const data = $("edit-data").value;
  $("write-result").textContent = "写入中…";
  try {
    const r = await api(`/api/blocks/${idx}`, {
      method: "PUT",
      body: JSON.stringify({ data, encoding }),
    });
    const ack = r.written_to.includes("B")
      ? "已确认：主盘 A 与替换盘 B 均落盘"
      : `已确认：仅主盘 A 落盘（状态 ${r.state}），块代次 ${r.generation}`;
    $("write-result").textContent = ack;
    toast(ack);
    await refresh();
  } catch (e) {
    $("write-result").textContent = "";
    toast(e.message, true);
  }
}

// --------------------------------------------------------------------- //
// 绑定
// --------------------------------------------------------------------- //
$("btn-detach-b").addEventListener("click", () => call("/api/disks/b/detach", { method: "POST" }));
$("btn-attach-same").addEventListener("click", () =>
  call("/api/disks/b/attach", { method: "POST", body: JSON.stringify({ mode: "same" }) }));
$("btn-attach-empty").addEventListener("click", () =>
  call("/api/disks/b/attach", { method: "POST", body: JSON.stringify({ mode: "empty" }) }));
$("btn-detach-a").addEventListener("click", () => call("/api/disks/a/detach", { method: "POST" }));
$("btn-attach-a").addEventListener("click", () => call("/api/disks/a/attach", { method: "POST" }));
$("btn-reset").addEventListener("click", async () => {
  if (!confirm("确认重置？两块盘镜像文件将被清空重建。")) return;
  await call("/api/reset", { method: "POST" });
  toast("环境已重置为两块全新空盘");
});
$("btn-read").addEventListener("click", readBlock);
$("btn-write").addEventListener("click", writeBlock);

refresh();
pollTimer = setInterval(refresh, 1000);
