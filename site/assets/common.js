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

export function formatPct(rate) {
  if (typeof rate !== "number" || !Number.isFinite(rate)) return "—";
  return `${(rate * 100).toFixed(1)} %`;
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
