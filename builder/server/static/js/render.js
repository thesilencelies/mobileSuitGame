// DOM rendering for all four deckbuilder tabs, live budget strip, and modals.

import { api } from './api.js';
import { ZONES, cardRestriction, weaponGroupRestriction } from './rules.js';
import { state } from './state.js';

const $ = (id) => document.getElementById(id);

export function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function fmtMove(mv) {
  const n = Number(mv || 0);
  if (n > 0) return `+${n}`;
  return String(n);
}

function fmtZones(map, isBlock = false, ranges = null) {
  const parts = [];
  for (const z of ZONES) {
    const v = Number((map && map[z]) || 0);
    if (v <= 0) continue;
    const short = z[0];
    if (isBlock) {
      parts.push(v >= 2 ? `${short}★` : short);
    } else {
      const r = ranges && Number(ranges[z] || 0);
      parts.push(r > 0 ? `${short}${v}@${r}` : `${short}${v}`);
    }
  }
  return parts.join(' ');
}

function cardSummaryStatsHtml(card) {
  const init = (card.initiative || []).join('/');
  const mv = fmtMove(card.movement);
  const atk = fmtZones(card.attacks, false, card.ranges);
  const blk = fmtZones(card.blocks, true);
  const bits = [
    `<span class="st-init">Init ${escapeHtml(init)}</span>`,
    `<span>Mv ${escapeHtml(mv)}</span>`,
  ];
  if (atk) bits.push(`<span class="st-atk">Atk ${escapeHtml(atk)}</span>`);
  if (blk) bits.push(`<span class="st-blk">Blk ${escapeHtml(blk)}</span>`);
  if (card.type === 'drone' && card.droneHealth) {
    bits.push(`<span>HP ${card.droneHealth} / Mv ${card.droneMovement}</span>`);
  }
  if (card.persistence === null) bits.push('<span>∞</span>');
  else if (card.persistence > 0) bits.push(`<span>Persist ${card.persistence}</span>`);
  return bits.join('');
}

let openCardDetailCb = () => {};
export function setCardDetailHandler(fn) { openCardDetailCb = fn; }

// ------------------------------------------------------------------ budget strip

export function renderBudget(ev) {
  if (!ev) return;
  const f = state.frame;
  const s = ev.stats;

  $('stat-frame-name').textContent = f ? f.name : 'Pick Frame';
  $('stat-cards').textContent = `${s.cardCount}/${s.deckSize}`;
  $('stat-weapons').textContent = `${s.weaponSlotsUsed}/${s.weaponSlotsMax}`;
  $('stat-boosters').textContent = `${s.boosterCount}/${s.boosterMax}`;
  $('stat-pilot').textContent = `${s.pilotCount}/${s.pilotMax}`;
  $('stat-hand').textContent = `${s.handCount}/${s.handTarget}`;

  setPillState('pill-cards', s.cardCount === s.deckSize ? 'ok' : (s.cardCount > s.deckSize ? 'err' : 'warn'));
  setPillState('pill-weapons', s.weaponSlotsUsed > s.weaponSlotsMax ? 'err' : (s.weaponSlotsUsed === s.weaponSlotsMax ? 'ok' : ''));
  setPillState('pill-boosters', s.boosterCount > s.boosterMax ? 'err' : (s.boosterCount === s.boosterMax && s.boosterMax > 0 ? 'ok' : ''));
  setPillState('pill-pilot', (s.pilotCount > s.pilotMax || s.pilotGroups.length > 1) ? 'err' : (s.pilotCount > 0 ? 'ok' : ''));
  setPillState('pill-hand', ev.handLegal ? 'ok' : 'warn');

  const totalIssues = ev.errors.length + ev.handErrors.length;
  const statusEl = $('stat-status');
  if (ev.legal) {
    statusEl.textContent = '✓ Legal';
    setPillState('pill-status', 'ok');
  } else if (ev.deckLegal) {
    statusEl.textContent = `Hand ${s.handCount}/${s.handTarget}`;
    setPillState('pill-status', 'warn');
  } else {
    statusEl.textContent = `⚠ ${totalIssues} issue${totalIssues === 1 ? '' : 's'}`;
    setPillState('pill-status', 'err');
  }

  $('nav-badge-cards').textContent = String(s.cardCount);
  $('nav-badge-hand').textContent = String(s.handCount);
}

function setPillState(id, stateVal) {
  const el = $(id);
  if (!el) return;
  if (stateVal) el.dataset.state = stateVal;
  else delete el.dataset.state;
}

// ------------------------------------------------------------------ Tab 1: Frame

export function renderFrameTab() {
  const cat = state.catalogue;
  if (!cat) return;
  const f = state.frame;

  // Selected frame hero card
  const summary = $('selected-frame-summary');
  if (f) {
    const extras = [];
    if (f.shield > 0) extras.push(`Shield ${f.shield}`);
    if ((f.keywords || []).includes('flying')) extras.push('Flying');
    if ((f.keywords || []).includes('deathstrike')) extras.push('Deathstrike');
    summary.innerHTML = `
      <div class="sf-art">
        <img src="${escapeHtml(f.standeeUrl)}" alt="${escapeHtml(f.name)}" onerror="this.style.display='none'">
      </div>
      <div class="sf-body">
        <div class="sf-title">${escapeHtml(f.name)}</div>
        <div class="sf-faction">${escapeHtml(f.faction)}</div>
        <div class="sf-stats">
          <span class="sf-stat">Deck <b>${f.deckSize}</b></span>
          <span class="sf-stat">Weapons <b>${f.weaponSlots}</b></span>
          <span class="sf-stat">Boosters <b>${f.boosterSlots}</b></span>
          <span class="sf-stat">Move <b>${f.movement}</b></span>
          <span class="sf-stat">Armour <b>${f.armour.High}/${f.armour.Mid}/${f.armour.Low}</b></span>
          ${extras.map((e) => `<span class="sf-stat">${escapeHtml(e)}</span>`).join('')}
        </div>
        <div class="sf-ability">${escapeHtml(f.ability || 'No special ability')}</div>
      </div>
    `;
  } else {
    summary.innerHTML = `<div class="empty-state">Choose a frame below to begin building a deck.</div>`;
  }

  // Faction filter pills
  const filterHost = $('frame-faction-filters');
  const factions = ['All', ...cat.factions];
  filterHost.innerHTML = '';
  for (const fac of factions) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'chip';
    btn.textContent = fac;
    if (state.factionFilter === fac) btn.dataset.on = '1';
    btn.addEventListener('click', () => {
      state.factionFilter = fac;
      renderFrameTab();
    });
    filterHost.appendChild(btn);
  }

  // Frame grid
  const grid = $('frame-grid');
  grid.innerHTML = '';
  const visible = cat.frames.filter(
    (fr) => state.factionFilter === 'All' || fr.faction === state.factionFilter,
  );
  for (const fr of visible) {
    const tile = document.createElement('button');
    tile.type = 'button';
    tile.className = 'frame-tile';
    if (f && fr.name === f.name) tile.dataset.on = '1';
    tile.innerHTML = `
      <div class="frame-tile-top">
        <img src="${escapeHtml(fr.standeeUrl)}" alt="" loading="lazy" onerror="this.style.display='none'">
        <div>
          <div class="frame-tile-name">${escapeHtml(fr.name)}</div>
          <div class="frame-tile-fac">${escapeHtml(fr.faction)}</div>
        </div>
      </div>
      <div class="frame-tile-meta">
        <span>Deck ${fr.deckSize}</span>
        <span>Wpn ${fr.weaponSlots}</span>
        <span>Bst ${fr.boosterSlots}</span>
        <span>Mv ${fr.movement}</span>
        <span>Arm ${fr.armour.High}/${fr.armour.Mid}/${fr.armour.Low}</span>
      </div>
      <div class="frame-tile-ab">${escapeHtml(fr.ability || '')}</div>
    `;
    tile.addEventListener('click', () => {
      state.setFrame(fr.name);
    });
    grid.appendChild(tile);
  }
}

// ------------------------------------------------------------------ Tab 2: Loadout

export function renderLoadoutTab(ev) {
  const cat = state.catalogue;
  if (!cat || !ev) return;
  const f = state.frame;
  const s = ev.stats;

  // Section meters
  const mWpn = $('meter-weapons');
  mWpn.textContent = `${s.weaponSlotsUsed} / ${s.weaponSlotsMax} slots`;
  mWpn.dataset.state = s.weaponSlotsUsed > s.weaponSlotsMax ? 'err' : (s.weaponSlotsUsed === s.weaponSlotsMax ? 'ok' : '');

  const mPlt = $('meter-pilot');
  mPlt.textContent = s.pilotGroups.length
    ? `${s.pilotGroups.join('/')} · ${s.pilotCount}/${s.pilotMax}`
    : `${s.pilotCount} / ${s.pilotMax}`;
  mPlt.dataset.state = (s.pilotCount > s.pilotMax || s.pilotGroups.length > 1) ? 'err' : (s.pilotCount > 0 ? 'ok' : '');

  const mBst = $('meter-boosters');
  mBst.textContent = `${s.boosterCount} / ${s.boosterMax}`;
  mBst.dataset.state = s.boosterCount > s.boosterMax ? 'err' : (s.boosterCount === s.boosterMax && s.boosterMax > 0 ? 'ok' : '');

  $('meter-basics').textContent = `${s.frameCardCount + s.basicCount} cards`;

  renderWeaponGroups(ev);
  renderPilotSection(ev);
  renderBoostersSection(ev);
  renderFrameAndBasicSection(ev);
}

function renderWeaponGroups(ev) {
  const cat = state.catalogue;
  const f = state.frame;
  const slotsByGroup = ev.stats.slotsByGroup;
  const query = state.weaponSearch.trim().toLowerCase();
  const list = $('weapon-group-list');
  list.innerHTML = '';

  const filtered = cat.weaponGroups.filter((wg) => {
    const equipped = (slotsByGroup[wg.group] || 0) > 0;
    if (state.weaponFilter === 'melee' && !wg.isMelee) return false;
    if (state.weaponFilter === 'ranged' && !wg.isRanged) return false;
    if (state.weaponFilter === 'drone' && wg.cardType !== 'drone') return false;
    if (state.weaponFilter === 'equipped' && !equipped) return false;
    if (query) {
      const hay = `${wg.group} ${wg.faction} ${wg.cards.join(' ')}`.toLowerCase();
      if (!hay.includes(query)) return false;
    }
    return true;
  });

  // Sort: equipped first, then legal for current frame, then alphabetical.
  filtered.sort((a, b) => {
    const eqA = (slotsByGroup[a.group] || 0) > 0 ? 1 : 0;
    const eqB = (slotsByGroup[b.group] || 0) > 0 ? 1 : 0;
    if (eqA !== eqB) return eqB - eqA;
    const lockA = weaponGroupRestriction(a, f) ? 1 : 0;
    const lockB = weaponGroupRestriction(b, f) ? 1 : 0;
    if (lockA !== lockB) return lockA - lockB;
    return a.group.localeCompare(b.group);
  });

  if (!filtered.length) {
    list.innerHTML = `<div class="empty-state">No weapons match this filter.</div>`;
    return;
  }

  for (const wg of filtered) {
    const slots = slotsByGroup[wg.group] || 0;
    const cardTotal = wg.cards.reduce((sum, k) => sum + (ev.counts[k] || 0), 0);
    const restriction = weaponGroupRestriction(wg, f);
    const expanded = state.expandedWeapons.has(wg.group);

    const wrap = document.createElement('div');
    wrap.className = 'weapon-group';
    if (slots > 0) wrap.dataset.equipped = '1';
    if (restriction) wrap.dataset.locked = '1';

    const tags = [];
    if (wg.cardType === 'drone') tags.push(`<span class="tag drone">Drone</span>`);
    else if (wg.isRanged && wg.isMelee) tags.push(`<span class="tag ranged">Ranged/Melee</span>`);
    else if (wg.isRanged) tags.push(`<span class="tag ranged">Ranged · R${wg.maxRange}</span>`);
    else tags.push(`<span class="tag melee">Melee</span>`);
    if (wg.faction) tags.push(`<span class="tag faction">${escapeHtml(wg.faction)}</span>`);
    if (restriction) tags.push(`<span class="tag warn">${escapeHtml(restriction)}</span>`);

    const atkSummary = ZONES.filter((z) => wg.attackZones[z] > 0).map((z) => z[0]).join('/');
    const blkSummary = ZONES.filter((z) => wg.blockZones[z] > 0).map((z) => z[0]).join('/');

    const head = document.createElement('div');
    head.className = 'wg-head';
    head.innerHTML = `
      <div class="wg-info">
        <div class="wg-title-row">
          <span class="wg-name">${escapeHtml(wg.group)}</span>
          ${tags.join('')}
        </div>
        <div class="wg-sub">
          <span>${cardTotal} card${cardTotal === 1 ? '' : 's'} in deck (${wg.cards.length}/slot)</span>
          <span>Init ${wg.minInit}${wg.maxInit !== wg.minInit ? `–${wg.maxInit}` : ''}</span>
          ${atkSummary ? `<span>Atk ${atkSummary}</span>` : ''}
          ${blkSummary ? `<span>Blk ${blkSummary}</span>` : ''}
          <span class="wg-chev">${expanded ? '▴ Hide cards' : '▾ Cards'}</span>
        </div>
      </div>
      <div class="stepper">
        <button class="step-btn" data-act="dec" type="button" aria-label="Remove weapon slot" ${slots <= 0 ? 'disabled' : ''}>−</button>
        <span class="step-val">${slots}</span>
        <button class="step-btn" data-act="inc" type="button" aria-label="Add weapon slot">+</button>
      </div>
    `;

    head.querySelector('.wg-info').addEventListener('click', () => {
      if (state.expandedWeapons.has(wg.group)) state.expandedWeapons.delete(wg.group);
      else state.expandedWeapons.add(wg.group);
      renderWeaponGroups(state.evaluate());
    });
    head.querySelector('[data-act="dec"]').addEventListener('click', (e) => {
      e.stopPropagation();
      state.setWeaponGroupSlots(wg.group, slots - 1);
    });
    head.querySelector('[data-act="inc"]').addEventListener('click', (e) => {
      e.stopPropagation();
      state.setWeaponGroupSlots(wg.group, slots + 1);
    });
    wrap.appendChild(head);

    if (expanded) {
      const inner = document.createElement('div');
      inner.className = 'wg-cards';
      for (const key of wg.cards) {
        inner.appendChild(buildCardRow(key, ev));
      }
      wrap.appendChild(inner);
    }
    list.appendChild(wrap);
  }
}

function renderPilotSection(ev) {
  const cat = state.catalogue;
  const selector = $('pilot-selector');
  selector.innerHTML = '';

  const noneChip = document.createElement('button');
  noneChip.type = 'button';
  noneChip.className = 'chip';
  noneChip.textContent = 'None';
  if (!state.selectedPilot) noneChip.dataset.on = '1';
  noneChip.addEventListener('click', () => state.selectPilot(''));
  selector.appendChild(noneChip);

  for (const p of cat.pilots) {
    const count = p.cards.reduce((sum, k) => sum + (ev.counts[k] || 0), 0);
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = 'chip';
    chip.textContent = count > 0 ? `${p.group} (${count})` : p.group;
    if (state.selectedPilot === p.group) chip.dataset.on = '1';
    chip.addEventListener('click', () => state.selectPilot(p.group));
    selector.appendChild(chip);
  }

  const list = $('pilot-card-list');
  list.innerHTML = '';
  const active = cat.pilots.find((p) => p.group === state.selectedPilot);
  if (!active) {
    list.innerHTML = `<div class="empty-state">Select a pilot archetype above to choose up to 4 pilot cards.</div>`;
    return;
  }
  for (const key of active.cards) {
    list.appendChild(buildCardRow(key, ev, { maxPerCard: 1 }));
  }
}

function renderBoostersSection(ev) {
  const cat = state.catalogue;
  const f = state.frame;
  const list = $('booster-card-list');
  list.innerHTML = '';
  const hint = $('boosters-hint');
  if (f && f.boosterSlots === 0) {
    hint.textContent = `${f.name} has 0 booster slots.`;
  } else {
    hint.textContent = `Up to ${f ? f.boosterSlots : 0} booster cards total (duplicates allowed).`;
  }
  for (const key of cat.boosters) {
    list.appendChild(buildCardRow(key, ev));
  }
}

function renderFrameAndBasicSection(ev) {
  const cat = state.catalogue;
  const f = state.frame;
  const frameWrap = $('faction-frame-cards-wrap');
  const frameList = $('frame-card-list');
  frameList.innerHTML = '';

  const matchingFrameCards = cat.frameCards.filter((k) => {
    const c = cat.cards[k];
    return c && (!c.faction || !f || c.faction === f.faction);
  });

  if (matchingFrameCards.length) {
    frameWrap.hidden = false;
    for (const key of matchingFrameCards) {
      frameList.appendChild(buildCardRow(key, ev, { maxPerCard: 1 }));
    }
  } else {
    frameWrap.hidden = true;
  }

  const basicList = $('basic-card-list');
  basicList.innerHTML = '';
  for (const key of cat.basics) {
    basicList.appendChild(buildCardRow(key, ev));
  }
}

function buildCardRow(key, ev, { maxPerCard = null, showGroup = false } = {}) {
  const card = state.cardMap[key];
  const count = ev.counts[key] || 0;
  const restriction = cardRestriction(card, state.frame);

  const row = document.createElement('div');
  row.className = 'card-row';
  if (count > 0) row.dataset.in = '1';
  if (restriction) row.dataset.locked = '1';

  const thumbBtn = document.createElement('button');
  thumbBtn.type = 'button';
  thumbBtn.className = 'card-mini-thumb';
  thumbBtn.title = `Inspect ${card.name}`;
  thumbBtn.innerHTML = `<img src="${api.cardImageUrl(key, 180)}" alt="${escapeHtml(card.name)}" loading="lazy" onerror="this.style.display='none'">`;
  thumbBtn.addEventListener('click', () => openCardDetailCb(key));

  const body = document.createElement('div');
  body.className = 'card-row-body';
  body.innerHTML = `
    <div class="card-row-top">
      <span class="card-row-name">${escapeHtml(card.name)}</span>
      ${showGroup ? `<span class="card-row-group">${escapeHtml(card.group)}</span>` : ''}
      ${restriction ? `<span class="tag warn">${escapeHtml(restriction)}</span>` : ''}
    </div>
    <div class="card-row-stats">${cardSummaryStatsHtml(card)}</div>
    ${card.cleanText ? `<div class="card-row-text">${escapeHtml(card.cleanText)}</div>` : ''}
  `;
  body.addEventListener('click', () => openCardDetailCb(key));

  const stepper = document.createElement('div');
  stepper.className = 'stepper';
  const atMax = maxPerCard !== null && count >= maxPerCard;
  stepper.innerHTML = `
    <button class="step-btn" data-act="dec" type="button" aria-label="Remove copy" ${count <= 0 ? 'disabled' : ''}>−</button>
    <span class="step-val">${count}</span>
    <button class="step-btn" data-act="inc" type="button" aria-label="Add copy" ${atMax ? 'disabled' : ''}>+</button>
  `;
  stepper.querySelector('[data-act="dec"]').addEventListener('click', () => state.addCard(key, -1));
  stepper.querySelector('[data-act="inc"]').addEventListener('click', () => state.addCard(key, 1));

  row.append(thumbBtn, body, stepper);
  return row;
}

// ------------------------------------------------------------------ Tab 3: Cards

export function renderCardsTab(ev) {
  if (!ev || !state.catalogue) return;
  const s = ev.stats;

  // Analytics summary
  $('deck-analytics').innerHTML = `
    <div class="row-between">
      <h2>Deck Profile</h2>
      <span class="hint">${s.meleeAttacks} melee · ${s.rangedAttacks} ranged</span>
    </div>
    <div class="analytics-grid">
      <div class="an-box">
        <div class="an-k">Attack H/M/L</div>
        <div class="an-v">${s.attackZones.High} / ${s.attackZones.Mid} / ${s.attackZones.Low}</div>
        <div class="an-sub">cards attacking</div>
      </div>
      <div class="an-box">
        <div class="an-k">Block H/M/L</div>
        <div class="an-v">${s.blockZones.High} / ${s.blockZones.Mid} / ${s.blockZones.Low}</div>
        <div class="an-sub">super: ${s.superBlockZones.High}/${s.superBlockZones.Mid}/${s.superBlockZones.Low}</div>
      </div>
      <div class="an-box">
        <div class="an-k">Speed / Move</div>
        <div class="an-v">${s.avgInitiative} / ${s.avgMovement >= 0 ? `+${s.avgMovement}` : s.avgMovement}</div>
        <div class="an-sub">avg init / mv</div>
      </div>
    </div>
  `;

  $('cards-tab-hint').textContent =
    `${s.cardCount} / ${s.deckSize} cards (${Object.keys(ev.counts).length} unique)`;
  $('btn-cards-list').dataset.on = state.cardsViewMode === 'list' && !state.browseOpen ? '1' : '0';
  $('btn-cards-grid').dataset.on = state.cardsViewMode === 'grid' && !state.browseOpen ? '1' : '0';
  $('btn-cards-browse').dataset.on = state.browseOpen ? '1' : '0';
  $('browse-cards-panel').hidden = !state.browseOpen;

  const container = $('deck-cards-container');
  container.innerHTML = '';

  const uniqueKeys = Object.keys(ev.counts);
  if (!uniqueKeys.length) {
    container.innerHTML = `<div class="empty-state">No cards yet. Use the <b>Loadout</b> tab or <b>+ Browse</b> to add cards.</div>`;
  } else {
    const categories = [
      { label: 'Weapons & Drones', types: new Set(['weapon', 'drone']) },
      { label: 'Pilot', types: new Set(['pilot']) },
      { label: 'Boosters', types: new Set(['booster']) },
      { label: 'Faction Frame', types: new Set(['frame']) },
      { label: 'Basic', types: new Set(['basic']) },
    ];
    for (const catDef of categories) {
      const keys = uniqueKeys
        .filter((k) => state.cardMap[k] && catDef.types.has(state.cardMap[k].type))
        .sort((a, b) => a.localeCompare(b));
      if (!keys.length) continue;
      const totalInCat = keys.reduce((acc, k) => acc + ev.counts[k], 0);
      const head = document.createElement('div');
      head.className = 'deck-cat-head';
      head.innerHTML = `<span>${catDef.label}</span><span>${totalInCat}</span>`;
      container.appendChild(head);

      if (state.cardsViewMode === 'grid') {
        const grid = document.createElement('div');
        grid.className = 'card-art-grid';
        for (const key of keys) {
          grid.appendChild(buildArtTile(key, ev));
        }
        container.appendChild(grid);
      } else {
        const list = document.createElement('div');
        list.className = 'card-rows';
        for (const key of keys) {
          const c = state.cardMap[key];
          const maxC = (c.type === 'pilot' || c.type === 'frame') ? 1 : null;
          list.appendChild(buildCardRow(key, ev, { maxPerCard: maxC, showGroup: true }));
        }
        container.appendChild(list);
      }
    }
  }

  if (state.browseOpen) renderBrowseList(ev);
}

function buildArtTile(key, ev) {
  const card = state.cardMap[key];
  const count = ev.counts[key] || 0;
  const maxPerCard = (card.type === 'pilot' || card.type === 'frame') ? 1 : null;
  const tile = document.createElement('div');
  tile.className = 'art-tile';
  tile.innerHTML = `
    <img src="${api.cardImageUrl(key, 240)}" alt="${escapeHtml(card.name)}" loading="lazy">
    ${count > 1 ? `<span class="art-count-pill">×${count}</span>` : ''}
    <div class="art-tile-bar">
      <button class="step-btn" data-act="dec" type="button">−</button>
      <span class="step-val">${count}</span>
      <button class="step-btn" data-act="inc" type="button" ${maxPerCard !== null && count >= maxPerCard ? 'disabled' : ''}>+</button>
    </div>
  `;
  tile.querySelector('img').addEventListener('click', () => openCardDetailCb(key));
  tile.querySelector('[data-act="dec"]').addEventListener('click', () => state.addCard(key, -1));
  tile.querySelector('[data-act="inc"]').addEventListener('click', () => state.addCard(key, 1));
  return tile;
}

export function renderBrowseList(ev) {
  if (!state.catalogue || !ev) return;
  const list = $('browse-cards-list');
  list.innerHTML = '';
  const q = state.browseSearch.trim().toLowerCase();
  const allCards = Object.values(state.cardMap).filter((c) => {
    if (state.browseType !== 'all' && c.type !== state.browseType) return false;
    if (q) {
      const hay = `${c.name} ${c.group} ${c.faction} ${c.cleanText} ${(c.keywords || []).join(' ')}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
  allCards.sort((a, b) => {
    const la = cardRestriction(a, state.frame) ? 1 : 0;
    const lb = cardRestriction(b, state.frame) ? 1 : 0;
    if (la !== lb) return la - lb;
    return a.key.localeCompare(b.key);
  });
  if (!allCards.length) {
    list.innerHTML = `<div class="empty-state">No cards match that search.</div>`;
    return;
  }
  for (const c of allCards) {
    const maxC = (c.type === 'pilot' || c.type === 'frame') ? 1 : null;
    list.appendChild(buildCardRow(c.key, ev, { maxPerCard: maxC, showGroup: true }));
  }
}

// ------------------------------------------------------------------ Tab 4: Opening Hand

export function renderHandTab(ev) {
  if (!ev || !state.catalogue) return;
  const s = ev.stats;

  const meter = $('meter-hand');
  meter.textContent = `${s.handCount} / ${s.handTarget}`;
  meter.dataset.state = ev.handLegal ? 'ok' : '';

  const slotsHost = $('hand-slots');
  slotsHost.innerHTML = '';
  for (let i = 0; i < s.handTarget; i++) {
    const key = state.openingHand[i];
    const slot = document.createElement('button');
    slot.type = 'button';
    slot.className = 'hand-slot';
    if (key && state.cardMap[key]) {
      slot.dataset.filled = '1';
      slot.title = `Remove ${state.cardMap[key].name} from opening hand`;
      slot.innerHTML = `
        <img src="${api.cardImageUrl(key, 180)}" alt="${escapeHtml(state.cardMap[key].name)}">
        <span class="hand-slot-x">×</span>
      `;
      slot.addEventListener('click', () => state.removeHandSlot(i));
    } else {
      slot.textContent = String(i + 1);
      slot.disabled = true;
    }
    slotsHost.appendChild(slot);
  }

  const poolHost = $('hand-pool-list');
  poolHost.innerHTML = '';
  const uniqueKeys = Object.keys(ev.counts).sort((a, b) => {
    // Show cards already in hand or high utility first, grouped cleanly
    const typeOrder = { booster: 0, drone: 1, pilot: 2, frame: 3, weapon: 4, basic: 5 };
    const ta = typeOrder[state.cardMap[a]?.type] ?? 9;
    const tb = typeOrder[state.cardMap[b]?.type] ?? 9;
    if (ta !== tb) return ta - tb;
    return a.localeCompare(b);
  });

  if (!uniqueKeys.length) {
    poolHost.innerHTML = `<div class="empty-state">Add cards to your deck first, then pick your 7-card opening hand here.</div>`;
    return;
  }

  for (const key of uniqueKeys) {
    const card = state.cardMap[key];
    const inDeck = ev.counts[key] || 0;
    const inHand = ev.handCounts[key] || 0;
    const canAdd = inHand < inDeck && state.openingHand.length < s.handTarget;

    const row = document.createElement('div');
    row.className = 'card-row';
    if (inHand > 0) row.dataset.in = '1';

    const thumbBtn = document.createElement('button');
    thumbBtn.type = 'button';
    thumbBtn.className = 'card-mini-thumb';
    thumbBtn.innerHTML = `<img src="${api.cardImageUrl(key, 180)}" alt="${escapeHtml(card.name)}" loading="lazy">`;
    thumbBtn.addEventListener('click', () => openCardDetailCb(key));

    const body = document.createElement('div');
    body.className = 'card-row-body';
    body.innerHTML = `
      <div class="card-row-top">
        <span class="card-row-name">${escapeHtml(card.name)}</span>
        <span class="card-row-group">${escapeHtml(card.group)}</span>
      </div>
      <div class="card-row-stats">${cardSummaryStatsHtml(card)}</div>
      ${card.cleanText ? `<div class="card-row-text">${escapeHtml(card.cleanText)}</div>` : ''}
    `;
    body.addEventListener('click', () => openCardDetailCb(key));

    const stepper = document.createElement('div');
    stepper.className = 'stepper';
    stepper.innerHTML = `
      <button class="step-btn" data-act="dec" type="button" ${inHand <= 0 ? 'disabled' : ''}>−</button>
      <span class="step-val sub">${inHand}/${inDeck}</span>
      <button class="step-btn" data-act="inc" type="button" ${!canAdd ? 'disabled' : ''}>+</button>
    `;
    stepper.querySelector('[data-act="dec"]').addEventListener('click', () => state.removeFromHand(key));
    stepper.querySelector('[data-act="inc"]').addEventListener('click', () => state.addToHand(key));

    row.append(thumbBtn, body, stepper);
    poolHost.appendChild(row);
  }
}

// ------------------------------------------------------------------ Modals

export function renderIssuesModal(ev) {
  const body = $('issues-body');
  if (!ev) return;
  const parts = [];
  if (ev.deckLegal) {
    parts.push(`<p class="issue-ok">✓ Deck construction is legal for ${escapeHtml(state.frame?.name || '')}.</p>`);
  } else {
    parts.push(`<h3 class="subhead">Deck Rules (${ev.errors.length})</h3>`);
    parts.push(`<ul class="issue-list">${ev.errors.map((e) => `<li class="issue-err">${escapeHtml(e)}</li>`).join('')}</ul>`);
  }
  if (ev.handLegal) {
    parts.push(`<p class="issue-ok mt-6">✓ Opening hand is ready (${ev.stats.handCount}/${ev.stats.handTarget}).</p>`);
  } else {
    parts.push(`<h3 class="subhead">Opening Hand</h3>`);
    parts.push(`<ul class="issue-list">${ev.handErrors.map((e) => `<li class="issue-warn">${escapeHtml(e)}</li>`).join('')}</ul>`);
  }
  body.innerHTML = parts.join('');
}

export function renderCardDetailModal(key) {
  const card = state.cardMap[key];
  if (!card) return;
  const inDeck = state.cardCount(key);
  const inHand = state.handCount(key);
  const maxC = (card.type === 'pilot' || card.type === 'frame') ? 1 : null;
  const restriction = cardRestriction(card, state.frame);

  $('card-modal-title').textContent = `${card.group} — ${card.name}`;
  const body = $('card-modal-body');

  const zonesHtml = ZONES.map((z) => {
    const atk = card.attacks[z] || 0;
    const rng = card.ranges[z] || 0;
    const dt = card.dtypes[z] || '';
    const blk = card.blocks[z] || 0;
    const atkStr = atk > 0 ? `${atk} ${dt}${rng > 0 ? ` (R${rng})` : ' (melee)'}` : '—';
    const blkStr = blk >= 2 ? 'Super Block' : (blk === 1 ? 'Block' : '—');
    return `
      <div class="cd-zone">
        <b>${z}</b>
        <div class="st-atk">${escapeHtml(atkStr)}</div>
        <div class="st-blk">${escapeHtml(blkStr)}</div>
      </div>
    `;
  }).join('');

  body.innerHTML = `
    <div class="card-detail-wrap">
      <div class="card-detail-top">
        <img class="card-detail-img" src="${api.cardImageUrl(key, 360)}" alt="${escapeHtml(card.name)}">
        <div class="card-detail-meta">
          <div class="card-detail-kv">Type: <b>${escapeHtml(card.type)}</b></div>
          <div class="card-detail-kv">Group: <b>${escapeHtml(card.group)}</b></div>
          ${card.faction ? `<div class="card-detail-kv">Faction: <b>${escapeHtml(card.faction)}</b></div>` : ''}
          <div class="card-detail-kv">Initiative: <b>${escapeHtml((card.initiative || []).join(' / '))}</b></div>
          <div class="card-detail-kv">Movement: <b>${escapeHtml(fmtMove(card.movement))}</b></div>
          ${card.persistence === null ? `<div class="card-detail-kv">Persistence: <b>∞</b></div>` : (card.persistence > 0 ? `<div class="card-detail-kv">Persistence: <b>${card.persistence} turns</b></div>` : '')}
          ${card.type === 'drone' ? `<div class="card-detail-kv">Drone: <b>HP ${card.droneHealth} · Mv ${card.droneMovement}</b></div>` : ''}
          ${restriction ? `<span class="tag warn">${escapeHtml(restriction)}</span>` : ''}
        </div>
      </div>
      <div class="card-detail-zones">${zonesHtml}</div>
      ${card.cleanText ? `<div class="hint" style="color:var(--text);font-size:13.5px;">${escapeHtml(card.cleanText)}</div>` : ''}
      <div class="card-detail-actions">
        <div>
          <span class="hint">In deck</span>
          <div class="stepper">
            <button class="step-btn" id="cd-deck-dec" type="button" ${inDeck <= 0 ? 'disabled' : ''}>−</button>
            <span class="step-val">${inDeck}</span>
            <button class="step-btn" id="cd-deck-inc" type="button" ${maxC !== null && inDeck >= maxC ? 'disabled' : ''}>+</button>
          </div>
        </div>
        <div>
          <span class="hint">Opening hand</span>
          <div class="stepper">
            <button class="step-btn" id="cd-hand-dec" type="button" ${inHand <= 0 ? 'disabled' : ''}>−</button>
            <span class="step-val">${inHand}/${inDeck}</span>
            <button class="step-btn" id="cd-hand-inc" type="button" ${inHand >= inDeck || state.openingHand.length >= 7 ? 'disabled' : ''}>+</button>
          </div>
        </div>
      </div>
    </div>
  `;

  body.querySelector('#cd-deck-dec').addEventListener('click', () => {
    state.addCard(key, -1);
    renderCardDetailModal(key);
  });
  body.querySelector('#cd-deck-inc').addEventListener('click', () => {
    state.addCard(key, 1);
    renderCardDetailModal(key);
  });
  body.querySelector('#cd-hand-dec').addEventListener('click', () => {
    state.removeFromHand(key);
    renderCardDetailModal(key);
  });
  body.querySelector('#cd-hand-inc').addEventListener('click', () => {
    state.addToHand(key);
    renderCardDetailModal(key);
  });
}
