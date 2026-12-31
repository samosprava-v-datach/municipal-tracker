import {
  $,
  BANDS,
  bandOf,
  barRow,
  docLinks,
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
  median,
  normalizeText,
  placeName,
  plural,
  pluralForm,
  setParam,
  showError,
  showMoreLabel,
  voteDocLinks,
  voteHeading,
  wholePct,
  wireReportLink,
  wireTabs,
} from "./common.js";

const DATA_ROOT = "assets/data";
const COUNCILORS_SHOWN = 15;
const VOTES_PAGE = 10;
const SESSIONS_PAGE = 10;
// Same threshold as MIN_COMPARE_SESSIONS in site_data.py: fewer sessions say little about attendance.
const MIN_SESSIONS = 5;
// A place this far behind the most recently updated one could not be downloaded since.
const STALE_MS = 7 * 86400 * 1000;
const TOPICS = ["rozpočet", "parkovanie", "doprava", "plat", "dotácie", "nájom", "škola"];

const state = {
  jurisdictions: [],
  commonTermId: null,
  place: null,
  terms: [],
  termId: null,
  windowKey: getParam("window") === "180d" ? "180d" : "full",
  absenceMode: getParam("absence") === "abs0" ? "abs0" : "abs0n",
  overview: null,
  sessions: [],
  votes: null,
  topics: [],
  tab: null,
  search: "",
  sort: "best",
  group: "all",
  band: null,
  showAll: false,
  pinnedSeat: null,
  topic: "",
  votesSort: "divided",
  votesShown: VOTES_PAGE,
  sessionsShown: SESSIONS_PAGE,
};

let loadSeq = 0;
let selectTab;

/* ---------- Cities and regions ---------- */

function isStale(j) {
  const updated = (x) => Date.parse(x.summary.last_updated_utc);
  const newest = Math.max(...state.jurisdictions.filter((x) => x.has_data).map(updated));
  return newest - updated(j) >= STALE_MS;
}

function placeRow(j) {
  if (!j.has_data) {
    return `<li><span class="bar-row bar-row-empty"><span class="bar-name">${escapeHtml(
      placeName(j),
    )}</span><span class="bar-note">Údaje pripravujeme</span></span></li>`;
  }
  const params = new URLSearchParams({ city: j.slug, term: j.summary.compare_term_id });
  const current = j.slug === state.place?.slug;
  return `<li><a class="bar-row" href="?${escapeHtml(params.toString())}" ${
    current ? 'aria-current="true"' : ""
  }>${barRow({
    name: placeName(j),
    note: isStale(j) ? `Údaje z ${formatUpdated(j.summary.last_updated_utc)}` : "",
    rate: j.summary.common_median_participation,
  })}</a></li>`;
}

function placesNote() {
  const newer = state.jurisdictions.some(
    (j) => j.has_data && j.summary.compare_term_id !== state.commonTermId,
  );
  return `V zozname je účasť typického poslanca v období ${formatTerm(state.commonTermId)}.${
    newer
      ? " Obdobie je pre všetkých rovnaké, aby sa dali porovnať. Stránka mesta alebo kraja už môže ukazovať novšie."
      : ""
  }`;
}

function renderHome() {
  const byName = [...state.jurisdictions].sort((a, b) => a.name.localeCompare(b.name, "sk"));
  $("cityPlaces").innerHTML = byName.filter((j) => j.level !== "region").map(placeRow).join("");
  $("regionPlaces").innerHTML = byName.filter((j) => j.level === "region").map(placeRow).join("");
  $("placesNote").textContent = placesNote();
  $("homeView").hidden = false;
}

function renderComparison() {
  const rate = (j) => j.summary.common_median_participation;
  $("compareNote").textContent = `${placesNote()} Najvyššia je hore.`;
  $("compareList").innerHTML = state.jurisdictions
    .filter((j) => j.has_data)
    .sort((a, b) => rate(b) - rate(a))
    .map(placeRow)
    .join("");
}

/* ---------- One city or region ---------- */

async function openPlace() {
  const j = state.place;
  document.title = `${placeName(j)} | Hlasovania v mestách a krajoch`;
  $("placeName").textContent = placeName(j);
  $("placeBody").innerHTML = `${escapeHtml(j.body_name)}. <a href="${escapeHtml(
    j.official_portal_url,
  )}" target="_blank" rel="noopener">Oficiálna stránka</a>`;
  $("placeView").hidden = false;
  if (!j.has_data) {
    showError(`Údaje pre ${placeName(j)} ešte pripravujeme. Vyberte si zatiaľ iné mesto alebo kraj.`);
    return;
  }

  $("updatedNote").textContent = `Údaje sme aktualizovali ${formatUpdated(
    j.summary.last_updated_utc,
  )}.${isStale(j) ? " Novšie sa nám zatiaľ nepodarilo stiahnuť, posledné zasadnutia tu môžu chýbať." : ""}`;
  const manifest = await fetchJson(`${DATA_ROOT}/${j.slug}/manifest.json`);
  state.terms = manifest.terms;
  const requested = getParam("term");
  state.termId = state.terms.includes(requested) ? requested : j.summary.compare_term_id;
  fillTermSelect(state.terms, state.termId);

  const isDistrict = j.group_label.startsWith("Volebný obvod");
  $("groupLabel").textContent = isDistrict ? "Volebný obvod" : "Klub";
  $("groupHeading").textContent = isDistrict ? "Účasť podľa obvodov" : "Účasť podľa klubov";
  renderComparison();
  await loadTerm();
}

async function loadTerm() {
  const seq = ++loadSeq;
  const root = `${DATA_ROOT}/${state.place.slug}/terms/${state.termId}`;
  const [overview, sessions] = await Promise.all([
    fetchJson(`${root}/overview_${state.windowKey}_${state.absenceMode}.json`),
    fetchJson(`${root}/sessions.json`),
  ]);
  if (seq !== loadSeq) return;

  state.overview = overview;
  state.sessions = sessions.sessions;
  state.pinnedSeat = null;
  if (!overview.groups.some((g) => g.group_key === state.group)) state.group = "all";
  $("pageError").hidden = true;
  $("overview").hidden = false;
  $("placeContent").hidden = false;
  renderOverview();
  renderTermNotice();
  renderGroups();
  renderCouncilors();
  renderSessions();
  if (state.tab === "hlasovania") loadVotes();
}

function reload() {
  loadTerm().catch(() =>
    showError("Údaje sa nepodarilo načítať. Skontrolujte pripojenie a obnovte stránku."),
  );
}

function renderTermNotice() {
  const el = $("termNotice");
  const compareTerm = state.place.summary.compare_term_id;
  const newest = state.terms[0];
  const button = (term, label) =>
    `<button type="button" class="button" data-term="${escapeHtml(term)}">${escapeHtml(label)}</button>`;
  if (state.sessions.length < MIN_SESSIONS && compareTerm !== state.termId) {
    el.innerHTML = `<p>Z tohto obdobia máme zatiaľ len ${plural(
      state.sessions.length,
      "zasadnutie",
      "zasadnutia",
      "zasadnutí",
    )}. Stačí raz chýbať a percento výrazne klesne.</p>${button(
      compareTerm,
      `Zobraziť obdobie ${formatTerm(compareTerm)}`,
    )}`;
    el.hidden = false;
  } else if (state.termId === compareTerm && newest !== compareTerm) {
    el.innerHTML = `<p>Pozeráte si predchádzajúce volebné obdobie. Noví poslanci mali zatiaľ len pár zasadnutí.</p>${button(
      newest,
      `Zobraziť nových poslancov`,
    )}`;
    el.hidden = false;
  } else {
    el.hidden = true;
  }
}

function changeTerm(termId) {
  state.termId = termId;
  state.votes = null;
  state.votesShown = VOTES_PAGE;
  state.sessionsShown = SESSIONS_PAGE;
  state.showAll = false;
  $("termSelect").value = termId;
  setParam("term", termId);
  reload();
}

/* ---------- Council chamber ---------- */

/** Seats of a half-circle chamber, ordered from its left end to its right end. */
function seatPositions(count) {
  const rows = count <= 32 ? 3 : count <= 56 ? 4 : 5;
  const outer = 306;
  const inner = 168;
  const radii = Array.from({ length: rows }, (_, i) => inner + ((outer - inner) * i) / (rows - 1));
  const total = radii.reduce((a, b) => a + b, 0);
  const seats = [];
  let used = 0;
  let share = 0;
  for (const r of radii) {
    share += (count * r) / total;
    const inRow = Math.round(share) - used;
    used += inRow;
    for (let i = 0; i < inRow; i += 1) {
      const angle = Math.PI * (inRow === 1 ? 0.5 : i / (inRow - 1));
      seats.push({ angle, r, x: 330 - r * Math.cos(angle), y: 328 - r * Math.sin(angle) });
    }
  }
  const pitch = Math.min((outer - inner) / (rows - 1), (Math.PI * total) / count);
  return { seats: seats.sort((a, b) => a.angle - b.angle || a.r - b.r), scale: Math.min(1.75, pitch / 32) };
}

function matchesFilters(c) {
  const q = normalizeText(state.search);
  return (
    (state.group === "all" || c.group_key === state.group) &&
    (!state.band || bandOf(c.participation_rate) === state.band) &&
    (!q || normalizeText(`${c.councilor_name} ${c.group}`).includes(q))
  );
}

function renderChamber() {
  const councilors = [...state.overview.councilors].sort(
    (a, b) => a.participation_rate - b.participation_rate,
  );
  const { seats, scale } = seatPositions(councilors.length);
  $("chamberSvg").innerHTML = councilors
    .map((c, i) => {
      const s = seats[i];
      const turn = (s.angle * 180) / Math.PI - 90;
      const classes = [
        "seat",
        `band-${bandOf(c.participation_rate)}`,
        matchesFilters(c) ? "" : "seat-dim",
        c.councilor_key === state.pinnedSeat ? "seat-pinned" : "",
      ].join(" ");
      return `<path class="${classes}" data-key="${escapeHtml(c.councilor_key)}"
        transform="translate(${s.x.toFixed(1)} ${s.y.toFixed(1)}) rotate(${turn.toFixed(1)}) scale(${scale.toFixed(2)})"
        d="M-12 8V-2A12 12 0 0 1 12-2V8A4 4 0 0 1 8 12H-8A4 4 0 0 1-12 8Z"/>`;
    })
    .join("");
  renderChamberInfo(state.pinnedSeat);
}

function renderChamberInfo(key) {
  const c = state.overview.councilors.find((x) => x.councilor_key === key);
  $("chamberInfo").innerHTML = c
    ? `<strong>${escapeHtml(c.councilor_name)}</strong>
       <span>účasť ${formatPct(c.participation_rate)}</span>
       <a href="${escapeHtml(profileUrl(c.councilor_key))}">Otvoriť profil</a>`
    : `<strong>${plural(state.overview.councilors.length, "poslanec", "poslanci", "poslancov")}</strong>
       <span>Meno sa ukáže po kliknutí na kreslo</span>`;
}

function renderOverview() {
  const ov = state.overview;
  const rates = ov.councilors.map((c) => c.participation_rate);
  const typical = median(rates);
  $("headline").textContent =
    typical === null
      ? "V tomto období nie sú žiadne hlasovania."
      : `Typický poslanec sa zúčastnil ${wholePct(typical)} zo 100 hlasovaní.`;

  $("bandFilters").innerHTML = BANDS.map((b) => {
    const count = rates.filter((r) => bandOf(r) === b.key).length;
    return `<button type="button" class="band-filter" data-band="${b.key}" aria-pressed="${
      state.band === b.key
    }">
      <span class="swatch band-${b.key}"></span>
      <span class="band-count">${count}</span>
      <span><strong>${b.label}</strong><br />${b.hint}</span>
    </button>`;
  }).join("");

  const { from_date: from, to_date: to } = ov.window;
  const dates = from === to ? formatSkDate(from) : `${formatSkDate(from)} až ${formatSkDate(to)}`;
  $("overviewRange").textContent = `${plural(
    ov.sessions_in_window,
    "zasadnutie",
    "zasadnutia",
    "zasadnutí",
  )}, ${plural(ov.total_votes_in_window, "hlasovanie", "hlasovania", "hlasovaní")} (${dates}). ${
    state.absenceMode === "abs0n"
      ? "Ak bol poslanec v sále a nehlasoval, rátame to ako neúčasť."
      : "Ak bol poslanec v sále a nehlasoval, ako neúčasť to nerátame."
  } Kreslá sme zoradili podľa účasti, v skutočnosti poslanci sedia inak.`;
  renderChamber();
}

/* ---------- Councilors ---------- */

function profileUrl(key) {
  const params = new URLSearchParams({
    city: state.place.slug,
    id: key,
    term: state.termId,
    window: state.windowKey,
    absence: state.absenceMode,
  });
  return `councilor/?${params.toString()}`;
}

function filteredCouncilors() {
  const byName = (a, b) => a.councilor_name.localeCompare(b.councilor_name, "sk");
  const compare = {
    best: (a, b) => b.participation_rate - a.participation_rate || byName(a, b),
    worst: (a, b) => a.participation_rate - b.participation_rate || byName(a, b),
    name: byName,
  }[state.sort];
  return state.overview.councilors.filter(matchesFilters).sort(compare);
}

function councilorNote(c) {
  const parts = [groupName(c.group)];
  // Councilors who joined late or left early have records only from a part of the term
  if (c.total_votes < state.overview.total_votes_in_window * 0.9) {
    parts.push(`máme len ${plural(c.total_votes, "hlasovanie", "hlasovania", "hlasovaní")}`);
  }
  return parts.filter(Boolean).join(", ");
}

function renderCouncilors() {
  const rows = filteredCouncilors();
  const shown = state.showAll ? rows : rows.slice(0, COUNCILORS_SHOWN);
  const filtered = state.group !== "all" || state.band || state.search;
  $("councilorCount").textContent = rows.length
    ? plural(rows.length, "poslanec", "poslanci", "poslancov")
    : "Nikoho sme nenašli. Skúste zrušiť filtre.";
  $("clearFilters").hidden = !filtered;
  $("councilorList").innerHTML = shown
    .map(
      (c) =>
        `<li><a class="bar-row" href="${escapeHtml(profileUrl(c.councilor_key))}">${barRow({
          name: c.councilor_name,
          note: councilorNote(c),
          rate: c.participation_rate,
        })}</a></li>`,
    )
    .join("");
  $("showAllCouncilors").hidden = shown.length === rows.length;
  $("showAllCouncilors").textContent = `Zobraziť všetkých ${formatInt(rows.length)}`;

  $("councilorTable").innerHTML = rows
    .map(
      (c) => `<tr>
        <th scope="row"><a href="${escapeHtml(profileUrl(c.councilor_key))}">${escapeHtml(c.councilor_name)}</a></th>
        <td class="num">${formatPct(c.participation_rate)}</td>
        ${[
          c.total_votes,
          c.votes_for,
          c.votes_against,
          c.votes_abstain,
          c.votes_not_voting,
          c.votes_absent,
        ]
          .map((n) => `<td class="num">${formatInt(n)}</td>`)
          .join("")}
      </tr>`,
    )
    .join("");
}

function renderGroups() {
  const groups = state.overview.groups;
  // With the groups of a few people only, the average of a group would be that of one person
  const councilors = state.overview.councilors;
  const known = councilors.filter((c) => groupName(c.group)).length;
  const useful = groups.length > 1 && known >= councilors.length / 2;
  const name = (g) => groupName(g.group) || "Neuvedené";
  $("groupField").hidden = !useful;
  $("groupSection").hidden = !useful;
  $("groupSelect").innerHTML = `<option value="all">Všetky</option>${groups
    .map((g) => `<option value="${escapeHtml(g.group_key)}">${escapeHtml(name(g))}</option>`)
    .join("")}`;
  $("groupSelect").value = state.group;
  $("groupList").innerHTML = groups
    .map(
      (g) =>
        `<li><button type="button" class="bar-row" data-group="${escapeHtml(
          g.group_key,
        )}" aria-pressed="${state.group === g.group_key}">${barRow({
          name: name(g),
          note: plural(g.councilors_count, "poslanec", "poslanci", "poslancov"),
          rate: g.participation_rate,
        })}</button></li>`,
    )
    .join("");
}

function applyFilters() {
  state.showAll = false;
  for (const btn of $("bandFilters").children) {
    btn.setAttribute("aria-pressed", String(btn.dataset.band === state.band));
  }
  for (const btn of $("groupList").querySelectorAll("button")) {
    btn.setAttribute("aria-pressed", String(btn.dataset.group === state.group));
  }
  $("groupSelect").value = state.group;
  renderChamber();
  renderCouncilors();
}

/* ---------- Votes ---------- */

async function loadVotes() {
  if (state.votes) {
    renderVotes();
    return;
  }
  const { termId } = state;
  $("votesCount").textContent = "Načítavam hlasovania…";
  $("votesList").innerHTML = "";
  $("votesMore").hidden = true;
  $("votesDownload").hidden = true;
  try {
    const bundle = await fetchJson(`${DATA_ROOT}/${state.place.slug}/terms/${termId}/votes.json`);
    if (termId !== state.termId) return;
    state.votes = bundle.votes;
    // Suggest only topics that find something in this place and term
    state.topics = TOPICS.filter((t) => state.votes.some((v) => matchesTopic(v, t)));
    $("votesDownload").hidden = false;
    renderVotes();
  } catch {
    if (termId !== state.termId) return;
    $("votesCount").textContent =
      "Hlasovania sa nepodarilo načítať. Skontrolujte pripojenie a obnovte stránku.";
  }
}

function matchesTopic(v, topic) {
  return normalizeText(`${v.agenda_item || ""} ${v.vote_title} ${v.session_title}`).includes(
    normalizeText(topic),
  );
}

function filteredVotes() {
  let votes = state.votes.filter((v) => matchesTopic(v, state.topic));
  const newest = (a, b) =>
    b.session_date.localeCompare(a.session_date) || (b.vote_number || 0) - (a.vote_number || 0);
  if (state.votesSort === "divided") {
    const divided = votes.filter((v) => v.contested);
    if (!state.topic && divided.length) votes = divided;
    return votes.sort(
      (a, b) =>
        b.controversy_score - a.controversy_score ||
        b.against_count - a.against_count ||
        newest(a, b),
    );
  }
  if (state.votesSort === "against") {
    return votes.sort(
      (a, b) =>
        b.against_count - a.against_count || b.abstain_count - a.abstain_count || newest(a, b),
    );
  }
  return votes.sort(newest);
}

function voteCard(v) {
  const { heading, context } = voteHeading(v);
  const counts = [
    ["ZA", "Za", v.for_count],
    ["PROTI", "Proti", v.against_count],
    ["ZDRZAL_SA", "Zdržali sa", v.abstain_count],
  ];
  const people = (label, list) =>
    list.length
      ? `<p><strong>${label}:</strong> ${list
          .map((c) => `<a href="${escapeHtml(profileUrl(c.key))}">${escapeHtml(c.name)}</a>`)
          .join(", ")}</p>`
      : "";
  const dissent =
    people("Proti", v.against_councilors) + people("Zdržali sa", v.abstain_councilors);
  return `<li>
    <h3>${escapeHtml(heading)}</h3>
    ${context ? `<p>${escapeHtml(context)}</p>` : ""}
    <p class="note">${formatSkDate(v.session_date)}, ${escapeHtml(v.session_title)}</p>
    <div class="votes" aria-hidden="true">${counts
      .map(([code, , n]) => `<i class="vote-${code}" style="flex:${n}"></i>`)
      .join("")}</div>
    <ul class="key">${counts
      .map(([code, label, n]) => `<li class="vote-${code}">${label} <strong>${n}</strong></li>`)
      .join("")}<li>Nehlasovali <strong>${v.not_voting_count}</strong></li><li>Neprítomní <strong>${
        v.absent_count
      }</strong></li></ul>
    ${dissent ? `<details><summary>Kto bol proti alebo sa zdržal</summary>${dissent}</details>` : ""}
    <p class="doc-links">${voteDocLinks(v)}</p>
  </li>`;
}

function renderVotes() {
  $("topicChips").innerHTML = state.topics
    .map(
      (t) =>
        `<button type="button" class="chip" aria-pressed="${
          normalizeText(state.topic) === normalizeText(t)
        }">${escapeHtml(t)}</button>`,
    )
    .join("");
  const votes = filteredVotes();
  $("votesCount").textContent = votes.length
    ? `${plural(votes.length, "hlasovanie", "hlasovania", "hlasovaní")}${
        state.votesSort === "divided" && !state.topic
          ? `, pri ${pluralForm(votes.length, "ktorom", "ktorých", "ktorých")} sa poslanci nezhodli`
          : ""
      }`
    : "Nič sme nenašli. Skúste iné slovo alebo len jeho začiatok, napríklad „parkov“.";
  $("votesList").innerHTML = votes.slice(0, state.votesShown).map(voteCard).join("");
  $("votesMore").hidden = votes.length <= state.votesShown;
  $("votesMore").textContent = showMoreLabel(votes.length - state.votesShown);
}

/* ---------- Sessions ---------- */

function renderSessions() {
  const trends = state.overview.session_trends;
  $("trendChart").innerHTML = trends.length
    ? `<div class="trend" aria-hidden="true">${trends
        .map(
          (t) =>
            `<span class="trend-slot" title="${escapeHtml(
              `${formatSkDate(t.session_date)}: účasť ${formatPct(t.participation_rate)}`,
            )}"><span class="bar-fill" style="height:${(
              t.participation_rate * 100
            ).toFixed(1)}%"></span></span>`,
        )
        .join("")}</div>
      <div class="trend-dates note"><span>${formatSkDate(trends[0].session_date)}</span>${
        trends.length > 1 ? `<span>${formatSkDate(trends.at(-1).session_date)}</span>` : ""
      }</div>`
    : `<p>V tomto období nie sú žiadne zasadnutia.</p>`;

  const rates = new Map(trends.map((t) => [t.session_id, t.participation_rate]));
  $("sessionsList").innerHTML = state.sessions
    .slice(0, state.sessionsShown)
    .map((s) => {
      const rate = rates.get(s.session_id);
      return `<li>
        <h3>${escapeHtml(s.title)}</h3>
        <p class="note">${formatSkDate(s.session_date)}, ${plural(
          s.votes_count,
          "hlasovanie",
          "hlasovania",
          "hlasovaní",
        )}${rate === undefined ? "" : `, účasť ${formatPct(rate)}`}</p>
        <p class="doc-links">${docLinks([
          [s.source_url, "Oficiálny záznam"],
          [s.minutes_url, "Zápisnica"],
          [s.resolutions_url, "Uznesenia"],
          [s.video_url, "Video"],
        ])}</p>
      </li>`;
    })
    .join("");
  const left = state.sessions.length - state.sessionsShown;
  $("sessionsMore").hidden = left <= 0;
  $("sessionsMore").textContent = showMoreLabel(left);
}

/* ---------- Downloads ---------- */

function exportCouncilorsCsv() {
  downloadCsv(
    `${state.place.slug}_${state.termId}_councilors.csv`,
    ["poslanec", "klub_obvod", "ucast_pct", "hlasovania", "za", "proti", "zdrzal_sa", "nehlasoval", "nepritomny"],
    filteredCouncilors().map((c) => [
      c.councilor_name,
      c.group,
      (c.participation_rate * 100).toFixed(2),
      c.total_votes,
      c.votes_for,
      c.votes_against,
      c.votes_abstain,
      c.votes_not_voting,
      c.votes_absent,
    ]),
  );
}

function exportVotesCsv() {
  downloadCsv(
    `${state.place.slug}_${state.termId}_votes.csv`,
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
    filteredVotes().map((v) => [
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
}

/* ---------- Events ---------- */

function wireEvents() {
  $("termSelect").addEventListener("change", (e) => changeTerm(e.target.value));
  $("termNotice").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-term]");
    if (btn) changeTerm(btn.dataset.term);
  });

  $("absenceCheck").checked = state.absenceMode === "abs0n";
  $("absenceCheck").addEventListener("change", (e) => {
    state.absenceMode = e.target.checked ? "abs0n" : "abs0";
    setParam("absence", e.target.checked ? null : "abs0");
    reload();
  });
  $("windowCheck").checked = state.windowKey === "180d";
  $("windowCheck").addEventListener("change", (e) => {
    state.windowKey = e.target.checked ? "180d" : "full";
    setParam("window", e.target.checked ? "180d" : null);
    reload();
  });

  const seatKey = (e) => e.target.closest(".seat")?.dataset.key;
  $("chamberSvg").addEventListener("pointerover", (e) => {
    if (e.pointerType === "mouse") renderChamberInfo(seatKey(e) ?? state.pinnedSeat);
  });
  $("chamberSvg").addEventListener("pointerleave", () => renderChamberInfo(state.pinnedSeat));
  $("chamberSvg").addEventListener("click", (e) => {
    state.pinnedSeat = seatKey(e) ?? null;
    renderChamber();
  });

  $("bandFilters").addEventListener("click", (e) => {
    const key = e.target.closest("[data-band]")?.dataset.band;
    if (!key) return;
    state.band = state.band === key ? null : key;
    applyFilters();
    selectTab("poslanci");
  });
  $("groupList").addEventListener("click", (e) => {
    const key = e.target.closest("[data-group]")?.dataset.group;
    if (!key) return;
    state.group = state.group === key ? "all" : key;
    applyFilters();
    $("panel-poslanci").scrollIntoView();
  });
  $("groupSelect").addEventListener("change", (e) => {
    state.group = e.target.value;
    applyFilters();
  });
  $("searchInput").addEventListener("input", (e) => {
    state.search = e.target.value;
    applyFilters();
  });
  $("sortSelect").addEventListener("change", (e) => {
    state.sort = e.target.value;
    renderCouncilors();
  });
  $("clearFilters").addEventListener("click", () => {
    state.search = "";
    state.group = "all";
    state.band = null;
    $("searchInput").value = "";
    applyFilters();
    $("searchInput").focus();
  });
  $("showAllCouncilors").addEventListener("click", () => {
    state.showAll = true;
    renderCouncilors();
  });

  $("topicInput").addEventListener("input", (e) => {
    state.topic = e.target.value.trim();
    state.votesShown = VOTES_PAGE;
    if (state.votes) renderVotes();
  });
  $("topicChips").addEventListener("click", (e) => {
    const chip = e.target.closest(".chip");
    if (!chip) return;
    const index = [...$("topicChips").children].indexOf(chip);
    state.topic = chip.getAttribute("aria-pressed") === "true" ? "" : state.topics[index];
    $("topicInput").value = state.topic;
    state.votesShown = VOTES_PAGE;
    renderVotes();
    $("topicChips").children[index].focus();
  });
  $("votesSort").addEventListener("change", (e) => {
    state.votesSort = e.target.value;
    state.votesShown = VOTES_PAGE;
    if (state.votes) renderVotes();
  });
  $("votesMore").addEventListener("click", () => {
    state.votesShown += VOTES_PAGE;
    renderVotes();
  });
  $("sessionsMore").addEventListener("click", () => {
    state.sessionsShown += SESSIONS_PAGE;
    renderSessions();
  });

  $("exportCouncilorsCsv").addEventListener("click", exportCouncilorsCsv);
  $("exportCouncilorsJson").addEventListener("click", () =>
    downloadJson(`${state.place.slug}_${state.termId}_councilors.json`, {
      jurisdiction: state.place.slug,
      term_id: state.termId,
      window: state.windowKey,
      absence_mode: state.absenceMode,
      councilors: filteredCouncilors(),
    }),
  );
  $("exportVotesCsv").addEventListener("click", exportVotesCsv);
  $("exportVotesJson").addEventListener("click", () =>
    downloadJson(`${state.place.slug}_${state.termId}_votes.json`, {
      jurisdiction: state.place.slug,
      term_id: state.termId,
      votes: filteredVotes(),
    }),
  );
}

async function init() {
  try {
    const index = await fetchJson(`${DATA_ROOT}/jurisdictions.json`);
    state.jurisdictions = index.jurisdictions;
    state.commonTermId = index.common_term_id;
    state.place = state.jurisdictions.find((j) => j.slug === getParam("city")) || null;
    if (state.place) {
      wireEvents();
      selectTab = wireTabs((key) => {
        state.tab = key;
        // During start-up loadTerm() loads the votes once the term is known
        if (key === "hlasovania" && state.overview) loadVotes();
      });
      selectTab(getParam("tab"));
      await openPlace();
    } else {
      renderHome();
    }
    // The help section moves down once the content above it is rendered
    if (["#ako", "#zdroje"].includes(window.location.hash)) {
      $(window.location.hash.slice(1)).scrollIntoView();
    }
  } catch {
    showError("Údaje sa nepodarilo načítať. Skontrolujte pripojenie a obnovte stránku.");
  }
}

wireReportLink();
init();
