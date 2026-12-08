// NetFrame Deckbuilder -- bootstrap and UI controller.

import { api } from './api.js';
import {
  renderBrowseList,
  renderBudget,
  renderCardDetailModal,
  renderCardsTab,
  renderFrameTab,
  renderHandTab,
  renderIssuesModal,
  renderLoadoutTab,
  setCardDetailHandler,
} from './render.js';
import { state } from './state.js';
import { StorageModal } from './storage.js';

const $ = (id) => document.getElementById(id);

let toastTimer = null;
function toast(msg) {
  const el = $('toast');
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 2600);
}

let storageModal = null;

async function boot() {
  storageModal = new StorageModal(toast);
  setCardDetailHandler(openCardModal);
  bindEvents();

  try {
    const catalogue = await api.getCatalogue();
    state.initCatalogue(catalogue);
    $('deck-name-input').value = state.deckName;

    // If starting completely blank on first visit, pre-load the selected frame's shipped deck
    // so the user immediately sees a working example they can customize.
    if (state.cards.length === 0 && state.frame && state.frame.defaultDeckName) {
      try {
        const shipped = await api.getRepoDeck(state.frame.defaultDeckName);
        state.loadDeckData({
          frame: shipped.frame || state.frame.name,
          name: `${state.frame.name} Custom`,
          cards: shipped.cards,
          openingHand: shipped.openingHand,
          repoName: shipped.name,
        });
        $('deck-name-input').value = state.deckName;
      } catch {
        // Fine if a frame has no shipped deck yet.
      }
    }

    state.subscribe(() => renderAll());
    renderAll();
  } catch (err) {
    toast(`Could not reach server: ${err.message}`);
  }
}

function renderAll() {
  const ev = state.evaluate();
  if (!ev) return;
  renderBudget(ev);
  if (state.activeTab === 'frame') renderFrameTab();
  else if (state.activeTab === 'loadout') renderLoadoutTab(ev);
  else if (state.activeTab === 'cards') renderCardsTab(ev);
  else if (state.activeTab === 'hand') renderHandTab(ev);
}

function switchTab(tab) {
  state.activeTab = tab;
  for (const btn of document.querySelectorAll('#bottom-nav .nav-tab')) {
    btn.dataset.active = btn.dataset.tab === tab ? '1' : '0';
  }
  for (const sec of document.querySelectorAll('.tab-view')) {
    sec.dataset.active = sec.id === `view-${tab}` ? '1' : '0';
  }
  renderAll();
  document.querySelector('.stage').scrollTop = 0;
}

function openCardModal(key) {
  renderCardDetailModal(key);
  $('modal-card').hidden = false;
}

function bindEvents() {
  // Deck name
  $('deck-name-input').addEventListener('input', (e) => {
    state.setDeckName(e.target.value);
  });

  // Top bar actions
  $('btn-save').addEventListener('click', () => storageModal.open('local'));
  $('btn-load').addEventListener('click', () => storageModal.open('repo'));
  $('pill-frame').addEventListener('click', () => switchTab('frame'));
  $('pill-status').addEventListener('click', () => {
    renderIssuesModal(state.evaluate());
    $('modal-issues').hidden = false;
  });

  // Bottom navigation
  for (const btn of document.querySelectorAll('#bottom-nav .nav-tab')) {
    btn.addEventListener('click', () => switchTab(btn.dataset.tab));
  }

  // Frame tab: Load shipped deck for the currently selected frame
  $('btn-load-shipped').addEventListener('click', async () => {
    const f = state.frame;
    if (!f) return;
    try {
      const shipped = await api.getRepoDeck(f.defaultDeckName);
      state.loadDeckData({
        frame: shipped.frame || f.name,
        name: f.name,
        cards: shipped.cards,
        openingHand: shipped.openingHand,
        repoName: shipped.name,
      });
      $('deck-name-input').value = state.deckName;
      toast(`Loaded ${f.name}'s shipped deck + hand`);
    } catch (err) {
      toast(`No shipped deck found: ${err.message}`);
    }
  });

  // Loadout tab: weapon filters & search
  $('weapon-search').addEventListener('input', (e) => {
    state.weaponSearch = e.target.value;
    if (state.activeTab === 'loadout') renderLoadoutTab(state.evaluate());
  });
  for (const chip of document.querySelectorAll('#weapon-type-filters .chip')) {
    chip.addEventListener('click', () => {
      state.weaponFilter = chip.dataset.wfilter;
      for (const c of document.querySelectorAll('#weapon-type-filters .chip')) {
        c.dataset.on = c.dataset.wfilter === state.weaponFilter ? '1' : '0';
      }
      renderLoadoutTab(state.evaluate());
    });
  }

  // Cards tab: view toggles & browse
  $('btn-cards-list').addEventListener('click', () => {
    state.cardsViewMode = 'list';
    state.browseOpen = false;
    renderCardsTab(state.evaluate());
  });
  $('btn-cards-grid').addEventListener('click', () => {
    state.cardsViewMode = 'grid';
    state.browseOpen = false;
    renderCardsTab(state.evaluate());
  });
  $('btn-cards-browse').addEventListener('click', () => {
    state.browseOpen = !state.browseOpen;
    renderCardsTab(state.evaluate());
  });
  $('btn-close-browse').addEventListener('click', () => {
    state.browseOpen = false;
    renderCardsTab(state.evaluate());
  });
  $('browse-search').addEventListener('input', (e) => {
    state.browseSearch = e.target.value;
    renderBrowseList(state.evaluate());
  });
  for (const chip of document.querySelectorAll('#browse-type-filters .chip')) {
    chip.addEventListener('click', () => {
      state.browseType = chip.dataset.btype;
      for (const c of document.querySelectorAll('#browse-type-filters .chip')) {
        c.dataset.on = c.dataset.btype === state.browseType ? '1' : '0';
      }
      renderBrowseList(state.evaluate());
    });
  }
  $('btn-clear-deck').addEventListener('click', () => {
    if (!state.cards.length) return;
    if (window.confirm('Clear all cards and opening hand from this deck?')) {
      state.clearDeck();
      toast('Deck cleared');
    }
  });

  // Hand tab: suggest & clear
  $('btn-suggest-hand').addEventListener('click', async () => {
    if (!state.cards.length) {
      toast('Add cards to your deck first');
      return;
    }
    try {
      const res = await api.suggestHand(state.cards);
      state.setOpeningHand(res.openingHand || []);
      toast(`Picked ${(res.openingHand || []).length} suggested opening hand cards`);
    } catch (err) {
      toast(`Could not suggest hand: ${err.message}`);
    }
  });
  $('btn-clear-hand').addEventListener('click', () => {
    state.clearHand();
    toast('Opening hand cleared');
  });

  // Issues modal
  $('btn-close-issues').addEventListener('click', () => { $('modal-issues').hidden = true; });
  $('modal-issues').addEventListener('click', (e) => {
    if (e.target === $('modal-issues')) $('modal-issues').hidden = true;
  });

  // Card detail modal
  $('btn-close-card').addEventListener('click', () => { $('modal-card').hidden = true; });
  $('modal-card').addEventListener('click', (e) => {
    if (e.target === $('modal-card')) $('modal-card').hidden = true;
  });
}

window.addEventListener('DOMContentLoaded', boot);
