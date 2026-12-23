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

const DATA_ROOT = "assets/data";

const state = {
  jurisdictions: [],
  currentSlug: null,
  manifest: null,
  termId: null,
  windowKey: "full",
  absenceMode: "abs0n",
  groupKey: "all",
  search: "",
  levelFilter: "all",
  krajFilter: "all",
  okresFilter: "all",
  overview: null,
  sessions: [],
  votesBundle: null,
  topicSearch: "",
  votesSortMode: "controversial",
  votesVisibleLimit: 20,
};

const QUICK_TOPICS = ["rozpočet", "parkovanie", "doprava", "plat", "dotácie", "nájom", "škola"];

function percentile(sorted, p) {
  if (!sorted.length) return null;
  const idx = (sorted.length - 1) * p;
  const lo = Math.floor(idx);
  const hi = Math.ceil(idx);
  if (lo === hi) return sorted[lo];
  return sorted[lo] * (1 - (idx - lo)) + sorted[hi] * (idx - lo);
}

function hashHue(text) {
  let h = 2166136261;
  for (let i = 0; i < text.length; i += 1) {
    h ^= text.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return Math.abs(h) % 360;
}

function levelBadge(level) {
  if (level === "region") return "VÚC";
  if (level === "city") return "Mesto";
  return "Obec";
}

function getFilteredJurisdictions() {
  return state.jurisdictions.filter((j) => {
    if (state.levelFilter !== "all" && j.level !== state.levelFilter) return false;
    if (state.krajFilter !== "all" && j.kraj !== state.krajFilter) return false;
    if (state.okresFilter !== "all" && (j.okres || "VÚC") !== state.okresFilter) return false;
    return true;
  });
}

function populateRegionFilters() {
  const kraje = [...new Set(state.jurisdictions.map((j) => j.kraj).filter(Boolean))].sort((a, b) =>
    a.localeCompare(b, "sk"),
  );
  const okresy = [
    ...new Set(state.jurisdictions.map((j) => j.okres).filter(Boolean)),
  ].sort((a, b) => a.localeCompare(b, "sk"));

  const krajSel = $("krajFilter");
  krajSel.innerHTML = `<option value="all">Všetky kraje</option>${kraje
    .map((k) => `<option value="${escapeHtml(k)}">${escapeHtml(k)}</option>`)
    .join("")}`;

  const okresSel = $("okresFilter");
  okresSel.innerHTML = `<option value="all">Všetky okresy</option>${okresy
    .map((o) => `<option value="${escapeHtml(o)}">Okres ${escapeHtml(o)}</option>`)
    .join("")}`;
}

function renderJurisdictionControls() {
  const filtered = getFilteredJurisdictions();
  const sel = $("jurisdictionSelect");
  sel.innerHTML = filtered
    .map((j) => {
      const suffix = j.has_data ? "" : " (pripravujeme)";
      return `<option value="${escapeHtml(j.slug)}" ${
        j.slug === state.currentSlug ? "selected" : ""
      }>${escapeHtml(j.name)}${suffix}</option>`;
    })
    .join("");

  const pills = $("jurisdictionPills");
  pills.innerHTML = filtered
    .map((j) => {
      const active = j.slug === state.currentSlug ? "active" : "";
      const planned = j.has_data ? "" : "planned";
      const tag = j.has_data ? levelBadge(j.level) : "Čoskoro";
      return `<button type="button" class="jpill ${active} ${planned}" data-slug="${escapeHtml(
        j.slug,
      )}">${escapeHtml(j.name)} <span class="badge">${escapeHtml(tag)}</span></button>`;
    })
    .join("");

  pills.querySelectorAll(".jpill").forEach((btn) => {
    btn.addEventListener("click", () => {
      selectJurisdiction(btn.dataset.slug);
    });
  });
}

function getCurrentJurisdiction() {
  return state.jurisdictions.find((j) => j.slug === state.currentSlug) || null;
}

async function selectJurisdiction(slug) {
  state.currentSlug = slug;
  state.groupKey = "all";
  setParam("city", slug);
  renderJurisdictionControls();

  const j = getCurrentJurisdiction();
  if (!j) return;

  $("brandKicker").textContent = [
    levelBadge(j.level),
    j.okres ? `Okres ${j.okres}` : null,
    j.kraj,
  ]
    .filter(Boolean)
    .join(" · ");
  $("pageTitle").textContent = `${j.name} — Dochádzka`;
  $("pageTagline").textContent = j.body_name;
  $("sourcePillWrap").innerHTML = `<a class="source-pill" href="${escapeHtml(
    j.official_portal_url,
  )}" target="_blank" rel="noopener">Oficiálny portál ↗</a>`;

  $("groupSelectLabel").textContent = j.group_label || "Klub / Obvod";
  $("tableGroupHeader").textContent = j.group_label || "Klub / Obvod";
  $("groupPanelTitle").textContent = `${j.group_label || "Kluby / Obvody"}`;

  if (!j.has_data) {
    $("dashboardContent").style.display = "none";
    $("selectedGroupBanner").style.display = "none";
    $("plannedNotice").style.display = "block";
    $("plannedNotice").innerHTML = `
      <strong>${escapeHtml(j.name)} (${escapeHtml(j.body_name)})</strong> ešte nemá napojený zberač dát.<br />
      Pre pridanie stačí implementovať <code>src/municipal_tracker/scrapers/${escapeHtml(
        j.slug,
      )}.py</code> s jednotným výstupným formátom.
      <div style="margin-top:10px"><a href="${escapeHtml(
        j.official_portal_url,
      )}" target="_blank" rel="noopener">Pozrieť oficiálny portál samosprávy ↗</a></div>
    `;
    $("kpis").innerHTML = "";
    $("meta").textContent = "Dáta pre túto samosprávu ešte nie sú zozbierané.";
    ["termSelect", "windowSelect", "absenceSelect", "groupSelect"].forEach((id) => {
      $(id).disabled = true;
    });
    return;
  }

  $("plannedNotice").style.display = "none";
  $("dashboardContent").style.display = "block";

  state.manifest = await fetchJson(`${DATA_ROOT}/${j.slug}/manifest.json`);
  const terms = state.manifest.terms || [];
  const urlTerm = getParam("term");
  state.termId = terms.includes(urlTerm) ? urlTerm : state.manifest.default_term_id || terms[0];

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
  $("windowSelect").disabled = false;
  $("absenceSelect").disabled = false;
  $("groupSelect").disabled = false;

  await loadTermData();
}

async function loadTermData() {
  const slug = state.currentSlug;
  const termId = state.termId;
  state.votesVisibleLimit = 20;
  const [overview, sessionsPayload, votesBundle] = await Promise.all([
    fetchJson(
      `${DATA_ROOT}/${slug}/terms/${termId}/overview_${state.windowKey}_${state.absenceMode}.json`,
    ),
    fetchJson(`${DATA_ROOT}/${slug}/terms/${termId}/sessions.json`),
    fetchJson(`${DATA_ROOT}/${slug}/terms/${termId}/votes.json`).catch(() => ({
      total_votes: 0,
      contested_votes_count: 0,
      votes: [],
    })),
  ]);

  state.overview = overview;
  state.sessions = sessionsPayload.sessions || [];
  state.votesBundle = votesBundle;
  populateGroupSelect(overview.groups || []);
  renderDashboard();
}

function populateGroupSelect(groups) {
  const sel = $("groupSelect");
  const current = state.groupKey;
  sel.innerHTML = `<option value="all">Všetky</option>${groups
    .map(
      (g) =>
        `<option value="${escapeHtml(g.group_key)}" ${
          g.group_key === current ? "selected" : ""
        }>${escapeHtml(g.group)} (${g.councilors_count})</option>`,
    )
    .join("")}`;
}

function getFilteredCouncilors() {
  const all = state.overview?.councilors || [];
  const q = normalizeText(state.search);
  return all.filter((c) => {
    if (state.groupKey !== "all" && c.group_key !== state.groupKey) return false;
    if (q && !normalizeText(c.councilor_name).includes(q) && !normalizeText(c.group).includes(q)) {
      return false;
    }
    return true;
  });
}

function renderDashboard() {
  const ov = state.overview;
  if (!ov) return;

  const councilors = getFilteredCouncilors();
  renderKpis(ov, councilors);
  renderSelectedGroupBanner();
  renderRankings(councilors);
  renderAllTable(councilors);
  renderGroupBars(ov.groups || []);
  renderTrendChart(ov.session_trends || []);
  renderVotesExplorer();
  renderSessions(state.sessions);
  renderComparisonTable();
}

function renderTrendChart(trends) {
  const el = $("trendChart");
  if (!trends.length) {
    el.innerHTML = `<div class="meta">Žiadne zasadnutia v zvolenom období.</div>`;
    return;
  }

  $("trendHint").textContent = `${trends.length} zasadnutí chronologicky (${
    state.absenceMode === "abs0n" ? "režim 0 + N" : "režim iba 0"
  })`;

  const width = Math.max(560, trends.length * 36 + 64);
  const height = 210;
  const padLeft = 42;
  const padRight = 16;
  const padTop = 18;
  const padBottom = 44;
  const plotW = width - padLeft - padRight;
  const plotH = height - padTop - padBottom;
  const step = plotW / Math.max(1, trends.length);
  const barW = Math.max(10, Math.min(28, step * 0.68));

  const gridLines = [0, 0.25, 0.5, 0.75, 1]
    .map((pct) => {
      const y = padTop + plotH * (1 - pct);
      return `
        <line x1="${padLeft}" y1="${y.toFixed(1)}" x2="${width - padRight}" y2="${y.toFixed(
          1,
        )}" stroke="#e6e0d5" stroke-dasharray="${pct === 0 ? "none" : "3,3"}" />
        <text x="${padLeft - 6}" y="${(y + 4).toFixed(
          1,
        )}" text-anchor="end" font-size="11" fill="#6b7d8f">${Math.round(pct * 100)}%</text>
      `;
    })
    .join("");

  const bars = trends
    .map((t, i) => {
      const rate = Math.max(0, Math.min(1, Number(t.participation_rate) || 0));
      const bh = plotH * rate;
      const x = padLeft + i * step + (step - barW) / 2;
      const y = padTop + plotH - bh;
      const color = rate >= 0.75 ? "#1e3a5f" : rate >= 0.55 ? "#b45309" : "#b71c1c";
      const label = t.session_date ? t.session_date.slice(2, 10) : `#${i + 1}`;
      const showLabel = trends.length <= 18 || i % Math.ceil(trends.length / 15) === 0;
      const tip = `${formatSkDate(t.session_date)} — ${t.title}: ${formatPct(rate)} (${
        t.votes_count
      } hlasovaní)`;
      return `
        <g>
          <rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(
            1,
          )}" height="${Math.max(2, bh).toFixed(1)}" rx="2" fill="${color}">
            <title>${escapeHtml(tip)}</title>
          </rect>
          ${
            showLabel
              ? `<text x="${(x + barW / 2).toFixed(1)}" y="${
                  height - 14
                }" text-anchor="middle" font-size="10" fill="#6b7d8f">${escapeHtml(label)}</text>`
              : ""
          }
        </g>
      `;
    })
    .join("");

  el.innerHTML = `
    <div class="svg-scroll">
      <svg viewBox="0 0 ${width} ${height}" width="${width}" height="${height}" role="img" aria-label="Vývoj dochádzky po zasadnutiach">
        ${gridLines}
        ${bars}
      </svg>
    </div>
  `;
}

function getFilteredExplorerVotes() {
  const all = state.votesBundle?.votes || [];
  const q = normalizeText(state.topicSearch);

  let filtered = all.filter((v) => {
    if (q) {
      const hay = normalizeText(
        `${v.agenda_item || ""} ${v.vote_title || ""} ${v.session_title || ""}`,
      );
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  if (state.votesSortMode === "controversial") {
    if (!q) {
      const contested = filtered.filter((v) => (v.controversy_score || 0) > 0);
      if (contested.length) filtered = contested;
    }
    filtered = [...filtered].sort(
      (a, b) =>
        (b.controversy_score || 0) - (a.controversy_score || 0) ||
        (b.against_count || 0) - (a.against_count || 0) ||
        String(b.session_date || "").localeCompare(String(a.session_date || "")),
    );
  } else if (state.votesSortMode === "against") {
    filtered = [...filtered].sort(
      (a, b) =>
        (b.against_count || 0) - (a.against_count || 0) ||
        (b.abstain_count || 0) - (a.abstain_count || 0) ||
        String(b.session_date || "").localeCompare(String(a.session_date || "")),
    );
  } else {
    filtered = [...filtered].sort(
      (a, b) =>
        String(b.session_date || "").localeCompare(String(a.session_date || "")) ||
        (b.vote_number || 0) - (a.vote_number || 0),
    );
  }

  return filtered;
}

function renderVotesExplorer() {
  const chips = $("topicChips");
  chips.innerHTML = QUICK_TOPICS.map(
    (t) =>
      `<button type="button" class="topic-chip ${
        normalizeText(state.topicSearch) === normalizeText(t) ? "active" : ""
      }" data-topic="${escapeHtml(t)}">${escapeHtml(t)}</button>`,
  ).join("");
  chips.querySelectorAll(".topic-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      const t = btn.dataset.topic;
      state.topicSearch = normalizeText(state.topicSearch) === normalizeText(t) ? "" : t;
      $("topicSearchInput").value = state.topicSearch;
      state.votesVisibleLimit = 20;
      renderVotesExplorer();
    });
  });

  const filtered = getFilteredExplorerVotes();
  const totalInTerm = state.votesBundle?.total_votes || 0;
  const contestedInTerm = state.votesBundle?.contested_votes_count || 0;
  $("votesExplorerHint").textContent = `Zobrazených ${Math.min(
    state.votesVisibleLimit,
    filtered.length,
  )} z ${filtered.length} (${contestedInTerm} sporných z ${totalInTerm} hlasovaní v období)`;

  const list = $("votesExplorerList");
  if (!filtered.length) {
    list.innerHTML = `<div class="meta">Žiadne hlasovania nezodpovedajú hľadaniu.</div>`;
    $("votesLoadMoreWrap").style.display = "none";
    return;
  }

  const slice = filtered.slice(0, state.votesVisibleLimit);
  list.innerHTML = slice
    .map((v) => {
      const f = v.for_count || 0;
      const a = v.against_count || 0;
      const ab = v.abstain_count || 0;
      const active = Math.max(1, f + a + ab);
      const pFor = ((f / active) * 100).toFixed(1);
      const pAgainst = ((a / active) * 100).toFixed(1);
      const pAbstain = ((ab / active) * 100).toFixed(1);

      const isGeneric = normalizeText(v.vote_title) === "hlasovanie";
      const headline = v.agenda_item || v.vote_title;
      const subVote =
        v.agenda_item && !isGeneric
          ? `<div class="vote-sub-label">Hlasovanie: <strong>${escapeHtml(v.vote_title)}</strong></div>`
          : "";

      const renderMiniCouncilors = (arr, label, cls) => {
        if (!arr || !arr.length) return "";
        const links = arr
          .slice(0, 8)
          .map(
            (c) =>
              `<a href="${escapeHtml(councilorProfileUrl(c.key))}">${escapeHtml(c.name)}</a>`,
          )
          .join(", ");
        const extra = arr.length > 8 ? ` +${arr.length - 8} ďalších` : "";
        return `<div class="dissent-line"><span class="status-pill ${cls}">${label} (${arr.length})</span> ${links}${extra}</div>`;
      };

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
        <div class="vote-card">
          <div class="vote-card-head">
            <div>
              <a href="${escapeHtml(v.source_url)}" target="_blank" rel="noopener"><strong>${escapeHtml(
                headline,
              )}</strong></a>
              ${subVote}
              <div class="rank-sub">${formatSkDate(v.session_date)} · ${escapeHtml(
                v.session_title,
              )}</div>
            </div>
            <div class="vote-counts-pills">
              <span class="status-pill status-ZA">ZA ${f}</span>
              <span class="status-pill status-PROTI">PROTI ${a}</span>
              <span class="status-pill status-ZDRZAL_SA">ZDRŽAL SA ${ab}</span>
            </div>
          </div>
          <div class="split-bar" title="ZA: ${f}, PROTI: ${a}, ZDRŽAL SA: ${ab}">
            <div class="split-for" style="width:${pFor}%"></div>
            <div class="split-against" style="width:${pAgainst}%"></div>
            <div class="split-abstain" style="width:${pAbstain}%"></div>
          </div>
          ${renderMiniCouncilors(v.against_councilors, "PROTI", "status-PROTI")}
          ${renderMiniCouncilors(v.abstain_councilors, "ZDRŽAL SA", "status-ZDRZAL_SA")}
          <div class="vote-doc-links">${docLinks}</div>
        </div>
      `;
    })
    .join("");

  if (filtered.length > state.votesVisibleLimit) {
    $("votesLoadMoreWrap").style.display = "flex";
    $("votesLoadMoreBtn").textContent = `Zobraziť ďalšie (${
      filtered.length - state.votesVisibleLimit
    } zostáva)`;
  } else {
    $("votesLoadMoreWrap").style.display = "none";
  }
}

function renderComparisonTable() {
  const active = state.jurisdictions.filter((j) => j.has_data && j.summary);
  const tbody = $("comparisonBody");
  tbody.innerHTML = active
    .map((j) => {
      const s = j.summary;
      const isCurrent = j.slug === state.currentSlug;
      return `
        <tr data-slug="${escapeHtml(j.slug)}" class="${isCurrent ? "active-row" : ""}">
          <td><strong>${escapeHtml(j.name)}</strong></td>
          <td>${escapeHtml(levelBadge(j.level))}</td>
          <td>${escapeHtml(j.kraj)}</td>
          <td>${escapeHtml(s.compare_term_id || s.default_term_id)}</td>
          <td class="num"><strong>${formatPct(s.median_participation)}</strong></td>
          <td class="num">${formatPct(s.avg_participation)}</td>
          <td class="num">${formatInt(s.compare_sessions)}</td>
          <td class="num">${formatInt(s.compare_votes)}</td>
        </tr>
      `;
    })
    .join("");

  tbody.querySelectorAll("tr").forEach((tr) => {
    tr.addEventListener("click", () => {
      selectJurisdiction(tr.dataset.slug);
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
  });
}

function renderKpis(ov, councilors) {
  const rates = councilors
    .map((c) => c.participation_rate)
    .filter((v) => typeof v === "number")
    .sort((a, b) => a - b);
  const median = percentile(rates, 0.5);
  const avg = rates.length ? rates.reduce((a, b) => a + b, 0) / rates.length : null;
  const best = rates.length ? rates[rates.length - 1] : null;
  const worst = rates.length ? rates[0] : null;

  const items = [
    { label: "Hlasovania", value: formatInt(ov.total_votes_in_window) },
    { label: "Zasadnutia", value: formatInt(ov.sessions_in_window) },
    { label: "Medián účasti", value: formatPct(median) },
    { label: "Najlepšia účasť", value: formatPct(best) },
    { label: "Najhoršia účasť", value: formatPct(worst) },
  ];

  $("kpis").innerHTML = items
    .map(
      (it) =>
        `<div class="kpi"><div class="kpi-label">${escapeHtml(
          it.label,
        )}</div><div class="kpi-value">${escapeHtml(it.value)}</div></div>`,
    )
    .join("");

  const win = ov.window || {};
  const rangeStr =
    win.from_date && win.to_date
      ? `${formatSkDate(win.from_date)} – ${formatSkDate(win.to_date)}`
      : "—";
  const avgStr = avg !== null ? ` · Priemer: ${formatPct(avg)}` : "";
  $("meta").textContent = `Obdobie dát: ${rangeStr} · Poslancov vo výbere: ${councilors.length}${avgStr}`;
}

function renderSelectedGroupBanner() {
  const banner = $("selectedGroupBanner");
  if (state.groupKey === "all") {
    banner.style.display = "none";
    return;
  }
  const grp = (state.overview?.groups || []).find((g) => g.group_key === state.groupKey);
  banner.style.display = "flex";
  banner.innerHTML = `
    <span>Filtrované podľa: <strong>${escapeHtml(grp?.group || state.groupKey)}</strong></span>
    <button type="button" id="clearGroupBtn">Zrušiť filter</button>
  `;
  $("clearGroupBtn").addEventListener("click", () => {
    state.groupKey = "all";
    $("groupSelect").value = "all";
    renderDashboard();
  });
}

function councilorProfileUrl(councilorKey) {
  const params = new URLSearchParams({
    city: state.currentSlug,
    id: councilorKey,
    term: state.termId,
    window: state.windowKey,
    absence: state.absenceMode,
  });
  return `councilor/?${params.toString()}`;
}

function renderRankList(containerId, rows, isBottom) {
  const el = $(containerId);
  if (!rows.length) {
    el.innerHTML = `<div class="meta">Žiadni poslanci nezodpovedajú filtru.</div>`;
    return;
  }
  el.innerHTML = rows
    .map(
      (c, idx) => `
      <a class="rank-row" href="${escapeHtml(councilorProfileUrl(c.councilor_key))}">
        <div class="rank-num">${idx + 1}.</div>
        <div style="min-width:0">
          <div class="rank-name">${escapeHtml(c.councilor_name)}</div>
          <div class="rank-sub">${escapeHtml(c.group)}</div>
        </div>
        <div class="rank-metric">
          <div class="rank-pct ${isBottom ? "low" : ""}">${formatPct(c.participation_rate)}</div>
          <div class="rank-abs">${formatInt(c.absences)} abs. / ${formatInt(c.total_votes)}</div>
        </div>
      </a>
    `,
    )
    .join("");
}

function renderRankings(councilors) {
  const top = [...councilors]
    .sort(
      (a, b) =>
        b.participation_rate - a.participation_rate ||
        a.councilor_name.localeCompare(b.councilor_name, "sk"),
    )
    .slice(0, 10);

  const bottom = [...councilors]
    .sort(
      (a, b) =>
        a.participation_rate - b.participation_rate ||
        b.absences - a.absences ||
        a.councilor_name.localeCompare(b.councilor_name, "sk"),
    )
    .slice(0, 10);

  renderRankList("topList", top, false);
  renderRankList("bottomList", bottom, true);
}

function renderAllTable(councilors) {
  $("allCountHint").textContent = `${councilors.length} poslancov (kliknutím otvoríte profil a všetky hlasovania)`;
  const tbody = $("allCouncilorsBody");
  tbody.innerHTML = councilors
    .map(
      (c) => `
      <tr data-href="${escapeHtml(councilorProfileUrl(c.councilor_key))}">
        <td><a class="table-name-link" href="${escapeHtml(
          councilorProfileUrl(c.councilor_key),
        )}"><strong>${escapeHtml(c.councilor_name)}</strong></a></td>
        <td>${escapeHtml(c.group)}</td>
        <td class="num"><strong>${formatPct(c.participation_rate)}</strong></td>
        <td class="num">${formatInt(c.total_votes)}</td>
        <td class="num">${formatInt(c.votes_for)}</td>
        <td class="num">${formatInt(c.votes_against)}</td>
        <td class="num">${formatInt(c.votes_abstain)}</td>
        <td class="num">${formatInt(c.votes_not_voting)}</td>
        <td class="num">${formatInt(c.votes_absent)}</td>
      </tr>
    `,
    )
    .join("");

  tbody.querySelectorAll("tr").forEach((tr) => {
    tr.addEventListener("click", (e) => {
      if (e.target.closest("a")) return;
      window.location.href = tr.dataset.href;
    });
  });
}

function renderGroupBars(groups) {
  const el = $("groupBars");
  if (!groups.length) {
    el.innerHTML = `<div class="meta">Žiadne dáta.</div>`;
    return;
  }
  el.innerHTML = groups
    .map((g) => {
      const pct = Math.max(0, Math.min(100, (g.participation_rate || 0) * 100));
      const hue = hashHue(g.group_key);
      const active = state.groupKey === g.group_key ? "active" : "";
      return `
        <button type="button" class="club-bar-row ${active}" data-group="${escapeHtml(
          g.group_key,
        )}">
          <div class="club-left">
            <span class="dot" style="--h:${hue}"></span>
            <span class="club-name">${escapeHtml(g.group)} (${g.councilors_count})</span>
          </div>
          <div class="bar-track"><div class="bar-fill" style="width:${pct.toFixed(
            1,
          )}%;--h:${hue}"></div></div>
          <div class="club-pct">${formatPct(g.participation_rate)}</div>
        </button>
      `;
    })
    .join("");

  el.querySelectorAll(".club-bar-row").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.dataset.group;
      state.groupKey = state.groupKey === key ? "all" : key;
      $("groupSelect").value = state.groupKey;
      renderDashboard();
    });
  });
}

function renderSessions(sessions) {
  $("sessionsHint").textContent = `${sessions.length} zasadnutí s hlasovaniami`;
  const el = $("sessionsList");
  if (!sessions.length) {
    el.innerHTML = `<div class="meta">Žiadne zasadnutia s hlasovaniami v tomto období.</div>`;
    return;
  }
  el.innerHTML = sessions
    .slice(0, 25)
    .map((s) => {
      const links = [
        `<a href="${escapeHtml(s.source_url)}" target="_blank" rel="noopener">Hlasovania ↗</a>`,
        s.minutes_url
          ? `<a href="${escapeHtml(s.minutes_url)}" target="_blank" rel="noopener">Zápisnica</a>`
          : "",
        s.resolutions_url
          ? `<a href="${escapeHtml(s.resolutions_url)}" target="_blank" rel="noopener">Uznesenia</a>`
          : "",
        s.video_url
          ? `<a href="${escapeHtml(s.video_url)}" target="_blank" rel="noopener">Video</a>`
          : "",
      ]
        .filter(Boolean)
        .join("");

      return `
        <div class="session-row">
          <div>
            <div class="session-title">${escapeHtml(s.title)}</div>
            <div class="session-meta">${formatSkDate(s.session_date)} · ${formatInt(
              s.votes_count,
            )} hlasovaní</div>
          </div>
          <div class="session-links">${links}</div>
        </div>
      `;
    })
    .join("");
}

async function openCouncilorModal(councilorKey) {
  const dlg = $("councilorDialog");
  $("modalTitle").textContent = "Načítavam…";
  $("modalSub").textContent = "";
  $("modalBody").innerHTML = `<div class="meta">Načítavam detail hlasovaní…</div>`;
  dlg.showModal();

  try {
    const detail = await fetchJson(
      `${DATA_ROOT}/${state.currentSlug}/terms/${state.termId}/councilors/${councilorKey}.json`,
    );
    const ovRow = (state.overview?.councilors || []).find((c) => c.councilor_key === councilorKey);
    $("modalTitle").textContent = detail.councilor_name;
    $("modalSub").textContent = `${detail.group} · Obdobie ${detail.term_id}${
      ovRow ? ` · Účasť: ${formatPct(ovRow.participation_rate)}` : ""
    }`;

    const counts = detail.counts || {};
    const breakdownHtml = ["ZA", "PROTI", "ZDRZAL_SA", "NEHLASOVAL", "NEPRITOMNY"]
      .map(
        (code) => `
        <div class="kpi">
          <div class="kpi-label">${escapeHtml(STATUS_LABELS[code])}</div>
          <div class="kpi-value">${formatInt(counts[code] ?? 0)}</div>
        </div>
      `,
      )
      .join("");

    const votesHtml = (detail.recent_votes || [])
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

    $("modalBody").innerHTML = `
      <div class="breakdown-grid">${breakdownHtml}</div>
      <div class="panel-head" style="margin-top:8px">
        <h2 style="font-size:19px">Posledné hlasovania</h2>
        <div class="hint">Kliknutím otvoríte oficiálny záznam na webe samosprávy</div>
      </div>
      <div class="vote-log">${votesHtml}</div>
    `;
  } catch (err) {
    $("modalBody").innerHTML = `<div class="meta">Nepodarilo sa načítať detail: ${escapeHtml(
      err.message,
    )}</div>`;
  }
}

function wireEvents() {
  $("levelFilter").addEventListener("change", (e) => {
    state.levelFilter = e.target.value;
    renderJurisdictionControls();
  });
  $("krajFilter").addEventListener("change", (e) => {
    state.krajFilter = e.target.value;
    renderJurisdictionControls();
  });
  $("okresFilter").addEventListener("change", (e) => {
    state.okresFilter = e.target.value;
    renderJurisdictionControls();
  });
  $("jurisdictionSelect").addEventListener("change", (e) => {
    selectJurisdiction(e.target.value);
  });

  $("termSelect").addEventListener("change", (e) => {
    state.termId = e.target.value;
    setParam("term", state.termId);
    loadTermData();
  });
  $("windowSelect").addEventListener("change", (e) => {
    state.windowKey = e.target.value;
    loadTermData();
  });
  $("absenceSelect").addEventListener("change", (e) => {
    state.absenceMode = e.target.value;
    loadTermData();
  });
  $("groupSelect").addEventListener("change", (e) => {
    state.groupKey = e.target.value;
    renderDashboard();
  });
  $("searchInput").addEventListener("input", (e) => {
    state.search = e.target.value;
    renderDashboard();
  });

  $("topicSearchInput").addEventListener("input", (e) => {
    state.topicSearch = e.target.value;
    state.votesVisibleLimit = 20;
    renderVotesExplorer();
  });
  $("votesSortMode").addEventListener("change", (e) => {
    state.votesSortMode = e.target.value;
    state.votesVisibleLimit = 20;
    renderVotesExplorer();
  });
  $("votesLoadMoreBtn").addEventListener("click", () => {
    state.votesVisibleLimit += 20;
    renderVotesExplorer();
  });

  $("exportCouncilorsCsv").addEventListener("click", () => {
    const rows = getFilteredCouncilors();
    downloadCsv(
      `${state.currentSlug}_${state.termId}_councilors.csv`,
      [
        "poslanec",
        "klub_obvod",
        "ucast_pct",
        "hlasovania",
        "za",
        "proti",
        "zdrzal_sa",
        "nehlasoval",
        "nepritomny",
      ],
      rows.map((c) => [
        c.councilor_name,
        c.group,
        ((c.participation_rate || 0) * 100).toFixed(2),
        c.total_votes,
        c.votes_for,
        c.votes_against,
        c.votes_abstain,
        c.votes_not_voting,
        c.votes_absent,
      ]),
    );
  });
  $("exportCouncilorsJson").addEventListener("click", () => {
    downloadJson(`${state.currentSlug}_${state.termId}_councilors.json`, {
      jurisdiction: state.currentSlug,
      term_id: state.termId,
      window: state.windowKey,
      absence_mode: state.absenceMode,
      councilors: getFilteredCouncilors(),
    });
  });

  $("exportVotesCsv").addEventListener("click", () => {
    const rows = getFilteredExplorerVotes();
    downloadCsv(
      `${state.currentSlug}_${state.termId}_votes.csv`,
      [
        "datum",
        "zasadnutie",
        "bod_programu",
        "hlasovanie",
        "za",
        "proti",
        "zdrzal_sa",
        "nehlasoval",
        "nepritomny",
        "kontroverznost",
        "zdroj_url",
      ],
      rows.map((v) => [
        v.session_date,
        v.session_title,
        v.agenda_item || "",
        v.vote_title,
        v.for_count,
        v.against_count,
        v.abstain_count,
        v.not_voting_count,
        v.absent_count,
        v.controversy_score,
        v.source_url,
      ]),
    );
  });
  $("exportVotesJson").addEventListener("click", () => {
    downloadJson(`${state.currentSlug}_${state.termId}_votes.json`, {
      jurisdiction: state.currentSlug,
      term_id: state.termId,
      votes: getFilteredExplorerVotes(),
    });
  });

  $("modalClose").addEventListener("click", () => $("councilorDialog").close());
  $("councilorDialog").addEventListener("click", (e) => {
    if (e.target === $("councilorDialog")) $("councilorDialog").close();
  });
}

async function init() {
  wireEvents();
  try {
    const index = await fetchJson(`${DATA_ROOT}/jurisdictions.json`);
    state.jurisdictions = index.jurisdictions || [];
    populateRegionFilters();

    const requested = getParam("city");
    const valid = state.jurisdictions.some((j) => j.slug === requested);
    const initialSlug = valid ? requested : index.default_jurisdiction || "trnava";
    await selectJurisdiction(initialSlug);
  } catch (err) {
    $("meta").textContent = `Chyba pri načítaní dát: ${err.message}. Spustite najprv build_site_data.py.`;
  }
}

init();
