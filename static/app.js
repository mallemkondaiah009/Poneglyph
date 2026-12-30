const state = {
  view: "chat", // "chat" | "library"
  threadId: "chat-" + Math.random().toString(36).slice(2, 8),
  selectedDocIds: new Set(),
  documents: [],
  threads: [],
  chatFilter: "",
  libFilter: "",
  libTab: "all",
  libView: "grid",
  latestCitations: [],
};

const el = {
  appShell: document.querySelector(".app-shell"),
  chatWorkspace: document.getElementById("chatWorkspace"),
  libraryPage: document.getElementById("libraryPage"),
  libSidebarOpenBtn: document.getElementById("libSidebarOpenBtn"),
  libBackToChatBtn: document.getElementById("libBackToChatBtn"),
  libSearchInput: document.getElementById("libSearchInput"),
  viewGridBtn: document.getElementById("viewGridBtn"),
  viewListBtn: document.getElementById("viewListBtn"),
  toggleUrlTileBtn: document.getElementById("toggleUrlTileBtn"),
  sidebar: document.getElementById("sidebar"),
  sidebarBackdrop: document.getElementById("sidebarBackdrop"),
  sidebarCollapseBtn: document.getElementById("sidebarCollapseBtn"),
  sidebarOpenBtn: document.getElementById("sidebarOpenBtn"),
  newThreadBtn: document.getElementById("newThreadBtn"),
  searchToggleBtn: document.getElementById("searchToggleBtn"),
  searchBarWrap: document.getElementById("searchBarWrap"),
  chatSearchInput: document.getElementById("chatSearchInput"),
  libraryBtn: document.getElementById("libraryBtn"),
  uploadsCountBadge: document.getElementById("uploadsCountBadge"),
  threadList: document.getElementById("threadList"),
  threadTitle: document.getElementById("threadTitle"),
  scopeBadge: document.getElementById("scopeBadge"),
  sourcesToggleBtn: document.getElementById("sourcesToggleBtn"),
  sourcesToggleLabel: document.getElementById("sourcesToggleLabel"),
  fileInput: document.getElementById("fileInput"),
  attachBtn: document.getElementById("attachBtn"),
  activeJobPill: document.getElementById("activeJobPill"),
  dropZone: document.getElementById("dropZone"),
  browseBtn: document.getElementById("browseBtn"),
  urlForm: document.getElementById("urlForm"),
  urlInput: document.getElementById("urlInput"),
  jobStatus: document.getElementById("jobStatus"),
  docList: document.getElementById("docList"),
  clearFilterBtn: document.getElementById("clearFilterBtn"),
  chatScroll: document.getElementById("chatMessages"),
  chatColumn: document.querySelector(".chat-column"),
  chatForm: document.getElementById("chatForm"),
  chatInput: document.getElementById("chatInput"),
  sendBtn: document.getElementById("sendBtn"),
  evidenceDrawer: document.getElementById("evidenceDrawer"),
  closeDrawerBtn: document.getElementById("closeDrawerBtn"),
  evidenceList: document.getElementById("evidenceList"),
  evidenceMeta: document.getElementById("evidenceMeta"),
  imageModal: document.getElementById("imageModal"),
  modalImg: document.getElementById("modalImg"),
  modalCaption: document.getElementById("modalCaption"),
  closeModalBtn: document.getElementById("closeModalBtn"),
  docViewerModal: document.getElementById("docViewerModal"),
  docViewerTitle: document.getElementById("docViewerTitle"),
  docViewerNewTab: document.getElementById("docViewerNewTab"),
  docViewerFrame: document.getElementById("docViewerFrame"),
  docViewerRich: document.getElementById("docViewerRich"),
  closeDocViewerBtn: document.getElementById("closeDocViewerBtn"),
  confirmModal: document.getElementById("confirmModal"),
  confirmTitle: document.getElementById("confirmTitle"),
  confirmMessage: document.getElementById("confirmMessage"),
  confirmCancelBtn: document.getElementById("confirmCancelBtn"),
  confirmOkBtn: document.getElementById("confirmOkBtn"),
  toastContainer: document.getElementById("toastContainer"),
  chatMenu: document.getElementById("chatMenu"),
  chatMenuPinBtn: document.getElementById("chatMenuPinBtn"),
  chatMenuPinLabel: document.getElementById("chatMenuPinLabel"),
  chatMenuRenameBtn: document.getElementById("chatMenuRenameBtn"),
  chatMenuDeleteBtn: document.getElementById("chatMenuDeleteBtn"),
  renameModal: document.getElementById("renameModal"),
  renameForm: document.getElementById("renameForm"),
  renameInput: document.getElementById("renameInput"),
  renameCancelBtn: document.getElementById("renameCancelBtn"),
  ingestModal: document.getElementById("ingestModal"),
  ingestStatusTag: document.getElementById("ingestStatusTag"),
  ingestSourceTitle: document.getElementById("ingestSourceTitle"),
  ingestPct: document.getElementById("ingestPct"),
  ingestBgBtn: document.getElementById("ingestBgBtn"),
  closeIngestModalBtn: document.getElementById("closeIngestModalBtn"),
  ingestModalBody: document.getElementById("ingestModalBody"),
};

let activeIngestTab = "activity";
let latestJobSnapshot = null;

function openIngestModal() {
  el.ingestModal.classList.remove("hidden");
}

function closeIngestModal() {
  el.ingestModal.classList.add("hidden");
}

function renderIngestModal(job) {
  latestJobSnapshot = job;
  const pct = Math.max(0, Math.min(100, job.progress || 0));
  const isDone = job.status === "completed";
  const isErr = job.status === "failed";

  el.ingestStatusTag.textContent = isErr ? "Failed" : isDone ? "Ready" : "Processing";
  el.ingestSourceTitle.textContent = job.source;
  el.ingestPct.textContent = `${pct}%`;

  const stageIdx = isDone
    ? 4
    : job.status === "indexing"
    ? 3
    : job.status === "captioning"
    ? (pct >= 72 ? 2 : 1)
    : 0;
  const stages = ["Parse", "Extract & OCR", "Chunk", "Index"];
  const stepperHtml = stages
    .map((name, i) => {
      const cls = i < stageIdx ? "done" : i === stageIdx && !isErr ? "active" : "";
      const icon = i < stageIdx ? "✓" : String(i + 1);
      return `<div class="stepper-step ${cls}"><span class="stepper-dot">${icon}</span><span>${name}</span></div>`;
    })
    .join("");

  const previews = job.chunk_previews || [];
  const imgPreviews = previews.filter((p) => p.type === "image");
  const tblPreviews = previews.filter((p) => p.type === "table");
  const txtPreviews = previews.filter((p) => p.type === "text");

  let panelHtml = "";
  if (activeIngestTab === "activity") {
    panelHtml = `<div class="pipeline-terminal" style="max-height:none;flex:1;">${(job.events || [])
      .map(
        (ev) =>
          `<div class="pipeline-event ${ev.status}"><span class="ev-dot"></span><span class="ev-time">${ev.time}</span><span><strong>${_escapeHtml(ev.label)}</strong>${ev.detail ? ` — ${_escapeHtml(ev.detail)}` : ""}</span></div>`
      )
      .join("") || `<div class="empty-subtle">${_escapeHtml(job.stage || job.status)}</div>`}</div>`;
  } else if (activeIngestTab === "images") {
    panelHtml = imgPreviews.length
      ? `<div class="ingest-img-grid">${imgPreviews
          .map(
            (p) => `
            <div class="ingest-img-card">
              ${p.image_url ? `<img src="${p.image_url}" alt="Extracted figure" data-zoom="1" />` : ""}
              <div class="ingest-img-caption">${p.page ? `p.${p.page} · ` : ""}${_escapeHtml(p.snippet || "")}</div>
            </div>`
          )
          .join("")}</div>`
      : `<div class="empty-subtle">No extracted images yet...</div>`;
  } else if (activeIngestTab === "tables") {
    panelHtml = tblPreviews.length
      ? tblPreviews
          .map(
            (p) => `
            <div class="ingest-table-card">
              ${p.page ? `<span class="slide-label">Page ${p.page}</span>` : ""}
              ${p.table_image_url ? `<img src="${p.table_image_url}" alt="Table snapshot" data-zoom="1" />` : ""}
              <div class="evidence-snippet">${renderMarkdown(p.snippet || "")}</div>
            </div>`
          )
          .join("")
      : `<div class="empty-subtle">No extracted tables yet...</div>`;
  } else {
    panelHtml = txtPreviews.length
      ? txtPreviews
          .map((p) => `<div class="ingest-text-card">${_escapeHtml(p.snippet || "")}</div>`)
          .join("")
      : `<div class="empty-subtle">No text chunks yet...</div>`;
  }

  el.ingestModalBody.innerHTML = `
    <div class="pipeline-bar"><div class="pipeline-fill" style="width:${pct}%"></div></div>
    <div class="pipeline-stepper">${stepperHtml}</div>
    <div class="pipeline-kpis">
      <div class="pipeline-kpi"><span>Tables</span><strong>${job.tables_found || job.table_chunks || 0}</strong></div>
      <div class="pipeline-kpi"><span>Figures</span><strong>${job.images_found || job.image_chunks || 0}</strong></div>
      <div class="pipeline-kpi"><span>Chunks</span><strong>${job.chunks_added || previews.length || 0}</strong></div>
    </div>
    <div class="ingest-tabs">
      <button type="button" class="ingest-tab${activeIngestTab === "activity" ? " active" : ""}" data-itab="activity">Activity</button>
      <button type="button" class="ingest-tab${activeIngestTab === "images" ? " active" : ""}" data-itab="images">Images (${imgPreviews.length})</button>
      <button type="button" class="ingest-tab${activeIngestTab === "tables" ? " active" : ""}" data-itab="tables">Tables (${tblPreviews.length})</button>
      <button type="button" class="ingest-tab${activeIngestTab === "text" ? " active" : ""}" data-itab="text">Text (${txtPreviews.length})</button>
    </div>
    <div class="ingest-panel">${panelHtml}</div>
  `;

  el.ingestModalBody.querySelectorAll(".ingest-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      activeIngestTab = btn.dataset.itab;
      if (latestJobSnapshot) renderIngestModal(latestJobSnapshot);
    });
  });

  el.ingestModalBody.querySelectorAll('[data-zoom="1"]').forEach((img) => {
    img.addEventListener("click", () => {
      el.modalImg.src = img.src;
      el.modalCaption.textContent = job.source;
      el.imageModal.classList.remove("hidden");
    });
  });
}

let menuTargetThread = null;
let renameTargetThread = null;

function closeChatMenu() {
  el.chatMenu.classList.add("hidden");
  document.querySelectorAll(".thread-item.menu-open").forEach((n) => n.classList.remove("menu-open"));
  menuTargetThread = null;
}

function openChatMenu(thread, anchorBtn, rowEl) {
  const alreadyOpen = menuTargetThread && menuTargetThread.thread_id === thread.thread_id && !el.chatMenu.classList.contains("hidden");
  closeChatMenu();
  if (alreadyOpen) return;

  menuTargetThread = thread;
  el.chatMenuPinLabel.textContent = thread.pinned ? "Unpin" : "Pin";
  rowEl.classList.add("menu-open");

  const rect = anchorBtn.getBoundingClientRect();
  el.chatMenu.classList.remove("hidden");
  const menuW = el.chatMenu.offsetWidth || 204;
  const menuH = el.chatMenu.offsetHeight || 136;
  const top = rect.bottom + menuH > window.innerHeight - 10 ? rect.top - menuH - 6 : rect.bottom + 6;
  const left = Math.min(Math.max(8, rect.right - menuW), window.innerWidth - menuW - 8);
  el.chatMenu.style.top = `${Math.max(8, top)}px`;
  el.chatMenu.style.left = `${left}px`;
}

function openRenameModal(thread) {
  renameTargetThread = thread;
  el.renameInput.value = thread.title || thread.thread_id;
  el.renameModal.classList.remove("hidden");
  el.renameInput.focus();
  el.renameInput.select();
}

function closeRenameModal() {
  el.renameModal.classList.add("hidden");
  renameTargetThread = null;
}

function showToast(message, type = "info", duration = 3400) {
  if (!el.toastContainer) return;
  const icons = {
    success: `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>`,
    error: `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>`,
    info: `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>`,
  };
  const toast = document.createElement("div");
  toast.className = `toast ${type}`;
  toast.style.setProperty("--toast-duration", `${duration}ms`);
  toast.innerHTML = `
    <span class="toast-icon">${icons[type] || icons.info}</span>
    <span class="toast-body">${message}</span>
    <button type="button" class="toast-close" aria-label="Dismiss">&times;</button>
    <span class="toast-progress"></span>
  `;
  let closed = false;
  const remove = () => {
    if (closed) return;
    closed = true;
    toast.classList.add("fade-out");
    setTimeout(() => toast.remove(), 220);
  };
  toast.querySelector(".toast-close").addEventListener("click", (e) => {
    e.stopPropagation();
    remove();
  });
  toast.addEventListener("click", remove);
  el.toastContainer.appendChild(toast);
  setTimeout(remove, duration);
}

let confirmResolver = null;

function confirmAction({ title, message, confirmText = "Delete" }) {
  el.confirmTitle.textContent = title;
  el.confirmMessage.textContent = message;
  el.confirmOkBtn.textContent = confirmText;
  el.confirmModal.classList.remove("hidden");
  el.confirmOkBtn.focus();
  return new Promise((resolve) => {
    confirmResolver = resolve;
  });
}

function closeConfirm(result) {
  el.confirmModal.classList.add("hidden");
  if (confirmResolver) {
    const r = confirmResolver;
    confirmResolver = null;
    r(result);
  }
}

function isMobile() {
  return window.innerWidth <= 860;
}

function setEmptyState(isEmpty) {
  state.hasMessages = !isEmpty;
  el.appShell.classList.toggle("is-empty", isEmpty);
  if (el.chatInput) {
    el.chatInput.placeholder = isEmpty ? "How can I help you today?" : "Write a message...";
  }
}

function toggleSidebar() {
  if (isMobile()) {
    const open = el.appShell.classList.toggle("mobile-sidebar-open");
    el.sidebarBackdrop.classList.toggle("hidden", !open);
  } else {
    el.appShell.classList.toggle("sidebar-collapsed");
  }
}

function closeMobileSidebar() {
  el.appShell.classList.remove("mobile-sidebar-open");
  el.sidebarBackdrop.classList.add("hidden");
}

function syncHash() {
  const target = state.view === "library"
    ? "#/library"
    : state.hasMessages
    ? `#/chat/${encodeURIComponent(state.threadId)}`
    : "#/";
  if (window.location.hash !== target) {
    history.replaceState(null, "", target);
  }
}

function openLibrary() {
  state.view = "library";
  closeSourcesDrawer();
  el.chatWorkspace.classList.add("hidden");
  el.libraryPage.classList.remove("hidden");
  el.libraryBtn.classList.add("active");
  syncHash();
}

function closeLibrary() {
  state.view = "chat";
  el.libraryPage.classList.add("hidden");
  el.chatWorkspace.classList.remove("hidden");
  el.libraryBtn.classList.remove("active");
  syncHash();
}

function openSourcesDrawer() {
  el.evidenceDrawer.classList.add("open");
}

function closeSourcesDrawer() {
  el.evidenceDrawer.classList.remove("open");
}

function _escapeHtml(s) {
  return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function _colLetter(idx) {
  let s = "";
  let n = idx + 1;
  while (n > 0) {
    const r = (n - 1) % 26;
    s = String.fromCharCode(65 + r) + s;
    n = Math.floor((n - 1) / 26);
  }
  return s;
}

function _renderSheetTable(rows, filterText = "") {
  if (!rows || !rows.length) return `<div class="empty-subtle">Empty sheet</div>`;
  const [header, ...body] = rows;
  const q = filterText.trim().toLowerCase();
  const filtered = q
    ? body.filter((r) => r.some((c) => String(c).toLowerCase().includes(q)))
    : body;

  const colRow = `<tr class="excel-col-letters"><th class="sheet-corner"></th>${header
    .map((_, i) => `<th>${_colLetter(i)}</th>`)
    .join("")}</tr>`;
  const headerRow = `<tr class="excel-header-row"><th class="sheet-row-num">1</th>${header
    .map((c) => `<th>${_escapeHtml(c)}</th>`)
    .join("")}</tr>`;
  const thead = `<thead>${colRow}${headerRow}</thead>`;
  const tbody = `<tbody>${filtered
    .map(
      (r, idx) =>
        `<tr><td class="sheet-row-num">${idx + 2}</td>${r
          .map((c) => `<td title="${_escapeHtml(c)}">${_escapeHtml(c)}</td>`)
          .join("")}</tr>`
    )
    .join("")}</tbody>`;
  return `<div class="sheet-table-wrap"><table class="sheet-table excel-grid">${thead}${tbody}</table></div>`;
}

async function openDocViewer(docId, title) {
  const fileUrl = `/api/documents/${encodeURIComponent(docId)}/file`;
  const ext = (title || "").split(".").pop().toLowerCase();
  const isNative = ["pdf", "png", "jpg", "jpeg", "webp", "bmp", "tiff", "gif"].includes(ext);

  el.docViewerTitle.textContent = title;
  el.docViewerNewTab.href = fileUrl;
  el.docViewerNewTab.textContent = isNative ? "Open in new tab" : "Download file";
  el.docViewerModal.classList.remove("hidden");

  if (isNative) {
    el.docViewerRich.classList.add("hidden");
    el.docViewerRich.innerHTML = "";
    el.docViewerFrame.classList.remove("hidden");
    el.docViewerFrame.src = fileUrl;
    return;
  }

  // Rich in-app preview for Excel, CSV, DOCX, PPTX, MD, TXT, JSON
  el.docViewerFrame.classList.add("hidden");
  el.docViewerFrame.src = "";
  el.docViewerRich.classList.remove("hidden");
  el.docViewerRich.innerHTML = `<div class="empty-subtle">Loading preview...</div>`;

  try {
    const res = await fetch(`/api/documents/${encodeURIComponent(docId)}/preview`);
    if (!res.ok) throw new Error("Preview unavailable");
    const data = await res.json();

    if (data.type === "pdf" && data.url) {
      el.docViewerRich.classList.add("hidden");
      el.docViewerRich.innerHTML = "";
      el.docViewerFrame.classList.remove("hidden");
      el.docViewerFrame.src = data.url;
      return;
    }

    if (data.type === "sheets") {
      const sheets = data.sheets || [];
      if (!sheets.length) {
        el.docViewerRich.innerHTML = `<div class="empty-subtle">No rows found in workbook.</div>`;
        return;
      }
      let activeIdx = 0;
      const toolbarHtml = `
        <div class="excel-toolbar">
          <input type="text" id="excelFilterInput" class="excel-filter-input" placeholder="Search rows in sheet..." autocomplete="off" />
          <span id="excelMetaBadge" class="excel-meta-badge"></span>
        </div>
      `;
      const tabsHtml = `<div class="excel-bottom-bar">${sheets
        .map(
          (s, i) =>
            `<button type="button" class="sheet-tab-btn${i === 0 ? " active" : ""}" data-sheet-idx="${i}">${_escapeHtml(s.name)}</button>`
        )
        .join("")}</div>`;

      el.docViewerRich.innerHTML = `${toolbarHtml}<div id="sheetContainer" style="flex:1;min-height:0;display:flex;flex-direction:column;"></div>${tabsHtml}`;
      const container = document.getElementById("sheetContainer");
      const metaBadge = document.getElementById("excelMetaBadge");
      const filterInput = document.getElementById("excelFilterInput");

      const updateSheet = () => {
        const s = sheets[activeIdx];
        const rows = s.rows || [];
        const cols = rows[0] ? rows[0].length : 0;
        const dataRows = Math.max(0, rows.length - 1);
        metaBadge.textContent = `${dataRows} rows · ${cols} columns`;
        container.innerHTML = _renderSheetTable(rows, filterInput.value);
      };
      updateSheet();

      filterInput.addEventListener("input", updateSheet);
      el.docViewerRich.querySelectorAll(".sheet-tab-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          el.docViewerRich.querySelectorAll(".sheet-tab-btn").forEach((b) => b.classList.remove("active"));
          btn.classList.add("active");
          activeIdx = Number(btn.dataset.sheetIdx);
          filterInput.value = "";
          updateSheet();
        });
      });
    } else if (data.type === "docx") {
      el.docViewerRich.innerHTML = (data.blocks || [])
        .map((b) => {
          if (b.kind === "heading") return `<h3 class="rich-doc-heading">${_escapeHtml(b.text)}</h3>`;
          if (b.kind === "table") return _renderSheetTable(b.rows);
          return `<p class="rich-doc-p">${_escapeHtml(b.text)}</p>`;
        })
        .join("");
    } else if (data.type === "pptx") {
      el.docViewerRich.innerHTML = (data.slides || [])
        .map(
          (sl) => `
          <div class="slide-card">
            <span class="slide-label">Slide ${sl.number}</span>
            ${(sl.texts || []).map((t) => `<p class="rich-doc-p">${_escapeHtml(t)}</p>`).join("")}
            ${(sl.tables || []).map((rows) => _renderSheetTable(rows)).join("")}
          </div>`
        )
        .join("");
    } else if (data.type === "text") {
      if (data.ext === ".md") {
        el.docViewerRich.innerHTML = `<div class="msg-body">${renderMarkdown(data.content || "")}</div>`;
      } else {
        el.docViewerRich.innerHTML = `<pre class="rich-code">${_escapeHtml(data.content || "")}</pre>`;
      }
    } else {
      el.docViewerRich.innerHTML = `<div class="empty-subtle">Preview not available. Use "Download file" above.</div>`;
    }
  } catch (err) {
    el.docViewerRich.innerHTML = `<div class="empty-subtle">Could not load preview. Click "Download file" above.</div>`;
  }
}

function closeDocViewer() {
  el.docViewerModal.classList.add("hidden");
  el.docViewerFrame.src = "";
  el.docViewerRich.innerHTML = "";
}

function renderMarkdown(text) {
  if (window.marked && typeof window.marked.parse === "function") {
    const html = window.marked.parse(text, { gfm: true, breaks: true });
    // Wrap tables in a horizontal-scroll container for responsive crisp layout
    return html
      .replace(/<table(\s|>)/g, '<div class="table-scroll-wrap"><table$1')
      .replace(/<\/table>/g, "</table></div>");
  }
  return text.replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/\n/g, "<br>");
}

function attachCopyButton(footerEl, getText) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "msg-copy-btn";
  btn.title = "Copy response";
  btn.innerHTML = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg><span>Copy</span>`;
  btn.addEventListener("click", () => {
    const txt = getText();
    if (!txt) return;
    navigator.clipboard.writeText(txt).then(() => {
      showToast("Copied to clipboard.", "success");
    });
  });
  footerEl.prepend(btn);
}

function linkInlineCitations(html) {
  return html.replace(/(?:\[|【)(\d+)(?:\]|】)/g, (match, num) => {
    return `<button type="button" class="cite-chip" data-cite-idx="${num}">${num}</button>`;
  });
}

function autoResizeTextarea() {
  const ta = el.chatInput;
  const val = ta.value;
  if (!val) {
    el.chatForm.classList.remove("is-multiline");
    ta.style.height = "auto";
    return;
  }
  ta.style.height = "auto";
  const nextH = Math.min(ta.scrollHeight, 220);
  const isMulti = val.includes("\n") || ta.scrollHeight > 44;
  el.chatForm.classList.toggle("is-multiline", isMulti);
  ta.style.height = "auto";
  ta.style.height = Math.min(ta.scrollHeight, 220) + "px";
}

async function refreshThreads() {
  try {
    const res = await fetch("/api/threads");
    state.threads = await res.json();
    renderThreadList();
  } catch {
    el.threadList.innerHTML = `<div class="empty-subtle">Unable to load chats</div>`;
  }
}

function _buildThreadRow(t) {
  const item = document.createElement("div");
  item.className = "thread-item" + (t.thread_id === state.threadId ? " active" : "");

  const dot = document.createElement("span");
  dot.className = "thread-dot";

  const title = document.createElement("span");
  title.className = "thread-item-title";
  title.textContent = t.title || t.thread_id;
  title.title = t.title || t.thread_id;

  const moreBtn = document.createElement("button");
  moreBtn.type = "button";
  moreBtn.className = "thread-more-btn";
  moreBtn.title = "More options";
  moreBtn.setAttribute("aria-label", "More options");
  moreBtn.innerHTML = `<svg width="15" height="15" viewBox="0 0 24 24" fill="currentColor"><circle cx="5" cy="12" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="19" cy="12" r="2"/></svg>`;
  moreBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    openChatMenu(t, moreBtn, item);
  });

  item.addEventListener("click", () => {
    loadThreadHistory(t.thread_id, t.title);
    if (isMobile()) closeMobileSidebar();
  });

  item.append(dot, title, moreBtn);
  return item;
}

function renderThreadList() {
  const q = state.chatFilter.trim().toLowerCase();
  const visible = q
    ? state.threads.filter((t) => (t.title || t.thread_id).toLowerCase().includes(q))
    : state.threads;

  if (!visible.length) {
    el.threadList.innerHTML = `<div class="empty-subtle">${q ? "No matching chats" : "No conversations yet"}</div>`;
    return;
  }

  el.threadList.innerHTML = "";
  const pinned = visible.filter((t) => t.pinned);
  const regular = visible.filter((t) => !t.pinned);

  if (pinned.length) {
    const label = document.createElement("div");
    label.className = "thread-group-label";
    label.textContent = "Pinned";
    el.threadList.appendChild(label);
    for (const t of pinned) el.threadList.appendChild(_buildThreadRow(t));
  }

  if (regular.length) {
    const label = document.createElement("div");
    label.className = "thread-group-label";
    label.textContent = "Chats";
    el.threadList.appendChild(label);
    for (const t of regular) el.threadList.appendChild(_buildThreadRow(t));
  }
}

function startNewChat() {
  state.hasMessages = false;
  closeLibrary();
  state.threadId = "chat-" + Math.random().toString(36).slice(2, 8);
  el.chatColumn.innerHTML = "";
  el.threadTitle.textContent = "";
  el.sourcesToggleBtn.classList.add("hidden");
  closeSourcesDrawer();
  setEmptyState(true);
  renderThreadList();
  syncHash();
  el.chatInput.focus();
}

async function refreshDocuments() {
  try {
    const res = await fetch("/api/documents");
    state.documents = await res.json();
    renderDocList();
    if (state.documents.length) {
      el.uploadsCountBadge.textContent = String(state.documents.length);
      el.uploadsCountBadge.classList.remove("hidden");
    } else {
      el.uploadsCountBadge.classList.add("hidden");
    }
  } catch {
    el.docList.innerHTML = `<div class="empty-subtle">Unable to load files</div>`;
  }
}

function updateScopeBadge() {
  if (state.selectedDocIds.size === 0) {
    el.scopeBadge.classList.add("hidden");
    el.clearFilterBtn.classList.add("hidden");
  } else {
    el.scopeBadge.classList.remove("hidden");
    el.clearFilterBtn.classList.remove("hidden");
    el.scopeBadge.textContent = `${state.selectedDocIds.size} doc${state.selectedDocIds.size === 1 ? "" : "s"} scoped`;
  }
}

function getFileBadge(doc) {
  if (doc.source_type === "web") return { label: "WEB", cls: "web" };
  const ext = (doc.source || "").split(".").pop().toLowerCase();
  if (ext === "pdf") return { label: "PDF", cls: "pdf" };
  if (["csv", "xlsx", "xls"].includes(ext)) return { label: ext.toUpperCase(), cls: "csv" };
  if (["png", "jpg", "jpeg", "webp", "bmp", "tiff"].includes(ext)) return { label: "IMG", cls: "img" };
  return { label: ext.slice(0, 4).toUpperCase() || "DOC", cls: "" };
}

function renderDocList() {
  const q = (state.libFilter || "").trim().toLowerCase();
  const visible = state.documents.filter((d) => {
    if (state.libTab === "files" && d.source_type === "web") return false;
    if (state.libTab === "web" && d.source_type !== "web") return false;
    if (q && !(d.source || "").toLowerCase().includes(q)) return false;
    return true;
  });

  el.docList.classList.toggle("list-mode", state.libView === "list");

  if (!visible.length) {
    el.docList.innerHTML = `
      <div class="lib-empty">
        <h3>${q ? "No matching items" : "No files in your library yet"}</h3>
        <p>${q ? "Try another search term." : "Click any category tile above or Upload to add documents, tables, images, or URLs."}</p>
      </div>`;
    return;
  }

  el.docList.innerHTML = "";
  for (const doc of visible) {
    const isSelected = state.selectedDocIds.has(doc.doc_id);
    const card = document.createElement("div");
    card.className = "gallery-card" + (isSelected ? " selected" : "");

    const badge = getFileBadge(doc);
    const metaParts = [];
    if (doc.table_chunks) metaParts.push(`${doc.table_chunks} table${doc.table_chunks === 1 ? "" : "s"}`);
    if (doc.image_chunks) metaParts.push(`${doc.image_chunks} image${doc.image_chunks === 1 ? "" : "s"}`);
    if (!metaParts.length) metaParts.push(doc.source_type === "web" ? "Web page" : `${doc.chunk_count} chunks`);

    const ext = (doc.source || "").split(".").pop().toLowerCase();
    const isSheet = ["xlsx", "csv"].includes(ext);
    const hasThumbEndpoint = ["pdf", "pptx", "docx", "png", "jpg", "jpeg", "webp", "bmp", "tiff"].includes(ext);

    let previewHtml = "";
    if (isSheet) {
      previewHtml = `
        <div class="gallery-sheet" data-sheet-thumb="${doc.doc_id}">
          <div class="sheet-title">${doc.source}</div>
          <div class="sheet-line mid"></div>
          <div class="sheet-line"></div>
          <span class="sheet-ext">${badge.label}</span>
        </div>
      `;
    } else if (hasThumbEndpoint) {
      previewHtml = `<img src="/api/documents/${encodeURIComponent(doc.doc_id)}/thumbnail" alt="${doc.source}" loading="lazy" onerror="this.style.display='none';this.nextElementSibling.classList.remove('hidden');" />
        <div class="gallery-sheet hidden">
          <div class="sheet-title">${doc.source}</div>
          <div class="sheet-line mid"></div>
          <div class="sheet-line"></div>
          <div class="sheet-line short"></div>
          <span class="sheet-ext">${badge.label}</span>
        </div>`;
    } else if (doc.preview_url) {
      previewHtml = `<img src="${doc.preview_url}" alt="${doc.source}" loading="lazy" />`;
    } else {
      previewHtml = `
        <div class="gallery-sheet">
          <div class="sheet-title">${doc.source}</div>
          <div class="sheet-line mid"></div>
          <div class="sheet-line"></div>
          <div class="sheet-line short"></div>
          <span class="sheet-ext">${badge.label}</span>
        </div>
      `;
    }

    card.innerHTML = `
      <div class="gallery-preview">${previewHtml}</div>
      <div class="gallery-meta-row">
        <div class="gallery-info">
          <div class="gallery-name" title="${doc.source}">${doc.source}</div>
          <div class="gallery-sub">${metaParts.join(" · ")}</div>
        </div>
        <div class="gallery-actions">
          <button type="button" class="gallery-icon-btn ask-btn" title="Ask in chat" aria-label="Ask in chat">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>
            </svg>
          </button>
          <button type="button" class="gallery-icon-btn danger del-btn" title="Delete" aria-label="Delete">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <polyline points="3 6 5 6 21 6"/>
              <path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/>
              <path d="M10 11v6"/><path d="M14 11v6"/>
            </svg>
          </button>
        </div>
      </div>
    `;

    card.addEventListener("click", (e) => {
      if (e.target.closest(".gallery-actions")) return;
      openDocViewer(doc.doc_id, doc.source);
    });

    card.querySelector(".ask-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      state.selectedDocIds.clear();
      state.selectedDocIds.add(doc.doc_id);
      updateScopeBadge();
      renderDocList();
      closeLibrary();
      el.chatInput.focus();
      showToast(`Chat scoped to ${doc.source}`, "info");
    });

    card.querySelector(".del-btn").addEventListener("click", async (e) => {
      e.stopPropagation();
      const ok = await confirmAction({
        title: "Delete file?",
        message: `"${doc.source}" along with its indexed chunks, extracted tables, and images will be permanently removed.`,
        confirmText: "Delete",
      });
      if (!ok) return;
      await fetch(`/api/documents/${doc.doc_id}`, { method: "DELETE" });
      state.selectedDocIds.delete(doc.doc_id);
      updateScopeBadge();
      await refreshDocuments();
      showToast(`Deleted "${doc.source}"`, "success");
    });

    el.docList.appendChild(card);

    // Populate real miniature spreadsheet table preview asynchronously
    if (isSheet) {
      const slot = card.querySelector(`[data-sheet-thumb="${doc.doc_id}"]`);
      if (slot) {
        fetch(`/api/documents/${encodeURIComponent(doc.doc_id)}/preview`)
          .then((r) => (r.ok ? r.json() : null))
          .then((data) => {
            const firstSheet = data && data.sheets && data.sheets[0];
            if (!firstSheet || !firstSheet.rows || !firstSheet.rows.length) return;
            const rows = firstSheet.rows.slice(0, 5).map((r) => r.slice(0, 4));
            const [head, ...body] = rows;
            const tableHtml = `
              <div class="mini-sheet-bar">${_escapeHtml(firstSheet.name)}</div>
              <table class="mini-sheet-table">
                <thead><tr>${head.map((c) => `<th>${_escapeHtml(c)}</th>`).join("")}</tr></thead>
                <tbody>${body.map((r) => `<tr>${r.map((c) => `<td>${_escapeHtml(c)}</td>`).join("")}</tr>`).join("")}</tbody>
              </table>
            `;
            slot.className = "mini-sheet-preview";
            slot.innerHTML = tableHtml;
          })
          .catch(() => {});
      }
    }
  }
}

let pipelineDismissTimer = null;

function dismissPipelineCard() {
  if (pipelineDismissTimer) {
    clearTimeout(pipelineDismissTimer);
    pipelineDismissTimer = null;
  }
  el.jobStatus.classList.add("fade-out");
  setTimeout(() => {
    el.jobStatus.classList.add("hidden");
    el.jobStatus.classList.remove("fade-out", "is-complete", "is-error");
  }, 320);
}

function renderPipelineCard(job) {
  const pct = Math.max(0, Math.min(100, job.progress || 0));
  const isDone = job.status === "completed";
  const isErr = job.status === "failed";
  const statusTag = isErr ? "Failed" : isDone ? "Ready" : "Processing";

  // 4-stage pipeline stepper
  const stageIdx = isDone
    ? 4
    : job.status === "indexing"
    ? 3
    : job.status === "captioning"
    ? (pct >= 72 ? 2 : 1)
    : 0;
  const stages = ["Parse", "Extract & OCR", "Chunk", "Index"];
  const stepperHtml = stages
    .map((name, i) => {
      const cls = i < stageIdx ? "done" : i === stageIdx && !isErr ? "active" : "";
      const icon = i < stageIdx ? "✓" : String(i + 1);
      return `<div class="stepper-step ${cls}"><span class="stepper-dot">${icon}</span><span>${name}</span></div>`;
    })
    .join("");

  const eventsHtml = (job.events || [])
    .slice(-7)
    .map(
      (ev) => `
      <div class="pipeline-event ${ev.status}">
        <span class="ev-dot"></span>
        <span class="ev-time">${ev.time}</span>
        <span><strong>${ev.label}</strong>${ev.detail ? ` — ${ev.detail}` : ""}</span>
      </div>`
    )
    .join("");

  const previewsHtml = (job.chunk_previews || []).length
    ? `<div class="pipeline-previews">${job.chunk_previews
        .slice(-3)
        .map(
          (p) =>
            `<div class="preview-chip"><span class="badge ${p.type}" style="margin-right:6px;">${p.type}</span>${p.page ? `p.${p.page} · ` : ""}${p.snippet}</div>`
        )
        .join("")}</div>`
    : "";

  el.jobStatus.className = `pipeline-card${isDone ? " is-complete" : ""}${isErr ? " is-error" : ""}`;
  el.jobStatus.innerHTML = `
    <div class="pipeline-head">
      <div class="pipeline-head-left">
        <span class="pipeline-status-tag">${statusTag}</span>
        <span class="pipeline-source" title="${job.source}">${job.source}</span>
      </div>
      <div class="pipeline-head-right">
        <span class="pipeline-pct">${pct}%</span>
        <button type="button" class="pipeline-dismiss" title="Dismiss" aria-label="Dismiss">&times;</button>
      </div>
    </div>
    <div class="pipeline-bar"><div class="pipeline-fill" style="width:${pct}%"></div></div>
    <div class="pipeline-stepper">${stepperHtml}</div>
    <div class="pipeline-kpis">
      <div class="pipeline-kpi"><span>Tables</span><strong>${job.tables_found || job.table_chunks || 0}</strong></div>
      <div class="pipeline-kpi"><span>Figures</span><strong>${job.images_found || job.image_chunks || 0}</strong></div>
      <div class="pipeline-kpi"><span>Chunks</span><strong>${job.chunks_added || (job.chunk_previews || []).length || 0}</strong></div>
    </div>
    <div class="pipeline-terminal">${eventsHtml || `<div class="pipeline-event"><span class="ev-dot"></span><span>${job.stage || job.status}</span></div>`}</div>
    ${previewsHtml}
  `;
  const dismissBtn = el.jobStatus.querySelector(".pipeline-dismiss");
  if (dismissBtn) dismissBtn.addEventListener("click", dismissPipelineCard);
}

async function pollJob(jobId) {
  if (pipelineDismissTimer) {
    clearTimeout(pipelineDismissTimer);
    pipelineDismissTimer = null;
  }
  activeIngestTab = "activity";
  openIngestModal();
  el.jobStatus.classList.remove("hidden", "fade-out", "is-complete", "is-error");
  el.activeJobPill.classList.remove("hidden");
  const handleJobUpdate = async (job) => {
    renderPipelineCard(job);
    renderIngestModal(job);
    el.activeJobPill.textContent = `${job.progress || 0}% · ${job.stage || job.status}`;

    if (job.status === "completed") {
      await refreshDocuments();
      el.activeJobPill.classList.add("hidden");
      if (job.duplicate) {
        showToast(`${job.source} is already indexed.`, "info");
      } else {
        showToast(`${job.source} indexed (${job.chunks_added} chunks).`, "success");
      }
      // Smoothly auto-dismiss background card after 4.5s (modal stays open if user is inspecting tabs)
      pipelineDismissTimer = setTimeout(dismissPipelineCard, 4500);
      return true;
    }
    if (job.status === "failed") {
      el.activeJobPill.textContent = "Upload failed";
      showToast(`Failed to index ${job.source}.`, "error");
      return true;
    }
    return false;
  };

  // Stream live updates via SSE (zero polling overhead)
  await new Promise((resolve) => {
    let finished = false;
    const es = new EventSource(`/api/ingest/stream/${encodeURIComponent(jobId)}`);
    const closeAndResolve = () => {
      if (finished) return;
      finished = true;
      es.close();
      resolve();
    };

    es.onmessage = async (event) => {
      try {
        const job = JSON.parse(event.data);
        const done = await handleJobUpdate(job);
        if (done) closeAndResolve();
      } catch (_) {}
    };

    es.onerror = async () => {
      // Check persisted SQLite status if SSE drops (e.g. server restart)
      closeAndResolve();
      try {
        const res = await fetch(`/api/ingest/status/${encodeURIComponent(jobId)}`);
        if (res.ok) {
          const job = await res.json();
          await handleJobUpdate(job);
        }
      } catch (_) {}
    };
  });
}

async function uploadFiles(files) {
  openLibrary();
  for (const file of files) {
    const form = new FormData();
    form.append("file", file);
    const res = await fetch("/api/ingest/file", { method: "POST", body: form });
    if (!res.ok) {
      const err = await res.json();
      el.jobStatus.className = "pipeline-card error";
      el.jobStatus.textContent = err.detail || "Upload failed";
      showToast(err.detail || "Upload failed", "error");
      continue;
    }
    const job = await res.json();
    showToast(`Uploading ${file.name}...`, "info");
    pollJob(job.job_id);
  }
}

function renderEvidenceDrawer(citations) {
  state.latestCitations = citations || [];
  if (!state.latestCitations.length) {
    el.sourcesToggleBtn.classList.add("hidden");
    el.evidenceMeta.textContent = "0 matched";
    el.evidenceList.innerHTML = "";
    closeSourcesDrawer();
    return;
  }

  el.sourcesToggleBtn.classList.remove("hidden");
  el.sourcesToggleLabel.textContent = `Sources (${state.latestCitations.length})`;
  el.evidenceMeta.textContent = `${state.latestCitations.length} matched`;
  el.evidenceList.innerHTML = "";

  for (const c of state.latestCitations) {
    const card = document.createElement("div");
    card.className = "evidence-card";
    card.id = `cite-card-${c.index}`;

    const pageInfo = c.page ? ` · p.${c.page}` : "";
    const scoreInfo = typeof c.score === "number" ? ` · ${c.score.toFixed(2)}` : "";

    let mediaHtml = "";
    if (c.table_image_url) {
      mediaHtml += `
        <span class="evidence-thumb-label">Table Snapshot</span>
        <img class="evidence-thumb" src="${c.table_image_url}" alt="${c.title}" data-caption="${c.title}${pageInfo}" />
      `;
    }
    if (c.image_url) {
      mediaHtml += `
        <span class="evidence-thumb-label">Figure / Image</span>
        <img class="evidence-thumb" src="${c.image_url}" alt="${c.title}" data-caption="${c.title}${pageInfo}" />
      `;
    }

    const linkHtml = c.url
      ? `<a class="evidence-link" href="${c.url}" target="_blank" rel="noopener noreferrer">${c.url}</a>`
      : "";

    card.innerHTML = `
      <div class="evidence-card-header">
        <span class="evidence-title">[${c.index}] ${c.title}${pageInfo}${scoreInfo}</span>
        <span class="badge ${c.chunk_type}">${c.chunk_type}</span>
      </div>
      ${mediaHtml}
      ${linkHtml}
      <div class="evidence-snippet">${renderMarkdown(c.snippet || "")}</div>
    `;

    card.querySelectorAll(".evidence-thumb").forEach((img) => {
      img.addEventListener("click", () => {
        el.modalImg.src = img.src;
        el.modalCaption.textContent = img.dataset.caption || "";
        el.imageModal.classList.remove("hidden");
      });
    });

    el.evidenceList.appendChild(card);
  }
}

function renderInlineSources(container, citations) {
  if (!citations || !citations.length) {
    container.classList.add("hidden");
    return;
  }
  container.classList.remove("hidden");
  container.innerHTML = "";

  for (const c of citations) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "inline-source-card";
    const thumbUrl = c.table_image_url || c.image_url;
    const thumbHtml = thumbUrl
      ? `<img class="inline-source-thumb" src="${thumbUrl}" alt="" />`
      : `<span class="inline-source-idx">${c.index}</span>`;
    btn.innerHTML = `${thumbHtml}<span class="inline-source-title">${c.title}</span>`;
    btn.addEventListener("click", () => {
      renderEvidenceDrawer(citations);
      openSourcesDrawer();
      highlightCitation(c.index);
    });
    container.appendChild(btn);
  }
}

function highlightCitation(index) {
  openSourcesDrawer();
  const card = document.getElementById(`cite-card-${index}`);
  if (!card) return;
  document.querySelectorAll(".evidence-card.highlighted").forEach((n) => n.classList.remove("highlighted"));
  card.classList.add("highlighted");
  card.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function appendMessage(role, content = "") {
  setEmptyState(false);

  const div = document.createElement("div");
  div.className = `msg ${role}`;
  if (role === "user") {
    div.innerHTML = `<div class="msg-user-bubble"></div>`;
    div.querySelector(".msg-user-bubble").textContent = content;
  } else {
    div.innerHTML = `
      <div class="trace-box hidden">
        <button type="button" class="trace-toggle" aria-expanded="true">
          <span class="trace-summary">Thinking...</span>
          <span class="trace-chevron" aria-hidden="true">
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
              <polyline points="6 9 12 15 18 9"/>
            </svg>
          </span>
        </button>
        <div class="trace-steps"></div>
      </div>
      <div class="msg-body"></div>
      <div class="inline-sources hidden"></div>
      <div class="msg-footer hidden"></div>
    `;
    const toggle = div.querySelector(".trace-toggle");
    const stepsEl = div.querySelector(".trace-steps");
    const chevron = div.querySelector(".trace-chevron");
    toggle.addEventListener("click", () => {
      const collapsed = stepsEl.classList.toggle("hidden");
      chevron.classList.toggle("is-collapsed", collapsed);
      toggle.setAttribute("aria-expanded", String(!collapsed));
    });
  }
  el.chatColumn.appendChild(div);
  el.chatScroll.scrollTop = el.chatScroll.scrollHeight;
  return div;
}

async function sendMessage(query) {
  if (!el.threadTitle.textContent) {
    el.threadTitle.textContent = query.slice(0, 48) + (query.length > 48 ? "…" : "");
  }

  appendMessage("user", query);
  syncHash();
  const assistantEl = appendMessage("assistant");
  const traceBoxEl = assistantEl.querySelector(".trace-box");
  const traceSummaryEl = assistantEl.querySelector(".trace-summary");
  const traceStepsEl = assistantEl.querySelector(".trace-steps");
  const traceChevronEl = assistantEl.querySelector(".trace-chevron");
  const traceToggleEl = assistantEl.querySelector(".trace-toggle");
  const bodyEl = assistantEl.querySelector(".msg-body");
  const inlineSourcesEl = assistantEl.querySelector(".inline-sources");
  const footerEl = assistantEl.querySelector(".msg-footer");

  el.sendBtn.disabled = true;
  traceBoxEl.classList.remove("hidden");
  traceToggleEl.classList.add("is-running");

  const stepRows = new Map();
  let stepCount = 0;
  let fullText = "";

  try {
    const res = await fetch("/api/chat/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        query,
        thread_id: state.threadId,
        doc_ids: state.selectedDocIds.size ? Array.from(state.selectedDocIds) : null,
      }),
    });

    if (!res.ok) {
      const err = await res.json();
      bodyEl.textContent = `Error: ${err.detail || res.statusText}`;
      return;
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      const blocks = buffer.split("\n\n");
      buffer = blocks.pop() || "";

      for (const block of blocks) {
        let eventName = "message";
        let dataLine = "";
        for (const line of block.split("\n")) {
          if (line.startsWith("event:")) eventName = line.slice(6).trim();
          else if (line.startsWith("data:")) dataLine += line.slice(5).trim();
        }
        if (!dataLine) continue;
        const payload = JSON.parse(dataLine);

        if (eventName === "status") {
          if (payload.phase === "start") {
            stepCount += 1;
            const row = document.createElement("div");
            row.className = "trace-step running";
            row.innerHTML = `<span class="trace-step-label"></span><span class="trace-detail"></span>`;
            row.querySelector(".trace-step-label").textContent = payload.label;
            traceStepsEl.appendChild(row);
            stepRows.set(payload.node, row);
            traceSummaryEl.textContent = payload.label;
          } else {
            const row = stepRows.get(payload.node);
            if (row) {
              row.classList.remove("running");
              if (payload.detail) {
                row.querySelector(".trace-detail").textContent = payload.detail;
              }
            }
          }
        } else if (eventName === "citations") {
          renderEvidenceDrawer(payload.citations);
          renderInlineSources(inlineSourcesEl, payload.citations);
        } else if (eventName === "token") {
          fullText += payload.token;
          bodyEl.innerHTML = linkInlineCitations(renderMarkdown(fullText));
          el.chatScroll.scrollTop = el.chatScroll.scrollHeight;
        } else if (eventName === "done") {
          const cites = payload.citations || [];
          renderEvidenceDrawer(cites);
          renderInlineSources(inlineSourcesEl, cites);
          const totalMs = Object.values(payload.timings_ms || {}).reduce((a, b) => a + b, 0);
          const routeLabel = (payload.route || "direct").replace("_", " ");
          const secs = (totalMs / 1000).toFixed(1);
          const metaLine = document.createElement("div");
          metaLine.className = "trace-meta-line";
          metaLine.textContent = `Thought for ${secs}s`;
          traceStepsEl.prepend(metaLine);
          traceSummaryEl.textContent = `Completed ${stepCount} step${stepCount === 1 ? "" : "s"} · ${secs}s`;
          traceToggleEl.classList.remove("is-running");
          traceStepsEl.classList.add("hidden");
          traceChevronEl.classList.add("is-collapsed");
          traceToggleEl.setAttribute("aria-expanded", "false");
          footerEl.classList.remove("hidden");
          footerEl.innerHTML = `<span class="msg-route">${routeLabel}</span><span>·</span><span>${(totalMs / 1000).toFixed(1)}s</span>`;
          attachCopyButton(footerEl, () => fullText);
          refreshThreads();
        } else if (eventName === "error") {
          bodyEl.textContent = `Error: ${payload.detail}`;
        }
      }
    }
  } finally {
    el.sendBtn.disabled = false;
  }
}

async function loadThreadHistory(threadId, titleOverride = null) {
  state.threadId = threadId;
  state.view = "chat";
  el.libraryPage.classList.add("hidden");
  el.chatWorkspace.classList.remove("hidden");
  el.libraryBtn.classList.remove("active");
  el.threadTitle.textContent = titleOverride || "";
  closeSourcesDrawer();
  el.sourcesToggleBtn.classList.add("hidden");
  renderThreadList();

  const res = await fetch(`/api/threads/${encodeURIComponent(state.threadId)}/history`);
  const data = await res.json();
  el.chatColumn.innerHTML = "";
  if (!data.messages.length) {
    setEmptyState(true);
    syncHash();
    return;
  }
  setEmptyState(false);
  if (!el.threadTitle.textContent) {
    const firstUser = data.messages.find((m) => m.role === "user");
    if (firstUser) {
      el.threadTitle.textContent = firstUser.content.slice(0, 48) + (firstUser.content.length > 48 ? "…" : "");
    }
  }
  syncHash();
  for (const m of data.messages) {
    if (m.role === "user") appendMessage("user", m.content);
    else {
      const msgEl = appendMessage("assistant");
      if (m.trace_steps && m.trace_steps.length) {
        const traceBoxEl = msgEl.querySelector(".trace-box");
        const traceSummaryEl = msgEl.querySelector(".trace-summary");
        const traceStepsEl = msgEl.querySelector(".trace-steps");
        const traceChevronEl = msgEl.querySelector(".trace-chevron");
        const traceToggleEl = msgEl.querySelector(".trace-toggle");
        const secs = m.duration_ms ? (m.duration_ms / 1000).toFixed(1) : null;
        traceBoxEl.classList.remove("hidden");
        traceSummaryEl.textContent = `Completed ${m.trace_steps.length} step${m.trace_steps.length === 1 ? "" : "s"}${secs ? ` · ${secs}s` : ""}`;
        if (secs) {
          const metaLine = document.createElement("div");
          metaLine.className = "trace-meta-line";
          metaLine.textContent = `Thought for ${secs}s`;
          traceStepsEl.appendChild(metaLine);
        }
        for (const s of m.trace_steps) {
          const row = document.createElement("div");
          row.className = "trace-step";
          row.innerHTML = `<span class="trace-step-label"></span><span class="trace-detail"></span>`;
          row.querySelector(".trace-step-label").textContent = s.label;
          if (s.detail) row.querySelector(".trace-detail").textContent = s.detail;
          traceStepsEl.appendChild(row);
        }
        traceStepsEl.classList.add("hidden");
        traceChevronEl.classList.add("is-collapsed");
        traceToggleEl.setAttribute("aria-expanded", "false");
      }
      msgEl.querySelector(".msg-body").innerHTML = linkInlineCitations(renderMarkdown(m.content));
      if (m.citations && m.citations.length) {
        renderInlineSources(msgEl.querySelector(".inline-sources"), m.citations);
        renderEvidenceDrawer(m.citations);
      }
      const footerEl = msgEl.querySelector(".msg-footer");
      footerEl.classList.remove("hidden");
      footerEl.innerHTML = "";
      attachCopyButton(footerEl, () => m.content);
      if (m.route) {
        const meta = document.createElement("span");
        meta.className = "msg-meta";
        const routeLabel = m.route.replace("_", " ");
        const secs = m.duration_ms ? ` · ${(m.duration_ms / 1000).toFixed(1)}s` : "";
        meta.innerHTML = `<span class="msg-route"></span>${secs}`;
        meta.querySelector(".msg-route").textContent = routeLabel;
        footerEl.appendChild(meta);
      }
    }
  }
}

// Event Listeners
el.sidebarCollapseBtn.addEventListener("click", toggleSidebar);
el.sidebarOpenBtn.addEventListener("click", toggleSidebar);
el.sidebarBackdrop.addEventListener("click", closeMobileSidebar);

el.newThreadBtn.addEventListener("click", () => {
  startNewChat();
  if (isMobile()) closeMobileSidebar();
});

el.searchToggleBtn.addEventListener("click", () => {
  const hidden = el.searchBarWrap.classList.toggle("hidden");
  if (!hidden) el.chatSearchInput.focus();
});

el.chatSearchInput.addEventListener("input", () => {
  state.chatFilter = el.chatSearchInput.value;
  renderThreadList();
});

el.libraryBtn.addEventListener("click", () => {
  openLibrary();
  if (isMobile()) closeMobileSidebar();
});

el.libSidebarOpenBtn.addEventListener("click", toggleSidebar);
el.libBackToChatBtn.addEventListener("click", closeLibrary);
el.activeJobPill.addEventListener("click", openIngestModal);
el.ingestBgBtn.addEventListener("click", closeIngestModal);
el.closeIngestModalBtn.addEventListener("click", closeIngestModal);
el.ingestModal.querySelector(".modal-backdrop").addEventListener("click", closeIngestModal);

if (el.libSearchInput) {
  el.libSearchInput.addEventListener("input", () => {
    state.libFilter = el.libSearchInput.value;
    renderDocList();
  });
}

document.querySelectorAll(".lib-tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    document.querySelectorAll(".lib-tab").forEach((t) => t.classList.remove("active"));
    tab.classList.add("active");
    state.libTab = tab.dataset.libTab;
    renderDocList();
  });
});

if (el.viewGridBtn && el.viewListBtn) {
  el.viewGridBtn.addEventListener("click", () => {
    state.libView = "grid";
    el.viewGridBtn.classList.add("active");
    el.viewListBtn.classList.remove("active");
    renderDocList();
  });
  el.viewListBtn.addEventListener("click", () => {
    state.libView = "list";
    el.viewListBtn.classList.add("active");
    el.viewGridBtn.classList.remove("active");
    renderDocList();
  });
}

document.querySelectorAll("[data-upload-accept]").forEach((tile) => {
  tile.addEventListener("click", () => {
    el.fileInput.setAttribute("accept", tile.dataset.uploadAccept);
    el.fileInput.click();
    setTimeout(() => {
      el.fileInput.setAttribute(
        "accept",
        ".pdf,.docx,.pptx,.xlsx,.csv,.json,.html,.htm,.md,.txt,.png,.jpg,.jpeg,.webp,.bmp,.tiff"
      );
    }, 500);
  });
});

if (el.toggleUrlTileBtn) {
  el.toggleUrlTileBtn.addEventListener("click", () => {
    const hidden = el.urlForm.classList.toggle("hidden");
    if (!hidden) el.urlInput.focus();
  });
}

el.sourcesToggleBtn.addEventListener("click", () => {
  if (el.evidenceDrawer.classList.contains("open")) closeSourcesDrawer();
  else openSourcesDrawer();
});
el.closeDrawerBtn.addEventListener("click", closeSourcesDrawer);

el.attachBtn.addEventListener("click", () => el.fileInput.click());
el.browseBtn.addEventListener("click", (e) => {
  e.stopPropagation();
  el.fileInput.click();
});
el.dropZone.addEventListener("click", () => el.fileInput.click());
el.fileInput.addEventListener("change", () => {
  if (el.fileInput.files.length) uploadFiles(el.fileInput.files);
  el.fileInput.value = "";
});

el.dropZone.addEventListener("dragover", (e) => {
  e.preventDefault();
  el.dropZone.classList.add("dragover");
});
el.dropZone.addEventListener("dragleave", () => el.dropZone.classList.remove("dragover"));
el.dropZone.addEventListener("drop", (e) => {
  e.preventDefault();
  el.dropZone.classList.remove("dragover");
  if (e.dataTransfer.files.length) uploadFiles(e.dataTransfer.files);
});

el.urlForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const url = el.urlInput.value.trim();
  if (!url) return;
  const res = await fetch("/api/ingest/url", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ url }),
  });
  const job = await res.json();
  el.urlInput.value = "";
  pollJob(job.job_id);
});

el.clearFilterBtn.addEventListener("click", () => {
  state.selectedDocIds.clear();
  updateScopeBadge();
  renderDocList();
  showToast("Chat filter cleared.", "info");
});

el.chatForm.addEventListener("submit", (e) => {
  e.preventDefault();
  const q = el.chatInput.value.trim();
  if (!q || el.sendBtn.disabled) return;
  el.chatInput.value = "";
  autoResizeTextarea();
  sendMessage(q);
});

el.chatInput.addEventListener("input", autoResizeTextarea);
el.chatInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    el.chatForm.requestSubmit();
  }
});

el.chatColumn.addEventListener("click", (e) => {
  const chip = e.target.closest(".cite-chip");
  if (chip) highlightCitation(chip.dataset.citeIdx);
});

el.closeModalBtn.addEventListener("click", () => el.imageModal.classList.add("hidden"));
el.imageModal.querySelector(".modal-backdrop").addEventListener("click", () => {
  el.imageModal.classList.add("hidden");
});
el.closeDocViewerBtn.addEventListener("click", closeDocViewer);
el.docViewerModal.querySelector(".modal-backdrop").addEventListener("click", closeDocViewer);
el.confirmCancelBtn.addEventListener("click", () => closeConfirm(false));
el.confirmOkBtn.addEventListener("click", () => closeConfirm(true));
el.confirmModal.querySelector(".modal-backdrop").addEventListener("click", () => closeConfirm(false));

el.chatMenuPinBtn.addEventListener("click", async () => {
  const t = menuTargetThread;
  closeChatMenu();
  if (!t) return;
  const nextPinned = !t.pinned;
  await fetch(`/api/threads/${encodeURIComponent(t.thread_id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ pinned: nextPinned }),
  });
  await refreshThreads();
  showToast(nextPinned ? "Conversation pinned." : "Conversation unpinned.", "success");
});

el.chatMenuRenameBtn.addEventListener("click", () => {
  const t = menuTargetThread;
  closeChatMenu();
  if (!t) return;
  openRenameModal(t);
});

el.chatMenuDeleteBtn.addEventListener("click", async () => {
  const t = menuTargetThread;
  closeChatMenu();
  if (!t) return;
  const ok = await confirmAction({
    title: "Delete conversation?",
    message: `"${t.title || t.thread_id}" and its message history will be permanently removed.`,
    confirmText: "Delete",
  });
  if (!ok) return;
  await fetch(`/api/threads/${encodeURIComponent(t.thread_id)}`, { method: "DELETE" });
  if (state.threadId === t.thread_id) startNewChat();
  await refreshThreads();
  showToast("Conversation deleted.", "success");
});

el.renameCancelBtn.addEventListener("click", closeRenameModal);
el.renameModal.querySelector(".modal-backdrop").addEventListener("click", closeRenameModal);
el.renameForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const t = renameTargetThread;
  const newTitle = el.renameInput.value.trim();
  if (!t || !newTitle) return;
  await fetch(`/api/threads/${encodeURIComponent(t.thread_id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ title: newTitle }),
  });
  if (state.threadId === t.thread_id) {
    el.threadTitle.textContent = newTitle;
  }
  closeRenameModal();
  await refreshThreads();
  showToast("Conversation renamed.", "success");
});

document.addEventListener("click", (e) => {
  if (!el.chatMenu.classList.contains("hidden") && !e.target.closest("#chatMenu") && !e.target.closest(".thread-more-btn")) {
    closeChatMenu();
  }
});

document.addEventListener("keydown", (e) => {
  // Ctrl+F focuses Library search when Your library is open
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "f" && state.view === "library" && el.libSearchInput) {
    e.preventDefault();
    el.libSearchInput.focus();
    el.libSearchInput.select();
    return;
  }
  // Working keyboard shortcuts when the chat ••• menu is open
  if (!el.chatMenu.classList.contains("hidden") && menuTargetThread) {
    const k = e.key.toLowerCase();
    if (k === "p") {
      e.preventDefault();
      el.chatMenuPinBtn.click();
      return;
    }
    if (k === "r") {
      e.preventDefault();
      el.chatMenuRenameBtn.click();
      return;
    }
    if (e.key === "Backspace" || e.key === "Delete") {
      e.preventDefault();
      el.chatMenuDeleteBtn.click();
      return;
    }
  }
  if (e.key === "Escape") {
    closeIngestModal();
    closeChatMenu();
    closeRenameModal();
    closeConfirm(false);
    closeSourcesDrawer();
    el.imageModal.classList.add("hidden");
    closeDocViewer();
    closeMobileSidebar();
  }
});

// Init & restore exact view/chat from URL hash on refresh
async function restoreFromHash() {
  const hash = window.location.hash || "";
  if (hash === "#/library") {
    openLibrary();
    return;
  }
  const chatMatch = hash.match(/^#\/chat\/(.+)$/);
  if (chatMatch) {
    const tid = decodeURIComponent(chatMatch[1]);
    const existing = state.threads.find((t) => t.thread_id === tid);
    await loadThreadHistory(tid, existing ? existing.title : null);
    return;
  }
  setEmptyState(true);
}

window.addEventListener("hashchange", restoreFromHash);

Promise.all([refreshDocuments(), refreshThreads()]).then(restoreFromHash);
