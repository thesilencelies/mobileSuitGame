// Transport seam for the NetFrame Deckbuilder.

async function request(path, options = {}) {
  const res = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    ...options,
  });
  const text = await res.text();
  let body = null;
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
  getHealth: () => request('/api/health'),
  getCatalogue: () => request('/api/catalogue'),
  validate: (frame, cards, openingHand) =>
    post('/api/validate', { frame, cards, openingHand }),
  suggestHand: (cards) =>
    post('/api/suggest-hand', { cards }),

  // Local decks (shared with playtest)
  listLocalDecks: () => request('/api/local-decks'),
  getLocalDeck: (id) => request(`/api/local-decks/${encodeURIComponent(id)}`),
  saveLocalDeck: (id, payload) =>
    post(`/api/local-decks/${encodeURIComponent(id)}`, payload),
  deleteLocalDeck: (id) =>
    request(`/api/local-decks/${encodeURIComponent(id)}`, { method: 'DELETE' }),

  // Repo decks (decks/ & decks/hands/)
  listRepoDecks: () => request('/api/repo-decks'),
  getRepoDeck: (name) => request(`/api/repo-decks/${encodeURIComponent(name)}`),
  saveRepoDeck: (name, payload) =>
    post(`/api/repo-decks/${encodeURIComponent(name)}`, payload),

  cardImageUrl(key, width = 240) {
    return `/api/card-image/${encodeURIComponent(key)}?w=${width}`;
  },
};
