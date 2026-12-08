// Client-side deck legality & analytics, matching playtest/engine/cards.py.

export const ZONES = ['High', 'Mid', 'Low'];

export function normalise(text) {
  return String(text || '').toLowerCase().replace(/[^a-z0-9]/g, '');
}

/** Fuzzy similarity for frame locks (handles "J7R-Salryman" in Weapon actions.csv). */
function frameLockMatches(lock, frameName) {
  const a = normalise(lock);
  const b = normalise(frameName);
  if (!a || a === b) return true;
  if (a.includes(b) || b.includes(a)) return true;
  // Simple Dice coefficient over bigrams as a lightweight match
  const bigrams = (s) => {
    const out = new Map();
    for (let i = 0; i < s.length - 1; i++) {
      const bg = s.slice(i, i + 2);
      out.set(bg, (out.get(bg) || 0) + 1);
    }
    return out;
  };
  const ba = bigrams(a);
  const bb = bigrams(b);
  let shared = 0;
  for (const [k, v] of ba) shared += Math.min(v, bb.get(k) || 0);
  const total = (a.length - 1) + (b.length - 1);
  return total > 0 && (2 * shared) / total >= 0.78;
}

/** Check if a single card is allowed for the chosen frame. Returns a reason string or ''. */
export function cardRestriction(card, frame) {
  if (!card || !frame) return '';
  if (card.faction && card.faction !== frame.faction) {
    return `${card.faction} only`;
  }
  if (card.frameLock && !frameLockMatches(card.frameLock, frame.name)) {
    return `${card.frameLock} only`;
  }
  if (frame.forbidsRanged && (card.type === 'weapon' || card.type === 'drone') && card.isRanged) {
    return `${frame.name} cannot use ranged weapons`;
  }
  return '';
}

/** Check if a weapon/drone group is allowed for the chosen frame. */
export function weaponGroupRestriction(wg, frame) {
  if (!wg || !frame) return '';
  if (wg.faction && wg.faction !== frame.faction) {
    return `${wg.faction} only`;
  }
  if (wg.frameLock && !frameLockMatches(wg.frameLock, frame.name)) {
    return `${wg.frameLock} only`;
  }
  if (frame.forbidsRanged && wg.isRanged) {
    return `${frame.name} cannot use ranged weapons`;
  }
  return '';
}

/** Count weapon slots per weapon/drone group: max copies of any card in that group. */
export function weaponSlotsByGroup(cardKeys, catalogue) {
  const perGroup = {};
  for (const key of cardKeys) {
    const card = catalogue[key];
    if (!card || (card.type !== 'weapon' && card.type !== 'drone')) continue;
    if (!perGroup[card.group]) perGroup[card.group] = {};
    perGroup[card.group][key] = (perGroup[card.group][key] || 0) + 1;
  }
  const slots = {};
  for (const [group, counts] of Object.entries(perGroup)) {
    slots[group] = Math.max(...Object.values(counts));
  }
  return slots;
}

/** Full legality check + deck stats breakdown. */
export function evaluateDeck(frame, cardKeys, openingHand, catalogue, maxPilotCards = 4, handTargetSize = 7) {
  const errors = [];
  const handErrors = [];
  const counts = {};
  for (const k of cardKeys) counts[k] = (counts[k] || 0) + 1;

  const cards = cardKeys.map((k) => catalogue[k]).filter(Boolean);
  const missing = cardKeys.filter((k) => !catalogue[k]);
  if (missing.length) errors.push(`Unknown cards: ${missing.join(', ')}`);

  const slotsByGroup = weaponSlotsByGroup(cardKeys, catalogue);
  const weaponSlotsUsed = Object.values(slotsByGroup).reduce((a, b) => a + b, 0);

  const pilots = cards.filter((c) => c.type === 'pilot');
  const pilotGroups = [...new Set(pilots.map((c) => c.group))].sort();
  const boosters = cards.filter((c) => c.type === 'booster');
  const frameCards = cards.filter((c) => c.type === 'frame');
  const basics = cards.filter((c) => c.type === 'basic');

  if (!frame) {
    errors.push('No frame selected');
  } else {
    if (cardKeys.length !== frame.deckSize) {
      errors.push(`Deck has ${cardKeys.length} cards (needs exactly ${frame.deckSize} for ${frame.name})`);
    }
    if (pilots.length > maxPilotCards) {
      errors.push(`${pilots.length} pilot cards (max ${maxPilotCards})`);
    }
    if (pilotGroups.length > 1) {
      errors.push(`Pilot cards from multiple pilots: ${pilotGroups.join(', ')}`);
    }
    const dupePilots = Object.entries(counts)
      .filter(([k, n]) => n > 1 && catalogue[k] && catalogue[k].type === 'pilot')
      .map(([k]) => k);
    if (dupePilots.length) {
      errors.push(`Duplicate pilot cards: ${dupePilots.join(', ')}`);
    }
    if (boosters.length > frame.boosterSlots) {
      errors.push(`${boosters.length} booster cards (max ${frame.boosterSlots})`);
    }
    if (weaponSlotsUsed > frame.weaponSlots) {
      const detail = Object.entries(slotsByGroup)
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([g, n]) => `${g}×${n}`)
        .join(', ');
      errors.push(`${weaponSlotsUsed} weapon slots used (max ${frame.weaponSlots}): ${detail}`);
    }
    const dupeFrames = Object.entries(counts)
      .filter(([k, n]) => n > 1 && catalogue[k] && catalogue[k].type === 'frame')
      .map(([k]) => k);
    if (dupeFrames.length) {
      errors.push(`Duplicate frame cards: ${dupeFrames.join(', ')}`);
    }
    const seen = new Set();
    for (const card of cards) {
      if (seen.has(card.key)) continue;
      seen.add(card.key);
      const reason = cardRestriction(card, frame);
      if (reason) errors.push(`${card.key}: ${reason}`);
    }
  }

  // Opening hand checks
  const handTarget = frame ? Math.min(handTargetSize, frame.deckSize) : handTargetSize;
  if (openingHand.length !== handTarget) {
    handErrors.push(`Opening hand has ${openingHand.length} cards (expected ${handTarget})`);
  }
  const handCounts = {};
  for (const k of openingHand) handCounts[k] = (handCounts[k] || 0) + 1;
  for (const [k, n] of Object.entries(handCounts)) {
    if (n > (counts[k] || 0)) {
      handErrors.push(`Opening hand has ${n}× ${k}, but deck has ${counts[k] || 0}`);
    }
  }

  // Analytics
  const attackZones = { High: 0, Mid: 0, Low: 0 };
  const blockZones = { High: 0, Mid: 0, Low: 0 };
  const superBlockZones = { High: 0, Mid: 0, Low: 0 };
  let rangedAttacks = 0;
  let meleeAttacks = 0;
  let mvSum = 0;
  let initSum = 0;
  let initCount = 0;

  for (const c of cards) {
    for (const z of ZONES) {
      if ((c.attacks && c.attacks[z]) > 0) attackZones[z]++;
      if ((c.blocks && c.blocks[z]) > 0) blockZones[z]++;
      if ((c.blocks && c.blocks[z]) >= 2) superBlockZones[z]++;
    }
    if (c.isRanged) rangedAttacks++;
    else if (c.isAttack) meleeAttacks++;
    mvSum += Number(c.movement || 0);
    if (c.initiative && c.initiative.length) {
      initSum += Number(c.initiative[0]);
      initCount++;
    }
  }

  return {
    deckLegal: errors.length === 0,
    handLegal: handErrors.length === 0,
    legal: errors.length === 0 && handErrors.length === 0,
    errors,
    handErrors,
    counts,
    handCounts,
    stats: {
      cardCount: cardKeys.length,
      deckSize: frame ? frame.deckSize : 0,
      weaponSlotsUsed,
      weaponSlotsMax: frame ? frame.weaponSlots : 0,
      slotsByGroup,
      boosterCount: boosters.length,
      boosterMax: frame ? frame.boosterSlots : 0,
      pilotCount: pilots.length,
      pilotMax: maxPilotCards,
      pilotGroups,
      frameCardCount: frameCards.length,
      basicCount: basics.length,
      handCount: openingHand.length,
      handTarget,
      attackZones,
      blockZones,
      superBlockZones,
      rangedAttacks,
      meleeAttacks,
      avgMovement: cards.length ? +(mvSum / cards.length).toFixed(2) : 0,
      avgInitiative: initCount ? +(initSum / initCount).toFixed(1) : 0,
    },
  };
}
