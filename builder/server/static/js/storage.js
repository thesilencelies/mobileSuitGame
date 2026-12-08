// Save & Load modal: Local Decks (shared with Playtest), Repo decks/, and Device Files.

import { api } from './api.js';
import { escapeHtml } from './render.js';
import { state } from './state.js';

const $ = (id) => document.getElementById(id);

export class StorageModal {
  constructor(toastFn) {
    this.toast = toastFn;
    this.activeTab = 'local';
    this._bind();
  }

  _bind() {
    $('btn-close-storage').addEventListener('click', () => this.close());
    $('modal-storage').addEventListener('click', (e) => {
      if (e.target === $('modal-storage')) this.close();
    });

    for (const btn of document.querySelectorAll('.modal-tab')) {
      btn.addEventListener('click', () => this.switchTab(btn.dataset.stab));
    }

    $('local-filter-frame').addEventListener('change', () => this.refreshLocalList());

    // Local save
    $('btn-local-save').addEventListener('click', () => this._saveLocal());

    // Repo save
    $('repo-save-name').addEventListener('input', () => this._updateRepoHints());
    $('btn-repo-save').addEventListener('click', () => this._saveRepo());

    // Device file downloads
    $('btn-dl-json').addEventListener('click', () => this._downloadJson());
    $('btn-dl-csv').addEventListener('click', () => this._downloadDeckCsv());

    // Device file import
    $('btn-import-file').addEventListener('click', () => $('file-import-input').click());
    $('file-import-input').addEventListener('change', (e) => this._handleImportFile(e));
  }

  open(defaultTab = 'local') {
    $('modal-storage').hidden = false;
    const f = state.frame;
    $('local-save-name').value = state.deckName || (f ? `${f.name} Custom` : 'Custom Deck');
    $('repo-save-name').value = state.activeRepoName || (f ? f.defaultDeckName : '');
    this._updateRepoHints();
    this.switchTab(defaultTab);
    this.refreshLocalList();
    this.refreshRepoList();
  }

  close() {
    $('modal-storage').hidden = true;
  }

  switchTab(tab) {
    this.activeTab = tab;
    for (const btn of document.querySelectorAll('.modal-tab')) {
      btn.dataset.on = btn.dataset.stab === tab ? '1' : '0';
    }
    for (const name of ['local', 'repo', 'file']) {
      $(`spanel-${name}`).dataset.on = name === tab ? '1' : '0';
    }
  }

  _safeBaseName() {
    const raw = (state.deckName || state.activeRepoName || state.frameName || 'netframe_deck').trim();
    return raw.replace(/[^a-zA-Z0-9_-]+/g, '_').replace(/^_+|_+$/g, '') || 'netframe_deck';
  }

  _updateRepoHints() {
    const raw = $('repo-save-name').value.trim().replace(/\.csv$/i, '');
    const stem = raw ? (raw.startsWith('deck_') ? raw : `deck_${raw}`) : 'deck_<name>';
    $('repo-save-path-hint').innerHTML =
      `Writes <code>decks/${escapeHtml(stem)}.csv</code> (<code>card,is_opening_hand</code>).`;

    const ev = state.evaluate();
    const warn = $('repo-save-warning');
    const warnings = [];
    if (ev && !ev.deckLegal) {
      warnings.push(`Deck has ${ev.errors.length} legality issue(s): ${ev.errors[0]}`);
    }
    if (ev && !ev.handLegal && state.openingHand.length > 0) {
      warnings.push(ev.handErrors[0]);
    }
    if (warnings.length) {
      warn.hidden = false;
      warn.textContent = `Heads up: ${warnings.join(' · ')}`;
    } else {
      warn.hidden = true;
    }
  }

  async _saveLocal() {
    const f = state.frame;
    if (!f) {
      this.toast('Choose a frame first');
      return;
    }
    const name = ($('local-save-name').value || state.deckName || `${f.name} Custom`).trim();
    const id = name.toLowerCase().replace(/[^a-z0-9_-]+/g, '_').replace(/^_+|_+$/g, '') || 'custom_deck';
    try {
      const res = await api.saveLocalDeck(id, {
        name,
        frame: f.name,
        cards: state.cards,
        openingHand: state.openingHand,
      });
      state.deckName = res.name;
      state.activeLocalId = res.id;
      $('deck-name-input').value = res.name;
      state.emit();
      $('local-save-hint').textContent = `Saved locally as "${res.name}" — ready to pick in Playtest!`;
      this.toast(`Saved "${res.name}" locally`);
      this.refreshLocalList();
    } catch (err) {
      this.toast(`Save failed: ${err.message}`);
    }
  }

  async _saveRepo() {
    const f = state.frame;
    if (!f) {
      this.toast('Choose a frame first');
      return;
    }
    const name = ($('repo-save-name').value || f.defaultDeckName || '').trim();
    if (!name) {
      this.toast('Enter a deck filename');
      return;
    }
    const ev = state.evaluate();
    if (ev && !ev.deckLegal) {
      const proceed = window.confirm(
        `This deck has ${ev.errors.length} rule issue(s):\n\n• ${ev.errors.join('\n• ')}\n\nSave to decks/ anyway?`,
      );
      if (!proceed) return;
    }
    try {
      const res = await api.saveRepoDeck(name, {
        cards: state.cards,
        openingHand: state.openingHand,
      });
      state.activeRepoName = res.name;
      state.emit();
      this.toast(`Saved ${res.deckFile} (${res.handCount} opening hand)`);
      this.refreshRepoList();
    } catch (err) {
      this.toast(`Repo save failed: ${err.message}`);
    }
  }

  async refreshLocalList() {
    const host = $('local-decks-list');
    host.innerHTML = `<div class="empty-state">Loading local decks...</div>`;
    try {
      const res = await api.listLocalDecks();
      const onlyFrame = $('local-filter-frame').checked && state.frameName;
      const decks = (res.decks || []).filter((d) => !onlyFrame || d.frame === state.frameName);
      host.innerHTML = '';
      if (!decks.length) {
        host.innerHTML = `<div class="empty-state">No saved local decks${onlyFrame ? ` for ${escapeHtml(state.frameName)}` : ''} yet.</div>`;
        return;
      }
      for (const d of decks) {
        const row = document.createElement('div');
        row.className = 'saved-item';
        const statusTag = d.legal
          ? `<span class="tag ok">Legal</span>`
          : `<span class="tag warn">${d.errors.length} err</span>`;
        row.innerHTML = `
          <div class="saved-item-info">
            <div class="saved-item-name">${escapeHtml(d.name)} ${statusTag}</div>
            <div class="saved-item-meta">${escapeHtml(d.frame || 'Unknown')} · ${d.size} cards · hand ${d.handSize}</div>
          </div>
          <div class="saved-item-actions">
            <button class="btn sm" data-act="load" type="button">Load</button>
            <button class="btn danger sm" data-act="del" type="button" title="Delete local deck">✕</button>
          </div>
        `;
        row.querySelector('[data-act="load"]').addEventListener('click', async () => {
          try {
            const full = await api.getLocalDeck(d.id);
            state.loadDeckData({
              frame: full.frame,
              name: full.name,
              cards: full.cards,
              openingHand: full.openingHand,
              localId: full.id,
            });
            $('deck-name-input').value = state.deckName;
            this.close();
            this.toast(`Loaded "${full.name}"`);
          } catch (err) {
            this.toast(`Load failed: ${err.message}`);
          }
        });
        row.querySelector('[data-act="del"]').addEventListener('click', async () => {
          if (!window.confirm(`Delete local deck "${d.name}"?`)) return;
          try {
            await api.deleteLocalDeck(d.id);
            this.toast(`Deleted "${d.name}"`);
            this.refreshLocalList();
          } catch (err) {
            this.toast(`Delete failed: ${err.message}`);
          }
        });
        host.appendChild(row);
      }
    } catch (err) {
      host.innerHTML = `<div class="empty-state">Failed to load local decks: ${escapeHtml(err.message)}</div>`;
    }
  }

  async refreshRepoList() {
    const host = $('repo-decks-list');
    host.innerHTML = `<div class="empty-state">Loading repository decks...</div>`;
    try {
      const res = await api.listRepoDecks();
      const decks = res.decks || [];
      host.innerHTML = '';
      if (!decks.length) {
        host.innerHTML = `<div class="empty-state">No deck files found in decks/.</div>`;
        return;
      }
      for (const d of decks) {
        const row = document.createElement('div');
        row.className = 'saved-item';
        const statusTag = d.legal
          ? `<span class="tag ok">Legal</span>`
          : `<span class="tag warn">${d.errors.length} err</span>`;
        row.innerHTML = `
          <div class="saved-item-info">
            <div class="saved-item-name">${escapeHtml(d.frame || d.name)} ${statusTag}</div>
            <div class="saved-item-meta">${escapeHtml(d.filename)} · ${d.size} cards · hand ${d.handSize}</div>
          </div>
          <div class="saved-item-actions">
            <button class="btn sm" data-act="load" type="button">Load</button>
          </div>
        `;
        row.querySelector('[data-act="load"]').addEventListener('click', async () => {
          try {
            const full = await api.getRepoDeck(d.name);
            state.loadDeckData({
              frame: full.frame,
              name: full.frame || full.name,
              cards: full.cards,
              openingHand: full.openingHand,
              repoName: full.name,
            });
            $('deck-name-input').value = state.deckName;
            this.close();
            this.toast(`Loaded ${full.filename}`);
          } catch (err) {
            this.toast(`Load failed: ${err.message}`);
          }
        });
        host.appendChild(row);
      }
    } catch (err) {
      host.innerHTML = `<div class="empty-state">Failed to load repo decks: ${escapeHtml(err.message)}</div>`;
    }
  }

  _downloadJson() {
    const payload = {
      schema: 'netframe.deck/1',
      name: state.deckName || state.frameName || 'Custom Deck',
      frame: state.frameName,
      cards: state.cards,
      openingHand: state.openingHand,
      exported: new Date().toISOString(),
    };
    const blob = new Blob([JSON.stringify(payload, null, 2) + '\n'], {
      type: 'application/json;charset=utf-8',
    });
    triggerDownload(blob, `${this._safeBaseName()}.json`);
    this.toast('Downloaded JSON deck bundle');
  }

  _downloadDeckCsv() {
    const remaining = {};
    for (const k of state.openingHand) remaining[k] = (remaining[k] || 0) + 1;
    const lines = ['card,is_opening_hand'];
    for (const k of state.cards) {
      const inHand = remaining[k] > 0 ? 1 : 0;
      if (inHand) remaining[k] -= 1;
      const escaped = k.includes(',') || k.includes('"')
        ? `"${k.replace(/"/g, '""')}"`
        : k;
      lines.push(`${escaped},${inHand}`);
    }
    const text = lines.join('\n') + '\n';
    const filename = `${this._safeBaseName()}.csv`;
    const blob = new Blob([text], { type: 'text/csv;charset=utf-8' });
    triggerDownload(blob, filename);
    this.toast(`Downloaded ${filename}`);
  }

  _handleImportFile(event) {
    const file = event.target.files && event.target.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      try {
        const text = String(reader.result || '').trim();
        if (file.name.toLowerCase().endsWith('.json') || text.startsWith('{')) {
          const parsed = JSON.parse(text);
          if (!Array.isArray(parsed.cards)) {
            throw new Error('JSON file must contain a "cards" array');
          }
          state.loadDeckData({
            frame: parsed.frame || state.frameName,
            name: parsed.name || file.name.replace(/\.json$/i, ''),
            cards: parsed.cards,
            openingHand: parsed.openingHand || parsed.opening_hand || [],
          });
          $('deck-name-input').value = state.deckName;
          this.close();
          this.toast(`Imported "${state.deckName}"`);
        } else {
          // Unified 2-column (card,is_opening_hand) or legacy 1-column CSV
          const keys = [];
          const hand = [];
          let firstSeen = false;
          for (const rawLine of text.split(/\r?\n/)) {
            const line = rawLine.trim();
            if (!line || line.startsWith('#')) continue;
            const parts = line.split(',').map((s) => s.trim().replace(/^"(.*)"$/, '$1'));
            const col0 = parts[0] || '';
            const col1 = (parts[1] || '').toLowerCase();
            if (!firstSeen && (col0.toLowerCase() === 'card' || col0.toLowerCase() === 'card_name' || col0.toLowerCase() === 'name')
              && (!col1 || col1 === 'is_opening_hand' || col1 === 'opening_hand' || col1 === 'hand')) {
              firstSeen = true;
              continue;
            }
            firstSeen = true;
            const key = col0.startsWith('card/') ? col0.slice(5) : col0;
            if (!key) continue;
            keys.push(key);
            if (col1 === '1' || col1 === 'true' || col1 === 'yes' || col1 === 'y') {
              hand.push(key);
            }
          }
          const unknown = keys.filter((k) => !state.cardMap[k]);
          if (unknown.length) {
            throw new Error(`Unknown card(s): ${unknown.slice(0, 4).join(', ')}`);
          }
          state.loadDeckData({
            frame: state.frameName,
            name: file.name.replace(/\.csv$/i, ''),
            cards: keys,
            openingHand: hand,
          });
          $('deck-name-input').value = state.deckName;
          this.close();
          this.toast(`Imported ${keys.length} cards (${hand.length} opening hand) from ${file.name}`);
        }
      } catch (err) {
        this.toast(`Import error: ${err.message}`);
      }
    };
    reader.readAsText(file);
    event.target.value = '';
  }
}

function triggerDownload(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}
