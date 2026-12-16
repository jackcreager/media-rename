(() => {
  const csrfToken = document.querySelector('meta[name="csrf-token"]')?.getAttribute("content") || "";

  let currentMode = "auto";
  let activeJobId = null;
  let pollTimer = null;
  let lastJobData = null;

  // Browse modal state
  let browseTargetInputId = null;
  let browseAllowFiles = true;
  let browseCurrentDir = "";
  let browseParentDir = null;
  let browseSelectedFile = null;
  let browseRecursiveMode = false;
  let browseLastDirs = [];
  let browseLastFiles = [];
  let defaultHomeDir = "";

  // Manual match modal state
  let matchTargetFilePath = null;
  let matchTargetFileName = "";
  let matchModalType = "movie";

  const $ = (id) => document.getElementById(id);

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function foldText(str) {
    return String(str ?? "")
      .normalize("NFKD")
      .replace(/[\u0300-\u036f]/g, "")
      .toLowerCase();
  }

  function cleanFilenameForSearch(filename) {
    // Strip extension, year in parens, resolution/release tags, and accents for an easy initial search query
    let s = String(filename ?? "").replace(/\.[^.]+$/, "");
    s = s.normalize("NFKD").replace(/[\u0300-\u036f]/g, "");
    s = s.replace(/\(\s*(?:19|20)\d{2}\s*\).*/g, "");
    s = s.replace(/[\._]+/g, " ");
    s = s.replace(/\b(?:2160p|1080p|720p|480p|bluray|remux|web-dl|webrip|hdtv|x264|x265|hevc)\b.*/i, "");
    s = s.replace(/\s*[-–—]\s*/g, " ").replace(/\s+/g, " ").trim();
    return s;
  }

  async function apiGet(url) {
    const res = await fetch(url, { headers: { Accept: "application/json" } });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  async function apiPost(url, payload) {
    const res = await fetch(url, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        "X-CSRF-Token": csrfToken,
      },
      body: JSON.stringify(payload || {}),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  function showAlert(message, type = "info") {
    const el = $("alert-banner");
    el.className = `alert alert-${type}`;
    el.textContent = message;
    el.classList.remove("hidden");
  }

  function hideAlert() {
    $("alert-banner").classList.add("hidden");
  }

  function renderStats(stats) {
    $("stat-transcripts").textContent = String(stats.cached_transcripts ?? 0);
    const dailyCap = Math.max(0, parseInt($("daily-limit").value, 10) || 0);
    const used = stats.requests_today ?? 0;
    $("stat-daily").textContent = dailyCap > 0 ? `${used} / ${dailyCap}` : `${used} / ∞`;

    const bar = $("stat-daily-bar");
    const pct = dailyCap > 0 ? Math.min(100, Math.round((used / dailyCap) * 100)) : 0;
    bar.style.width = `${pct}%`;
    bar.classList.toggle("warn", pct >= 80);

    if (stats.default_browse_dir) defaultHomeDir = stats.default_browse_dir;
    renderUndoList(stats.undo_manifests || []);
  }

  async function refreshStats() {
    try {
      const stats = await apiGet("/api/stats");
      renderStats(stats);
    } catch (err) {
      showAlert(`Failed to load cache stats: ${err.message}`, "error");
    }
  }

  function renderUndoList(manifests) {
    const container = $("undo-list");
    if (!manifests.length) {
      container.innerHTML = `<p class="muted">No undo manifests yet.</p>`;
      return;
    }
    container.innerHTML = manifests
      .map(
        (m) => `
      <div class="undo-item">
        <div>
          <code>${escapeHtml(m.name)}</code>
          <div class="muted">${escapeHtml(m.operation_count)} file op(s) • ${escapeHtml(
          (m.created_at || "").replace("T", " ").slice(0, 19)
        )}</div>
        </div>
        <button type="button" class="btn btn-secondary btn-sm" data-undo-path="${escapeHtml(m.path)}">
          Undo Batch
        </button>
      </div>`
      )
      .join("");

    container.querySelectorAll("[data-undo-path]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const path = btn.getAttribute("data-undo-path");
        if (!confirm("Revert all file operations from this batch back to their original paths?")) return;
        btn.disabled = true;
        try {
          const res = await apiPost("/api/undo", { manifest_path: path });
          renderStats(res.stats);
          const warn = res.errors?.length ? ` (${res.errors.length} warning(s): ${res.errors[0]})` : "";
          showAlert(`Reverted ${res.reverted_count} file operation(s).${warn}`, res.errors?.length ? "warn" : "success");
        } catch (err) {
          showAlert(`Undo failed: ${err.message}`, "error");
        } finally {
          btn.disabled = false;
        }
      });
    });
  }

  // Mode switcher (Auto / Known Movie / Known TV Series)
  function updateModeUi() {
    const showTarget = currentMode === "movie" || currentMode === "series";
    $("target-fields").classList.toggle("hidden", !showTarget);
    $("season-field").classList.toggle("hidden", currentMode !== "series");
    $("title-search-results").classList.add("hidden");
    $("title-search-results").innerHTML = "";
    if (currentMode === "movie") {
      $("title-label").innerHTML = 'Movie Title <span class="muted">(type partial name — accents optional)</span>';
      $("title-input").placeholder = "e.g. pikachu, nausicaa, inception";
      $("imdb-input").placeholder = "e.g. tt1375666";
    } else if (currentMode === "series") {
      $("title-label").innerHTML = 'TV Series Name <span class="muted">(type partial name — accents optional)</span>';
      $("title-input").placeholder = "e.g. planet earth, cosmos";
      $("imdb-input").placeholder = "e.g. tt0795176";
    }
  }

  document.querySelectorAll(".seg-btn[data-mode]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".seg-btn[data-mode]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      currentMode = btn.getAttribute("data-mode");
      updateModeUi();
    });
  });
  updateModeUi();

  // Live partial-title search for Known Movie / Known TV Series
  async function runTitleSearch() {
    const q = $("title-input").value.trim();
    const box = $("title-search-results");
    if (q.length < 2) {
      showAlert("Type at least 2 characters to search titles.", "warn");
      return;
    }
    const type = currentMode === "series" ? "series" : "movie";
    const year = $("year-input").value.trim();
    const dailyLimit = $("daily-limit").value.trim() || "150";
    const offline = $("opt-offline").checked ? "1" : "0";

    $("btn-title-search").disabled = true;
    $("btn-title-search").textContent = "Searching…";
    try {
      const qs = new URLSearchParams({ type, q, year, daily_limit: dailyLimit, offline });
      const data = await apiGet(`/api/search?${qs.toString()}`);
      const results = data.results || [];
      box.classList.remove("hidden");
      if (!results.length) {
        box.innerHTML = `<p class="muted" style="padding: 6px 8px; margin: 0;">No matching titles found for "${escapeHtml(q)}".</p>`;
      } else {
        box.innerHTML = results
          .map(
            (r, idx) => `
          <button type="button" class="search-result-item" data-result-idx="${idx}">
            <span class="search-result-title">${escapeHtml(r.title)}${r.year ? ` (${escapeHtml(r.year)})` : ""}</span>
            <span class="search-result-meta">
              ${r.imdb_id ? `<span class="badge badge-info">${escapeHtml(r.imdb_id)}</span>` : ""}
              <span class="badge badge-planned">Pick</span>
            </span>
          </button>`
          )
          .join("");
        box.querySelectorAll("[data-result-idx]").forEach((btn) => {
          btn.addEventListener("click", () => {
            const picked = results[parseInt(btn.getAttribute("data-result-idx"), 10)];
            if (!picked) return;
            $("title-input").value = picked.title || "";
            $("year-input").value = picked.year ? String(picked.year) : "";
            $("imdb-input").value = picked.imdb_id || "";
            box.classList.add("hidden");
            showAlert(`Selected: ${picked.title}${picked.year ? ` (${picked.year})` : ""}${picked.imdb_id ? ` [${picked.imdb_id}]` : ""}`, "info");
          });
        });
      }
      refreshStats();
    } catch (err) {
      showAlert(`Title search failed: ${err.message}`, "error");
    } finally {
      $("btn-title-search").disabled = false;
      $("btn-title-search").textContent = "Search";
    }
  }

  $("btn-title-search").addEventListener("click", runTitleSearch);
  $("title-input").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      runTitleSearch();
    }
  });

  $("daily-limit").addEventListener("input", () => refreshStats());
  $("btn-refresh-stats").addEventListener("click", () => refreshStats());

  // --- Folder & Video File Browser Modal ---

  function updateBrowseSelectionButtons() {
    const fileBtn = $("btn-browse-select-file");
    if (browseAllowFiles && browseSelectedFile) {
      fileBtn.classList.remove("hidden");
      fileBtn.disabled = false;
    } else {
      fileBtn.classList.add("hidden");
      fileBtn.disabled = true;
    }
  }

  function renderBrowseEntries() {
    const list = $("browse-entries");
    const filterRaw = $("browse-filter-input").value.trim();
    const filterNorm = foldText(filterRaw);

    const dirs = browseRecursiveMode
      ? []
      : browseLastDirs.filter((d) => !filterNorm || foldText(d.name).includes(filterNorm));
    const files = browseAllowFiles
      ? browseLastFiles.filter((f) => !filterNorm || foldText(f.rel || f.name).includes(filterNorm))
      : [];

    const chunks = [];
    if (dirs.length) {
      if (browseAllowFiles && files.length) {
        chunks.push(`<div class="browse-section-label">Folders (${dirs.length})</div>`);
      }
      chunks.push(
        dirs
          .map((d) => {
            const icon = d.kind === "drive" ? "💾" : "📁";
            return `<button type="button" class="dir-entry" data-dir="${escapeHtml(d.path)}">${icon} ${escapeHtml(d.name)}</button>`;
          })
          .join("")
      );
    }

    if (files.length) {
      const label = browseRecursiveMode ? `All Video Files (${files.length})` : `Video Files in This Folder (${files.length})`;
      chunks.push(`<div class="browse-section-label">${label} — click to select, double-click to pick</div>`);
      chunks.push(
        files
          .map((f) => {
            const isSel = browseSelectedFile && browseSelectedFile === f.path;
            const display = f.rel || f.name;
            const sizeTxt = f.size_mb ? `${f.size_mb} MB` : "";
            return `
            <button type="button" class="file-entry ${isSel ? "selected" : ""}" data-file="${escapeHtml(f.path)}">
              <span class="file-entry-main">
                <span>🎬</span>
                <span class="file-entry-name" title="${escapeHtml(display)}">${escapeHtml(display)}</span>
              </span>
              <span class="file-entry-meta">
                ${sizeTxt ? `<span>${escapeHtml(sizeTxt)}</span>` : ""}
                <span class="badge badge-info">${escapeHtml(f.ext || "VIDEO")}</span>
              </span>
            </button>`;
          })
          .join("")
      );
    }

    if (!chunks.length) {
      list.innerHTML = `<p class="muted" style="padding: 8px 4px;">${
        filterNorm ? "No folders or video files match your filter." : "No subfolders or video files here."
      }</p>`;
    } else {
      list.innerHTML = chunks.join("");
    }

    list.querySelectorAll(".dir-entry").forEach((el) => {
      el.addEventListener("click", () => loadBrowseDir(el.getAttribute("data-dir")));
    });
    list.querySelectorAll(".file-entry").forEach((el) => {
      el.addEventListener("click", () => {
        browseSelectedFile = el.getAttribute("data-file");
        renderBrowseEntries();
        updateBrowseSelectionButtons();
      });
      el.addEventListener("dblclick", () => {
        browseSelectedFile = el.getAttribute("data-file");
        commitBrowseSelection(browseSelectedFile);
      });
    });
  }

  function commitBrowseSelection(pathValue) {
    if (browseTargetInputId && pathValue) {
      $(browseTargetInputId).value = pathValue;
    }
    $("browse-modal").classList.add("hidden");
  }

  async function loadBrowseDir(dirPath) {
    browseRecursiveMode = false;
    browseSelectedFile = null;
    $("browse-filter-input").value = "";
    try {
      const q = dirPath ? `?path=${encodeURIComponent(dirPath)}` : "";
      const data = await apiGet(`/api/browse${q}`);
      browseCurrentDir = data.current || "";
      browseParentDir = data.parent;
      browseLastDirs = data.directories || [];
      browseLastFiles = data.files || [];
      if (browseAllowFiles && data.selected_file) {
        browseSelectedFile = data.selected_file;
      }

      $("browse-path-input").value = data.is_roots ? "" : (data.current || "");
      $("browse-path-input").placeholder =
        data.platform === "windows"
          ? "Drive (Z:\\) or network share (\\\\SERVER\\Share)"
          : "Path (e.g. /Volumes/Media)";
      $("btn-browse-roots").textContent = data.platform === "windows" ? "Drives" : "Drives / Volumes";
      $("btn-browse-up").disabled = !data.parent;
      $("btn-browse-select").disabled = !browseCurrentDir || !!data.is_roots || !!data.error;

      const recBtn = $("btn-browse-recursive");
      recBtn.classList.toggle("hidden", !browseAllowFiles || !browseCurrentDir || !!data.is_roots || !!data.error);
      recBtn.textContent = "All Subfolder Files";

      if (data.error) {
        $("browse-meta").textContent = data.error;
      } else if (data.is_roots) {
        $("browse-meta").textContent =
          data.platform === "windows"
            ? `${browseLastDirs.length} drive(s) detected — or type a UNC network share above and press Go`
            : `${browseLastDirs.length} location(s) available`;
      } else {
        $("browse-meta").textContent = `${browseLastDirs.length} subfolder(s) • ${browseLastFiles.length} video file(s) directly here`;
      }

      renderBrowseEntries();
      updateBrowseSelectionButtons();
    } catch (err) {
      $("browse-meta").textContent = `Error: ${err.message}`;
    }
  }

  async function loadBrowseRecursiveFiles(dirPath) {
    if (!dirPath) return;
    browseRecursiveMode = true;
    browseSelectedFile = null;
    $("browse-filter-input").value = "";
    $("browse-meta").textContent = "Listing video files in folder & subfolders…";
    try {
      const data = await apiGet(`/api/list_files?path=${encodeURIComponent(dirPath)}&recursive=1`);
      browseCurrentDir = data.root || dirPath;
      browseLastFiles = data.files || [];
      $("browse-path-input").value = browseCurrentDir;
      $("btn-browse-recursive").textContent = "Back to Folders";
      const truncNote = data.truncated ? " (showing first 500)" : "";
      $("browse-meta").textContent = `${data.total} video file(s) found under this folder${truncNote} — filter below and click any file`;
      renderBrowseEntries();
      updateBrowseSelectionButtons();
    } catch (err) {
      $("browse-meta").textContent = `Error listing files: ${err.message}`;
    }
  }

  document.querySelectorAll("[data-browse-target]").forEach((btn) => {
    btn.addEventListener("click", () => {
      browseTargetInputId = btn.getAttribute("data-browse-target");
      browseAllowFiles = btn.getAttribute("data-allow-files") === "true";
      $("browse-title").textContent = browseAllowFiles ? "Select Folder or Video File" : "Select Output Folder";
      const existing = $(browseTargetInputId).value.trim();
      $("browse-modal").classList.remove("hidden");
      loadBrowseDir(existing || defaultHomeDir);
    });
  });

  $("btn-list-files").addEventListener("click", async () => {
    browseTargetInputId = "input-path";
    browseAllowFiles = true;
    $("browse-title").textContent = "Pick a Video File";
    const existing = $("input-path").value.trim() || defaultHomeDir;
    $("browse-modal").classList.remove("hidden");
    await loadBrowseDir(existing);
    if (browseCurrentDir) {
      await loadBrowseRecursiveFiles(browseCurrentDir);
      $("browse-filter-input").focus();
    }
  });

  $("btn-browse-recursive").addEventListener("click", () => {
    if (browseRecursiveMode) {
      loadBrowseDir(browseCurrentDir);
    } else {
      loadBrowseRecursiveFiles(browseCurrentDir);
    }
  });

  $("browse-filter-input").addEventListener("input", () => renderBrowseEntries());

  document.querySelectorAll("[data-close-modal]").forEach((el) => {
    el.addEventListener("click", () => $("browse-modal").classList.add("hidden"));
  });

  $("btn-browse-up").addEventListener("click", () => {
    if (browseParentDir) loadBrowseDir(browseParentDir);
  });
  $("btn-browse-home").addEventListener("click", () => loadBrowseDir(defaultHomeDir));
  $("btn-browse-roots").addEventListener("click", () => loadBrowseDir("__ROOTS__"));
  $("browse-go-form").addEventListener("submit", (ev) => {
    ev.preventDefault();
    const typed = $("browse-path-input").value.trim();
    loadBrowseDir(typed || "__ROOTS__");
  });
  $("btn-browse-select").addEventListener("click", () => commitBrowseSelection(browseCurrentDir));
  $("btn-browse-select-file").addEventListener("click", () => commitBrowseSelection(browseSelectedFile));

  // --- Manual Match / Quick Fix Modal ---

  function openManualMatchModal(filePath, fileName, defaultType = "movie") {
    if (!lastJobData) return;
    matchTargetFilePath = filePath;
    matchTargetFileName = fileName;
    matchModalType = defaultType === "episode" ? "series" : "movie";

    $("match-file-name").textContent = fileName;
    $("match-search-input").value = cleanFilenameForSearch(fileName);
    $("match-search-results").innerHTML = "";
    $("match-search-status").textContent = "Click Search (or type a shorter partial word like 'pikachu' or 'nausicaa').";

    document.querySelectorAll(".match-type-btn").forEach((b) => {
      b.classList.toggle("active", b.getAttribute("data-match-type") === matchModalType);
    });
    $("match-ep-fields").classList.toggle("hidden", matchModalType !== "series");
    $("match-modal").classList.remove("hidden");
    $("match-search-input").focus();
    $("match-search-input").select();
  }

  document.querySelectorAll("[data-close-match-modal]").forEach((el) => {
    el.addEventListener("click", () => $("match-modal").classList.add("hidden"));
  });

  document.querySelectorAll(".match-type-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".match-type-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      matchModalType = btn.getAttribute("data-match-type");
      $("match-ep-fields").classList.toggle("hidden", matchModalType !== "series");
      $("match-search-results").innerHTML = "";
    });
  });

  $("match-search-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const q = $("match-search-input").value.trim();
    if (q.length < 2) return;
    const statusEl = $("match-search-status");
    const box = $("match-search-results");
    $("btn-match-search").disabled = true;
    statusEl.textContent = "Searching open catalogs…";
    try {
      const qs = new URLSearchParams({
        type: matchModalType,
        q,
        daily_limit: $("daily-limit").value.trim() || "150",
        offline: $("opt-offline").checked ? "1" : "0",
      });
      const data = await apiGet(`/api/search?${qs.toString()}`);
      const results = data.results || [];
      if (!results.length) {
        statusEl.textContent = `No matches for "${q}". Try a shorter keyword (e.g. one distinctive word).`;
        box.innerHTML = "";
        return;
      }
      statusEl.textContent = `Found ${results.length} match(es) — click one to assign to ${matchTargetFileName}:`;
      box.innerHTML = results
        .map(
          (r, idx) => `
        <button type="button" class="search-result-item" data-assign-idx="${idx}">
          <span class="search-result-title">${escapeHtml(r.title)}${r.year ? ` (${escapeHtml(r.year)})` : ""}</span>
          <span class="search-result-meta">
            ${r.imdb_id ? `<span class="badge badge-info">${escapeHtml(r.imdb_id)}</span>` : ""}
            <span class="badge badge-planned">Assign</span>
          </span>
        </button>`
        )
        .join("");

      box.querySelectorAll("[data-assign-idx]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const picked = results[parseInt(btn.getAttribute("data-assign-idx"), 10)];
          if (!picked || !lastJobData || !matchTargetFilePath) return;
          btn.disabled = true;
          statusEl.textContent = `Assigning "${picked.title}"…`;
          try {
            const payload = {
              file_path: matchTargetFilePath,
              media_type: matchModalType === "series" ? "episode" : "movie",
              title: picked.title,
              year: picked.year || "",
              imdb_id: picked.imdb_id || "",
              tvdb_id: picked.tvdb_id || "",
            };
            if (matchModalType === "series") {
              payload.season = parseInt($("match-season-input").value, 10) || 1;
              payload.episode = parseInt($("match-episode-input").value, 10) || 1;
            }
            const updatedJob = await apiPost(`/api/jobs/${lastJobData.job_id}/assign`, payload);
            lastJobData = updatedJob;
            renderJobState(updatedJob);
            renderPreview(updatedJob);
            $("match-modal").classList.add("hidden");
            showAlert(`Assigned "${picked.title}" to ${matchTargetFileName}. Review and click Apply Selected.`, "success");
          } catch (err) {
            statusEl.textContent = `Assign failed: ${err.message}`;
            btn.disabled = false;
          }
        });
      });
      refreshStats();
    } catch (err) {
      statusEl.textContent = `Search error: ${err.message}`;
    } finally {
      $("btn-match-search").disabled = false;
    }
  });

  // --- Inspect Media (0 web requests) ---
  $("btn-inspect").addEventListener("click", async () => {
    const inputPath = $("input-path").value.trim();
    if (!inputPath) {
      showAlert("Enter or browse to a media folder or video file first.", "warn");
      return;
    }
    hideAlert();
    $("btn-inspect").disabled = true;
    $("btn-inspect").textContent = "Inspecting…";
    try {
      const data = await apiPost("/api/inspect", {
        input_path: inputPath,
        lang: $("lang-code").value.trim() || "eng",
        max_files: 6,
      });
      renderInspectResults(data);
      showAlert(
        `Inspected ${data.inspected_count} of ${data.total_videos_found} video file(s) locally (0 web requests).`,
        "info"
      );
    } catch (err) {
      showAlert(`Inspect failed: ${err.message}`, "error");
    } finally {
      $("btn-inspect").disabled = false;
      $("btn-inspect").textContent = "Inspect Media (0 reqs)";
    }
  });

  function renderInspectResults(data) {
    const card = $("inspect-card");
    card.classList.remove("hidden");
    $("inspect-summary").textContent = `Showing ${data.inspected_count} of ${data.total_videos_found} video file(s)`;
    const list = $("inspect-list");

    if (!data.files.length) {
      list.innerHTML = `<p class="muted">No supported video files found in that folder.</p>`;
      return;
    }

    list.innerHTML = data.files
      .map((f) => {
        const hint = f.filename_hint || {};
        let hintBadge = `<span class="badge badge-warn">Unlabeled filename</span>`;
        if (hint.usable) {
          if (hint.media_type === "episode") {
            const s = String(hint.season ?? 0).padStart(2, "0");
            const e = String(hint.episode ?? 0).padStart(2, "0");
            hintBadge = `<span class="badge badge-episode">TV: ${escapeHtml(hint.title)} S${s}E${e}</span>`;
          } else {
            const yr = hint.year ? ` (${hint.year})` : "";
            hintBadge = `<span class="badge badge-movie">MOVIE: ${escapeHtml(hint.title)}${yr}</span>`;
          }
        }

        const tracksHtml = f.tracks.length
          ? f.tracks
              .map((t) => {
                const isPgs = (t.codec_id || "").toUpperCase() === "S_HDMV/PGS";
                const cls = t.kind === "TEXT" ? "badge-planned" : isPgs ? "badge-info" : "badge-collision";
                const kindLabel = isPgs ? "PGS OCR" : t.kind;
                const flags = [t.forced ? "forced" : "", t.default ? "default" : ""].filter(Boolean).join(", ");
                return `<span class="badge ${cls}">#${t.track_number} ${escapeHtml(t.codec_id)} (${kindLabel}, ${escapeHtml(
                  t.language
                )}${flags ? `, ${flags}` : ""})</span>`;
              })
              .join("")
          : `<span class="badge badge-already_organized">No embedded subtitle tracks</span>`;

        const quotesHtml = f.quotes && f.quotes.length
          ? `<ul class="inspect-quotes">${f.quotes.map((q) => `<li>"${escapeHtml(q)}"</li>`).join("")}</ul>`
          : f.error
            ? `<div class="muted" style="margin-top:6px;">${escapeHtml(f.error)}</div>`
            : "";

        return `
        <div class="inspect-item">
          <div class="inspect-item-head">
            <div>
              <span class="badge badge-info">${escapeHtml(f.container || "VIDEO")}</span>
              <strong>${escapeHtml(f.name)}</strong>
            </div>
            <span class="muted">${f.line_count ? `${f.line_count} subtitle lines (${escapeHtml(f.source)})` : "Filename/metadata mode"}</span>
          </div>
          <div class="inspect-tracks">${hintBadge} ${tracksHtml}</div>
          ${quotesHtml}
        </div>`;
      })
      .join("");
  }

  // --- Start Dry-Run Preview Scan ---
  $("scan-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const inputPath = $("input-path").value.trim();
    if (!inputPath) {
      showAlert("Please select an input media folder or video file.", "warn");
      return;
    }
    const titleVal = $("title-input").value.trim();
    const imdbVal = $("imdb-input").value.trim();
    if ((currentMode === "movie" || currentMode === "series") && !titleVal && !imdbVal) {
      const label = currentMode === "movie" ? "Movie Title" : "TV Series Name";
      showAlert(`Enter a ${label} (or use Search) or switch to Auto (Movies & TV).`, "warn");
      return;
    }

    hideAlert();
    $("title-search-results").classList.add("hidden");
    setRunningUi(true);
    try {
      const payload = {
        input_path: inputPath,
        output_path: $("output-path").value.trim(),
        mode: currentMode,
        strategy: $("strategy-select").value,
        naming_style: $("naming-style").value,
        title: titleVal,
        year: $("year-input").value.trim(),
        imdb_or_url: imdbVal,
        season: $("season-filter").value.trim(),
        lang: $("lang-code").value.trim() || "eng",
        max_files: parseInt($("max-files").value, 10) || 0,
        offset: parseInt($("batch-offset").value, 10) || 0,
        max_requests: parseInt($("max-requests").value, 10) || 0,
        daily_limit: parseInt($("daily-limit").value, 10) || 0,
        delay: parseFloat($("delay-sec").value) || 0.0,
        offline: $("opt-offline").checked,
        organize_folders: $("opt-organize").checked,
        separate_libraries: $("opt-separate-libs").checked,
      };
      const res = await apiPost("/api/scan", payload);
      activeJobId = res.job_id;
      $("job-card").classList.remove("hidden");
      pollJob();
    } catch (err) {
      setRunningUi(false);
      showAlert(`Could not start scan: ${err.message}`, "error");
    }
  });

  $("btn-cancel").addEventListener("click", async () => {
    if (!activeJobId) return;
    $("btn-cancel").disabled = true;
    try {
      await apiPost(`/api/jobs/${activeJobId}/cancel`, {});
    } catch (_) {}
  });

  function setRunningUi(isRunning) {
    $("btn-scan").disabled = isRunning;
    $("btn-inspect").disabled = isRunning;
    $("btn-cancel").classList.toggle("hidden", !isRunning);
    $("btn-cancel").disabled = false;
  }

  async function pollJob() {
    if (!activeJobId) return;
    try {
      const data = await apiGet(`/api/jobs/${activeJobId}`);
      lastJobData = data;
      renderJobState(data);

      if (data.status === "running") {
        pollTimer = setTimeout(pollJob, 700);
      } else {
        setRunningUi(false);
        refreshStats();
        renderPreview(data);
        if (data.status === "error") {
          showAlert(data.error || "Scan failed.", "error");
        } else if (data.stop_reason) {
          showAlert(`Request limit reached: ${data.stop_reason}`, "warn");
        } else if (data.status === "done") {
          const planned = data.actions.filter((a) => a.status === "planned").length;
          showAlert(
            `Dry-run complete: ${planned} file(s) ready to rename (${data.requests_made} web request(s), ${data.cache_hits} cache hit(s)).`,
            "success"
          );
        }
      }
    } catch (err) {
      setRunningUi(false);
      showAlert(`Polling error: ${err.message}`, "error");
    }
  }

  function renderJobState(data) {
    const badge = $("job-badge");
    badge.textContent = data.status.toUpperCase();
    badge.className = `badge badge-${data.status}`;
    $("job-phase").textContent = data.phase || "";
    $("job-files-metric").textContent = `${data.batch_files_count} / ${data.total_files_found} files`;
    $("job-reqs-metric").textContent = `${data.requests_made} reqs (${data.cache_hits} cache hits)`;

    const logsEl = $("job-logs");
    logsEl.textContent = (data.logs || []).join("\n");
    logsEl.scrollTop = logsEl.scrollHeight;
  }

  function updateSelectedCount() {
    const checks = document.querySelectorAll(".action-select:checked");
    $("selected-count").textContent = String(checks.length);
    $("btn-apply").disabled = checks.length === 0;
  }

  function renderPreview(data) {
    const actions = data.actions || [];
    const failures = data.failures || [];
    const wrap = $("actions-table-wrap");
    const empty = $("empty-preview");
    const controls = $("preview-controls");

    const maxFiles = parseInt($("max-files").value, 10) || 0;
    const offset = parseInt($("batch-offset").value, 10) || 0;
    const hasMore = maxFiles > 0 && offset + data.batch_files_count < data.total_files_found;
    $("btn-next-batch").classList.toggle("hidden", !hasMore);

    if (!actions.length && !failures.length) {
      empty.classList.remove("hidden");
      wrap.classList.add("hidden");
      controls.classList.add("hidden");
      $("failures-section").classList.add("hidden");
      return;
    }

    empty.classList.add("hidden");
    controls.classList.remove("hidden");
    $("preview-subtitle").textContent = `Batch of ${data.batch_files_count} from ${data.total_files_found} total video file(s)`;

    if (actions.length) {
      wrap.classList.remove("hidden");
      wrap.innerHTML = actions
        .map((a) => {
          const selectable = a.status === "planned";
          const canRematch = a.status === "planned" || a.status === "collision";
          const confPct = (a.confidence * 100).toFixed(1);
          const mediaBadge =
            a.media_type === "episode"
              ? `<span class="badge badge-episode">TV EPISODE</span>`
              : `<span class="badge badge-movie">MOVIE</span>`;
          const methodBadge = `<span class="badge badge-info">${escapeHtml(
            (a.match_method || "match").toUpperCase()
          )} ${confPct}%</span>`;
          const quotesHtml = (a.matched_phrases || []).length
            ? `<div class="quotes-strip">${a.matched_phrases
                .map((q) => `<span>"${escapeHtml(q)}"</span>`)
                .join("")}</div>`
            : "";
          const noteHtml = a.note ? `<div class="muted" style="margin-top:4px;">Note: ${escapeHtml(a.note)}</div>` : "";
          const sidecarHtml = a.sidecar_count
            ? `<span class="badge badge-info">+${a.sidecar_count} sidecar</span>`
            : "";
          const rematchBtn = canRematch
            ? `<button type="button" class="btn btn-ghost btn-sm" data-fix-path="${escapeHtml(a.source)}" data-fix-name="${escapeHtml(a.source_rel)}" data-fix-type="${escapeHtml(a.media_type)}">Change…</button>`
            : "";

          return `
          <div class="action-row ${escapeHtml(a.status)}">
            <input type="checkbox" class="action-select" data-index="${a.index}" ${selectable ? "checked" : "disabled"} />
            <div>
              <div class="action-top">
                <div class="action-badges">
                  <span class="badge badge-${escapeHtml(a.status)}">${escapeHtml(a.status.replace("_", " ").toUpperCase())}</span>
                  ${mediaBadge}
                  ${methodBadge}
                  ${sidecarHtml}
                </div>
                <div style="display:flex; align-items:center; gap:8px;">
                  <strong style="font-size:13px;">${escapeHtml(a.display_label)}</strong>
                  ${rematchBtn}
                </div>
              </div>
              <div class="path-flow">
                <div class="path-src">${escapeHtml(a.source_rel)}</div>
                <div class="path-dst">&rarr; ${escapeHtml(a.destination_rel)}</div>
              </div>
              ${quotesHtml}
              ${noteHtml}
            </div>
          </div>`;
        })
        .join("");

      wrap.querySelectorAll(".action-select").forEach((cb) => {
        cb.addEventListener("change", updateSelectedCount);
      });
      wrap.querySelectorAll("[data-fix-path]").forEach((btn) => {
        btn.addEventListener("click", () => {
          openManualMatchModal(
            btn.getAttribute("data-fix-path"),
            btn.getAttribute("data-fix-name"),
            btn.getAttribute("data-fix-type")
          );
        });
      });
    } else {
      wrap.classList.add("hidden");
      wrap.innerHTML = "";
    }

    const failSec = $("failures-section");
    if (failures.length) {
      failSec.classList.remove("hidden");
      $("failures-count").textContent = String(failures.length);
      $("failures-list").innerHTML = failures
        .map(
          (f) => `
          <div class="failure-item">
            <div class="failure-text"><strong>${escapeHtml(f.file)}</strong> — ${escapeHtml(f.reason)}</div>
            <button type="button" class="btn btn-secondary btn-sm" data-fix-path="${escapeHtml(f.path)}" data-fix-name="${escapeHtml(f.file)}" data-fix-type="movie">Pick Match…</button>
          </div>`
        )
        .join("");
      $("failures-list")
        .querySelectorAll("[data-fix-path]")
        .forEach((btn) => {
          btn.addEventListener("click", () => {
            openManualMatchModal(
              btn.getAttribute("data-fix-path"),
              btn.getAttribute("data-fix-name"),
              btn.getAttribute("data-fix-type")
            );
          });
        });
    } else {
      failSec.classList.add("hidden");
    }

    updateSelectedCount();
  }

  $("btn-select-all").addEventListener("click", () => {
    const boxes = Array.from(document.querySelectorAll(".action-select:not(:disabled)"));
    const allChecked = boxes.length > 0 && boxes.every((b) => b.checked);
    boxes.forEach((b) => {
      b.checked = !allChecked;
    });
    updateSelectedCount();
  });

  $("btn-next-batch").addEventListener("click", () => {
    const maxFiles = parseInt($("max-files").value, 10) || 25;
    const offset = parseInt($("batch-offset").value, 10) || 0;
    $("batch-offset").value = String(offset + maxFiles);
    $("scan-form").requestSubmit();
  });

  $("btn-apply").addEventListener("click", async () => {
    if (!lastJobData) return;
    const indices = Array.from(document.querySelectorAll(".action-select:checked")).map((cb) =>
      parseInt(cb.getAttribute("data-index"), 10)
    );
    if (!indices.length) return;

    const verb = $("opt-copy").checked ? "copy" : "move/rename";
    if (!confirm(`Are you sure you want to ${verb} ${indices.length} file(s)? An undo manifest will be saved automatically.`)) {
      return;
    }

    $("btn-apply").disabled = true;
    try {
      const res = await apiPost("/api/apply", {
        job_id: lastJobData.job_id,
        selected_indices: indices,
        copy_mode: $("opt-copy").checked,
        cleanup_empty_dirs: $("opt-cleanup").checked,
      });
      lastJobData.actions = res.actions;
      renderPreview(lastJobData);
      renderStats(res.stats);
      showAlert(
        `Applied ${res.applied_count} rename(s)! Undo manifest saved: ${res.manifest_path || "(none)"}`,
        "success"
      );
    } catch (err) {
      showAlert(`Apply failed: ${err.message}`, "error");
      updateSelectedCount();
    }
  });

  refreshStats();
})();
