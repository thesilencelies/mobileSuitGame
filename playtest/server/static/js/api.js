// THE TRANSPORT SEAM.
//
// This is the only module in the client that talks to the outside world. No
// view calls `fetch` (or anything else) directly -- they all go through the
// `api` object below. That is deliberate: the engine currently sits behind
// HTTP on localhost, but if it ever has to run *inside* the browser instead
// (Pyodide, a JS port, whatever), replacing this one file is the entire job.
// Everything else in the client only knows these method names and the shape of
// the JSON that comes back.
//
// The contract, in full:
//
//   getHealth()                     -> {ok, build, cardData, commit, frames, ai, ...}
//   getCatalogue()                  -> {"{Group}_{Name}": cardJson, ...}
//   getFrames()                     -> {frameName: frameJson, ...}
//   getDecks()                      -> {decks: [...]}
//   getAiParams()                   -> {source, params: [...], presets: {...}}
//   newGame(config)                 -> {gameId, view}
//   getState(gameId)                -> view
//   sendCommand(gameId, kind, payload) -> view
//   undo(gameId)                    -> view
//   getLog(gameId)                  -> {gameId, log}
//   exportGame(gameId)              -> the whole game as one JSON document
//   getThreat(gameId, frameId, at)  -> {reach, los, from, movement, ...}
//   setAiParams(gameId, params)     -> view
//   cardImageUrl(key, width)        -> a URL the client can put in an <img>
//   terrainImageUrl(cardName)       -> the terrain card's playable grid
//   tokenImageUrl(kind, hp, card)   -> the piece art for a token at that hp
//   frameImageUrl(frameName)        -> the frame's standee, cut out of its art
//
// Nothing here may reference an external host: the app has to work with no
// network at all.

const BASE = '';                 // same origin, relative -- never an absolute host

async function request(path, options = {}) {
  const res = await fetch(BASE + path, {
    headers: { 'Content-Type': 'application/json' },
    ...options,
  });
  let body = null;
  const text = await res.text();
  if (text) {
    try { body = JSON.parse(text); } catch { body = { detail: text }; }
  }
  if (!res.ok) {
    const detail = (body && (body.detail || body.error)) || res.statusText;
    const err = new Error(typeof detail === 'string' ? detail : JSON.stringify(detail));
    err.status = res.status;
    err.body = body;
    throw err;
  }
  return body;
}

const post = (path, payload) =>
  request(path, { method: 'POST', body: JSON.stringify(payload || {}) });

export const api = {
  // -- static data ---------------------------------------------------
  getHealth: () => request('/api/health'),
  getCatalogue: () => request('/api/cards'),
  getFrames: () => request('/api/frames'),
  getDecks: () => request('/api/decks'),
  importLocalDeck: (payload) => post('/api/local-decks/import', payload),
  getAiParams: () => request('/api/ai/params'),
  getAiPolicies: () => request('/api/ai/policies'),
  saveLearnedPolicies: (payload) => post('/api/ai/policies/learned', payload),
  deleteLearnedPolicy: (key) =>
    request(`/api/ai/policies/learned/${encodeURIComponent(key)}`, { method: 'DELETE' }),

  // -- a game --------------------------------------------------------
  newGame: (config) => post('/api/game', config),
  getState: (gameId) => request(`/api/game/${gameId}`),

  // `attack_target`'s own payload has a `kind` key, which would collide with
  // the command kind, so every command goes in the nested form.
  // `replayMine` asks the server to record the player's own frames in the
  // replay as well as the AI's -- see "Watching the AI move" in the README.
  sendCommand: (gameId, kind, payload, opts = {}) =>
    post(`/api/game/${gameId}/command`,
      { kind, payload, ...(opts.replayMine ? { replayMine: true } : {}) }),

  undo: (gameId) => post(`/api/game/${gameId}/undo`),
  getLog: (gameId) => request(`/api/game/${gameId}/log`),
  // The shareable transcript: config, seed, the public log and every
  // command both seats made. The AI's card identities are redacted until
  // the game is over, so exporting mid-game cannot spoil its hand.
  exportGame: (gameId) => request(`/api/game/${gameId}/export`),
  // `at` asks what the frame would see from a tile it is only considering,
  // rather than from where it is standing.
  getThreat: (gameId, frameId, at = null) =>
    request(`/api/game/${gameId}/threat?frame=${encodeURIComponent(frameId)}`
      + (at ? `&x=${at.x}&y=${at.y}` : '')),
  setAiParams: (gameId, params) =>
    post(`/api/game/${gameId}/ai-params`, { aiParams: params }),

  cardImageUrl,
  terrainImageUrl,
  tokenImageUrl,
  frameImageUrl,
  elevationIconUrl,
  tileIconUrl,
};

// Card art is named "{Group}_{Name}.png" -- the same string as the engine's
// card key. Those filenames contain spaces, so the key must be encoded or the
// request 404s. `width` asks for a downscaled copy: never ship the 378x537
// print-density original to a phone.
export function cardImageUrl(key, width = 240) {
  return `/api/card-image/${encodeURIComponent(key)}?w=${width}`;
}

// Terrain and token art are plain static files rather than an API route: the
// board asks for up to twenty terrain cards at once and they never change, so
// they want to sit in the browser's cache like any other image. `assets.py`
// writes them under these names -- keep `slug` in step with `assets.slug`.
export function terrainImageUrl(cardName) {
  return `/static/terrain/${slug(cardName)}.jpg`;
}

// The numbered token art *is* the damage state: `Tower4` is untouched and
// `Tower1` is one hit from destroyed, and each Power Reactor has two states.
// `hp` picks the file; anything without states ignores it.
//
// A drone has no art of its own: it is whatever its card summoned, so the
// stem comes from the card's *group* -- a Gun Tower is a gun tower and not a
// swarm. `card` is the drone's card key, which the view puts on the token;
// `assets.drone_token_sources()` writes the files under the same slug.
export function tokenImageUrl(kind, hp, card = '') {
  const key = String(kind || '').toLowerCase();
  if (key === 'drone') {
    const group = String(card || '').split('_')[0];
    return group ? `/static/tokens/${slug(group)}.png` : null;
  }
  const stem = TOKEN_ART[key];
  if (!stem) return null;
  if (typeof stem === 'string') return `/static/tokens/${stem}.png`;
  const step = Math.max(1, Math.min(stem.states, Number(hp) || 1));
  return `/static/tokens/${stem.stem}${step}.png`;
}

// The glyphs the printed terrain card stamps in a marked tile's corner: one
// stacked cube per elevation level ("e1".."e3"), a boxed X for impassable
// ("imp"), a boxed triangle for an obstacle ("obs"), and the objective ("obj")
// and token-spawn ("tkn") marks.
const TILE_ICONS = new Set(['e1', 'e2', 'e3', 'imp', 'obs', 'obj', 'tkn']);

export function tileIconUrl(stem) {
  return TILE_ICONS.has(stem) ? `/static/tiles/${stem}.png` : null;
}

export function elevationIconUrl(level) {
  return tileIconUrl(`e${level}`);
}

// The standees: the mech itself, cut out of its artwork by `assets.py` and
// standing on its tile. Same `slug` rule as the terrain, keyed by the frame's
// name -- which is what a frame in the view carries.
export function frameImageUrl(frameName) {
  return `/static/frames/${slug(frameName)}.png`;
}

const TOKEN_ART = {
  tower: { stem: 'Tower', states: 4 },
  reactor: { stem: 'PowerPlant', states: 2 },
  shiny: 'Shiny',
  relic: 'Relic',
  fugitive: 'Fugitive',
  barricade: 'Barricade',
  gravitywell: 'GravityWell',
  portal: 'Portal',
  illusion: 'Illusion',
  real: 'Real',
  image: 'Image',
  cage: 'Cage',
  rebound: 'Rebound',
  storm: 'Storm',
  gang: 'Gangs',
  refugee: 'Refugees',
};

function slug(name) {
  return String(name || '').trim().replace(/[^A-Za-z0-9]+/g, '_')
    .replace(/^_+|_+$/g, '');
}
