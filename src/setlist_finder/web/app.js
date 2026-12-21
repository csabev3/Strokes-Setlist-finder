// Strokes Setlist Finder: front end. Plain JS, no build step.
//
// Flow: load all songs once -> user picks songs (autocomplete) -> GET /api/match
// -> render one "window" per show. Videos already cached come with the match
// response; for un-searched shows we call /api/shows/{id}/videos, automatically
// only for the top AUTO_VIDEO results (each first search costs YouTube quota),
// and behind a button for the rest.
//
// Security: every piece of data is inserted with textContent / attributes via
// el(), never innerHTML, so a strange song or video title can't inject HTML.

const MAX_PICKS = 10;
const RESULT_LIMIT = 10;
const AUTO_VIDEO = 3;
const RARE_PLAYS = 25; // songs played at fewer shows than this get a "rare" badge

const EXAMPLES = [
  ["Eternal Summer", "Ode to the Mets", "Hard to Explain"],
  ["Under Control", "Trying Your Luck", "Barely Legal"],
  ["Heart in a Cage", "Juicebox", "12:51"],
];

const state = {
  songs: [], // [{id, name, play_count, weight}]
  byId: new Map(),
  picked: [], // song ids, in pick order
  active: -1, // highlighted suggestion
  requestId: 0, // ignore responses to searches that are no longer current
};

const $ = (selector) => document.querySelector(selector);
const input = $("#song-input");
const suggestionList = $("#suggestions");
const pickedList = $("#picked");
const statusBox = $("#status");
const resultList = $("#results");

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
  for (const child of children.flat()) {
    if (child == null || child === false) continue;
    node.append(child instanceof Node ? child : String(child));
  }
  return node;
}

/** replaceChildren() that skips null/false (it would otherwise print "null"). */
function fill(node, ...children) {
  node.replaceChildren(...children.flat().filter((c) => c != null && c !== false));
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

const formatDuration = (s) =>
  s == null
    ? ""
    : s >= 3600
      ? `${Math.floor(s / 3600)}:${String(Math.floor((s % 3600) / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`
      : `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;

const songIdsQuery = () => state.picked.map((id) => `song_ids=${id}`).join("&");

/** A retro window: striped title bar + body. */
function windowFrame(title, body, { tag = "div", className = "", accent = false } = {}) {
  return el(
    tag,
    { class: `window ${className}`.trim() },
    el(
      "div",
      { class: `titlebar${accent ? " titlebar--accent" : ""}` },
      el("span", { class: "titlebar__name" }, title),
      el("span", { class: "titlebar__controls", "aria-hidden": "true" }, el("i", {}, "_"), el("i", {}, "□"), el("i", {}, "✕")),
    ),
    el("div", { class: "window__body" }, body),
  );
}

function setStatus(...children) {
  fill(statusBox, ...children);
}

// ---- song picker ------------------------------------------------------------

function currentSuggestions() {
  const query = normalize(input.value.trim());
  if (!query) return [];
  return state.songs
    .filter((s) => !state.picked.includes(s.id) && normalize(s.name).includes(query))
    .sort(
      (a, b) =>
        normalize(b.name).startsWith(query) - normalize(a.name).startsWith(query) ||
        a.name.localeCompare(b.name),
    )
    .slice(0, 8);
}

function renderSuggestions() {
  const items = currentSuggestions();
  if (state.active >= items.length) state.active = items.length - 1;
  fill(
    suggestionList,
    items.map((song, i) =>
      el(
        "li",
        {
          id: `option-${song.id}`,
          role: "option",
          "aria-selected": String(i === state.active),
          class: i === state.active ? "active" : null,
          // mousedown (not click) so the input doesn't lose focus first
          onmousedown: (event) => {
            event.preventDefault();
            pick(song.id);
          },
        },
        el("span", {}, song.name),
        el("span", { class: "plays" }, `${song.play_count} shows`),
      ),
    ),
  );
  suggestionList.hidden = items.length === 0;
  input.setAttribute("aria-expanded", String(items.length > 0));
  input.setAttribute(
    "aria-activedescendant",
    state.active >= 0 && items[state.active] ? `option-${items[state.active].id}` : "",
  );
}

function renderPicked() {
  fill(
    pickedList,
    state.picked.map((id) => {
      const song = state.byId.get(id);
      return el(
        "li",
        { class: "chip" },
        song.name,
        song.play_count < RARE_PLAYS ? el("span", { class: "rare" }, "RARE") : null,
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
    : "type a song, e.g. reptilia";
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

function unpick(id) {
  state.picked = state.picked.filter((x) => x !== id);
  renderPicked();
  search();
  input.focus();
}

input.addEventListener("input", () => {
  state.active = 0;
  renderSuggestions();
});

input.addEventListener("keydown", (event) => {
  const items = currentSuggestions();
  if (event.key === "ArrowDown" && items.length) {
    state.active = (state.active + 1) % items.length;
  } else if (event.key === "ArrowUp" && items.length) {
    state.active = (state.active - 1 + items.length) % items.length;
  } else if (event.key === "Enter" && items.length) {
    pick(items[Math.max(state.active, 0)].id);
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

// ---- searching ----------------------------------------------------------------

function syncUrl() {
  const url = new URL(location.href);
  if (state.picked.length) url.searchParams.set("songs", state.picked.join(","));
  else url.searchParams.delete("songs");
  history.replaceState(null, "", url);
}

async function search() {
  syncUrl();
  const requestId = ++state.requestId;
  if (!state.picked.length) {
    fill(resultList);
    showIntro();
    return;
  }
  setStatus(el("p", {}, "> searching…"));
  try {
    const data = await api(`/api/match?${songIdsQuery()}&limit=${RESULT_LIMIT}`);
    if (requestId !== state.requestId) return; // a newer search started meanwhile
    renderResults(data);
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

// ---- results --------------------------------------------------------------------

function renderResults(data) {
  if (!data.results.length) {
    setStatus(el("p", {}, "> no shows played any of those songs."));
    fill(resultList);
    return;
  }
  const full = data.results.filter((r) => r.coverage >= 0.999).length;
  setStatus(
    el(
      "p",
      {},
      full
        ? `> ${full} show${full === 1 ? "" : "s"} played every song you picked.`
        : "> no show played all of them. closest matches:",
    ),
  );
  const pickedNames = new Set(data.songs.map((s) => s.name));
  fill(
    resultList,
    data.results.map((r, i) => resultCard(r, i + 1, pickedNames)),
  );
}

function resultCard(result, rank, pickedNames) {
  const { show } = result;
  const where = [show.venue, show.city, show.country].filter(Boolean).join(", ");
  const percent = Math.round(result.coverage * 100);
  const fileName = `show_${String(rank).padStart(2, "0")}  ${show.date.replaceAll("-", ".")}`;

  const body = [
    el(
      "div",
      { class: "show-head" },
      el("span", { class: "rank", "aria-hidden": "true" }, String(rank).padStart(2, "0")),
      el(
        "div",
        {},
        el("h2", { class: "show-date" }, formatDate(show.date)),
        el("div", { class: "show-where" }, where, show.tour ? ` · ${show.tour}` : ""),
      ),
    ),
    el(
      "div",
      { class: "meter", title: "Share of your picks played, weighted by rarity" },
      el("div", { class: "meter-bar" }, el("div", { class: "meter-fill", style: `width: ${percent}%` })),
      `${percent}% MATCH`,
    ),
    el(
      "ul",
      { class: "songs", "aria-label": "Your songs at this show" },
      result.matched.map((name) => el("li", { class: "song hit" }, name)),
      result.missing.map((name) =>
        el("li", { class: "song miss" }, el("span", { class: "visually-hidden" }, "not played: "), name),
      ),
    ),
    el(
      "div",
      { class: "links" },
      el("a", { href: show.setlist_url, target: "_blank", rel: "noopener" }, "setlist.fm ↗"),
      setlistDetails(show.id, pickedNames, result.song_count),
    ),
    videoSection(result, rank),
  ];
  return windowFrame(fileName, body, { tag: "li" });
}

function setlistDetails(showId, pickedNames, songCount) {
  const details = el("details", { class: "setlist" }, el("summary", {}, `tracklist (${songCount})`));
  details.addEventListener("toggle", async () => {
    if (!details.open || details.dataset.loaded) return;
    details.dataset.loaded = "1";
    const list = el("ol", {}, el("li", { class: "encore" }, "loading…"));
    details.append(list);
    try {
      const data = await api(`/api/shows/${encodeURIComponent(showId)}`);
      const rows = [];
      let inEncore = false;
      for (const song of data.songs) {
        if (song.encore && !inEncore) rows.push(el("li", { class: "encore" }, "— encore —"));
        inEncore = song.encore;
        const notes = [song.cover && "cover", song.tape && "tape", song.info].filter(Boolean).join(", ");
        const classes = [pickedNames.has(song.name) && "picked", song.tape && "tape"].filter(Boolean);
        rows.push(
          el("li", { class: classes.join(" ") || null }, song.name, notes ? ` (${notes})` : null),
        );
      }
      fill(list, rows);
    } catch (error) {
      fill(list, el("li", { class: "encore" }, `couldn't load: ${error.message}`));
    }
  });
  return details;
}

// ---- videos ---------------------------------------------------------------------

function videoSection(result, rank) {
  const box = el("div", { class: "videos" });
  const matchedCount = result.matched.length;
  if (result.videos_searched) {
    renderVideos(box, result.videos, matchedCount);
  } else if (rank <= AUTO_VIDEO) {
    // Search when the window scrolls into view, not before.
    box.textContent = "> looking for videos…";
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((e) => e.isIntersecting)) {
        observer.disconnect();
        loadVideos(box, result.show.id, matchedCount);
      }
    });
    observer.observe(box);
  } else {
    fill(
      box,
      el(
        "button",
        { type: "button", class: "btn", onclick: () => loadVideos(box, result.show.id, matchedCount) },
        "search youtube",
      ),
    );
  }
  return box;
}

async function loadVideos(box, showId, matchedCount) {
  fill(box, "> searching youtube…");
  try {
    const data = await api(`/api/shows/${encodeURIComponent(showId)}/videos?${songIdsQuery()}`);
    if (!data.searched) fill(box, `> ${data.note || "videos aren't available right now."}`);
    else renderVideos(box, data.videos, matchedCount);
  } catch (error) {
    fill(box, `> couldn't search youtube: ${error.message}`);
  }
}

function renderVideos(box, videos, matchedCount) {
  if (!videos.length) {
    fill(box, "> no video of this show found on youtube.");
    return;
  }
  const [best, ...others] = videos;
  const note =
    best.full_show && matchedCount >= 2
      ? `Full-show recording: all ${matchedCount} of your songs in one video.`
      : null;
  fill(
    box,
    mediaPlayer(best, note),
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

/** A "media player" window. The thumbnail becomes a real YouTube player only when clicked. */
function mediaPlayer(video, note) {
  const screen = el(
    "button",
    { type: "button", class: "screen", "aria-label": `Play: ${video.title}` },
    el("img", { src: `https://i.ytimg.com/vi/${video.id}/hqdefault.jpg`, alt: "", loading: "lazy" }),
    el("span", { class: "play" }),
  );
  screen.addEventListener("click", () => {
    screen.replaceWith(
      el(
        "div",
        { class: "screen" },
        el("iframe", {
          src: `https://www.youtube-nocookie.com/embed/${video.id}?autoplay=1`,
          title: video.title,
          allow: "autoplay; encrypted-media; picture-in-picture",
          allowfullscreen: true,
        }),
      ),
    );
  });

  return el(
    "div",
    { class: "media" },
    el(
      "div",
      { class: "titlebar" },
      el("span", { class: "titlebar__name" }, "media_player.exe"),
      el("span", { class: "titlebar__name" }, formatDuration(video.duration_s)),
    ),
    screen,
    el(
      "div",
      { class: "transport" },
      el("span", { class: "transport__keys", "aria-hidden": "true" }, "◄◄ ► ►►"),
      el("span", { class: "transport__title", title: video.title }, video.title),
      video.full_show ? el("span", { class: "tag" }, "FULL SHOW") : null,
    ),
    note ? el("p", { class: "video-note" }, note) : null,
    el(
      "details",
      { class: "why" },
      el("summary", {}, `why this video? (score ${video.score.toFixed(2)}, ${video.channel})`),
      el("ul", {}, video.reasons.map((r) => el("li", {}, r))),
    ),
  );
}

// ---- start --------------------------------------------------------------------------

async function init() {
  setStatus(el("p", {}, "> loading songs…"));
  try {
    state.songs = await api("/api/songs");
  } catch (error) {
    setStatus(el("p", { class: "error" }, `> couldn't load songs: ${error.message}`));
    return;
  }
  state.byId = new Map(state.songs.map((s) => [s.id, s]));
  // Restore picks from a shared link like /?songs=12,40
  const fromUrl = (new URL(location.href).searchParams.get("songs") || "")
    .split(",")
    .map(Number)
    .filter((id) => state.byId.has(id));
  state.picked = [...new Set(fromUrl)].slice(0, MAX_PICKS);
  renderPicked();
  search();
}

init();
