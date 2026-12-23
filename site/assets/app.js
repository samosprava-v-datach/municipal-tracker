import {
  $,
  STATUS_LABELS,
  escapeHtml,
  fetchJson,
  formatInt,
  formatPct,
  formatSkDate,
  getParam,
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
};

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
  const [overview, sessionsPayload] = await Promise.all([
    fetchJson(
      `${DATA_ROOT}/${slug}/terms/${termId}/overview_${state.windowKey}_${state.absenceMode}.json`,
    ),
    fetchJson(`${DATA_ROOT}/${slug}/terms/${termId}/sessions.json`),
  ]);

  state.overview = overview;
  state.sessions = sessionsPayload.sessions || [];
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
  renderSessions(state.sessions);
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
