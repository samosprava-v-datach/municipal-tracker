export function $(id) {
  return document.getElementById(id);
}

export function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

export function normalizeText(value) {
  return String(value ?? "")
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .trim();
}

/** Whole percent; only a perfect record reads as 100 and only a zero record as 0. */
export function wholePct(rate) {
  if (rate <= 0 || rate >= 1) return Math.round(rate * 100);
  return Math.min(99, Math.max(1, Math.round(rate * 100)));
}

export function formatPct(rate) {
  if (typeof rate !== "number" || !Number.isFinite(rate)) return "—";
  return `${wholePct(rate)}\u00a0%`;
}

/** Word in the form that a Slovak number needs: for 1, for 2–4 and for the others. */
export function pluralForm(n, one, few, many) {
  return n === 1 ? one : n >= 2 && n <= 4 ? few : many;
}

/** Slovak plural: 1 hlasovanie, 2–4 hlasovania, 5+ hlasovaní. */
export function plural(n, one, few, many) {
  return `${formatInt(n)}\u00a0${pluralForm(n, one, few, many)}`;
}

/** Label of a button that shows more rows of a list. */
export function showMoreLabel(left) {
  return `Zobraziť ďalšie (${pluralForm(left, "zostáva", "zostávajú", "zostáva")} ${formatInt(left)})`;
}

/** Number with the preposition "z", or "zo" when its spoken form starts with s, š (zo 100, zo 7). */
export function outOf(n) {
  let lead = n;
  while (lead >= 1000) lead = Math.floor(lead / 1000);
  // 1 000 is spoken "tisíc", 100–199 "sto"
  if (lead >= 200) lead = Math.floor(lead / 100);
  else if (lead >= 20 && lead < 100) lead = Math.floor(lead / 10);
  const zo = lead >= 100 || [4, 6, 7, 14, 16, 17].includes(lead);
  return `${zo ? "zo" : "z"}\u00a0${formatInt(n)}`;
}

export function formatTerm(termId) {
  return String(termId ?? "").replace("-", "\u2009–\u2009");
}

export function median(values) {
  if (!values.length) return null;
  const sorted = [...values].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

export const BANDS = [
  { key: "high", min: 90, label: "Takmer vždy hlasujú", hint: "účasť 90 % a viac" },
  { key: "mid", min: 70, label: "Väčšinou hlasujú", hint: "účasť 70 až 89 %" },
  { key: "low", min: 0, label: "Často chýbajú", hint: "účasť menej ako 70 %" },
];

/** Band of the displayed percentage, so a row reading 90 % is never in the 70–89 % band. */
export function bandOf(rate) {
  return BANDS.find((b) => wholePct(rate) >= b.min).key;
}

/** Name of a club or district, or "" when the source does not state one. */
export function groupName(group) {
  return ["(nezaradený)", "(neuvedené)", "."].includes(group) ? "" : (group ?? "");
}

export function placeName(jurisdiction) {
  return jurisdiction.name.replace(" (VÚC)", "");
}

/** Row content of a .bar-list item: name, optional note, bar and percentage. */
export function barRow({ name, note = "", rate }) {
  return `
    <span class="bar-name">${escapeHtml(name)}</span>
    <span class="bar-value">${formatPct(rate)}</span>
    <span class="bar-track"><span class="bar-fill" style="width:${(rate * 100).toFixed(1)}%"></span></span>
    ${note ? `<span class="bar-note">${escapeHtml(note)}</span>` : ""}`;
}

const MAX_HEADING = 300;

/** Some records put a whole resolution with its tables in the title. The record itself is linked. */
function shorten(text) {
  if (text.length <= MAX_HEADING) return text;
  return `${text.slice(0, MAX_HEADING).replace(/\s+\S*$/, "")}…`;
}

/** Heading and context of a vote; sources often name the item only "Bod 5" or just number it. */
export function voteHeading(vote) {
  const agenda = shorten(vote.agenda_item || "");
  const title = shorten((vote.vote_title || "").replace(/\s*[-–—]\s*$/, ""));
  const generic = !title || normalizeText(title) === "hlasovanie";
  if (/^\d+$/.test(title) && !agenda) {
    return { heading: `Hlasovanie č. ${title} (v zázname bez názvu)`, context: "" };
  }
  if (!agenda) return { heading: title || "Hlasovanie bez názvu", context: "" };
  if (generic || normalizeText(title) === normalizeText(agenda)) {
    return { heading: agenda, context: "" };
  }
  if (/^bod\s+\S+$/i.test(agenda.trim())) return { heading: title, context: agenda };
  return { heading: agenda, context: title };
}

export function docLinks(entries) {
  return entries
    .filter(([url]) => url)
    .map(
      ([url, label]) =>
        `<a href="${escapeHtml(url)}" target="_blank" rel="noopener">${escapeHtml(label)}</a>`,
    )
    .join("");
}

export function voteDocLinks(vote) {
  return docLinks([
    [vote.source_url, "Oficiálny záznam"],
    [vote.material_url, "Materiál"],
    [vote.minutes_url, "Zápisnica"],
    [vote.resolutions_url, "Uznesenia"],
  ]);
}

/** Wire the page's tab list; returns a function that selects a tab by its key (id "tab-<key>"). */
export function wireTabs(onSelect) {
  const tabs = [...document.querySelectorAll("[role=tab]")];
  const keyOf = (tab) => tab.id.slice("tab-".length);
  const select = (key) => {
    const current = tabs.find((t) => keyOf(t) === key) || tabs[0];
    for (const tab of tabs) {
      const active = tab === current;
      tab.setAttribute("aria-selected", String(active));
      tab.tabIndex = active ? 0 : -1;
      $(tab.getAttribute("aria-controls")).hidden = !active;
    }
    setParam("tab", current === tabs[0] ? null : keyOf(current));
    onSelect?.(keyOf(current));
  };
  tabs.forEach((tab, i) => {
    tab.addEventListener("click", () => select(keyOf(tab)));
    tab.addEventListener("keydown", (e) => {
      const step = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
      if (!step) return;
      const next = tabs[(i + step + tabs.length) % tabs.length];
      select(keyOf(next));
      next.focus();
    });
  });
  return select;
}

export function fillTermSelect(terms, termId) {
  $("termSelect").innerHTML = terms
    .map(
      (t) =>
        `<option value="${escapeHtml(t)}" ${t === termId ? "selected" : ""}>${escapeHtml(formatTerm(t))}</option>`,
    )
    .join("");
  $("termField").hidden = false;
}

export function showError(message) {
  $("pageError").textContent = message;
  $("pageError").hidden = false;
}

export function formatInt(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  return new Intl.NumberFormat("sk-SK").format(Math.round(value));
}

export function formatSkDate(isoDate) {
  if (!isoDate) return "—";
  const parts = String(isoDate).split("-");
  if (parts.length !== 3) return isoDate;
  return `${Number(parts[2])}. ${Number(parts[1])}. ${parts[0]}`;
}

/** Slovak calendar date of a UTC timestamp. */
export function formatUpdated(timestamp) {
  return new Intl.DateTimeFormat("sk-SK", { timeZone: "Europe/Bratislava" }).format(
    new Date(timestamp),
  );
}

/** Fill the report e-mail with the page as it is when the visitor clicks. */
export function wireReportLink() {
  const link = $("reportLink");
  const address = link.getAttribute("href");
  link.addEventListener("click", () => {
    const subject = encodeURIComponent(`Chyba na stránke: ${document.title}`);
    const body = encodeURIComponent(`Stránka: ${window.location.href}\r\n\r\nČo je nesprávne: `);
    link.href = `${address}?subject=${subject}&body=${body}`;
  });
}

export async function fetchJson(url) {
  const resp = await fetch(url, { cache: "no-store" });
  if (!resp.ok) {
    throw new Error(`HTTP ${resp.status} for ${url}`);
  }
  return resp.json();
}

export function getParam(name) {
  return new URL(window.location.href).searchParams.get(name);
}

export function setParam(name, value) {
  const url = new URL(window.location.href);
  if (value === null || value === undefined || value === "") {
    url.searchParams.delete(name);
  } else {
    url.searchParams.set(name, String(value));
  }
  window.history.replaceState(null, "", url.toString());
}

export const STATUS_TEXT = {
  ZA: "Za",
  PROTI: "Proti",
  ZDRZAL_SA: "Zdržal sa",
  NEHLASOVAL: "Nehlasoval",
  NEPRITOMNY: "Neprítomný",
};

/** Labels used in downloaded files. */
export const STATUS_LABELS = {
  ZA: "ZA",
  PROTI: "PROTI",
  ZDRZAL_SA: "ZDRŽAL SA",
  NEHLASOVAL: "NEHLASOVAL",
  NEPRITOMNY: "NEPRÍTOMNÝ",
};

function csvCell(value) {
  const s = String(value ?? "");
  if (s.includes(",") || s.includes('"') || s.includes("\n") || s.includes("\r")) {
    return `"${s.replaceAll('"', '""')}"`;
  }
  return s;
}

export function downloadCsv(filename, headers, rows) {
  const lines = [
    headers.map(csvCell).join(","),
    ...rows.map((r) => r.map(csvCell).join(",")),
  ];
  // UTF-8 BOM ensures Excel opens Slovak diacritics properly
  const blob = new Blob(["\uFEFF" + lines.join("\r\n")], {
    type: "text/csv;charset=utf-8;",
  });
  triggerDownload(filename, blob);
}

export function downloadJson(filename, payload) {
  const blob = new Blob([JSON.stringify(payload, null, 2)], {
    type: "application/json;charset=utf-8;",
  });
  triggerDownload(filename, blob);
}

function triggerDownload(filename, blob) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/**
 * Votes in the window of an overview file. _filter_window in site_data.py sets its first day for
 * the whole council, so a councilor's page counts the same days as the list.
 */
export function votesInWindow(votes, { key, from_date: from }) {
  return key === "full" || !from ? votes : votes.filter((v) => v.session_date >= from);
}

/** Votes of one councilor, newest first: vote details of the term joined with their ballots. */
export function joinCouncilorVotes(termVotes, voteStatuses) {
  return termVotes
    .filter((v) => v.vote_id in voteStatuses)
    .map((v) => ({
      session_id: v.session_id,
      session_date: v.session_date,
      session_title: v.session_title,
      vote_number: v.vote_number,
      vote_title: v.vote_title,
      agenda_item: v.agenda_item,
      material_url: v.material_url,
      minutes_url: v.minutes_url,
      resolutions_url: v.resolutions_url,
      status: voteStatuses[v.vote_id],
      source_url: v.source_url,
    }));
}
