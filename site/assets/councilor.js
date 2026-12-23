import {
  $,
  STATUS_LABELS,
  downloadCsv,
  downloadJson,
  escapeHtml,
  fetchJson,
  formatInt,
  formatPct,
  formatSkDate,
  getParam,
  joinCouncilorVotes,
  normalizeText,
  setParam,
} from "./common.js";

const DATA_ROOT = "../assets/data";
const PAGE_SIZE = 50;

const state = {
  city: getParam("city") || "trnava",
  councilorKey: getParam("id") || "",
  termId: getParam("term") || "",
  windowKey: getParam("window") === "180d" ? "180d" : "full",
  absenceMode: getParam("absence") === "abs0" ? "abs0" : "abs0n",
  statusFilter: "all",
  sessionFilter: "all",
  search: "",
  visibleLimit: PAGE_SIZE,
  manifest: null,
  detail: null,
  votes: [],
};

function levelBadge(level) {
  if (level === "region") return "VÚC";
  if (level === "city") return "Mesto";
  return "Obec";
}

function getWindowFilteredVotes() {
  const votes = state.votes;
  if (!votes.length || state.windowKey === "full") return votes;

  const dates = votes.map((v) => v.session_date).filter(Boolean).sort();
  if (!dates.length) return votes;
  const maxDate = new Date(`${dates[dates.length - 1]}T00:00:00Z`);
  const cutoff = new Date(maxDate.getTime() - 180 * 86400 * 1000).toISOString().slice(0, 10);
  return votes.filter((v) => !v.session_date || v.session_date >= cutoff);
}

function computeStats(votes) {
  const counts = {
    ZA: 0,
    PROTI: 0,
    ZDRZAL_SA: 0,
    NEHLASOVAL: 0,
    NEPRITOMNY: 0,
  };
  for (const v of votes) {
    if (v.status in counts) counts[v.status] += 1;
  }
  const total = votes.length;
  const absences =
    state.absenceMode === "abs0n" ? counts.NEPRITOMNY + counts.NEHLASOVAL : counts.NEPRITOMNY;
  const participated = total - absences;
  const voted = counts.ZA + counts.PROTI + counts.ZDRZAL_SA;
  const rate = total > 0 ? participated / total : null;
  return { total, participated, absences, voted, rate, counts };
}

function renderHeaderAndKpis(windowVotes) {
  const d = state.detail;
  const j = state.manifest?.jurisdiction;
  if (!d) return;

  document.title = `${d.councilor_name} — ${j?.name || state.city} Dochádzka`;
  $("brandKicker").textContent = [
    j ? levelBadge(j.level) : null,
    j?.name,
    j?.okres ? `Okres ${j.okres}` : null,
    j?.kraj,
  ]
    .filter(Boolean)
    .join(" · ");
  $("councilorName").textContent = d.councilor_name;
  $("councilorSub").textContent = `${d.group || "(nezaradený)"} · Obdobie ${d.term_id}`;
  $("backLink").href = `../?city=${encodeURIComponent(state.city)}&term=${encodeURIComponent(
    state.termId,
  )}`;
  if (j?.official_portal_url) {
    $("portalLinkWrap").innerHTML = `<a class="source-pill" href="${escapeHtml(
      j.official_portal_url,
    )}" target="_blank" rel="noopener">Oficiálny portál ↗</a>`;
  }

  const st = computeStats(windowVotes);
  const kpiItems = [
    { label: "Účasť", value: formatPct(st.rate) },
    { label: "Prítomný", value: formatInt(st.participated) },
    { label: "Absencie", value: formatInt(st.absences) },
    { label: "Hlasoval", value: formatInt(st.voted) },
    { label: "Spolu hlasovaní", value: formatInt(st.total) },
  ];
  $("kpis").innerHTML = kpiItems
    .map(
      (it) =>
        `<div class="kpi"><div class="kpi-label">${escapeHtml(
          it.label,
        )}</div><div class="kpi-value">${escapeHtml(it.value)}</div></div>`,
    )
    .join("");

  const dates = windowVotes.map((v) => v.session_date).filter(Boolean).sort();
  const rangeStr =
    dates.length > 0
      ? `${formatSkDate(dates[0])} – ${formatSkDate(dates[dates.length - 1])}`
      : "—";
  const sessionsCount = new Set(windowVotes.map((v) => v.session_id || v.session_date)).size;
  $("meta").textContent = `Obdobie dát: ${rangeStr} · Zasadnutí: ${sessionsCount} · Režim absencie: ${
    state.absenceMode === "abs0n" ? "0 + N" : "iba 0"
  }`;

  $("breakdownGrid").innerHTML = ["ZA", "PROTI", "ZDRZAL_SA", "NEHLASOVAL", "NEPRITOMNY"]
    .map(
      (code) => `
      <div class="kpi">
        <div class="kpi-label">${escapeHtml(STATUS_LABELS[code])}</div>
        <div class="kpi-value">${formatInt(st.counts[code])}</div>
      </div>
    `,
    )
    .join("");
}

function renderSessionAttendance(windowVotes) {
  const bySession = new Map();
  for (const v of windowVotes) {
    const key = v.session_id || `${v.session_date}-${v.session_title}`;
    if (!bySession.has(key)) {
      bySession.set(key, {
        key,
        date: v.session_date,
        title: v.session_title,
        minutes_url: v.minutes_url,
        resolutions_url: v.resolutions_url,
        votes: [],
      });
    }
    bySession.get(key).votes.push(v);
  }

  const sessions = [...bySession.values()].sort((a, b) =>
    String(b.date || "").localeCompare(String(a.date || "")),
  );
  $("sessionsSummaryHint").textContent = `${sessions.length} zasadnutí`;

  // Populate session dropdown filter
  const sel = $("sessionFilter");
  const prev = state.sessionFilter;
  sel.innerHTML = `<option value="all">Všetky zasadnutia (${sessions.length})</option>${sessions
    .map(
      (s) =>
        `<option value="${escapeHtml(s.key)}" ${s.key === prev ? "selected" : ""}>${formatSkDate(
          s.date,
        )} — ${escapeHtml(s.title)}</option>`,
    )
    .join("")}`;

  const el = $("sessionAttendanceList");
  if (!sessions.length) {
    el.innerHTML = `<div class="meta">Žiadne zasadnutia v zvolenom období.</div>`;
    return;
  }

  el.innerHTML = sessions
    .map((s) => {
      const st = computeStats(s.votes);
      const links = [
        s.minutes_url
          ? `<a href="${escapeHtml(s.minutes_url)}" target="_blank" rel="noopener">Zápisnica</a>`
          : "",
        s.resolutions_url
          ? `<a href="${escapeHtml(s.resolutions_url)}" target="_blank" rel="noopener">Uznesenia</a>`
          : "",
      ]
        .filter(Boolean)
        .join("");
      return `
        <div class="session-row">
          <div>
            <div class="session-title">${escapeHtml(s.title)}</div>
            <div class="session-meta">${formatSkDate(s.date)} · Prítomný: ${formatInt(
              st.participated,
            )} / ${formatInt(st.total)} (${formatPct(st.rate)}) · Absencie: ${formatInt(
              st.absences,
            )}</div>
          </div>
          <div class="session-links">
            <button type="button" class="filter-session-btn" data-session="${escapeHtml(
              s.key,
            )}">Filtrovať hlasovania</button>
            ${links}
          </div>
        </div>
      `;
    })
    .join("");

  el.querySelectorAll(".filter-session-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.sessionFilter = btn.dataset.session;
      state.visibleLimit = PAGE_SIZE;
      $("sessionFilter").value = state.sessionFilter;
      renderVoteLog(windowVotes);
      $("voteLog").scrollIntoView({ behavior: "smooth", block: "start" });
    });
  });
}

function renderAlignment() {
  const align = state.detail?.alignment;
  const alliesEl = $("alliesList");
  const oppEl = $("opponentsList");

  if (!align || !align.contested_votes_total) {
    alliesEl.innerHTML = `<div class="meta">Nedostatok sporných hlasovaní v tomto období.</div>`;
    oppEl.innerHTML = `<div class="meta">Nedostatok sporných hlasovaní v tomto období.</div>`;
    return;
  }

  $("alliesHint").textContent = `Na základe ${align.contested_votes_total} sporných hlasovaní`;
  $("opponentsHint").textContent = `Min. ${align.min_shared_votes || 1} spoločných sporných hlasovaní`;

  const renderPeerList = (el, peers, isOpp) => {
    if (!peers || !peers.length) {
      el.innerHTML = `<div class="meta">Žiadni poslanci nespĺňajú minimum spoločných hlasovaní.</div>`;
      return;
    }
    el.innerHTML = peers
      .map((p, idx) => {
        const href = `?city=${encodeURIComponent(state.city)}&id=${encodeURIComponent(
          p.councilor_key,
        )}&term=${encodeURIComponent(state.termId)}&window=${encodeURIComponent(
          state.windowKey,
        )}&absence=${encodeURIComponent(state.absenceMode)}`;
        return `
          <a class="rank-row" href="${escapeHtml(href)}">
            <div class="rank-num">${idx + 1}.</div>
            <div style="min-width:0">
              <div class="rank-name">${escapeHtml(p.councilor_name)}</div>
              <div class="rank-sub">${escapeHtml(p.group)}</div>
            </div>
            <div class="rank-metric">
              <div class="rank-pct ${isOpp ? "low" : ""}">${formatPct(p.agreement_rate)}</div>
              <div class="rank-abs">${p.same_votes} / ${p.shared_votes} zhoda</div>
            </div>
          </a>
        `;
      })
      .join("");
  };

  renderPeerList(alliesEl, align.allies, false);
  renderPeerList(oppEl, align.opponents, true);
}

function getFilteredLogVotes(windowVotes) {
  const q = normalizeText(state.search);
  return windowVotes.filter((v) => {
    if (state.statusFilter !== "all" && v.status !== state.statusFilter) return false;
    const skey = v.session_id || `${v.session_date}-${v.session_title}`;
    if (state.sessionFilter !== "all" && skey !== state.sessionFilter) return false;
    if (q) {
      const hay = normalizeText(
        `${v.agenda_item || ""} ${v.vote_title || ""} ${v.session_title || ""}`,
      );
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

function renderVoteLog(windowVotes) {
  const filtered = getFilteredLogVotes(windowVotes);

  $("votesCountHint").textContent = `Zobrazených ${Math.min(
    state.visibleLimit,
    filtered.length,
  )} z ${filtered.length} hlasovaní`;

  const el = $("voteLog");
  if (!filtered.length) {
    el.innerHTML = `<div class="meta">Žiadne hlasovania nezodpovedajú filtru.</div>`;
    $("loadMoreWrap").style.display = "none";
    return;
  }

  const slice = filtered.slice(0, state.visibleLimit);
  el.innerHTML = slice
    .map((v) => {
      const isGeneric = normalizeText(v.vote_title) === "hlasovanie";
      const headline = v.agenda_item || v.vote_title;
      const subVote =
        v.agenda_item && !isGeneric
          ? `<div class="vote-sub-label">Hlasovanie: <strong>${escapeHtml(v.vote_title)}</strong></div>`
          : "";
      const docLinks = [
        `<a href="${escapeHtml(v.source_url)}" target="_blank" rel="noopener">Hlasovanie ↗</a>`,
        v.material_url
          ? `<a href="${escapeHtml(v.material_url)}" target="_blank" rel="noopener">Materiál PDF</a>`
          : "",
        v.minutes_url
          ? `<a href="${escapeHtml(v.minutes_url)}" target="_blank" rel="noopener">Zápisnica</a>`
          : "",
        v.resolutions_url
          ? `<a href="${escapeHtml(v.resolutions_url)}" target="_blank" rel="noopener">Uznesenia</a>`
          : "",
      ]
        .filter(Boolean)
        .join("");

      return `
        <div class="vote-log-row">
          <div class="meta">${formatSkDate(v.session_date)}</div>
          <div style="min-width:0">
            <a href="${escapeHtml(v.source_url)}" target="_blank" rel="noopener"><strong>${escapeHtml(
              headline,
            )}</strong></a>
            ${subVote}
            <div class="rank-sub">${escapeHtml(v.session_title)}</div>
            <div class="vote-doc-links">${docLinks}</div>
          </div>
          <div><span class="status-pill status-${escapeHtml(v.status)}">${escapeHtml(
            STATUS_LABELS[v.status] || v.status,
          )}</span></div>
        </div>
      `;
    })
    .join("");

  if (filtered.length > state.visibleLimit) {
    $("loadMoreWrap").style.display = "flex";
    $("loadMoreBtn").textContent = `Zobraziť ďalšie (${filtered.length - state.visibleLimit} zostáva)`;
  } else {
    $("loadMoreWrap").style.display = "none";
  }
}

function renderAll() {
  const windowVotes = getWindowFilteredVotes();
  renderHeaderAndKpis(windowVotes);
  renderAlignment();
  renderSessionAttendance(windowVotes);
  renderVoteLog(windowVotes);
}

async function loadTermDetail() {
  state.visibleLimit = PAGE_SIZE;
  state.sessionFilter = "all";
  try {
    const termRoot = `${DATA_ROOT}/${state.city}/terms/${state.termId}`;
    const [detail, votesBundle] = await Promise.all([
      fetchJson(`${termRoot}/councilors/${state.councilorKey}.json`),
      fetchJson(`${termRoot}/votes.json`),
    ]);
    state.detail = detail;
    state.votes = joinCouncilorVotes(votesBundle.votes, detail.vote_statuses);
    renderAll();
  } catch (err) {
    $("meta").textContent = `Pre obdobie ${state.termId} nemá tento poslanec záznamy (${err.message}).`;
    $("kpis").innerHTML = "";
    $("breakdownGrid").innerHTML = "";
    $("sessionAttendanceList").innerHTML = "";
    $("voteLog").innerHTML = `<div class="meta">Žiadne hlasovania v období ${escapeHtml(
      state.termId,
    )}.</div>`;
  }
}

function wireEvents() {
  $("windowSelect").value = state.windowKey;
  $("absenceSelect").value = state.absenceMode;

  $("termSelect").addEventListener("change", (e) => {
    state.termId = e.target.value;
    setParam("term", state.termId);
    loadTermDetail();
  });
  $("windowSelect").addEventListener("change", (e) => {
    state.windowKey = e.target.value;
    setParam("window", state.windowKey);
    state.visibleLimit = PAGE_SIZE;
    renderAll();
  });
  $("absenceSelect").addEventListener("change", (e) => {
    state.absenceMode = e.target.value;
    setParam("absence", state.absenceMode);
    renderAll();
  });
  $("voteSearchInput").addEventListener("input", (e) => {
    state.search = e.target.value;
    state.visibleLimit = PAGE_SIZE;
    renderVoteLog(getWindowFilteredVotes());
  });
  $("statusFilter").addEventListener("change", (e) => {
    state.statusFilter = e.target.value;
    state.visibleLimit = PAGE_SIZE;
    renderVoteLog(getWindowFilteredVotes());
  });
  $("sessionFilter").addEventListener("change", (e) => {
    state.sessionFilter = e.target.value;
    state.visibleLimit = PAGE_SIZE;
    renderVoteLog(getWindowFilteredVotes());
  });
  $("loadMoreBtn").addEventListener("click", () => {
    state.visibleLimit += PAGE_SIZE;
    renderVoteLog(getWindowFilteredVotes());
  });
  $("exportProfileCsv").addEventListener("click", () => {
    const rows = getFilteredLogVotes(getWindowFilteredVotes());
    downloadCsv(
      `${state.city}_${state.termId}_${state.councilorKey}_votes.csv`,
      ["datum", "zasadnutie", "bod_programu", "hlasovanie", "stav", "zdroj_url", "material_url"],
      rows.map((v) => [
        v.session_date,
        v.session_title,
        v.agenda_item || "",
        v.vote_title,
        STATUS_LABELS[v.status] || v.status,
        v.source_url,
        v.material_url || "",
      ]),
    );
  });
  $("exportProfileJson").addEventListener("click", () => {
    downloadJson(`${state.city}_${state.termId}_${state.councilorKey}_votes.json`, {
      jurisdiction: state.city,
      term_id: state.termId,
      councilor_name: state.detail?.councilor_name,
      group: state.detail?.group,
      votes: getFilteredLogVotes(getWindowFilteredVotes()),
    });
  });
}

async function init() {
  wireEvents();
  if (!state.councilorKey) {
    $("councilorName").textContent = "Chýba ID poslanca";
    $("meta").textContent = "Vráťte sa na prehľad a vyberte poslanca.";
    return;
  }

  try {
    state.manifest = await fetchJson(`${DATA_ROOT}/${state.city}/manifest.json`);
    const terms = state.manifest.terms || [];
    if (!terms.includes(state.termId)) {
      state.termId = state.manifest.default_term_id || terms[0];
    }

    const termSel = $("termSelect");
    termSel.innerHTML = terms
      .map(
        (t) =>
          `<option value="${escapeHtml(t)}" ${t === state.termId ? "selected" : ""}>${escapeHtml(
            t,
          )}</option>`,
      )
      .join("");
    termSel.disabled = false;

    await loadTermDetail();
  } catch (err) {
    $("councilorName").textContent = "Chyba načítania";
    $("meta").textContent = err.message;
  }
}

init();
