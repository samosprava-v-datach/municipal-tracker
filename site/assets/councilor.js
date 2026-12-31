import {
  $,
  STATUS_LABELS,
  STATUS_TEXT,
  barRow,
  downloadCsv,
  downloadJson,
  escapeHtml,
  fetchJson,
  fillTermSelect,
  formatInt,
  formatPct,
  formatSkDate,
  formatTerm,
  formatUpdated,
  getParam,
  groupName,
  joinCouncilorVotes,
  median,
  normalizeText,
  outOf,
  placeName,
  plural,
  pluralForm,
  setParam,
  showError,
  showMoreLabel,
  voteDocLinks,
  voteHeading,
  votesInWindow,
  wholePct,
  wireReportLink,
  wireTabs,
} from "./common.js";

const DATA_ROOT = "../assets/data";
const PAGE_SIZE = 20;
const STATUSES = Object.keys(STATUS_TEXT);

const state = {
  city: getParam("city") || "trnava",
  councilorKey: getParam("id") || "",
  termId: getParam("term") || "",
  windowKey: getParam("window") === "180d" ? "180d" : "full",
  absenceMode: getParam("absence") === "abs0" ? "abs0" : "abs0n",
  status: "all",
  session: "all",
  search: "",
  shown: PAGE_SIZE,
  manifest: null,
  detail: null,
  votes: [],
  overview: null,
};

let loadSeq = 0;
let selectTab;

const sessionKey = (v) => v.session_id || `${v.session_date}-${v.session_title}`;

const windowVotes = () => votesInWindow(state.votes, state.overview.window);

function computeStats(votes) {
  const counts = Object.fromEntries(STATUSES.map((s) => [s, 0]));
  for (const v of votes) counts[v.status] += 1;
  const absences = counts.NEPRITOMNY + (state.absenceMode === "abs0n" ? counts.NEHLASOVAL : 0);
  const total = votes.length;
  return { total, absences, counts, rate: total ? (total - absences) / total : null };
}

function renderHead() {
  const d = state.detail;
  const place = placeName(state.manifest.jurisdiction);
  document.title = `${d.councilor_name}, ${place} | Hlasovania v mestách a krajoch`;
  $("councilorName").textContent = d.councilor_name;
  $("councilorSub").textContent = [place, groupName(d.group)].filter(Boolean).join(", ");
  $("updatedNote").textContent = `Údaje sme aktualizovali ${formatUpdated(
    state.manifest.last_updated_utc,
  )}.`;
}

function renderBackLink() {
  const params = new URLSearchParams({ city: state.city, term: state.termId });
  if (state.windowKey !== "full") params.set("window", state.windowKey);
  if (state.absenceMode !== "abs0n") params.set("absence", state.absenceMode);
  $("backLink").href = `../?${params.toString()}`;
}

function renderOverview(votes) {
  const st = computeStats(votes);
  $("overview").hidden = !st.total;
  if (!st.total) {
    $("rangeNote").textContent =
      "Z posledných 180 dní obdobia nemáme žiadne hlasovanie tohto poslanca.";
    return;
  }
  $("headline").textContent = `Účasť na ${wholePct(st.rate)} zo 100 hlasovaní`;
  const typical = median(state.overview.councilors.map((c) => c.participation_rate));
  $("bigBar").innerHTML = `<span class="bar-track"><span class="bar-fill" style="width:${(
    st.rate * 100
  ).toFixed(1)}%"></span></span>${
    typical === null
      ? ""
      : `<span class="median-mark" style="left:${(typical * 100).toFixed(1)}%"></span>`
  }`;
  $("medianNote").textContent =
    typical === null
      ? ""
      : `Zvislá čiarka je typický poslanec tohto zastupiteľstva (${formatPct(typical)}).`;

  $("splitBar").innerHTML = STATUSES.map(
    (s) => `<i class="vote-${s}" style="flex:${st.counts[s]}"></i>`,
  ).join("");
  $("statusCounts").innerHTML = STATUSES.map(
    (s) =>
      `<button type="button" class="status-count vote-${s}" data-status="${s}" aria-pressed="${
        state.status === s
      }">${STATUS_TEXT[s]} <strong>${formatInt(
        st.counts[s],
      )}</strong></button>`,
  ).join("");

  const dates = votes.map((v) => v.session_date).filter(Boolean).sort();
  const range =
    dates[0] === dates.at(-1)
      ? formatSkDate(dates[0])
      : `${formatSkDate(dates[0])} až ${formatSkDate(dates.at(-1))}`;
  $("rangeNote").textContent = `Vynechané hlasovania: ${formatInt(st.absences)} ${outOf(st.total)} (${range})`;
}

function renderSessions(votes) {
  const sessions = new Map();
  for (const v of votes) {
    const key = sessionKey(v);
    if (!sessions.has(key)) sessions.set(key, []);
    sessions.get(key).push(v);
  }
  const rows = [...sessions].sort(([, a], [, b]) =>
    String(b[0].session_date || "").localeCompare(String(a[0].session_date || "")),
  );
  $("sessionFilter").innerHTML = `<option value="all">Všetky</option>${rows
    .map(
      ([key, [first]]) =>
        `<option value="${escapeHtml(key)}">${formatSkDate(first.session_date)}, ${escapeHtml(
          first.session_title,
        )}</option>`,
    )
    .join("")}`;
  if (!sessions.has(state.session)) state.session = "all";
  $("sessionFilter").value = state.session;

  $("sessionList").innerHTML = rows
    .map(([key, list]) => {
      const st = computeStats(list);
      return `<li><button type="button" class="bar-row" data-session="${escapeHtml(key)}">${barRow({
        name: `${formatSkDate(list[0].session_date)}, ${list[0].session_title}`,
        note: st.absences
          ? `Vynechané hlasovania: ${formatInt(st.absences)} ${outOf(st.total)}`
          : "Účasť na všetkých hlasovaniach",
        rate: st.rate,
      })}</button></li>`;
    })
    .join("");
}

function renderAlignment() {
  const align = state.detail.alignment;
  const enough = Boolean(align?.compared_councilors);
  $("alignment").hidden = !enough;
  $("alignmentNote").textContent = enough
    ? `Porovnali sme ${plural(
        align.contested_votes_total,
        "hlasovanie",
        "hlasovania",
        "hlasovaní",
      )} z celého obdobia, pri ${pluralForm(
        align.contested_votes_total,
        "ktorom",
        "ktorých",
        "ktorých",
      )} sa poslanci nezhodli. Pri každom mene je, v koľkých percentách prípadov hlasovali rovnako.`
    : align?.contested_votes_total
      ? "Keď sa poslanci nezhodli, hlasoval tento poslanec príliš málo alebo vôbec. Preto ho s ostatnými neporovnávame."
      : "Z tohto obdobia nemáme hlasovania, pri ktorých by sa poslanci nezhodli.";
  if (!enough) return;

  const list = (peers, how) =>
    peers
      .map((p) => {
        const params = new URLSearchParams({
          city: state.city,
          id: p.councilor_key,
          term: state.termId,
          window: state.windowKey,
          absence: state.absenceMode,
        });
        return `<li><a class="bar-row" href="?${escapeHtml(params.toString())}">${barRow({
          name: p.councilor_name,
          note: `${groupName(p.group) ? `${groupName(p.group)}, ` : ""}rovnako ${formatInt(
            p.same_votes,
          )} ${outOf(p.shared_votes)}`,
          rate: p.agreement_rate,
        })}</a></li>`;
      })
      .join("") || `<li class="note">Medzi porovnanými poslancami nikto nehlasoval ${how}.</li>`;
  $("alliesList").innerHTML = list(align.allies, "rovnako");
  $("opponentsList").innerHTML = list(align.opponents, "inak");
}

function filteredVotes() {
  const q = normalizeText(state.search);
  return windowVotes().filter(
    (v) =>
      (state.status === "all" || v.status === state.status) &&
      (state.session === "all" || sessionKey(v) === state.session) &&
      (!q ||
        normalizeText(`${v.agenda_item || ""} ${v.vote_title} ${v.session_title}`).includes(q)),
  );
}

function renderVotes() {
  const votes = filteredVotes();
  const filtered = state.status !== "all" || state.session !== "all" || state.search;
  $("votesCount").textContent =
    votes.length || !filtered
      ? plural(votes.length, "hlasovanie", "hlasovania", "hlasovaní")
      : "Nič sme nenašli. Skúste zrušiť filtre.";
  $("clearFilters").hidden = !filtered;
  $("statusFilter").value = state.status;
  for (const btn of $("statusCounts").children) {
    btn.setAttribute("aria-pressed", String(btn.dataset.status === state.status));
  }
  $("voteLog").innerHTML = votes
    .slice(0, state.shown)
    .map((v) => {
      const { heading, context } = voteHeading(v);
      return `<li class="vote-row">
        <span class="status vote-${v.status}">${STATUS_TEXT[v.status]}</span>
        <div>
          <h3>${escapeHtml(heading)}</h3>
          ${context ? `<p>${escapeHtml(context)}</p>` : ""}
          <p class="note">${formatSkDate(v.session_date)}, ${escapeHtml(v.session_title)}</p>
          <p class="doc-links">${voteDocLinks(v)}</p>
        </div>
      </li>`;
    })
    .join("");
  const left = votes.length - state.shown;
  $("loadMore").hidden = left <= 0;
  $("loadMore").textContent = showMoreLabel(left);
}

function filterVotes(changes) {
  Object.assign(state, changes, { shown: PAGE_SIZE });
  renderVotes();
}

/** The overview that the list of councilors shows with the same settings. */
function fetchOverview() {
  const { city, termId, windowKey, absenceMode } = state;
  return fetchJson(
    `${DATA_ROOT}/${city}/terms/${termId}/overview_${windowKey}_${absenceMode}.json`,
  );
}

function renderAll() {
  const votes = windowVotes();
  renderBackLink();
  renderOverview(votes);
  renderSessions(votes);
  renderVotes();
}

async function loadTerm() {
  const seq = ++loadSeq;
  const root = `${DATA_ROOT}/${state.city}/terms/${state.termId}`;
  renderBackLink();
  try {
    const [detail, bundle, overview] = await Promise.all([
      fetchJson(`${root}/councilors/${encodeURIComponent(state.councilorKey)}.json`),
      fetchJson(`${root}/votes.json`),
      fetchOverview(),
    ]);
    if (seq !== loadSeq) return;
    state.detail = detail;
    state.votes = joinCouncilorVotes(bundle.votes, detail.vote_statuses);
    state.overview = overview;
    state.session = "all";
    state.shown = PAGE_SIZE;
    $("pageError").hidden = true;
    $("profileContent").hidden = false;
    renderHead();
    renderAlignment();
    renderAll();
  } catch {
    if (seq !== loadSeq) return;
    if (!state.detail) $("councilorName").textContent = "Profil poslanca";
    $("overview").hidden = true;
    $("profileContent").hidden = true;
    $("rangeNote").textContent = "";
    showError(
      `Záznamy tohto poslanca z obdobia ${formatTerm(state.termId)} sa nepodarilo načítať. ` +
        "Možno vtedy poslancom nebol. Skúste iné volebné obdobie.",
    );
  }
}

async function changeCounting() {
  setParam("window", state.windowKey === "full" ? null : state.windowKey);
  setParam("absence", state.absenceMode === "abs0n" ? null : state.absenceMode);
  state.shown = PAGE_SIZE;
  const seq = ++loadSeq;
  try {
    const overview = await fetchOverview();
    if (seq !== loadSeq) return;
    state.overview = overview;
    $("pageError").hidden = true;
    renderAll();
  } catch {
    if (seq !== loadSeq) return;
    showError("Údaje sa nepodarilo načítať. Skontrolujte pripojenie a obnovte stránku.");
  }
}

function wireEvents() {
  $("statusFilter").innerHTML = `<option value="all">Všetky odpovede</option>${STATUSES.map(
    (s) => `<option value="${s}">${STATUS_TEXT[s]}</option>`,
  ).join("")}`;
  $("absenceCheck").checked = state.absenceMode === "abs0n";
  $("windowCheck").checked = state.windowKey === "180d";

  $("termSelect").addEventListener("change", (e) => {
    state.termId = e.target.value;
    setParam("term", state.termId);
    loadTerm();
  });
  $("absenceCheck").addEventListener("change", (e) => {
    state.absenceMode = e.target.checked ? "abs0n" : "abs0";
    changeCounting();
  });
  $("windowCheck").addEventListener("change", (e) => {
    state.windowKey = e.target.checked ? "180d" : "full";
    changeCounting();
  });

  $("statusCounts").addEventListener("click", (e) => {
    const status = e.target.closest("[data-status]")?.dataset.status;
    if (!status) return;
    filterVotes({ status: state.status === status ? "all" : status });
    selectTab("hlasovania");
  });
  $("sessionList").addEventListener("click", (e) => {
    const session = e.target.closest("[data-session]")?.dataset.session;
    if (!session) return;
    $("sessionFilter").value = session;
    $("voteSearchInput").value = "";
    filterVotes({ session, status: "all", search: "" });
    selectTab("hlasovania");
    $("tab-hlasovania").focus();
  });
  $("voteSearchInput").addEventListener("input", (e) =>
    filterVotes({ search: e.target.value.trim() }),
  );
  $("statusFilter").addEventListener("change", (e) => filterVotes({ status: e.target.value }));
  $("sessionFilter").addEventListener("change", (e) => filterVotes({ session: e.target.value }));
  $("clearFilters").addEventListener("click", () => {
    $("voteSearchInput").value = "";
    $("sessionFilter").value = "all";
    filterVotes({ status: "all", session: "all", search: "" });
    $("voteSearchInput").focus();
  });
  $("loadMore").addEventListener("click", () => {
    state.shown += PAGE_SIZE;
    renderVotes();
  });

  $("exportProfileCsv").addEventListener("click", () =>
    downloadCsv(
      `${state.city}_${state.termId}_${state.councilorKey}_votes.csv`,
      ["datum", "zasadnutie", "bod_programu", "hlasovanie", "stav", "zdroj_url", "material_url"],
      filteredVotes().map((v) => [
        v.session_date,
        v.session_title,
        v.agenda_item || "",
        v.vote_title,
        STATUS_LABELS[v.status],
        v.source_url,
        v.material_url || "",
      ]),
    ),
  );
  $("exportProfileJson").addEventListener("click", () =>
    downloadJson(`${state.city}_${state.termId}_${state.councilorKey}_votes.json`, {
      jurisdiction: state.city,
      term_id: state.termId,
      councilor_name: state.detail.councilor_name,
      group: state.detail.group,
      votes: filteredVotes(),
    }),
  );
}

async function init() {
  wireEvents();
  selectTab = wireTabs();
  selectTab(getParam("tab"));
  if (!state.councilorKey) {
    $("councilorName").textContent = "Profil poslanca";
    showError("Z odkazu nevieme, o ktorého poslanca ide. Vyberte si ho v zozname.");
    return;
  }
  try {
    state.manifest = await fetchJson(`${DATA_ROOT}/${state.city}/manifest.json`);
  } catch {
    $("councilorName").textContent = "Profil poslanca";
    showError("Údaje sa nepodarilo načítať. Skúste poslanca znova otvoriť zo zoznamu.");
    return;
  }
  const { terms, default_term_id: defaultTerm } = state.manifest;
  if (!terms.includes(state.termId)) state.termId = defaultTerm;
  fillTermSelect(terms, state.termId);
  await loadTerm();
}

wireReportLink();
init();
