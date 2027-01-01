// The Strokes Setlist Finder: front end. Plain JS, no build step.
//
// Flow: load songs + filter options once -> user picks songs (autocomplete)
// and optional filters -> GET /api/match -> render a compact row per show,
// RESULT_LIMIT at a time with a "load more" button. Opening a row shows its
// setlist and video; videos already cached come with the match response, and
// for un-searched shows we call /api/shows/{id}/videos only when a row is
// opened (a show's first search costs YouTube quota).
//
// Security: every piece of data is inserted with textContent / attributes via
// el(), never innerHTML, so a strange song or video title can't inject HTML.

const MAX_PICKS = 10;
const RESULT_LIMIT = 10;
const RARE_PLAYS = 25; // songs played at fewer shows than this get a "rare" badge
const PRO_TIP = "Pro-shot: filmed by festival or TV cameras (better sound)";

const EXAMPLES = [
  ["Eternal Summer", "Ode to the Mets", "Hard to Explain"],
  ["Under Control", "Trying Your Luck", "Barely Legal"],
  ["Killing Lies"],
];

const state = {
  songs: [], // [{id, name, play_count, weight}]
  byId: new Map(),
  byName: new Map(), // song name -> id, for linking names to song pages
  picked: [], // song ids, in pick order
  positions: {}, // song id -> "opener" | "closer" | "encore" (absent = anywhere)
  filters: { from: "", to: "", country: "", tour: "", full: false, pro: false },
  facets: null, // {year_min, year_max, countries}
  shownIds: [], // show ids on the page, in order (sent as "exclude" for load more)
  active: -1, // highlighted suggestion
  showHits: { query: "", shows: [] }, // shows matching what's typed (from /api/shows)
  requestId: 0, // ignore responses to searches that are no longer current
  pageId: 0, // same, for song pages
  searchScroll: 0, // where the search page was scrolled to, restored on "back"
};

const $ = (selector) => document.querySelector(selector);
const input = $("#song-input");
const suggestionList = $("#suggestions");
const pickedList = $("#picked");
const statusBox = $("#status");
const resultList = $("#results");
const filterBox = $("#filters");
const yearFrom = $("#year-from");
const yearTo = $("#year-to");
const countrySelect = $("#country");
const tourSelect = $("#tour");
const fullCheck = $("#full-show");
const proCheck = $("#pro-shot");

// ---- tiny helpers -----------------------------------------------------------

/** Create an element: el("a", {href: url, class: "x"}, "text", childNode). */
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value == null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat(Infinity)) {
    if (child == null || child === false) continue;
    node.append(child instanceof Node ? child : String(child));
  }
  return node;
}

/** replaceChildren() that skips null/false (it would otherwise print "null"). */
function fill(node, ...children) {
  node.replaceChildren(...children.flat(Infinity).filter((c) => c != null && c !== false));
}

async function api(path) {
  const response = await fetch(path);
  if (!response.ok) {
    let message = response.statusText;
    try {
      const detail = (await response.json()).detail;
      message = typeof detail === "string" ? detail : JSON.stringify(detail);
    } catch {}
    throw new Error(message);
  }
  return response.json();
}

/** Lowercase, no accents, straight quotes: for forgiving search. */
const normalize = (s) =>
  s
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .replace(/[\u2018\u2019]/g, "'")
    .toLowerCase();

const formatDate = (iso) =>
  new Date(`${iso}T00:00:00`).toLocaleDateString("en-US", {
    year: "numeric",
    month: "short",
    day: "numeric",
  });

function formatTime(seconds) {
  if (seconds == null) return "";
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = String(seconds % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${s}` : `${m}:${s}`;
}

/** A song name that opens its song page (plain text if we don't know the song). */
function songLink(name, id = state.byName.get(name)) {
  if (id == null || !state.byId.has(id)) return name;
  return el("a", { class: "song-link", href: `#/song/${id}`, title: `About ${name}` }, name);
}

/** What to call a show: its event ("Austin City Limits") if known, else the venue. */
const showName = (show) => show.event || show.venue || show.city || "Unknown venue";

/** Open a page like #/show/abc, remembering we came from the search (see route()). */
function openPage(href) {
  const fromSearch = page.hidden || history.state?.fromSearch;
  history.pushState({ fromSearch }, "", href);
  route();
}

/** "3 years, 8 months" / "5 months" / "12 days". */
function formatGap(days) {
  const years = Math.floor(days / 365.25);
  const months = Math.floor((days - years * 365.25) / 30.44);
  if (!years && !months) return `${days} day${days === 1 ? "" : "s"}`;
  const part = (n, unit) => (n ? `${n} ${unit}${n === 1 ? "" : "s"}` : null);
  return [part(years, "year"), part(months, "month")].filter(Boolean).join(", ");
}

const songIdsQuery = () => state.picked.map((id) => `song_ids=${id}`).join("&");

// Where in the set a pick must be. "anywhere" is the default and isn't stored.
const POSITIONS = ["anywhere", "opener", "closer", "encore"];
const positionOf = (id) => state.positions[id] || "anywhere";
const positionQuery = () =>
  state.picked
    .filter((id) => state.positions[id])
    .map((id) => `&position=${id}:${state.positions[id]}`)
    .join("");

function filterQuery() {
  const params = new URLSearchParams();
  if (state.filters.from) params.set("year_from", state.filters.from);
  if (state.filters.to) params.set("year_to", state.filters.to);
  if (state.filters.country) params.set("country", state.filters.country);
  if (state.filters.tour) params.set("tour", state.filters.tour);
  if (state.filters.full) params.set("full_show", "true");
  if (state.filters.pro) params.set("pro_shot", "true");
  const text = params.toString();
  return text ? `&${text}` : "";
}

function setStatus(...children) {
  fill(statusBox, ...children);
}

// ---- song picker ------------------------------------------------------------

/**
 * What the box suggests for what's typed: songs to add to the search, then shows
 * to open ("$2 bill", "coachella 2026"). Songs are matched here; shows come from
 * /api/shows, fetched as you type (see findShows).
 */
function currentSuggestions() {
  const query = normalize(input.value.trim());
  if (!query) return [];
  const songs = state.songs
    .filter((s) => !state.picked.includes(s.id) && normalize(s.name).includes(query))
    .sort(
      (a, b) =>
        normalize(b.name).startsWith(query) - normalize(a.name).startsWith(query) ||
        a.name.localeCompare(b.name),
    )
    .slice(0, 8)
    .map((song) => ({ kind: "song", key: `song-${song.id}`, song }));
  const shows = state.showHits.query === query ? state.showHits.shows : [];
  return [...songs, ...shows.map((show) => ({ kind: "show", key: `show-${show.id}`, show }))];
}

function choose(item) {
  if (item.kind === "song") {
    pick(item.song.id);
    return;
  }
  input.value = "";
  state.active = -1;
  renderSuggestions();
  openPage(`#/show/${item.show.id}`);
}

let showTimer = 0;
function findShows() {
  clearTimeout(showTimer);
  const query = normalize(input.value.trim());
  if (query.length < 2) return;
  showTimer = setTimeout(async () => {
    try {
      const shows = await api(`/api/shows?limit=5&q=${encodeURIComponent(input.value.trim())}`);
      state.showHits = { query, shows };
      if (normalize(input.value.trim()) === query) renderSuggestions();
    } catch {} // suggestions are a nicety; songs still work without them
  }, 150);
}

function renderSuggestions() {
  const items = currentSuggestions();
  if (state.active >= items.length) state.active = items.length - 1;
  const option = (item, i, ...content) =>
    el(
      "li",
      {
        id: `option-${item.key}`,
        role: "option",
        "aria-selected": String(i === state.active),
        class: [item.kind === "show" && "show-option", i === state.active && "active"]
          .filter(Boolean)
          .join(" ") || null,
        // mousedown (not click) so the input doesn't lose focus first
        onmousedown: (event) => {
          event.preventDefault();
          choose(item);
        },
      },
      ...content,
    );
  const firstShow = items.findIndex((item) => item.kind === "show");
  fill(
    suggestionList,
    items.map((item, i) => [
      i === firstShow ? el("li", { class: "group", role: "presentation" }, "Shows") : null,
      item.kind === "song"
        ? option(item, i, el("span", {}, item.song.name), el("span", { class: "plays" }, `${item.song.play_count} shows`))
        : option(
            item,
            i,
            el("span", {}, showName(item.show)),
            el("span", { class: "plays" }, formatDate(item.show.date)),
          ),
    ]),
  );
  suggestionList.hidden = items.length === 0;
  input.setAttribute("aria-expanded", String(items.length > 0));
  input.setAttribute(
    "aria-activedescendant",
    state.active >= 0 && items[state.active] ? `option-${items[state.active].key}` : "",
  );
}

function renderPicked() {
  fill(
    pickedList,
    state.picked.map((id) => {
      const song = state.byId.get(id);
      const where = positionOf(id);
      return el(
        "li",
        { class: where === "anywhere" ? "chip" : "chip chip--placed" },
        songLink(song.name, id),
        where === "anywhere" ? null : el("span", { class: "chip__pos" }, `· ${where}`),
        song.play_count < RARE_PLAYS ? el("span", { class: "rare" }, "RARE") : null,
        el(
          "button",
          {
            type: "button",
            class: "chip__menu-btn",
            "aria-label": `Where in the set: ${song.name} (${where})`,
            "aria-haspopup": "true",
            title: "Where in the set",
            onclick: (event) => togglePositionMenu(event.currentTarget, id),
          },
          "▾",
        ),
        el(
          "button",
          { type: "button", "aria-label": `Remove ${song.name}`, onclick: () => unpick(id) },
          "✕",
        ),
      );
    }),
  );
  input.placeholder = state.picked.length
    ? state.picked.length >= MAX_PICKS
      ? "max 10 songs"
      : "add another song"
    : "type a song or a show, e.g. reptilia, $2 bill";
  input.disabled = state.picked.length >= MAX_PICKS;
}

function pick(id) {
  if (state.picked.includes(id) || state.picked.length >= MAX_PICKS) return;
  state.picked.push(id);
  input.value = "";
  state.active = -1;
  renderSuggestions();
  renderPicked();
  search();
  input.focus();
}

/**
 * The ▾ menu on a chip: must the song be the opener, the closer, in the encore,
 * or anywhere? A show that played it somewhere else counts as not playing it.
 */
function togglePositionMenu(button, id) {
  const open = document.querySelector(".pos-menu");
  const wasThis = open?.dataset.song === String(id);
  closePositionMenu();
  if (wasThis) return;
  const choose = (where) => {
    if (where === "anywhere") delete state.positions[id];
    else state.positions[id] = where;
    closePositionMenu();
    renderPicked();
    search();
    pickedList.querySelector(`.chip__menu-btn[aria-label*="${CSS.escape(state.byId.get(id).name)}"]`)?.focus();
  };
  const menu = el(
    "ul",
    { class: "pos-menu", role: "menu", "data-song": String(id) },
    POSITIONS.map((where) =>
      el(
        "li",
        { role: "none" },
        el(
          "button",
          {
            type: "button",
            role: "menuitemradio",
            "aria-checked": String(positionOf(id) === where),
            onclick: () => choose(where),
          },
          el("span", { class: "pos-menu__dot", "aria-hidden": "true" }, positionOf(id) === where ? "●" : "○"),
          where,
        ),
      ),
    ),
  );
  button.closest(".chip").append(menu);
  button.setAttribute("aria-expanded", "true");
  menu.querySelector('[aria-checked="true"]')?.focus();
}

function closePositionMenu() {
  document.querySelector(".pos-menu")?.remove();
  document.querySelector('.chip__menu-btn[aria-expanded="true"]')?.setAttribute("aria-expanded", "false");
}

document.addEventListener("mousedown", (event) => {
  if (!event.target.closest(".pos-menu, .chip__menu-btn")) closePositionMenu();
});
document.addEventListener("keydown", (event) => {
  const menu = document.querySelector(".pos-menu");
  if (!menu) return;
  if (event.key === "Escape") {
    const chip = menu.closest(".chip");
    closePositionMenu();
    chip?.querySelector(".chip__menu-btn")?.focus();
  } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    event.preventDefault();
    const items = [...menu.querySelectorAll("button")];
    const i = items.indexOf(document.activeElement);
    const next = event.key === "ArrowDown" ? i + 1 : i - 1;
    items[(next + items.length) % items.length].focus();
  }
});

function unpick(id) {
  delete state.positions[id];
  state.picked = state.picked.filter((x) => x !== id);
  renderPicked();
  search();
  input.focus();
}

input.addEventListener("input", () => {
  state.active = 0;
  renderSuggestions();
  findShows();
});

input.addEventListener("keydown", (event) => {
  const items = currentSuggestions();
  if (event.key === "ArrowDown" && items.length) {
    state.active = (state.active + 1) % items.length;
  } else if (event.key === "ArrowUp" && items.length) {
    state.active = (state.active - 1 + items.length) % items.length;
  } else if (event.key === "Enter" && items.length) {
    choose(items[Math.max(state.active, 0)]);
  } else if (event.key === "Escape") {
    input.value = "";
    state.active = -1;
  } else if (event.key === "Backspace" && !input.value && state.picked.length) {
    unpick(state.picked.at(-1));
    return;
  } else {
    return;
  }
  event.preventDefault();
  renderSuggestions();
});

input.addEventListener("blur", () => {
  suggestionList.hidden = true;
  input.setAttribute("aria-expanded", "false");
});
input.addEventListener("focus", renderSuggestions);

// ---- filters ------------------------------------------------------------------

function setupFilters(facets) {
  state.facets = facets;
  const years = [];
  for (let y = facets.year_max; y >= facets.year_min; y--) years.push(y);
  fill(yearFrom, el("option", { value: "" }, "any"), years.map((y) => el("option", { value: y }, y)));
  fill(yearTo, el("option", { value: "" }, "any"), years.map((y) => el("option", { value: y }, y)));
  fill(
    countrySelect,
    el("option", { value: "" }, "Any country"),
    facets.countries.map((c) => el("option", { value: c.name }, `${c.name} (${c.shows})`)),
  );
  fill(
    tourSelect,
    el("option", { value: "" }, "Any tour"),
    facets.tours.map((t) => el("option", { value: t.name }, `${t.name} (${t.shows})`)),
  );
  yearFrom.value = state.filters.from;
  yearTo.value = state.filters.to;
  countrySelect.value = state.filters.country;
  tourSelect.value = state.filters.tour;
  fullCheck.checked = state.filters.full;
  proCheck.checked = state.filters.pro;
  filterBox.disabled = false;
}

function onFilterChange() {
  state.filters = {
    from: yearFrom.value,
    to: yearTo.value,
    country: countrySelect.value,
    tour: tourSelect.value,
    full: fullCheck.checked,
    pro: proCheck.checked,
  };
  // Keep the range sensible: if "from" is after "to", move "to" up to match.
  if (state.filters.from && state.filters.to && +state.filters.from > +state.filters.to) {
    state.filters.to = state.filters.from;
    yearTo.value = state.filters.to;
  }
  search();
}

yearFrom.addEventListener("change", onFilterChange);
yearTo.addEventListener("change", onFilterChange);
countrySelect.addEventListener("change", onFilterChange);
tourSelect.addEventListener("change", onFilterChange);
fullCheck.addEventListener("change", onFilterChange);
proCheck.addEventListener("change", onFilterChange);
$("#reset-filters").addEventListener("click", () => {
  yearFrom.value = yearTo.value = countrySelect.value = tourSelect.value = "";
  fullCheck.checked = proCheck.checked = false;
  onFilterChange();
});

const filtersActive = () => Object.values(state.filters).some(Boolean);

// ---- searching ----------------------------------------------------------------

function syncUrl() {
  const url = new URL(location.href);
  const set = (key, value) => (value ? url.searchParams.set(key, value) : url.searchParams.delete(key));
  set("songs", state.picked.map((id) => (state.positions[id] ? `${id}:${state.positions[id]}` : id)).join(","));
  set("from", state.filters.from);
  set("to", state.filters.to);
  set("country", state.filters.country);
  set("tour", state.filters.tour);
  set("full", state.filters.full ? "1" : "");
  set("pro", state.filters.pro ? "1" : "");
  history.replaceState(null, "", url);
}

async function search({ more = false } = {}) {
  syncUrl();
  const requestId = ++state.requestId;
  if (!state.picked.length) {
    state.shownIds = [];
    fill(resultList);
    showIntro();
    return;
  }
  if (!more) {
    state.shownIds = [];
    setStatus(el("p", {}, "> searching…"));
  }
  // "Load more" sends the shows already shown rather than an offset: rankings
  // shift as shows get searched on YouTube, so an offset would repeat or skip shows.
  const exclude = state.shownIds.map((id) => `&exclude=${encodeURIComponent(id)}`).join("");
  try {
    const data = await api(
      `/api/match?${songIdsQuery()}${positionQuery()}${filterQuery()}&limit=${RESULT_LIMIT}${exclude}`,
    );
    if (requestId !== state.requestId) return; // a newer search started meanwhile
    renderResults(data, more);
  } catch (error) {
    if (requestId !== state.requestId) return;
    setStatus(el("p", { class: "error" }, `> error: ${error.message}`));
  }
}

function showIntro() {
  const names = new Map(state.songs.map((s) => [s.name, s.id]));
  const examples = EXAMPLES.map((set) => set.filter((n) => names.has(n))).filter(
    (set) => set.length,
  );
  setStatus(
    el("p", {}, "> pick a few songs, or try:"),
    el(
      "div",
      { class: "examples" },
      examples.map((set) =>
        el(
          "button",
          {
            type: "button",
            class: "btn",
            onclick: () => {
              state.picked = set.map((n) => names.get(n));
              state.positions = {};
              renderPicked();
              search();
            },
          },
          set.join(" + "),
        ),
      ),
    ),
  );
}

// ---- results ----------------------------------------------------------------------
// A compact list, like a tour-dates list: one row per show. Clicking a row opens it
// in place (songs, notes, full setlist, video). Videos load only for opened rows,
// so browsing doesn't spend YouTube quota; the first result opens by itself.

function summary(data) {
  const placed = state.picked.some((id) => state.positions[id]);
  const where =
    filtersActive() || placed ? ` (with your ${placed && !filtersActive() ? "set spots" : "filters"})` : "";
  const shows = (n) => `${n} show${n === 1 ? "" : "s"}`;
  let text;
  if (!data.total) {
    text = `> no shows played ${state.picked.length > 1 ? "any of those songs" : "that song"}${where}.`;
  } else if (state.picked.length === 1) {
    text = `> ${shows(data.total)} played it${where}.`;
  } else if (data.full_matches) {
    const rest = data.total - data.full_matches;
    text = `> ${shows(data.full_matches)} played every song you picked${where}` +
      (rest ? `, ${rest} more played some.` : ".");
  } else {
    text = `> no show played all of them${where}. ${shows(data.total)} played some; closest first:`;
  }
  // Video filters can only know about shows someone has opened (searched on YouTube).
  if (state.filters.full || state.filters.pro) {
    text += " (Video filters only cover shows already checked on YouTube.)";
  }
  return text;
}

function renderResults(data, more) {
  setStatus(el("p", {}, summary(data)));
  const pickedNames = new Set(data.songs.map((s) => s.name));
  const start = more ? state.shownIds.length : 0;
  const rows = data.results.map((r, i) => resultRow(r, start + i + 1, pickedNames));
  if (more) {
    resultList.querySelector(".more")?.remove();
    resultList.append(...rows);
  } else {
    fill(resultList, rows);
    rows[0]?.querySelector(".row__head").click(); // open the best match
  }
  state.shownIds = [...(more ? state.shownIds : []), ...data.results.map((r) => r.show.id)];
  const left = data.total - state.shownIds.length;
  if (left > 0 && data.results.length) {
    resultList.append(
      el(
        "li",
        { class: "more" },
        el(
          "button",
          { type: "button", class: "btn", onclick: () => search({ more: true }) },
          `Load more (${left} left)`,
        ),
      ),
    );
  }
}

/**
 * The labels on the right of a row: is there a video, a full show, pro-shot?
 * Called again whenever the row's videos change (searched, or one YouTube won't
 * play here was skipped), so a row never advertises a video you can't watch.
 */
function videoBadge(cell, result) {
  const videos = result.videos_searched ? result.videos : null;
  let label;
  if (videos?.length) {
    label = el(
      "span",
      { class: "row__video row__video--yes" },
      videos.some((v) => v.full_show) ? "▶ FULL SHOW" : "▶ VIDEO",
    );
  } else if (videos) {
    label = el("span", { class: "row__video row__video--no" }, "NO VIDEO");
  } else {
    label = el("span", { class: "row__video row__video--unknown" }, "VIDEO ?");
  }
  const pro = videos?.some((v) => v.pro_shot)
    ? el("span", { class: "row__video row__video--pro", title: PRO_TIP }, "PRO")
    : null;
  fill(cell, pro, label);
}

function resultRow(result, rank, pickedNames) {
  const { show } = result;
  const percent = Math.round(result.coverage * 100);
  const place = [show.city, show.country].filter(Boolean).join(", ");
  const bodyId = `show-${show.id}`;
  const badge = el("span", { class: "row__videos" });
  videoBadge(badge, result);

  const head = el(
    "button",
    { type: "button", class: "row__head", "aria-expanded": "false", "aria-controls": bodyId },
    el("span", { class: "row__rank" }, String(rank).padStart(2, "0")),
    el("time", { class: "row__date", datetime: show.date }, formatDate(show.date)),
    el(
      "span",
      { class: "row__where" },
      el("span", { class: "row__venue" }, showName(show)),
      el(
        "span",
        { class: "row__place" },
        [show.event && show.venue, place, show.tour].filter(Boolean).join(" · "),
      ),
    ),
    el(
      "span",
      { class: "row__match", title: "Share of your picks played, weighted by rarity" },
      el("span", { class: "row__meter" }, el("span", { style: `width: ${percent}%` })),
      `${percent}%`,
    ),
    badge,
  );
  const body = el("div", { class: "row__body", id: bodyId, hidden: true });
  const row = el("li", { class: "row" }, head, body);

  head.addEventListener("click", () => {
    const open = head.getAttribute("aria-expanded") !== "true";
    head.setAttribute("aria-expanded", String(open));
    row.classList.toggle("open", open);
    body.hidden = !open;
    if (open && !body.hasChildNodes()) {
      fill(body, showDetails(result, pickedNames, (videos) => {
        videoBadge(badge, { ...result, videos_searched: true, videos });
      }));
    }
  });
  return row;
}

/** What an opened row shows: your songs, notes and the setlist beside the video. */
function showDetails(result, pickedNames, onVideos) {
  const { show } = result;
  const info = el(
    "div",
    { class: "details__info" },
    el(
      "ul",
      { class: "songs", "aria-label": "Your songs at this show" },
      result.matched.map((name) => el("li", { class: "song hit" }, songLink(name))),
      result.missing.map((name) => {
        const misplaced = (result.misplaced || []).includes(name);
        const asked = positionOf(state.byName.get(name));
        return el(
          "li",
          {
            class: misplaced ? "song miss misplaced" : "song miss",
            title: misplaced ? `Played, but not as ${asked === "encore" ? "an encore" : `the ${asked}`}` : "Not played",
          },
          el("span", { class: "visually-hidden" }, misplaced ? "played, but not in that spot: " : "not played: "),
          songLink(name),
          misplaced ? el("span", { class: "song__why" }, `(not ${asked === "encore" ? "in encore" : asked})`) : null,
        );
      }),
    ),
    result.notes.length
      ? el(
          "ul",
          { class: "notes", "aria-label": "Notes" },
          result.notes.map((n) =>
            el(
              "li",
              {},
              `${n.song}: ${n.note}`,
              n.source === "setlist.fm" ? el("span", { class: "src" }, " (setlist.fm)") : null,
            ),
          ),
        )
      : null,
    setlistPanel(show.id, pickedNames, result.song_count),
    el(
      "div",
      { class: "links" },
      el("a", { href: `#/show/${show.id}` }, "Show page ›"),
      el("a", { href: show.setlist_url, target: "_blank", rel: "noopener" }, "Setlist on setlist.fm ↗"),
    ),
  );
  return el("div", { class: "details" }, info, videoSection(result, onVideos));
}

/** The show's full setlist, your picks highlighted. Loaded when the row opens. */
function setlistPanel(showId, pickedNames, songCount) {
  const list = el("ol", { class: "setlist" }, el("li", { class: "encore" }, "loading…"));
  api(`/api/shows/${encodeURIComponent(showId)}`)
    .then((data) => fillSetlist(list, data.songs, pickedNames))
    .catch((error) => fill(list, el("li", { class: "encore" }, `couldn't load: ${error.message}`)));
  return el("div", { class: "setlist-box" }, el("h3", {}, `Setlist (${songCount} songs)`), list);
}

/** A setlist in order, encore marked, your picks highlighted, songs linking to their pages. */
function fillSetlist(list, songs, pickedNames) {
  const rows = [];
  let inEncore = false;
  for (const song of songs) {
    if (song.encore && !inEncore) rows.push(el("li", { class: "encore" }, "— encore —"));
    inEncore = song.encore;
    const notes = [song.cover && "cover", song.tape && "tape", song.info].filter(Boolean).join(", ");
    const classes = [pickedNames.has(song.name) && "picked", song.tape && "tape"].filter(Boolean);
    rows.push(
      el(
        "li",
        { class: classes.join(" ") || null },
        song.tape ? song.name : songLink(song.name, song.song_id),
        notes ? ` (${notes})` : null,
      ),
    );
  }
  fill(list, rows);
}

// ---- videos ---------------------------------------------------------------------

function videoSection(result, onVideos) {
  const box = el("div", { class: "videos" });
  if (result.videos_searched) renderVideos(box, result.videos, result.matched, onVideos);
  else loadVideos(box, result.show.id, result.matched, onVideos); // opened = wants to see it
  return box;
}

async function loadVideos(box, showId, matched, onVideos) {
  fill(box, el("p", { class: "video-note" }, "> searching youtube…"));
  try {
    const data = await api(`/api/shows/${encodeURIComponent(showId)}/videos?${songIdsQuery()}`);
    if (!data.searched) {
      fill(box, el("p", { class: "video-note" }, `> ${data.note || "videos aren't available right now."}`));
      return;
    }
    renderVideos(box, data.videos, matched, onVideos);
    onVideos?.(data.videos);
  } catch (error) {
    fill(box, el("p", { class: "video-note" }, `> couldn't search youtube: ${error.message}`));
  }
}

function renderVideos(box, videos, matched, onVideos, skipped = 0) {
  const note = skipped
    ? el("p", { class: "video-note" }, `> skipped ${skipped} video(s) YouTube won't play outside its site.`)
    : null;
  if (!videos.length) {
    fill(box, note, el("div", { class: "no-video" }, "No video of this show found on YouTube."));
    return;
  }
  const [best, ...others] = videos;
  // If YouTube refuses to play the best one here, move on to the next.
  const onUnplayable = () => {
    renderVideos(box, others, matched, onVideos, skipped + 1);
    onVideos?.(others); // e.g. the row stops saying FULL SHOW if that was the one
  };
  fill(
    box,
    note,
    mediaPlayer(best, matched, onUnplayable),
    others.length
      ? el(
          "ul",
          { class: "more-videos", "aria-label": "More videos" },
          others.map((v) =>
            el(
              "li",
              {},
              el("a", { href: v.url, target: "_blank", rel: "noopener" }, v.title),
              v.full_show ? " (full show)" : null,
            ),
          ),
        )
      : null,
  );
}

/** What to tell the user about where their song(s) are in this video. */
function videoNote(video, matched) {
  if (video.start_s != null && video.start_label) {
    return `Starts at ${video.start_label} (${formatTime(video.start_s)}).`;
  }
  const missing = video.missing_songs || [];
  if (missing.length) {
    const have = matched.length - missing.length;
    return `Not in this recording: ${missing.join(", ")}` +
      (have ? ` (it has ${have} of your songs).` : " (not in its tracklist).");
  }
  if (!video.full_show) return null;
  if (!matched.length) return "Full-show recording: the whole set in one video.";
  if (matched.length === 1) {
    return `Full show: ${matched[0]} is in here, but the uploader didn't timestamp it.`;
  }
  return `Full-show recording: all ${matched.length} of your songs in one video.`;
}

// YouTube's IFrame Player API: loaded once, on the first click on a video. Unlike
// a plain <iframe>, it tells us when a video can't play here (onError).
let youtubeApi = null;
function loadYouTubeApi() {
  youtubeApi ??= new Promise((resolve, reject) => {
    window.onYouTubeIframeAPIReady = () => resolve(window.YT);
    const script = el("script", { src: "https://www.youtube.com/iframe_api" });
    script.onerror = () => reject(new Error("couldn't load the YouTube player"));
    document.head.append(script);
  });
  return youtubeApi;
}

// Player error codes that mean "this video will never play here":
// 100 removed or private; 101 and 150 the owner blocks playing it on other sites.
const UNPLAYABLE = new Set([100, 101, 150]);

/**
 * A "media player" window. The thumbnail becomes a real YouTube player only when
 * clicked (keeps the page fast); it starts at video.start_s when we know where your
 * song is, and "jump" buttons seek to each of your songs' timestamps. If YouTube
 * won't play the video here, we tell the server (so it's hidden for everyone) and
 * call onUnplayable() to show the next video instead.
 */
function mediaPlayer(video, matched, onUnplayable) {
  let player = null; // YT.Player once started
  let screen = el(
    "button",
    { type: "button", class: "screen", "aria-label": `Play: ${video.title}` },
    el("img", { src: `https://i.ytimg.com/vi/${video.id}/hqdefault.jpg`, alt: "", loading: "lazy" }),
    el("span", { class: "play" }),
    video.start_s != null ? el("span", { class: "starts-at" }, `▶ from ${formatTime(video.start_s)}`) : null,
  );

  const unplayable = () => {
    fetch(`/api/videos/${encodeURIComponent(video.id)}/unplayable`, { method: "POST" }).catch(() => {});
    onUnplayable();
  };

  const play = async (start) => {
    if (player) {
      player.seekTo(start || 0, true);
      player.playVideo();
      return;
    }
    const target = el("div");
    const frame = el("div", { class: "screen" }, target);
    screen.replaceWith(frame);
    screen = frame;
    try {
      const YT = await loadYouTubeApi();
      player = new YT.Player(target, {
        host: "https://www.youtube-nocookie.com",
        videoId: video.id,
        playerVars: { autoplay: 1, start: start || 0, playsinline: 1, rel: 0 },
        events: { onError: (event) => UNPLAYABLE.has(event.data) && unplayable() },
      });
    } catch (error) {
      fill(
        frame,
        el("a", { href: video.url, target: "_blank", rel: "noopener", class: "fallback" }, `${error.message}. Watch on YouTube ↗`),
      );
    }
  };
  screen.addEventListener("click", () => play(video.start_s));

  const note = videoNote(video, matched);
  return el(
    "div",
    { class: "media" },
    el(
      "div",
      { class: "titlebar" },
      el("span", { class: "titlebar__name" }, "Media Player"),
      el("span", { class: "titlebar__name" }, formatTime(video.duration_s)),
    ),
    screen,
    el(
      "div",
      { class: "transport" },
      el("span", { class: "transport__keys", "aria-hidden": "true" }, "◄◄ ► ►►"),
      el("span", { class: "transport__title", title: video.title }, video.title),
      video.pro_shot ? el("span", { class: "tag tag--pro", title: PRO_TIP }, "PRO") : null,
      video.full_show ? el("span", { class: "tag" }, "FULL SHOW") : null,
    ),
    video.song_moments.length > 1 || (video.song_moments.length === 1 && video.start_s == null)
      ? el(
          "div",
          { class: "jumps" },
          "Jump to:",
          video.song_moments.map((m) =>
            el(
              "button",
              { type: "button", class: "btn btn--small", onclick: () => play(m.start_s) },
              `${m.song} ${formatTime(m.start_s)}`,
            ),
          ),
        )
      : null,
    note ? el("p", { class: "video-note" }, note) : null,
    video.pro_shot ? el("p", { class: "video-note" }, "Pro-shot: filmed by the festival or TV cameras, so the sound is usually much better than a phone's.") : null,
    el(
      "details",
      { class: "why" },
      el("summary", {}, `why this video? (score ${video.score.toFixed(2)}, ${video.channel})`),
      el("ul", {}, video.reasons.map((r) => el("li", {}, r))),
    ),
  );
}

// ---- pages: #/song/<id> ---------------------------------------------------------------
// The search and results stay in the DOM (hidden) while a page is open, so going
// back finds them exactly as they were, open rows and all.

const page = $("#page");
const pageTitle = $("#page-title");
const pageBody = $("#page-body");

function route() {
  const match = location.hash.match(/^#\/(song|show)\/([\w-]+)$/);
  const wasOpen = !page.hidden;
  if (!match) {
    page.hidden = true;
    document.body.classList.remove("paged");
    document.title = "The Strokes Setlist Finder";
    if (wasOpen) window.scrollTo(0, state.searchScroll);
    return;
  }
  if (!wasOpen) state.searchScroll = window.scrollY;
  page.hidden = false;
  document.body.classList.add("paged");
  if (match[1] === "song") songPage(Number(match[2]));
  else showPage(match[2]);
  page.scrollIntoView({ block: "start" });
}

function backButton() {
  return el(
    "button",
    {
      type: "button",
      class: "btn",
      // Back in history if we came from the search; a shared link has nothing to go back to.
      onclick: () => (history.state?.fromSearch ? history.back() : (location.hash = "")),
    },
    "◄ Back to search",
  );
}

// Links to pages are plain href="#/..."; mark those history entries as "came from
// the search" so the Back button can use history.back() and keep the scroll.
document.addEventListener("click", (event) => {
  const link = event.target.closest?.('a[href^="#/"]');
  if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey) return;
  event.preventDefault();
  openPage(link.getAttribute("href"));
});

/** "Aug 2, 2003 · Austin City Limits, Austin", linking to the show's page. */
function showLine(show) {
  const name = showName(show);
  // "Primavera Sound São Paulo", not "Primavera Sound São Paulo, São Paulo"
  const where = [name, show.city && !name.includes(show.city) && show.city].filter(Boolean).join(", ");
  return el(
    "a",
    { href: `#/show/${show.id}`, class: "show-line" },
    el("time", { datetime: show.date }, formatDate(show.date)),
    where ? ` · ${where}` : "",
  );
}

async function songPage(id) {
  const requestId = ++state.pageId;
  const known = state.byId.get(id);
  pageTitle.textContent = `song.exe — ${known ? known.name : "loading"}`;
  fill(pageBody, backButton(), el("p", { class: "page-status" }, "> loading…"));
  let song;
  try {
    song = await api(`/api/songs/${id}`);
  } catch (error) {
    if (requestId !== state.pageId) return;
    fill(pageBody, backButton(), el("p", { class: "page-status error" }, `> ${error.message}`));
    return;
  }
  if (requestId !== state.pageId) return;
  pageTitle.textContent = `song.exe — ${song.name}`;
  document.title = `${song.name} · The Strokes Setlist Finder`;

  const picked = state.picked.includes(song.id);
  const share = Math.round((song.play_count / song.total_shows) * 100);
  const tile = (label, ...value) =>
    el("div", { class: "tile" }, el("div", { class: "tile__label" }, label), el("div", { class: "tile__value" }, value));
  const gap = song.longest_gap;
  const times = (n) => `${n} time${n === 1 ? "" : "s"}`;

  fill(
    pageBody,
    el(
      "div",
      { class: "page-actions" },
      backButton(),
      el(
        "button",
        {
          type: "button",
          class: "btn",
          disabled: picked || state.picked.length >= MAX_PICKS,
          onclick: () => {
            pick(song.id);
            location.hash = "";
          },
        },
        picked ? "✓ In your search" : "+ Find shows with it",
      ),
    ),
    el(
      "h2",
      { class: "page-name" },
      song.name,
      song.play_count < RARE_PLAYS ? el("span", { class: "rare" }, "RARE") : null,
      song.cover ? el("span", { class: "tag" }, "COVER") : null,
    ),
    el(
      "div",
      { class: "tiles" },
      tile(
        "Played live",
        el("strong", {}, `${song.play_count} show${song.play_count === 1 ? "" : "s"}`),
        el("span", { class: "tile__sub" }, `${share}% of all ${song.total_shows} shows`),
      ),
      tile(
        "Live debut",
        showLine(song.first),
        song.debut_note ? el("span", { class: "tile__sub" }, `★ ${song.debut_note} (setlist.fm)`) : null,
      ),
      tile("Last played", showLine(song.last)),
      tile(
        "Longest gap",
        gap
          ? [
              el("strong", {}, formatGap(gap.days)),
              el("span", { class: "tile__sub" }, `${formatDate(gap.before.date)} → ${formatDate(gap.after.date)}`),
            ]
          : el("span", { class: "tile__sub" }, "only played once"),
      ),
    ),
    el(
      "p",
      { class: "set-spot" },
      "In the set: ",
      el("strong", {}, song.openers ? `opened ${times(song.openers)}` : "never opened"),
      " · ",
      el("strong", {}, song.closers ? `closed ${times(song.closers)}` : "never closed"),
      " · ",
      el("strong", {}, song.encores ? `in the encore ${times(song.encores)}` : "never in the encore"),
    ),
    yearChart(song),
    songVideos(song),
    el(
      "p",
      { class: "page-credit" },
      "Worked out from every Strokes setlist on ",
      el("a", { href: "https://www.setlist.fm", target: "_blank", rel: "noopener" }, "setlist.fm"),
      ".",
    ),
  );
}

/** A show's own page: its setlist, videos, and the shows with the closest setlists. */
async function showPage(id) {
  const requestId = ++state.pageId;
  pageTitle.textContent = "show.exe — loading";
  fill(pageBody, backButton(), el("p", { class: "page-status" }, "> loading…"));
  let show, similar;
  try {
    [show, similar] = await Promise.all([
      api(`/api/shows/${encodeURIComponent(id)}`),
      api(`/api/shows/${encodeURIComponent(id)}/similar`).catch(() => []), // none if no setlist
    ]);
  } catch (error) {
    if (requestId !== state.pageId) return;
    fill(pageBody, backButton(), el("p", { class: "page-status error" }, `> ${error.message}`));
    return;
  }
  if (requestId !== state.pageId) return;
  const name = showName(show);
  pageTitle.textContent = `show.exe — ${name}`;
  document.title = `${name} ${show.date.slice(0, 4)} · The Strokes Setlist Finder`;

  const pickedNames = new Set(state.picked.map((i) => state.byId.get(i)?.name));
  const matched = show.songs.filter((s) => pickedNames.has(s.name)).map((s) => s.name);
  const live = show.songs.filter((s) => !s.tape).length;
  const place = [show.city, show.country].filter(Boolean).join(", ");
  const list = el("ol", { class: "setlist setlist--tall" });
  fillSetlist(list, show.songs, pickedNames);
  const videos = el("div", { class: "videos" });
  loadVideos(videos, show.id, matched);

  fill(
    pageBody,
    el(
      "div",
      { class: "page-actions" },
      backButton(),
      el("a", { href: show.setlist_url, target: "_blank", rel: "noopener", class: "btn btn--link" }, "Setlist on setlist.fm ↗"),
    ),
    el("h2", { class: "page-name" }, name),
    el(
      "p",
      { class: "page-sub" },
      el("time", { datetime: show.date }, formatDate(show.date)),
      " · ",
      [show.event && show.venue, place, show.tour].filter(Boolean).join(" · "),
    ),
    el(
      "div",
      { class: "details show-details" },
      el("div", { class: "setlist-box" }, el("h3", {}, `Setlist (${live} songs)`), list),
      videos,
    ),
    similar.length ? similarShows(similar) : null,
    el(
      "p",
      { class: "page-credit" },
      "Setlist from ",
      el("a", { href: show.setlist_url, target: "_blank", rel: "noopener" }, "setlist.fm"),
      ".",
    ),
  );
}

/** "Shows like this one": the closest whole setlists, as a black list like the results. */
function similarShows(similar) {
  return el(
    "section",
    { class: "similar" },
    el("h3", {}, "Shows like this one"),
    el(
      "ol",
      { class: "similar__list results-screen" },
      similar.map(({ show, similarity }) =>
        el(
          "li",
          {},
          el(
            "a",
            { href: `#/show/${show.id}`, class: "similar__row" },
            el("time", { datetime: show.date }, formatDate(show.date)),
            el(
              "span",
              { class: "similar__where" },
              el("span", { class: "row__venue" }, showName(show)),
              el("span", { class: "row__place" }, [show.city, show.country].filter(Boolean).join(", ")),
            ),
            el("span", { class: "similar__pct", title: "How alike the setlists are (rare songs count more)" }, `${Math.round(similarity * 100)}% alike`),
          ),
        ),
      ),
    ),
  );
}

/**
 * Plays per year as a column chart (one series, so no legend). Years the band
 * played no shows at all are marked, so a gap reads as "hiatus", not "dropped".
 * Each column has a tooltip and the same numbers are in a table underneath.
 */
function yearChart(song) {
  const top = Math.max(...song.per_year.map((y) => y.plays), 1);
  const best = song.per_year.find((y) => y.plays === top);
  const label = (y) =>
    y.shows
      ? `${y.year}: played at ${y.plays} of ${y.shows} shows (${Math.round((y.plays / y.shows) * 100)}%)`
      : `${y.year}: no Strokes shows this year`;
  const every = song.per_year.length > 14 ? 2 : 1; // thin out the year labels when crowded
  return el(
    "section",
    { class: "chart-box" },
    el("h3", {}, "Plays per year"),
    el(
      "div",
      { class: "years", role: "img", "aria-label": `Plays per year, peaking at ${top} in ${best.year}` },
      song.per_year.map((y, i) =>
        el(
          "div",
          { class: `year${y.shows ? "" : " year--off"}`, tabindex: "0", "data-tip": label(y) },
          el(
            "div",
            { class: "year__plot" },
            y === best ? el("span", { class: "year__value" }, y.plays) : null,
            y.plays ? el("span", { class: "year__bar", style: `height: ${(y.plays / top) * 100}%` }) : null,
          ),
          el("span", { class: "year__label" }, i % every === 0 || i === song.per_year.length - 1 ? `'${String(y.year).slice(2)}` : ""),
        ),
      ),
    ),
    el(
      "details",
      { class: "chart-table" },
      el("summary", {}, "show as a table"),
      el(
        "table",
        {},
        el("thead", {}, el("tr", {}, el("th", {}, "Year"), el("th", {}, "Played at"), el("th", {}, "Shows that year"))),
        el(
          "tbody",
          {},
          song.per_year.map((y) =>
            el("tr", {}, el("td", {}, y.year), el("td", {}, y.plays), el("td", {}, y.shows)),
          ),
        ),
      ),
    ),
  );
}

/** The best clips of the song found so far; click one to play it in the player. */
function songVideos(song) {
  const box = el("section", { class: "song-videos" }, el("h3", {}, `Best videos of ${song.name}`));
  if (!song.videos.length) {
    box.append(
      el(
        "div",
        { class: "no-video" },
        "No clips of this song found yet. Videos are looked up show by show, as shows get opened.",
      ),
    );
    return box;
  }
  const player = el("div", { class: "song-videos__player" });
  const list = el("ol", { class: "song-videos__list" });
  let items = song.videos;
  const show = (index) => {
    const item = items[index];
    fill(
      player,
      mediaPlayer(item.video, [song.name], () => {
        items = items.filter((_, i) => i !== index); // YouTube won't play it here
        if (items.length) render(0);
        else fill(player, el("div", { class: "no-video" }, "None of these videos play outside YouTube."));
      }),
    );
  };
  const render = (current) => {
    fill(
      list,
      items.map((item, i) =>
        el(
          "li",
          {},
          el(
            "button",
            {
              type: "button",
              class: `clip${i === current ? " clip--on" : ""}`,
              "aria-pressed": String(i === current),
              onclick: () => render(i),
            },
            el("img", { src: `https://i.ytimg.com/vi/${item.video.id}/mqdefault.jpg`, alt: "", loading: "lazy" }),
            el(
              "span",
              { class: "clip__text" },
              el(
                "time",
                { datetime: item.show.date },
                formatDate(item.show.date),
                item.video.pro_shot ? el("span", { class: "tag tag--pro", title: PRO_TIP }, "PRO") : null,
              ),
              el("span", {}, [showName(item.show), item.show.city].filter(Boolean).join(", ")),
            ),
          ),
        ),
      ),
    );
    show(current);
  };
  render(0);
  box.append(el("div", { class: "song-videos__grid" }, player, list));
  return box;
}

// ---- start --------------------------------------------------------------------------

/** Fill the stats.exe side window with a few numbers from the data. */
function showStats(songs, facets, health) {
  const byPlays = [...songs].sort((a, b) => b.play_count - a.play_count);
  const most = byPlays[0];
  const rarest = byPlays.filter((s) => s.play_count === 1);
  const row = (label, value) => [el("dt", {}, label), el("dd", {}, value)];
  fill(
    $("#stats"),
    row("Shows", String(health.shows)),
    row("Years", `${facets.year_min}–${facets.year_max}`),
    row("Songs played live", String(health.songs)),
    most ? row("Most played", [songLink(most.name, most.id), ` (${most.play_count})`]) : null,
    rarest.length ? row("Played only once", `${rarest.length} songs`) : null,
    row("Countries", String(facets.countries.length)),
  );
}

function startClock() {
  const clock = $("#clock");
  const tick = () => {
    clock.textContent = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  };
  tick();
  setInterval(tick, 30_000);
}

$("#about-open").addEventListener("click", () => $("#about").showModal());

async function init() {
  startClock();
  setStatus(el("p", {}, "> loading songs…"));
  // Restore a shared link like /?songs=12,40&from=2020&country=Brazil
  const params = new URL(location.href).searchParams;
  state.filters = {
    from: params.get("from") || "",
    to: params.get("to") || "",
    country: params.get("country") || "",
    tour: params.get("tour") || "",
    full: params.get("full") === "1",
    pro: params.get("pro") === "1",
  };
  try {
    const [songs, facets, health] = await Promise.all([
      api("/api/songs"),
      api("/api/filters"),
      api("/api/health"),
    ]);
    state.songs = songs;
    state.byId = new Map(songs.map((s) => [s.id, s]));
    state.byName = new Map(songs.map((s) => [s.name, s.id]));
    setupFilters(facets);
    showStats(songs, facets, health);
  } catch (error) {
    setStatus(el("p", { class: "error" }, `> couldn't load songs: ${error.message}`));
    return;
  }
  // songs=12:opener,40 -> picks 12 (as the opener) and 40 (anywhere)
  const fromUrl = (params.get("songs") || "")
    .split(",")
    .map((part) => part.split(":"))
    .filter(([id]) => state.byId.has(Number(id)));
  state.picked = [...new Set(fromUrl.map(([id]) => Number(id)))].slice(0, MAX_PICKS);
  for (const [id, where] of fromUrl) {
    if (POSITIONS.includes(where) && where !== "anywhere") state.positions[Number(id)] = where;
  }
  renderPicked();
  search();
  window.addEventListener("popstate", route);
  route();
}

init();
