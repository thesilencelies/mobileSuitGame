// Reactive deckbuilder state store with localStorage draft auto-save.

import { cardRestriction, evaluateDeck } from './rules.js';

const DRAFT_KEY = 'netframe.deckbuilder.draft.v1';

class DeckBuilderState {
  constructor() {
    this.catalogue = null;      // payload from GET /api/catalogue
    this.frameName = '';
    this.deckName = '';
    this.activeLocalId = '';    // set when loaded/saved as a local deck
    this.activeRepoName = '';   // set when loaded/saved as a repo deck
    this.cards = [];            // list of "{Group}_{Name}" keys (preserves order)
    this.openingHand = [];      // list of up to 7 "{Group}_{Name}" keys
    this.selectedPilot = '';    // pilot group currently shown in Loadout tab

    // UI filter & view state
    this.activeTab = 'frame';
    this.factionFilter = 'All';
    this.weaponFilter = 'all';
    this.weaponSearch = '';
    this.expandedWeapons = new Set();
    this.cardsViewMode = 'list'; // 'list' | 'grid'
    this.browseOpen = false;
    this.browseType = 'all';
    this.browseSearch = '';

    this._listeners = new Set();
  }

  subscribe(fn) {
    this._listeners.add(fn);
    return () => this._listeners.delete(fn);
  }

  emit({ saveDraft = true } = {}) {
    if (saveDraft) this._persistDraft();
    for (const fn of this._listeners) fn(this);
  }

  initCatalogue(cat) {
    this.catalogue = cat;
    const restored = this._restoreDraft();
    if (!restored && cat.frames.length) {
      this.frameName = cat.frames[0].name;
      this.deckName = `${this.frameName} Custom`;
    }
    this._syncSelectedPilotFromDeck();
  }

  get frame() {
    if (!this.catalogue) return null;
    return this.catalogue.framesByName[this.frameName] || null;
  }

  get cardMap() {
    return (this.catalogue && this.catalogue.cards) || {};
  }

  evaluate() {
    if (!this.catalogue) return null;
    return evaluateDeck(
      this.frame,
      this.cards,
      this.openingHand,
      this.cardMap,
      this.catalogue.maxPilotCards || 4,
      this.catalogue.openingHandSize || 7,
    );
  }

  setDeckName(name) {
    this.deckName = name;
    this.emit();
  }

  setFrame(frameName, { stripIncompatible = true } = {}) {
    if (!this.catalogue || !this.catalogue.framesByName[frameName]) return;
    const prevName = this.frameName;
    this.frameName = frameName;
    if (!this.deckName || this.deckName === `${prevName} Custom`) {
      this.deckName = `${frameName} Custom`;
    }
    this.activeRepoName = this.catalogue.framesByName[frameName].defaultDeckName || '';

    if (stripIncompatible && prevName && prevName !== frameName) {
      const nextFrame = this.frame;
      this.cards = this.cards.filter((k) => {
        const c = this.cardMap[k];
        return c && !cardRestriction(c, nextFrame);
      });
      this._pruneOpeningHand();
    }
    this.emit();
  }

  loadDeckData({ frame, name, cards, openingHand, localId = '', repoName = '' }) {
    if (frame && this.catalogue && this.catalogue.framesByName[frame]) {
      this.frameName = frame;
    }
    this.deckName = name || (this.frame ? `${this.frame.name} Custom` : 'Custom Deck');
    this.cards = (cards || []).filter((k) => Boolean(this.cardMap[k]));
    this.openingHand = (openingHand || []).filter((k) => Boolean(this.cardMap[k]));
    this._pruneOpeningHand();
    this.activeLocalId = localId || '';
    this.activeRepoName = repoName || (this.frame ? this.frame.defaultDeckName : '');
    this._syncSelectedPilotFromDeck();
    this.emit();
  }

  clearDeck() {
    this.cards = [];
    this.openingHand = [];
    this.selectedPilot = '';
    this.emit();
  }

  cardCount(key) {
    let n = 0;
    for (const k of this.cards) if (k === key) n++;
    return n;
  }

  handCount(key) {
    let n = 0;
    for (const k of this.openingHand) if (k === key) n++;
    return n;
  }

  addCard(key, delta = 1) {
    const card = this.cardMap[key];
    if (!card || delta === 0) return;

    if (delta > 0) {
      for (let i = 0; i < delta; i++) {
        // Pilot switching / cap guard: keep single pilot & no duplicates.
        if (card.type === 'pilot') {
          if (this.cardCount(key) >= 1) break;
          if (this.selectedPilot && this.selectedPilot !== card.group) {
            this.cards = this.cards.filter((k) => {
              const c = this.cardMap[k];
              return !c || c.type !== 'pilot' || c.group === card.group;
            });
          }
          this.selectedPilot = card.group;
        }
        // Frame cards: max 1 copy each
        if (card.type === 'frame' && this.cardCount(key) >= 1) break;
        this.cards.push(key);
      }
    } else {
      let toRemove = -delta;
      for (let i = this.cards.length - 1; i >= 0 && toRemove > 0; i--) {
        if (this.cards[i] === key) {
          this.cards.splice(i, 1);
          toRemove--;
        }
      }
    }
    this._pruneOpeningHand();
    this._syncSelectedPilotFromDeck();
    this.emit();
  }

  /** Set the number of weapon slots equipped for a weapon/drone group. */
  setWeaponGroupSlots(groupName, targetSlots) {
    if (!this.catalogue) return;
    const wg = this.catalogue.weaponGroups.find((w) => w.group === groupName);
    if (!wg) return;
    const next = Math.max(0, targetSlots);

    if (next === 0) {
      const set = new Set(wg.cards);
      this.cards = this.cards.filter((k) => !set.has(k));
    } else {
      // Current slots = max copy count of any card in this group
      let curSlots = 0;
      for (const k of wg.cards) curSlots = Math.max(curSlots, this.cardCount(k));

      if (next > curSlots) {
        // Equipping another slot: add 1 copy of every card in the group per added slot
        const addCount = next - curSlots;
        for (let s = 0; s < addCount; s++) {
          for (const k of wg.cards) this.cards.push(k);
        }
      } else if (next < curSlots) {
        // Reducing slots: cap each card in the group at `next`
        const keptCounts = {};
        this.cards = this.cards.filter((k) => {
          if (!wg.cards.includes(k)) return true;
          const seen = keptCounts[k] || 0;
          if (seen < next) {
            keptCounts[k] = seen + 1;
            return true;
          }
          return false;
        });
      }
    }
    this._pruneOpeningHand();
    this.emit();
  }

  /** Switch active pilot archetype. Clears cards from any other pilot. */
  selectPilot(pilotGroup) {
    this.selectedPilot = pilotGroup || '';
    this.cards = this.cards.filter((k) => {
      const c = this.cardMap[k];
      if (!c || c.type !== 'pilot') return true;
      return pilotGroup && c.group === pilotGroup;
    });
    this._pruneOpeningHand();
    this.emit();
  }

  // Opening hand operations
  addToHand(key) {
    const target = (this.catalogue && this.catalogue.openingHandSize) || 7;
    if (this.openingHand.length >= target) return false;
    if (this.handCount(key) >= this.cardCount(key)) return false;
    this.openingHand.push(key);
    this.emit();
    return true;
  }

  removeFromHand(key) {
    const idx = this.openingHand.lastIndexOf(key);
    if (idx === -1) return false;
    this.openingHand.splice(idx, 1);
    this.emit();
    return true;
  }

  removeHandSlot(index) {
    if (index < 0 || index >= this.openingHand.length) return;
    this.openingHand.splice(index, 1);
    this.emit();
  }

  setOpeningHand(keys) {
    this.openingHand = (keys || []).filter((k) => Boolean(this.cardMap[k]));
    this._pruneOpeningHand();
    this.emit();
  }

  clearHand() {
    this.openingHand = [];
    this.emit();
  }

  _pruneOpeningHand() {
    const deckCounts = {};
    for (const k of this.cards) deckCounts[k] = (deckCounts[k] || 0) + 1;
    const used = {};
    const pruned = [];
    for (const k of this.openingHand) {
      const have = deckCounts[k] || 0;
      const take = used[k] || 0;
      if (take < have) {
        used[k] = take + 1;
        pruned.push(k);
      }
    }
    this.openingHand = pruned;
  }

  _syncSelectedPilotFromDeck() {
    for (const k of this.cards) {
      const c = this.cardMap[k];
      if (c && c.type === 'pilot') {
        this.selectedPilot = c.group;
        return;
      }
    }
  }

  _persistDraft() {
    try {
      localStorage.setItem(DRAFT_KEY, JSON.stringify({
        frameName: this.frameName,
        deckName: this.deckName,
        activeLocalId: this.activeLocalId,
        activeRepoName: this.activeRepoName,
        cards: this.cards,
        openingHand: this.openingHand,
        selectedPilot: this.selectedPilot,
      }));
    } catch { /* ignore private mode / quota errors */ }
  }

  _restoreDraft() {
    try {
      const raw = localStorage.getItem(DRAFT_KEY);
      if (!raw) return false;
      const saved = JSON.parse(raw);
      if (!saved || !saved.frameName || !this.catalogue.framesByName[saved.frameName]) {
        return false;
      }
      this.frameName = saved.frameName;
      this.deckName = saved.deckName || `${saved.frameName} Custom`;
      this.activeLocalId = saved.activeLocalId || '';
      this.activeRepoName = saved.activeRepoName || '';
      this.cards = (saved.cards || []).filter((k) => Boolean(this.cardMap[k]));
      this.openingHand = (saved.openingHand || []).filter((k) => Boolean(this.cardMap[k]));
      this.selectedPilot = saved.selectedPilot || '';
      this._pruneOpeningHand();
      return true;
    } catch {
      return false;
    }
  }
}

export const state = new DeckBuilderState();
