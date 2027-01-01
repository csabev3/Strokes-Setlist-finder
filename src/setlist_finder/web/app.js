// Strokes Setlist Finder: front end. Plain JS, no build step.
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

const EXAMPLES = [
  ["Eternal Summer", "Ode to the Mets", "Hard to Explain"],
  ["Under Control", "Trying Your Luck", "Barely Legal"],
  ["Killing Lies"],
];

const state = {
  songs: [], // [{id, name, play_count, weight}]
  byId: new Map(),
  picked: [], // song ids, in pick order
  filters: { from: "", to: "", country: "", tour: "" },
  facets: null, // {year_min, year_max, countries}
  shownIds: [], // show ids on the page, in order (sent as "exclude" for load more)
  active: -1, // highlighted suggestion
  requestId: 0, // ignore responses to searches that are no longer current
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

function formatTime(seconds) {
  if (seconds == null) return "";
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = String(seconds % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${s}` : `${m}:${s}`;
}

const songIdsQuery = () => state.picked.map((id) => `song_ids=${id}`).join("&");

function filterQuery() {
  const params = new URLSearchParams();
  if (state.filters.from) params.set("year_from", state.filters.from);
  if (state.filters.to) params.set("year_to", state.filters.to);
  if (state.filters.country) params.set("country", state.filters.country);
  if (state.filters.tour) params.set("tour", state.filters.tour);
  const text = params.toString();
  return text ? `&${text}` : "";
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
  filterBox.disabled = false;
}

function onFilterChange() {
  state.filters = {
    from: yearFrom.value,
    to: yearTo.value,
    country: countrySelect.value,
    tour: tourSelect.value,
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
$("#reset-filters").addEventListener("click", () => {
  yearFrom.value = yearTo.value = countrySelect.value = tourSelect.value = "";
  onFilterChange();
});

const filtersActive = () => Object.values(state.filters).some(Boolean);

// ---- searching ----------------------------------------------------------------

function syncUrl() {
  const url = new URL(location.href);
  const set = (key, value) => (value ? url.searchParams.set(key, value) : url.searchParams.delete(key));
  set("songs", state.picked.join(","));
  set("from", state.filters.from);
  set("to", state.filters.to);
  set("country", state.filters.country);
  set("tour", state.filters.tour);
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
      `/api/match?${songIdsQuery()}${filterQuery()}&limit=${RESULT_LIMIT}${exclude}`,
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
  const where = filtersActive() ? " (with your filters)" : "";
  if (!data.total) return `> no shows played ${state.picked.length > 1 ? "any of those songs" : "that song"}${where}.`;
  const shows = (n) => `${n} show${n === 1 ? "" : "s"}`;
  if (state.picked.length === 1) return `> ${shows(data.total)} played it${where}.`;
  if (data.full_matches) {
    const rest = data.total - data.full_matches;
    return `> ${shows(data.full_matches)} played every song you picked${where}` +
      (rest ? `, ${rest} more played some.` : ".");
  }
  return `> no show played all of them${where}. ${shows(data.total)} played some; closest first:`;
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

/** The little label on the right of a row: is there a video? */
function videoBadge(badge, result) {
  if (result.videos_searched && result.videos.length) {
    badge.className = "row__video row__video--yes";
    badge.textContent = result.videos.some((v) => v.full_show) ? "▶ FULL SHOW" : "▶ VIDEO";
  } else if (result.videos_searched) {
    badge.className = "row__video row__video--no";
    badge.textContent = "NO VIDEO";
  } else {
    badge.className = "row__video row__video--unknown";
    badge.textContent = "VIDEO ?";
  }
}

function resultRow(result, rank, pickedNames) {
  const { show } = result;
  const percent = Math.round(result.coverage * 100);
  const place = [show.city, show.country].filter(Boolean).join(", ");
  const bodyId = `show-${show.id}`;
  const badge = el("span");
  videoBadge(badge, result);

  const head = el(
    "button",
    { type: "button", class: "row__head", "aria-expanded": "false", "aria-controls": bodyId },
    el("span", { class: "row__rank" }, String(rank).padStart(2, "0")),
    el("time", { class: "row__date", datetime: show.date }, formatDate(show.date)),
    el(
      "span",
      { class: "row__where" },
      el("span", { class: "row__venue" }, show.venue || show.city || "Unknown venue"),
      el("span", { class: "row__place" }, place, show.tour ? ` · ${show.tour}` : ""),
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
      result.matched.map((name) => el("li", { class: "song hit" }, name)),
      result.missing.map((name) =>
        el("li", { class: "song miss" }, el("span", { class: "visually-hidden" }, "not played: "), name),
      ),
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
      el("a", { href: show.setlist_url, target: "_blank", rel: "noopener" }, "Setlist on setlist.fm ↗"),
    ),
  );
  return el("div", { class: "details" }, info, videoSection(result, onVideos));
}

/** The show's full setlist, your picks highlighted. Loaded when the row opens. */
function setlistPanel(showId, pickedNames, songCount) {
  const list = el("ol", { class: "setlist" }, el("li", { class: "encore" }, "loading…"));
  api(`/api/shows/${encodeURIComponent(showId)}`)
    .then((data) => {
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
    })
    .catch((error) => fill(list, el("li", { class: "encore" }, `couldn't load: ${error.message}`)));
  return el("div", { class: "setlist-box" }, el("h3", {}, `Setlist (${songCount} songs)`), list);
}

// ---- videos ---------------------------------------------------------------------

function videoSection(result, onVideos) {
  const box = el("div", { class: "videos" });
  if (result.videos_searched) renderVideos(box, result.videos, result.matched);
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
    renderVideos(box, data.videos, matched);
    onVideos?.(data.videos);
  } catch (error) {
    fill(box, el("p", { class: "video-note" }, `> couldn't search youtube: ${error.message}`));
  }
}

function renderVideos(box, videos, matched, skipped = 0) {
  const note = skipped
    ? el("p", { class: "video-note" }, `> skipped ${skipped} video(s) YouTube won't play outside its site.`)
    : null;
  if (!videos.length) {
    fill(box, note, el("div", { class: "no-video" }, "No video of this show found on YouTube."));
    return;
  }
  const [best, ...others] = videos;
  // If YouTube refuses to play the best one here, move on to the next.
  const onUnplayable = () => renderVideos(box, others, matched, skipped + 1);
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
    el(
      "details",
      { class: "why" },
      el("summary", {}, `why this video? (score ${video.score.toFixed(2)}, ${video.channel})`),
      el("ul", {}, video.reasons.map((r) => el("li", {}, r))),
    ),
  );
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
    most ? row("Most played", `${most.name} (${most.play_count})`) : null,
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
  };
  try {
    const [songs, facets, health] = await Promise.all([
      api("/api/songs"),
      api("/api/filters"),
      api("/api/health"),
    ]);
    state.songs = songs;
    setupFilters(facets);
    showStats(songs, facets, health);
  } catch (error) {
    setStatus(el("p", { class: "error" }, `> couldn't load songs: ${error.message}`));
    return;
  }
  state.byId = new Map(state.songs.map((s) => [s.id, s]));
  const fromUrl = (params.get("songs") || "")
    .split(",")
    .map(Number)
    .filter((id) => state.byId.has(id));
  state.picked = [...new Set(fromUrl)].slice(0, MAX_PICKS);
  renderPicked();
  search();
}

init();
