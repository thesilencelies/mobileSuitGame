// The 15x16 battlefield on a phone.
//
// The problem: 240 tiles on a ~390px-wide screen. A DOM table of 240 nodes
// that the browser scrolls is unreadable and untappable, so the board is a
// single <canvas> with its own camera:
//
//   * FIT shows the whole board at once (~24 px/tile) -- enough to read the
//     shape of the fight, not enough to tap accurately;
//   * one finger pans, two fingers pinch, double-tap toggles between FIT and
//     a tactical zoom (~52 px/tile) centred on what you tapped, so a tile is
//     always at least a fingertip wide when you actually have to tap one;
//   * a minimap appears whenever you are zoomed in past FIT, showing the
//     viewport rectangle and every frame, so you never lose the board;
//   * the legal destinations for a `move` decision come from the engine's own
//     `pending.options`, so the green tiles are exactly the legal ones -- the
//     client never guesses movement.
//
// Two ways to look at it, both kept (the `art` option):
//
//   * ABSTRACT -- the terrain markings on a flat dark ground, the fastest read
//     of the shape of the fight, which is what you want at FIT;
//   * ART -- the dealt terrain cards drawn behind the grid, clipped to their
//     own 3x4 tile block and turned 180 degrees for the half of the board its
//     owner laid out facing themselves, exactly as the cards sit on a table.
//
// The markings themselves are the same in both, and they are the *printed*
// ones: raised ground is drawn with the terrain card's own colour ramp, walls
// and glyphs (see below), so a rooftop looks the same on the phone as it does
// on the table.

import {
  frameImageUrl, terrainImageUrl, tokenImageUrl, tileIconUrl,
} from './api.js';
import { frameMark } from './cards.js';

// ------------------------------------------------------- the tile, as printed
//
// A marked tile is drawn the way the printed terrain card draws it, so a
// rooftop or a blocked tile looks the same on the table and on the phone.
// Everything here is lifted from `terrain_cards.py` (TERRAIN_STYLE = "full"):
//
//   * the colour progression moves through e1 brown (105,55,15), e2 slate blue (60,110,150),
//     and e3 cyan (0,180,216), with distinct saturation and luminance
//     levels so height reads clearly in color and in grayscale alike;
//   * it is laid over the photograph at `fill opacity=0.5`, not as a neutral
//     wash, so height tints the ground which still shows through;
//   * and the height itself comes from the **walls**: each edge is drawn at
//     `ELEVATION_WALL_PER_LEVEL_PT` (3.5 pt) extra width per level this tile
//     stands above the neighbour across it. A tile flush with its neighbours
//     gets a hairline; one standing three levels proud of open ground gets a
//     band an eighth of the tile wide down that side. That is what fakes the
//     perspective onto a building's flank.
//
// Impassable and obstacle tiles come from the same place, and they are the
// reason the border is a routine rather than a `strokeRect`: the card gives a
// tile one colour and one base width from whichever code it carries, then adds
// the elevation walls on top of that.
//
//   * IMPASSIBLE_STYLE -- black at half opacity, and a 5 pt *red* border,
//     which is the whole of it: a tile you cannot enter is not shaded like one
//     you can.
//   * OBSTACLE_STYLE -- a yellow crosshatch at half opacity plus a dashed
//     yellow outline, and deliberately *no* colour or width of its own, so an
//     obstacle sitting on a rooftop keeps the rooftop's blue border and reads
//     as both. That is what the "these should not set the line style cause
//     they can appear at any elevation" comment in `terrain_cards.py` is for.
//
// Widths are in tile units: a printed tile is 2.06 cm, so 1 pt is 1/58.4 of a
// tile. The board's own tiles are square too, so the conversion is exact.
const ELEV_RGB = ['', '105,55,15', '60,110,150', '0,180,216'];
const ELEV_CSS = ['', '#69370f', '#3c6e96', '#00b4d8'];

//: The card lays every fill and hatch on at half opacity, over its photograph.
const ELEV_ALPHA = 0.5;

//: `semithick` (0.6 pt) and ELEVATION_WALL_PER_LEVEL_PT (3.5 pt), in tiles.
const WALL_BASE = 0.0103;
const WALL_PER_DROP = 0.0599;

//: IMPASSIBLE_STYLE: `fill=black` at half opacity, `draw=red` at 5 pt.
const IMPASSABLE_FILL = 'rgba(0,0,0,0.5)';
const IMPASSABLE_CSS = '#ff0000';
const IMPASSABLE_WALL = 0.0856;

//: OBSTACLE_STYLE: a yellow crosshatch, and a 3 pt dashed yellow outline on
//: 2 mm / off 2 mm. The hatch is pgf's `crosshatch` -- hairlines at +/-45.
const OBSTACLE_DASH_W = 0.0514;
const OBSTACLE_DASH = 0.0971;

//: The three hatched codes, exactly as `STYLE_DICT` gives them: pgf's
//: `crosshatch` / `vertical lines` / `horizontal lines` at `fill opacity=0.5`,
//: in the xcolor base colours the card names. pgf lays all three on a 5 pt
//: grid in hairline (0.4 pt), which in tile units is the step and width below.
//: The angles are the directions of the lines pgf draws.
const HATCH_STEP = 0.0856;
const HATCH_W = 0.0069;
//: `_hatch` draws each line along y and steps along x, so an angle of 0 is a
//: field of *vertical* lines and a quarter turn makes them horizontal.
const HATCH = {
  obstacle: { css: 'rgba(255,255,0,0.5)', angles: [Math.PI / 4, -Math.PI / 4] },
  objective: { css: 'rgba(0,255,0,0.5)', angles: [0] },
  spawn: { css: 'rgba(191,0,64,0.5)', angles: [Math.PI / 2] },
};

//: The glyph is 0.6 cm in a 2.06 cm tile, inset by half its width plus the
//: base border -- `terrain_iconwidth_value` and the offsets beside it. A tile
//: carrying two of them stacks the second one width to the left, as the card's
//: `hoffset` loop does.
const TILE_ICON_W = 0.291;
const TILE_ICON_INSET = 0.156;

// Ground has no printed styling, so the abstract view keeps its own dark
// ground for it and lets the ramp above sit on that instead of a photograph.
const GROUND_FILL = '#19212c';
const GROUND_EDGE = '#101720';

//: Flat versions of the ramp over `GROUND_FILL`, for the minimap -- too small
//: for a wall or a glyph, so the colour has to carry the height on its own.
const ELEV_FLAT = ['#19212c', '#384266', '#3c4e7a', '#415e96'];

//: A terrain card is 3 tiles across and 4 down (rules; engine/terrain.py).
//: Zone order, top to bottom -- the order a card prints them in, so the marks
//: on the board stack the same way.
const ZONE_ORDER = ['High', 'Mid', 'Low'];

//: Status pips under a frame. Every status is +/-2 to one stat, so the letter
//: names the *stat* and the colour says which way: initiative, cards drawn,
//: movement. Green is the buff of a pair, red the debuff -- so "M" in red is
//: Slowed and "M" in green is Boosted, and there is one thing to learn rather
//: than seven. Revealed has no opposite and gets the board's own gold.
// The counter a token draws as when no piece art is bundled for it. `mark` is
// the letter stamped on it: with one hit point there is no number to show, and
// a gang, a refugee and a relic all being plain circles tells the player
// nothing. Every kind the engine can spawn belongs here or in `api.js`'s
// TOKEN_ART -- a kind in neither draws as an unlabelled blob.
const TOKEN_STYLE = {
  reactor: { css: '#f2c14e', mark: 'R' },
  tower: { css: '#b9c6d6', mark: 'T' },
  shiny: { css: '#ffe28a', mark: 'S' },
  fugitive: { css: '#6fe3d0', mark: 'F' },
  relic: { css: '#ffd76e', mark: 'R' },
  gang: { css: '#ff8f5c', mark: 'G' },
  refugee: { css: '#9fd0ff', mark: 'C' },
  egg: { css: '#e9d7a0', mark: 'E' },
  image: { css: '#b9a6ff', mark: '?' },
  drone: { css: '#8fe0a0', mark: 'D' },
  cage: { css: '#8d8f96', mark: 'X' },
  rebound: { css: '#7fd4ff', mark: 'M' },
  storm: { css: '#c58cff', mark: 'W' },
};

//: The ring a token throws around itself, by kind. The radius and the words
//: come from the engine (`token.aura`); only the colour is the client's.
const AURA_CSS = {
  gravitywell: 'rgba(198,132,255,',
  storm: 'rgba(197,140,255,',
  rebound: 'rgba(127,212,255,',
};

const STATUS_PIPS = {
  stunned: { mark: 'I', css: '#ff5d5d' },
  stimmed: { mark: 'I', css: '#4ec98a' },
  dazed: { mark: 'C', css: '#ff5d5d' },
  lucid: { mark: 'C', css: '#4ec98a' },
  slowed: { mark: 'M', css: '#ff5d5d' },
  boosted: { mark: 'M', css: '#4ec98a' },
  revealed: { mark: 'R', css: '#f2c14e' },
};

//: A card still running in front of the frame -- Utter darkness, Fog of war,
//: Master duelist. Their names are in the frame's panel; on the board they
//: only have to say "something is up with this one".
const PERSIST_PIP = { mark: 'P', css: '#b98cff' };

const PIP_W = 0.19;

const CARD_COLS = 3;
const CARD_ROWS = 4;

export class BoardView {
  constructor(canvas) {
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.view = null;
    this.seat = 0;
    this.tiles = new Map();          // "x,y" -> tile
    this.w = 0; this.h = 0;
    this.cam = { x: 0, y: 0, scale: 24 };
    this.fitScale = 24;
    this.overlays = {
      reach: new Map(), los: new Set(), targets: new Set(), blocked: new Set(),
      deploy: new Set(), place: new Set(), picked: [], confirm: null,
    };
    this.selected = null;            // frame id
    this.acting = null;              // frame id currently resolving
    this.beat = null;                // what changed since the last replay frame
    this.options = { los: false, threat: true, cards: false, coords: false, art: true };
    this.cards = [];                 // dealt terrain cards, with their art
    this._art = new Map();           // url -> HTMLImageElement (or null)
    this.onTapTile = () => {};
    this.onTapFrame = () => {};
    this._dirty = true;
    this._pointers = new Map();
    this._insetAt = 0;               // when the board panels were last measured
    this._insetCache = { top: 0, right: 0, bottom: 0, left: 0 };
    this._pinch = null;
    this._lastTap = 0;
    this._t0 = performance.now();
    this._bind();
    this._loop();
  }

  // ------------------------------------------------------------- data

  setView(view, seat) {
    const first = !this.view;
    this.view = view;
    this.seat = seat;
    const board = view.board || { width: 0, height: 0, tiles: [] };
    if (board.width !== this.w || board.height !== this.h) {
      this.w = board.width; this.h = board.height;
      this.fit();
    }
    this.tiles = new Map();
    for (const t of board.tiles || []) this.tiles.set(`${t.x},${t.y}`, t);
    this.objectiveTiles = new Map();
    for (const obj of board.objectives || []) {
      for (const [x, y] of obj.tiles || []) this.objectiveTiles.set(`${x},${y}`, obj);
    }
    this._layoutCards();
    if (first) this.fit();
    this._dirty = true;
  }

  /** Recover the dealt terrain cards from the tiles, so the art can be blitted.
   *
   * Every tile carries the name of the card it came from, and the deal is a
   * fixed grid of 3x4-tile cards (`engine/setup.py`), so a card is the block of
   * tiles at `(col*3, row*4)`. A block whose tiles disagree about their card is
   * not a card this client understands, and is left to the abstract renderer.
   *
   * The top half of the board is the seat that laid its cards out facing
   * itself, so its art is rotated 180 degrees -- the same thing you see looking
   * across the table at an opponent's terrain.
   */
  _layoutCards() {
    this.cards = [];
    if (!this.w || !this.h) return;
    if (this.w % CARD_COLS || this.h % CARD_ROWS) return;
    const cardRows = this.h / CARD_ROWS;
    for (let row = 0; row < cardRows; row++) {
      for (let col = 0; col < this.w / CARD_COLS; col++) {
        const x0 = col * CARD_COLS;
        const y0 = row * CARD_ROWS;
        const name = (this.tiles.get(`${x0},${y0}`) || {}).card;
        if (!name) continue;
        let uniform = true;
        for (let dy = 0; dy < CARD_ROWS && uniform; dy++) {
          for (let dx = 0; dx < CARD_COLS; dx++) {
            const t = this.tiles.get(`${x0 + dx},${y0 + dy}`);
            if (!t || t.card !== name) { uniform = false; break; }
          }
        }
        if (!uniform) continue;
        this.cards.push({
          name, x: x0, y: y0,
          rotated: row < Math.floor(cardRows / 2),
          url: terrainImageUrl(name),
        });
      }
    }
  }

  /** An <img> for a bundled asset, loaded once. `null` until it is ready. */
  _image(url) {
    if (!url) return null;
    if (this._art.has(url)) return this._art.get(url);
    const img = new Image();
    img.decoding = 'async';
    img.addEventListener('load', () => { this._dirty = true; });
    img.addEventListener('error', () => { this._art.set(url, null); }, { once: true });
    img.src = url;
    this._art.set(url, img);
    return img;
  }

  setOverlays(overlays) {
    this.overlays = {
      reach: new Map(), beyond: new Map(), los: new Set(), targets: new Set(),
      blocked: new Set(), deploy: new Set(), place: new Set(), picked: [],
      confirm: null, ...overlays,
    };
    this._dirty = true;
  }

  /** What just happened, for the replay marks. `null` clears them. */
  setBeat(beat) { this.beat = beat || null; this._dirty = true; }

  setSelected(frameId) { this.selected = frameId; this._dirty = true; }
  setActing(frameId) { this.acting = frameId; this._dirty = true; }
  setOptions(options) { Object.assign(this.options, options); this._dirty = true; }
  invalidate() { this._dirty = true; }

  // ------------------------------------------------------------- camera

  get cssSize() {
    const rect = this.canvas.getBoundingClientRect();
    return { w: rect.width || 1, h: rect.height || 1 };
  }

  fit() {
    const { w, h } = this.cssSize;
    if (!this.w || !this.h) return;
    this.fitScale = Math.min(w / this.w, h / this.h) * 0.97;
    this.cam = { x: this.w / 2, y: this.h / 2, scale: this.fitScale };
    this._dirty = true;
  }

  get zoomedIn() { return this.cam.scale > this.fitScale * 1.12; }

  zoomBy(factor, anchor) {
    const before = anchor ? this.toBoard(anchor.x, anchor.y) : null;
    const min = this.fitScale * 0.9;
    this.cam.scale = Math.max(min, Math.min(110, this.cam.scale * factor));
    if (before) {
      const after = this.toBoard(anchor.x, anchor.y);
      this.cam.x += before.x - after.x;
      this.cam.y += before.y - after.y;
    }
    this._clamp();
    this._dirty = true;
  }

  centreOn(x, y, scale) {
    this.cam.x = x + 0.5;
    this.cam.y = y + 0.5;
    if (scale) this.cam.scale = scale;
    this._clamp();
    this._dirty = true;
  }

  tacticalZoom() { return Math.max(this.fitScale * 1.6, 52); }

  /** How far the panels floating over the board cover it, per side, in CSS px.
   *
   *  The legend and the tools sit in the top corners, the tile read-out and
   *  the acting card along the bottom. They are siblings of the canvas rather
   *  than something drawn on it, so they are measured rather than listed --
   *  add a panel and the pan margin below takes account of it by itself.
   *  Only a panel actually touching an edge counts against that edge.
   */
  _insets() {
    // Measured at most a few times a second: this runs from `_clamp`, which
    // runs on every frame of a drag, and reading a rect forces layout.
    // Panels do not move while a finger is down.
    const now = performance.now();
    if (this._insetAt && now - this._insetAt < 250) return this._insetCache;
    const host = this.canvas.parentElement;
    const c = this.canvas.getBoundingClientRect();
    const out = { top: 0, right: 0, bottom: 0, left: 0 };
    this._insetAt = now;
    this._insetCache = out;
    if (!host) return out;
    const edge = 16;
    for (const el of host.children) {
      if (el === this.canvas || el.hidden || !el.offsetParent) continue;
      const r = el.getBoundingClientRect();
      if (!r.width || !r.height) continue;
      if (r.left - c.left <= edge) out.left = Math.max(out.left, r.right - c.left);
      if (c.right - r.right <= edge) out.right = Math.max(out.right, c.right - r.left);
      if (r.top - c.top <= edge) out.top = Math.max(out.top, r.bottom - c.top);
      if (c.bottom - r.bottom <= edge) {
        out.bottom = Math.max(out.bottom, c.bottom - r.top);
      }
    }
    // However much they cover, never let the board be dragged more than this
    // far off: the point is to see a corner tile, not to lose the board.
    const cap = { x: c.width * 0.45, y: c.height * 0.45 };
    this._insetCache = {
      top: Math.min(out.top, cap.y), bottom: Math.min(out.bottom, cap.y),
      left: Math.min(out.left, cap.x), right: Math.min(out.right, cap.x),
    };
    return this._insetCache;
  }

  _clamp() {
    const { w, h } = this.cssSize;
    const halfW = w / (2 * this.cam.scale);
    const halfH = h / (2 * this.cam.scale);
    const padX = Math.max(0, halfW - this.w / 2);
    const padY = Math.max(0, halfH - this.h / 2);
    // The board normally stops when its edge reaches the edge of the view.
    // That leaves the outermost tiles permanently under the panels floating
    // over the board, where they cannot be read or tapped -- so the stop is
    // pushed out by exactly what those panels cover, and no further.
    const over = this._insets();
    const s = this.cam.scale;
    this.cam.x = Math.min(this.w - halfW + padX + over.right / s,
                          Math.max(halfW - padX - over.left / s, this.cam.x));
    this.cam.y = Math.min(this.h - halfH + padY + over.bottom / s,
                          Math.max(halfH - padY - over.top / s, this.cam.y));
  }

  toBoard(sx, sy) {
    const { w, h } = this.cssSize;
    return {
      x: (sx - w / 2) / this.cam.scale + this.cam.x,
      y: (sy - h / 2) / this.cam.scale + this.cam.y,
    };
  }

  toScreen(bx, by) {
    const { w, h } = this.cssSize;
    return {
      x: (bx - this.cam.x) * this.cam.scale + w / 2,
      y: (by - this.cam.y) * this.cam.scale + h / 2,
    };
  }

  // ------------------------------------------------------------- input

  _bind() {
    const c = this.canvas;
    c.addEventListener('pointerdown', (e) => {
      c.setPointerCapture(e.pointerId);
      this._pointers.set(e.pointerId, { x: e.clientX, y: e.clientY, x0: e.clientX, y0: e.clientY, t: performance.now(), moved: 0 });
      if (this._pointers.size === 2) this._startPinch();
    });
    c.addEventListener('pointermove', (e) => {
      const p = this._pointers.get(e.pointerId);
      if (!p) return;
      const dx = e.clientX - p.x;
      const dy = e.clientY - p.y;
      p.moved += Math.abs(dx) + Math.abs(dy);
      p.x = e.clientX; p.y = e.clientY;
      if (this._pointers.size === 2) { this._updatePinch(); return; }
      if (this._pointers.size === 1) {
        this.cam.x -= dx / this.cam.scale;
        this.cam.y -= dy / this.cam.scale;
        this._clamp();
        this._dirty = true;
      }
    });
    const end = (e) => {
      const p = this._pointers.get(e.pointerId);
      this._pointers.delete(e.pointerId);
      if (this._pointers.size < 2) this._pinch = null;
      if (!p) return;
      const quick = performance.now() - p.t < 500;
      if (quick && p.moved < 12 && this._pointers.size === 0) this._tap(e);
    };
    c.addEventListener('pointerup', end);
    c.addEventListener('pointercancel', (e) => { this._pointers.delete(e.pointerId); this._pinch = null; });
    c.addEventListener('wheel', (e) => {
      e.preventDefault();
      const rect = c.getBoundingClientRect();
      this.zoomBy(e.deltaY < 0 ? 1.12 : 0.89,
        { x: e.clientX - rect.left, y: e.clientY - rect.top });
    }, { passive: false });
    window.addEventListener('resize', () => { this._resize(); this._dirty = true; });
  }

  _startPinch() {
    const [a, b] = [...this._pointers.values()];
    this._pinch = {
      dist: Math.hypot(a.x - b.x, a.y - b.y) || 1,
      scale: this.cam.scale,
    };
  }

  _updatePinch() {
    if (!this._pinch) { this._startPinch(); return; }
    const [a, b] = [...this._pointers.values()];
    const dist = Math.hypot(a.x - b.x, a.y - b.y) || 1;
    const rect = this.canvas.getBoundingClientRect();
    const mid = { x: (a.x + b.x) / 2 - rect.left, y: (a.y + b.y) / 2 - rect.top };
    const target = this._pinch.scale * (dist / this._pinch.dist);
    this.zoomBy(target / this.cam.scale, mid);
  }

  _tap(e) {
    const rect = this.canvas.getBoundingClientRect();
    const sx = e.clientX - rect.left;
    const sy = e.clientY - rect.top;
    const now = performance.now();
    if (now - this._lastTap < 320) {          // double tap: fit <-> tactical
      this._lastTap = 0;
      const at = this.toBoard(sx, sy);
      if (this.zoomedIn) this.fit();
      else this.centreOn(Math.floor(at.x), Math.floor(at.y), this.tacticalZoom());
      return;
    }
    this._lastTap = now;
    const at = this.toBoard(sx, sy);
    const x = Math.floor(at.x);
    const y = Math.floor(at.y);
    if (x < 0 || y < 0 || x >= this.w || y >= this.h) return;
    const frame = this._frameAt(x, y);
    if (frame) this.onTapFrame(frame, x, y);
    else this.onTapTile(x, y);
  }

  _frameAt(x, y) {
    if (!this.view) return null;
    return (this.view.frames || []).find(
      (f) => f.alive && f.pos && f.pos.x === x && f.pos.y === y) || null;
  }

  // ------------------------------------------------------------- render

  _resize() {
    const { w, h } = this.cssSize;
    const dpr = Math.min(window.devicePixelRatio || 1, 2.5);
    const pw = Math.round(w * dpr);
    const ph = Math.round(h * dpr);
    if (this.canvas.width !== pw || this.canvas.height !== ph) {
      // The decision sheet grows and shrinks under the board, so the canvas
      // changes size constantly. If we were showing the whole board, keep
      // showing the whole board rather than leaving it letterboxed.
      const wasFit = this.fitScale > 0
        && Math.abs(this.cam.scale - this.fitScale) < this.fitScale * 0.03;
      this.canvas.width = pw;
      this.canvas.height = ph;
      if (wasFit || this.fitScale <= 0 || !isFinite(this.fitScale)) this.fit();
      else this._clamp();
      this._dirty = true;
    }
    this._dpr = dpr;
  }

  _loop() {
    const step = () => {
      this._resize();
      if (this._dirty || this.acting) this._draw();
      requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  }

  _draw() {
    this._dirty = false;
    const ctx = this.ctx;
    const { w, h } = this.cssSize;
    const dpr = this._dpr || 1;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = '#080b0f';
    ctx.fillRect(0, 0, w, h);
    if (!this.view || !this.w) return;

    const s = this.cam.scale;
    ctx.save();
    ctx.translate(w / 2 - this.cam.x * s, h / 2 - this.cam.y * s);
    ctx.scale(s, s);

    const tl = this.toBoard(0, 0);
    const br = this.toBoard(w, h);
    const x0 = Math.max(0, Math.floor(tl.x) - 1);
    const y0 = Math.max(0, Math.floor(tl.y) - 1);
    const x1 = Math.min(this.w - 1, Math.ceil(br.x) + 1);
    const y1 = Math.min(this.h - 1, Math.ceil(br.y) + 1);

    if (this.options.art) this._drawTerrainArt(ctx, x0, y0, x1, y1);
    this._drawTiles(ctx, x0, y0, x1, y1, s);
    this._drawOverlays(ctx, x0, y0, x1, y1, s);
    if (this.options.cards) this._drawCardSeams(ctx, x0, y0, x1, y1, s);
    this._drawTokens(ctx, s);
    this._drawFrames(ctx, s);
    this._drawBeat(ctx, s);
    ctx.restore();

    if (this.zoomedIn) this._drawMinimap(ctx, w, h);
  }

  /** The dealt terrain cards, each clipped to its own 3x4 block of tiles. */
  _drawTerrainArt(ctx, x0, y0, x1, y1) {
    for (const card of this.cards) {
      if (card.x > x1 || card.x + CARD_COLS <= x0) continue;
      if (card.y > y1 || card.y + CARD_ROWS <= y0) continue;
      const img = this._image(card.url);
      if (!img || !img.complete || !img.naturalWidth) continue;
      ctx.save();
      // A half-pixel bleed on each side: neighbouring cards must not show a
      // seam of background between them when the camera lands off-pixel.
      const bleed = 0.5 / this.cam.scale;
      if (card.rotated) {
        ctx.translate(card.x + CARD_COLS / 2, card.y + CARD_ROWS / 2);
        ctx.rotate(Math.PI);
        ctx.translate(-CARD_COLS / 2, -CARD_ROWS / 2);
        ctx.drawImage(img, -bleed, -bleed,
          CARD_COLS + 2 * bleed, CARD_ROWS + 2 * bleed);
      } else {
        ctx.drawImage(img, card.x - bleed, card.y - bleed,
          CARD_COLS + 2 * bleed, CARD_ROWS + 2 * bleed);
      }
      ctx.restore();
    }
  }

  _drawTiles(ctx, x0, y0, x1, y1, s) {
    const art = this.options.art;
    for (let y = y0; y <= y1; y++) {
      for (let x = x0; x <= x1; x++) {
        const t = this.tiles.get(`${x},${y}`);
        if (!t) continue;
        const elev = Math.max(0, Math.min(3, t.elev || 0));
        // Ground first -- the photograph in ART, a flat dark tile otherwise --
        // and then the card's own fill over it at half opacity, which is
        // exactly what the printed card does over its own photo. Elevation
        // wins over impassable where a tile is both, because `_merge_style`
        // keeps the first non-default value and the elevation code comes first.
        if (!art) {
          ctx.fillStyle = GROUND_FILL;
          ctx.fillRect(x, y, 1, 1);
        }
        if (elev > 0) {
          ctx.fillStyle = `rgba(${ELEV_RGB[elev]},${ELEV_ALPHA})`;
          ctx.fillRect(x, y, 1, 1);
        } else if (t.impassable) {
          ctx.fillStyle = IMPASSABLE_FILL;
          ctx.fillRect(x, y, 1, 1);
        }
        // The hatched codes, in the card's own order: an obstacle can sit on
        // an objective and both hatches show through each other, which is the
        // point of drawing them at half opacity.
        if (t.obstacle) this._hatch(ctx, x, y, 'obstacle');
        if (t.objective) this._hatch(ctx, x, y, 'objective');
        if (t.tokenSpawn) this._hatch(ctx, x, y, 'spawn');

        // The border last, so nothing is drawn over it: on a raised tile it
        // *is* the height, and on an impassable one it is the whole marking.
        this._drawTileBorder(ctx, x, y, t, elev, s);
        if (t.obstacle) this._dashedOutline(ctx, x, y);
        this._drawTileGlyphs(ctx, x, y, t, elev, s);
        this._drawElevationLevel(ctx, x, y, elev, s);

        if (this.options.coords && s > 34) {
          ctx.fillStyle = 'rgba(200,215,235,0.35)';
          ctx.font = `${0.22}px system-ui, sans-serif`;
          ctx.textAlign = 'left'; ctx.textBaseline = 'top';
          ctx.fillText(`${x},${y}`, x + 0.06, y + 0.05);
        }
      }
    }
  }

  /** How many levels this tile stands above the neighbour across one edge.
   *
   *  Off the board counts as ground, which is what the printed card assumes
   *  of its own edge -- but on the assembled board the neighbour is usually a
   *  real tile from the card next door, so a wall only appears where there is
   *  actually a drop.
   */
  _drop(x, y, elev) {
    const at = (px, py) => {
      const t = this.tiles.get(`${px},${py}`);
      return t ? Math.max(0, Math.min(3, t.elev || 0)) : 0;
    };
    return {
      top: Math.max(0, elev - at(x, y - 1)),
      bottom: Math.max(0, elev - at(x, y + 1)),
      left: Math.max(0, elev - at(x - 1, y)),
      right: Math.max(0, elev - at(x + 1, y)),
    };
  }

  /** One border, one edge at a time, the way `_tikz_square_lines` draws it.
   *
   *  The tile's code decides the colour and the base width -- a raised tile is
   *  its own blue at a hairline, an impassable one is red at 5 pt, plain ground
   *  is the grid line. On top of that each edge is widened by however far this
   *  tile stands above the neighbour across it, which is the wall.
   */
  _drawTileBorder(ctx, x, y, t, elev, s) {
    let css;
    let base;
    if (elev > 0) { css = ELEV_CSS[elev]; base = WALL_BASE; }
    else if (t.impassable) { css = IMPASSABLE_CSS; base = IMPASSABLE_WALL; }
    else {
      // Nothing printed here: the plain grid line, at a fixed pixel width so
      // it stays a hairline at any zoom rather than growing into a wall.
      ctx.strokeStyle = this.options.art ? 'rgba(8,12,18,0.45)' : GROUND_EDGE;
      ctx.lineWidth = 1 / s;
      ctx.strokeRect(x + 0.5 / s, y + 0.5 / s, 1 - 1 / s, 1 - 1 / s);
      return;
    }
    const drops = this._drop(x, y, elev);
    ctx.save();
    ctx.strokeStyle = css;
    ctx.lineCap = 'butt';
    for (const [edge, drop] of Object.entries(drops)) {
      const w = base + WALL_PER_DROP * drop;
      // Inset by half the width so the stroke stays inside the cell, exactly
      // as `_tikz_square_lines` does -- two neighbouring walls must not
      // overlap into a double-thick seam.
      const i = w / 2;
      ctx.lineWidth = w;
      ctx.beginPath();
      if (edge === 'top') { ctx.moveTo(x, y + i); ctx.lineTo(x + 1, y + i); }
      else if (edge === 'bottom') { ctx.moveTo(x, y + 1 - i); ctx.lineTo(x + 1, y + 1 - i); }
      else if (edge === 'left') { ctx.moveTo(x + i, y); ctx.lineTo(x + i, y + 1); }
      else { ctx.moveTo(x + 1 - i, y); ctx.lineTo(x + 1 - i, y + 1); }
      ctx.stroke();
    }
    ctx.restore();
  }

  /** One of the card's hatch patterns, clipped to the tile.
   *
   *  pgf draws a pattern as parallel hairlines on a fixed grid; a crosshatch
   *  is two of those at right angles. So one routine covers all three codes,
   *  and which one a tile gets is only a colour and a list of angles.
   */
  _hatch(ctx, x, y, kind) {
    const style = HATCH[kind];
    if (!style) return;
    ctx.save();
    ctx.beginPath();
    ctx.rect(x, y, 1, 1);
    ctx.clip();
    ctx.translate(x + 0.5, y + 0.5);
    ctx.strokeStyle = style.css;
    ctx.lineWidth = HATCH_W;
    for (const angle of style.angles) {
      ctx.save();
      ctx.rotate(angle);
      for (let o = -0.75; o <= 0.75; o += HATCH_STEP) {
        ctx.beginPath();
        ctx.moveTo(o, -0.75);
        ctx.lineTo(o, 0.75);
        ctx.stroke();
      }
      ctx.restore();
    }
    ctx.restore();
  }

  /** An obstacle's dashed yellow outline -- the card's `postaction`. */
  _dashedOutline(ctx, x, y) {
    ctx.save();
    ctx.strokeStyle = HATCH.obstacle.css;
    ctx.lineWidth = OBSTACLE_DASH_W;
    ctx.setLineDash([OBSTACLE_DASH, OBSTACLE_DASH]);
    // Inset by half the stroke. The card lets it straddle the tile edge, but
    // the board fills tiles one at a time and a spilled outline would be
    // painted over by the neighbour drawn after it.
    const i = OBSTACLE_DASH_W / 2;
    ctx.strokeRect(x + i, y + i, 1 - 2 * i, 1 - 2 * i);
    ctx.restore();
  }

  /** The elevation as a number, bottom-left.
   *
   *  The printed card says it with a stack of cubes, and this draws that too
   *  -- but at a phone's zoom one cube and two are a dozen pixels apart, and
   *  reading e2 as e3 is reading the movement cost wrong by a whole point. The
   *  bottom-left corner is the one free corner: the ordinal badge is top-left,
   *  the status pips are top-right and the code glyphs are bottom-right.
   */
  _drawElevationLevel(ctx, x, y, elev, s) {
    if (elev <= 0 || s < 26) return;
    ctx.save();
    ctx.fillStyle = 'rgba(9,13,19,0.82)';
    this._roundRect(ctx, x + 0.05, y + 1 - 0.28, 0.26, 0.23, 0.05);
    ctx.fill();
    ctx.strokeStyle = ELEV_CSS[Math.min(3, elev)];
    ctx.lineWidth = 1.4 / s;
    this._roundRect(ctx, x + 0.05, y + 1 - 0.28, 0.26, 0.23, 0.05);
    ctx.stroke();
    ctx.fillStyle = '#dbe6ff';
    ctx.font = `800 ${0.17}px system-ui, sans-serif`;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(`\u25B2${elev}`, x + 0.18, y + 1 - 0.165);
    ctx.restore();
  }

  /** The glyphs the card stamps in the tile's bottom-right corner.
   *
   *  More than one code on a tile means more than one glyph, and the card lays
   *  them out right to left from that corner, so this does too.
   */
  _drawTileGlyphs(ctx, x, y, t, elev, s) {
    if (s < 20) return;                 // smaller than a few pixels: pointless
    const stems = [];
    if (elev > 0) stems.push(`e${elev}`);
    if (t.impassable) stems.push('imp');
    if (t.obstacle) stems.push('obs');
    if (t.objective) stems.push('obj');
    if (t.tokenSpawn) stems.push('tkn');
    let cx = x + 1 - TILE_ICON_INSET;
    const cy = y + 1 - TILE_ICON_INSET;
    for (const stem of stems) {
      const art = this._image(tileIconUrl(stem));
      if (art && art.complete && art.naturalWidth) {
        ctx.save();
        // The glyph is black line art, drawn on a bright aerial photograph on
        // the card. Here it can land on a dark tile, so it gets a pale halo
        // rather than a repaint -- the shape stays the printed one.
        ctx.shadowColor = 'rgba(232,242,255,0.85)';
        ctx.shadowBlur = 3;
        const w = TILE_ICON_W;
        const h = w * (art.naturalHeight / art.naturalWidth);
        ctx.drawImage(art, cx - w / 2, cy - h / 2, w, h);
        ctx.restore();
      }
      cx -= TILE_ICON_W;
      if (cx < TILE_ICON_INSET) break;  // no room left in the row
    }
  }

  _drawCardSeams(ctx, x0, y0, x1, y1, s) {
    ctx.strokeStyle = 'rgba(150,180,220,0.30)';
    ctx.lineWidth = 1.6 / s;
    ctx.beginPath();
    for (let y = y0; y <= y1; y++) {
      for (let x = x0; x <= x1; x++) {
        const t = this.tiles.get(`${x},${y}`);
        if (!t) continue;
        const right = this.tiles.get(`${x + 1},${y}`);
        const below = this.tiles.get(`${x},${y + 1}`);
        if (right && right.card !== t.card) { ctx.moveTo(x + 1, y); ctx.lineTo(x + 1, y + 1); }
        if (below && below.card !== t.card) { ctx.moveTo(x, y + 1); ctx.lineTo(x + 1, y + 1); }
      }
    }
    ctx.stroke();
  }

  /** The area a token affects, as a wash and the silhouette of its edge.
   *
   *  A gravity well re-prices every step away from it for five tiles and puts
   *  nothing on the board to say so, which is how a perfectly correct refusal
   *  comes to look like an engine bug. The radius is the engine's
   *  (`token.aura.radius`) -- the client draws a ring, it does not know the
   *  rule.
   */
  _drawAuras(ctx, x0, y0, x1, y1, s) {
    for (const token of this.view.tokens || []) {
      if (!token.pos || token.alive === false || !token.aura) continue;
      const css = AURA_CSS[token.kind];
      if (!css) continue;
      const r = Number(token.aura.radius) || 0;
      if (r <= 0) continue;
      const inside = (x, y) => Math.max(Math.abs(x - token.pos.x),
                                        Math.abs(y - token.pos.y)) <= r;
      const lo = { x: token.pos.x - r, y: token.pos.y - r };
      const hi = { x: token.pos.x + r, y: token.pos.y + r };
      ctx.fillStyle = `${css}0.07)`;
      ctx.fillRect(lo.x, lo.y, hi.x - lo.x + 1, hi.y - lo.y + 1);
      // Only the boundary, the way the sight cone is drawn: an outline on
      // every tile of a 11x11 block is a grid, not a shape.
      ctx.beginPath();
      for (let y = Math.max(y0, lo.y); y <= Math.min(y1, hi.y); y++) {
        for (let x = Math.max(x0, lo.x); x <= Math.min(x1, hi.x); x++) {
          if (!inside(x, y)) continue;
          if (!inside(x, y - 1)) { ctx.moveTo(x, y); ctx.lineTo(x + 1, y); }
          if (!inside(x, y + 1)) { ctx.moveTo(x, y + 1); ctx.lineTo(x + 1, y + 1); }
          if (!inside(x - 1, y)) { ctx.moveTo(x, y); ctx.lineTo(x, y + 1); }
          if (!inside(x + 1, y)) { ctx.moveTo(x + 1, y); ctx.lineTo(x + 1, y + 1); }
        }
      }
      ctx.strokeStyle = `${css}0.75)`;
      ctx.lineWidth = 2 / s;
      ctx.lineJoin = 'round';
      ctx.setLineDash([0.22, 0.14]);
      ctx.stroke();
      ctx.setLineDash([]);
    }
  }

  _drawOverlays(ctx, x0, y0, x1, y1, s) {
    this._drawAuras(ctx, x0, y0, x1, y1, s);
    const { reach, beyond, los, targets, deploy, place, picked, confirm } = this.overlays;
    if (deploy && deploy.size) {
      const pulse = 0.5 + 0.5 * Math.sin((performance.now() - this._t0) / 420);
      for (const key of deploy) {
        const [x, y] = key.split(',').map(Number);
        if (x < x0 || x > x1 || y < y0 || y > y1) continue;
        ctx.fillStyle = `rgba(120,200,255,${0.16 + 0.10 * pulse})`;
        ctx.fillRect(x, y, 1, 1);
        ctx.strokeStyle = 'rgba(140,215,255,0.8)';
        ctx.lineWidth = 1.4 / s;
        ctx.strokeRect(x + 1 / s, y + 1 / s, 1 - 2 / s, 1 - 2 / s);
      }
    }
    if (this.options.los && los && los.size) {
      ctx.fillStyle = 'rgba(255,110,90,0.15)';
      for (const key of los) {
        const [x, y] = key.split(',').map(Number);
        if (x < x0 || x > x1 || y < y0 || y > y1) continue;
        ctx.fillRect(x, y, 1, 1);
      }
      // The *edge* of what can be seen, not a border on every tile: a wash
      // this pale over half the map has no readable shape, and a grid of
      // outlines inside it has too much. So only the sides where a seen tile
      // meets an unseen one are drawn, which is the silhouette of the cone.
      ctx.beginPath();
      for (const key of los) {
        const [x, y] = key.split(',').map(Number);
        if (x < x0 - 1 || x > x1 + 1 || y < y0 - 1 || y > y1 + 1) continue;
        if (!los.has(`${x},${y - 1}`)) { ctx.moveTo(x, y); ctx.lineTo(x + 1, y); }
        if (!los.has(`${x},${y + 1}`)) { ctx.moveTo(x, y + 1); ctx.lineTo(x + 1, y + 1); }
        if (!los.has(`${x - 1},${y}`)) { ctx.moveTo(x, y); ctx.lineTo(x, y + 1); }
        if (!los.has(`${x + 1},${y}`)) { ctx.moveTo(x + 1, y); ctx.lineTo(x + 1, y + 1); }
      }
      ctx.strokeStyle = 'rgba(255,96,72,0.85)';
      ctx.lineWidth = 2.2 / s;
      ctx.lineJoin = 'round';
      ctx.stroke();
    }
    // Priced but not offered: what the tile would have cost. Grey, and drawn
    // before the legal ones so a tile that is both never reads as reachable.
    if (beyond && beyond.size) {
      for (const [key, cost] of beyond) {
        const [x, y] = key.split(',').map(Number);
        if (x < x0 || x > x1 || y < y0 || y > y1) continue;
        ctx.fillStyle = 'rgba(150,165,185,0.18)';
        ctx.fillRect(x, y, 1, 1);
        ctx.strokeStyle = 'rgba(170,185,205,0.45)';
        ctx.lineWidth = 1.2 / s;
        ctx.setLineDash([0.12, 0.09]);
        ctx.strokeRect(x + 1 / s, y + 1 / s, 1 - 2 / s, 1 - 2 / s);
        ctx.setLineDash([]);
        if (s > 30 && cost !== null && cost !== undefined) {
          ctx.fillStyle = 'rgba(214,226,240,0.62)';
          ctx.font = `700 ${0.3}px system-ui, sans-serif`;
          ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
          ctx.fillText(String(cost), x + 0.5, y + 0.72);
        }
      }
    }
    if (reach && reach.size) {
      for (const [key, cost] of reach) {
        const [x, y] = key.split(',').map(Number);
        if (x < x0 || x > x1 || y < y0 || y > y1) continue;
        ctx.fillStyle = cost === 0 ? 'rgba(78,201,138,0.16)' : 'rgba(78,201,138,0.30)';
        ctx.fillRect(x, y, 1, 1);
        ctx.strokeStyle = 'rgba(78,201,138,0.75)';
        ctx.lineWidth = 1.4 / s;
        ctx.strokeRect(x + 1 / s, y + 1 / s, 1 - 2 / s, 1 - 2 / s);
        // `null` means the decision did not say what the tile costs, so no
        // number is drawn. It must not fall back to 0: "stay" on every tile
        // is worse than no label at all.
        if (s > 30 && cost !== null && cost !== undefined) {
          ctx.fillStyle = 'rgba(220,255,235,0.85)';
          ctx.font = `700 ${0.3}px system-ui, sans-serif`;
          ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
          ctx.fillText(cost === 0 ? 'stay' : String(cost), x + 0.5, y + 0.72);
        }
      }
    }
    // Somewhere to *put* something -- a barricade, a portal end, a drone.
    // Orange rather than movement's green: the question is not "where do I go"
    // but "where does this go", and confusing the two costs an action.
    if (place && place.size) {
      for (const key of place) {
        const [x, y] = key.split(',').map(Number);
        if (x < x0 || x > x1 || y < y0 || y > y1) continue;
        ctx.fillStyle = 'rgba(232,163,61,0.22)';
        ctx.fillRect(x, y, 1, 1);
        ctx.strokeStyle = 'rgba(255,183,77,0.8)';
        ctx.lineWidth = 1.4 / s;
        ctx.strokeRect(x + 1 / s, y + 1 / s, 1 - 2 / s, 1 - 2 / s);
      }
    }
    // The ones already marked, numbered in the order they were tapped. They
    // are not placed yet -- nothing is sent until the player commits.
    if (picked && picked.length) {
      const pulse = 0.5 + 0.5 * Math.sin((performance.now() - this._t0) / 320);
      picked.forEach((spot, i) => {
        const { x, y } = spot;
        if (x < x0 || x > x1 || y < y0 || y > y1) return;
        ctx.fillStyle = `rgba(232,163,61,${0.42 + 0.14 * pulse})`;
        ctx.fillRect(x, y, 1, 1);
        ctx.strokeStyle = '#ffb74d';
        ctx.lineWidth = 3 / s;
        ctx.strokeRect(x + 2 / s, y + 2 / s, 1 - 4 / s, 1 - 4 / s);
        if (s > 24 && picked.length > 1) {
          ctx.fillStyle = '#231303';
          ctx.font = `800 ${0.34}px system-ui, sans-serif`;
          ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
          ctx.fillText(String(i + 1), x + 0.5, y + 0.5);
        }
      });
    }
    if (targets && targets.size) {
      const pulse = 0.5 + 0.5 * Math.sin((performance.now() - this._t0) / 260);
      for (const key of targets) {
        const [x, y] = key.split(',').map(Number);
        ctx.strokeStyle = `rgba(255,93,93,${0.55 + 0.45 * pulse})`;
        ctx.lineWidth = 3 / s;
        ctx.strokeRect(x + 2 / s, y + 2 / s, 1 - 4 / s, 1 - 4 / s);
      }
    }
    if (confirm) this._drawConfirm(ctx, confirm, s);
  }

  /** The tile a tap has *proposed*, waiting for the second tap that commits it.
   *
   *  A phone makes a misfire far too cheap, and a move cannot be taken back,
   *  so a destination is picked twice: once to say where, once to mean it. The
   *  marker has to be unmistakable at FIT as well as zoomed in, hence the
   *  ring, the corner ticks and the pulse rather than a subtle tint.
   */
  _drawConfirm(ctx, confirm, s) {
    const { x, y } = confirm;
    const pulse = 0.5 + 0.5 * Math.sin((performance.now() - this._t0) / 190);
    ctx.save();
    ctx.fillStyle = `rgba(242,193,78,${0.18 + 0.14 * pulse})`;
    ctx.fillRect(x, y, 1, 1);
    ctx.strokeStyle = `rgba(255,214,110,${0.75 + 0.25 * pulse})`;
    ctx.lineWidth = 3.5 / s;
    this._roundRect(ctx, x + 0.06, y + 0.06, 0.88, 0.88, 0.16);
    ctx.stroke();
    // Corner ticks: at FIT the ring alone is only a few pixels across.
    ctx.lineWidth = 2.5 / s;
    ctx.beginPath();
    for (const [cx, cy, dx, dy] of [
      [0.02, 0.02, 1, 1], [0.98, 0.02, -1, 1],
      [0.02, 0.98, 1, -1], [0.98, 0.98, -1, -1]]) {
      ctx.moveTo(x + cx + 0.26 * dx, y + cy);
      ctx.lineTo(x + cx, y + cy);
      ctx.lineTo(x + cx, y + cy + 0.26 * dy);
    }
    ctx.stroke();
    if (s > 26) {
      ctx.fillStyle = 'rgba(255,236,180,0.95)';
      ctx.font = `800 ${0.24}px system-ui, sans-serif`;
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText('TAP AGAIN', x + 0.5, y + 0.5);
    }
    ctx.restore();
  }

  _drawTokens(ctx, s) {
    const now = performance.now();
    const pending = this.view.pending;
    const activeTokenId = (pending && pending.context && pending.context.token) || null;
    const activePos = (pending && pending.context && pending.context.pos) || null;

    for (const token of this.view.tokens || []) {
      if (!token.pos || token.alive === false) continue;
      const { x, y } = token.pos;
      const isActive = (activeTokenId && token.id === activeTokenId)
        || (activePos && token.pos.x === activePos.x && token.pos.y === activePos.y && token.kind === 'image');

      if (isActive) {
        const pulse = 0.5 + 0.5 * Math.sin((now - this._t0) / 180);
        ctx.save();
        ctx.strokeStyle = `rgba(242,193,78,${0.6 + 0.4 * pulse})`;
        ctx.lineWidth = 4 / s;
        ctx.shadowColor = 'rgba(242,193,78,0.85)';
        ctx.shadowBlur = 10;
        this._roundRect(ctx, x + 0.02, y + 0.02, 0.96, 0.96, 0.2);
        ctx.stroke();
        ctx.restore();
      }

      // The numbered piece art encodes remaining hit points, so an undamaged
      // Tower and a Tower one hit from gone are different pictures -- which is
      // a damage read-out you can take in without reading a number.
      // Ephemeral Images ship as three different pictures on purpose: the
      // side projecting them sees which one it is standing on and which are
      // decoys, and everyone else sees three identical images.
      let kind = token.kind;
      if (kind === 'image' && token.owner === this.seat) {
        kind = token.real ? 'real' : 'illusion';
      }
      const art = this.options.art
        ? this._image(tokenImageUrl(kind, token.hp, token.card)) : null;
      if (art && art.complete && art.naturalWidth) {
        ctx.drawImage(art, x + 0.04, y + 0.04, 0.92, 0.92);
        if (token.carrier) {
          ctx.strokeStyle = 'rgba(242,193,78,0.9)';
          ctx.lineWidth = 2 / s;
          this._roundRect(ctx, x + 0.06, y + 0.06, 0.88, 0.88, 0.16);
          ctx.stroke();
        }
        this._drawOwnerMark(ctx, token, s, isActive);
        continue;
      }
      const style = TOKEN_STYLE[token.kind] || {};
      ctx.beginPath();
      ctx.arc(x + 0.5, y + 0.5, 0.3, 0, Math.PI * 2);
      ctx.fillStyle = style.css || '#c8b6ff';
      ctx.globalAlpha = 0.85;
      ctx.fill();
      ctx.globalAlpha = 1;
      ctx.lineWidth = 1.5 / s;
      ctx.strokeStyle = token.carrier ? 'rgba(242,193,78,0.95)' : 'rgba(10,13,18,0.9)';
      ctx.stroke();
      // A counter with hit points shows them; one with a single hit point --
      // a gang, a refugee -- shows what it *is*, because three anonymous
      // circles in the same corner of the map are not a game state.
      const mark = token.maxHp > 1 ? String(token.hp) : (style.mark || '');
      if (mark && s > 18) {
        ctx.fillStyle = '#0a0d12';
        ctx.font = `700 ${0.34}px system-ui, sans-serif`;
        ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
        ctx.fillText(mark, x + 0.5, y + 0.54);
      }
      this._drawOwnerMark(ctx, token, s, isActive);
    }
  }

  /** Whose piece this is, for a token that stands in for a frame.
   *
   *  Three identical illusions in the middle of a fight are unreadable
   *  otherwise: with two Mystics on the table there can be six of them, and
   *  the picture alone says neither which side projected one nor which frame
   *  it belongs to. So an image gets the same two marks a frame does -- the
   *  seat's colour as a ring, and the frame's ordinal badge in the corner --
   *  and nothing else, because *which* of the three it is remains the thing
   *  the card exists to withhold.
   */
  _drawOwnerMark(ctx, token, s, isActive = false) {
    if (!token.frame || token.kind !== 'image') return;
    const { x, y } = token.pos;
    const mine = token.owner === this.seat;
    ctx.save();
    ctx.strokeStyle = mine ? '#3fa7ff' : '#ff5d5d';
    ctx.lineWidth = 2 / s;
    this._roundRect(ctx, x + 0.08, y + 0.08, 0.84, 0.84, 0.18);
    ctx.stroke();
    const mark = frameMark(token.frame);
    if (mark && s > 16) {
      ctx.fillStyle = 'rgba(9,13,19,0.88)';
      this._roundRect(ctx, x + 0.04, y + 0.04, 0.30, 0.24, 0.06);
      ctx.fill();
      ctx.strokeStyle = mine ? '#3fa7ff' : '#ff5d5d';
      ctx.lineWidth = 1.4 / s;
      this._roundRect(ctx, x + 0.04, y + 0.04, 0.30, 0.24, 0.06);
      ctx.stroke();
      ctx.fillStyle = '#e8f0ff';
      ctx.font = `800 ${0.19}px system-ui, sans-serif`;
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(mark, x + 0.19, y + 0.17);
    }
    if (mine && s > 14) {
      const isReal = !!token.real;
      const text = isReal ? 'REAL' : 'IMAGE';
      const badgeW = isReal ? 0.44 : 0.52;
      const badgeH = 0.22;
      const bx = x + 0.5 - badgeW / 2;
      const by = y + 0.72;
      ctx.fillStyle = isReal ? 'rgba(39, 174, 96, 0.95)' : 'rgba(142, 68, 173, 0.92)';
      this._roundRect(ctx, bx, by, badgeW, badgeH, 0.06);
      ctx.fill();
      ctx.strokeStyle = isReal ? '#2ecc71' : '#bb86fc';
      ctx.lineWidth = 1.2 / s;
      this._roundRect(ctx, bx, by, badgeW, badgeH, 0.06);
      ctx.stroke();
      ctx.fillStyle = '#ffffff';
      ctx.font = `800 ${0.15}px system-ui, sans-serif`;
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(text, x + 0.5, by + badgeH / 2 + 0.01);
    }
    if (isActive && s > 16) {
      const tagW = 0.54;
      const tagH = 0.22;
      const tx = x + 0.96 - tagW;
      const ty = y + 0.04;
      ctx.fillStyle = 'rgba(242, 193, 78, 0.95)';
      this._roundRect(ctx, tx, ty, tagW, tagH, 0.06);
      ctx.fill();
      ctx.fillStyle = '#0a0d12';
      ctx.font = `900 ${0.13}px system-ui, sans-serif`;
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText('MOVING', tx + tagW / 2, ty + tagH / 2 + 0.01);
    }
    ctx.restore();
  }

  /** Every frame on the board, back to front.
   *
   *  With art on, a frame is a **standee**: the mech itself, cut out of its
   *  card artwork, standing on the bottom edge of its tile. It is drawn taller
   *  than one tile because a mech that fits inside a 24-pixel square is a
   *  smudge -- so the drawing order matters, and frames are painted from the
   *  top of the board down, letting a nearer standee overlap the one behind
   *  it exactly as a model would on a table.
   *
   *  With art off you get the abstract counter, which is still the faster read
   *  at FIT: a coloured box with three letters and a damage strip.
   */
  _drawFrames(ctx, s) {
    const now = performance.now();
    const order = (this.view.frames || [])
      .filter((f) => f.pos)
      .slice()
      .sort((a, b) => (a.pos.y - b.pos.y) || (a.pos.x - b.pos.x));
    for (const f of order) {
      const mine = f.seat === this.seat;
      const { x, y } = f.pos;
      const alive = f.alive;
      const art = this.options.art ? this._image(frameImageUrl(f.name)) : null;
      const standee = !!(art && art.complete && art.naturalWidth);
      ctx.globalAlpha = alive ? 1 : 0.35;

      if (f.id === this.acting) {
        const pulse = 0.5 + 0.5 * Math.sin((now - this._t0) / 200);
        ctx.strokeStyle = `rgba(242,193,78,${0.4 + 0.6 * pulse})`;
        ctx.lineWidth = 3.5 / s;
        this._roundRect(ctx, x + 0.02, y + 0.02, 0.96, 0.96, 0.2);
        ctx.stroke();
      }
      if (f.id === this.selected) {
        ctx.strokeStyle = '#ffffff';
        ctx.lineWidth = 2.5 / s;
        this._roundRect(ctx, x + 0.04, y + 0.04, 0.92, 0.92, 0.18);
        ctx.stroke();
      }

      if (standee) {
        this._drawStandee(ctx, f, art, s, mine);
      } else {
        ctx.fillStyle = mine ? '#1d5a8f' : '#8f2626';
        this._roundRect(ctx, x + 0.11, y + 0.11, 0.78, 0.78, 0.16);
        ctx.fill();
        ctx.strokeStyle = mine ? '#3fa7ff' : '#ff5d5d';
        ctx.lineWidth = 2 / s;
        this._roundRect(ctx, x + 0.11, y + 0.11, 0.78, 0.78, 0.16);
        ctx.stroke();

        if (s > 14) {
          ctx.fillStyle = '#f2f7ff';
          ctx.font = `800 ${0.3}px system-ui, sans-serif`;
          ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
          // Left of centre: the right-hand strip is the damage read-out.
          ctx.fillText(abbrev(f.name), x + 0.45, y + 0.5);
        }
      }

      // Damage: three ticks down the right edge, High at the top.
      const zones = ['High', 'Mid', 'Low'];
      for (let i = 0; i < 3; i++) {
        const z = zones[i];
        const armour = (f.armour && f.armour[z]) || 0;
        const dmg = (f.damage && f.damage[z]) || 0;
        if (!armour) continue;
        const top = y + 0.14 + i * 0.25;
        ctx.fillStyle = 'rgba(6,9,13,0.75)';
        ctx.fillRect(x + 0.80, top, 0.09, 0.21);
        const share = Math.min(1, dmg / armour);
        if (share > 0) {
          ctx.fillStyle = (f.lastHit && f.lastHit[z]) ? '#ffb04d' : '#ff5d5d';
          ctx.fillRect(x + 0.80, top + 0.21 * (1 - share), 0.09, 0.21 * share);
        }
      }
      // Two frames of the same model look *identical* as standees, so the
      // ordinal off the frame's id is not decoration -- it is the only thing
      // telling them apart.
      this._drawFrameMark(ctx, f, s);
      if (alive) this._drawCarrying(ctx, f, s);
      if (alive) this._drawStatusPips(ctx, f, s);
      if (f.cloaked && mine && s > 14) {
        const bx = x + 0.5 - 0.22;
        const by = y + 0.72;
        ctx.fillStyle = 'rgba(39, 174, 96, 0.95)';
        this._roundRect(ctx, bx, by, 0.44, 0.22, 0.06);
        ctx.fill();
        ctx.strokeStyle = '#2ecc71';
        ctx.lineWidth = 1.2 / s;
        this._roundRect(ctx, bx, by, 0.44, 0.22, 0.06);
        ctx.stroke();
        ctx.fillStyle = '#ffffff';
        ctx.font = `800 ${0.15}px system-ui, sans-serif`;
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText('REAL', x + 0.5, by + 0.12);

        const pending = this.view.pending;
        const activePos = (pending && pending.context && pending.context.pos) || null;
        const isActive = (pending && pending.context && pending.context.is_real)
          || (activePos && f.pos.x === activePos.x && f.pos.y === activePos.y)
          || (f.id === this.acting && pending && (pending.kind === 'move' || pending.kind === 'effect_choice'));
        if (isActive && s > 16) {
          const tagW = 0.54;
          const tagH = 0.22;
          const tx = x + 0.96 - tagW;
          const ty = y + 0.04;
          ctx.fillStyle = 'rgba(242, 193, 78, 0.95)';
          this._roundRect(ctx, tx, ty, tagW, tagH, 0.06);
          ctx.fill();
          ctx.fillStyle = '#0a0d12';
          ctx.font = `900 ${0.13}px system-ui, sans-serif`;
          ctx.textAlign = 'center';
          ctx.textBaseline = 'middle';
          ctx.fillText('MOVING', tx + tagW / 2, ty + tagH / 2 + 0.01);
        }
      }
      ctx.globalAlpha = 1;
    }
  }

  // ------------------------------------------------- what just happened
  //
  // The replay marks. The rulebook draws its own play examples with a small,
  // fixed vocabulary (`rules/rules.tex`, the play-example helpers), and these
  // are those marks on the live board rather than a second invented language:
  //
  //   * a dotted ring where a frame was, and a dashed arrow to where it is
  //     (`\ghost` and the `moveline` style);
  //   * a red arrow from attacker to target -- solid at melee reach, dotted
  //     for a shot (`attackline` / `shotline`);
  //   * a burst carrying the number of marks that landed (`\burst`);
  //   * the block shield itself on a zone that was stopped (`\blockmark`),
  //     drawn from the same path the printed cards use.
  //
  // They are drawn on top of everything, and only while a replay frame is on
  // screen -- `setBeat(null)` is the resting state.

  _drawBeat(ctx, s) {
    const beat = this.beat;
    if (!beat) return;
    for (const move of beat.moves || []) this._moveMark(ctx, move, s);
    this._attackMark(ctx, s);
    for (const hit of beat.hits || []) this._burst(ctx, hit, s);
    for (const gone of beat.dead || []) this._deadMark(ctx, gone, s);
  }

  /** Where a frame was, and the route it took to where it is now. */
  _moveMark(ctx, move, s) {
    const a = { x: move.from.x + 0.5, y: move.from.y + 0.5 };
    const b = { x: move.to.x + 0.5, y: move.to.y + 0.5 };
    ctx.save();
    ctx.strokeStyle = '#f2c14e';
    ctx.lineWidth = 2.2 / s;
    ctx.setLineDash([0.1, 0.07]);
    ctx.beginPath();
    ctx.arc(a.x, a.y, 0.34, 0, Math.PI * 2);
    ctx.stroke();
    // Stop the shaft short of the destination so the arrowhead is the thing
    // that touches the tile, not a line ending under the standee.
    const len = Math.hypot(b.x - a.x, b.y - a.y) || 1;
    const ux = (b.x - a.x) / len;
    const uy = (b.y - a.y) / len;
    ctx.beginPath();
    ctx.moveTo(a.x + ux * 0.36, a.y + uy * 0.36);
    ctx.lineTo(b.x - ux * 0.34, b.y - uy * 0.34);
    ctx.stroke();
    ctx.setLineDash([]);
    this._arrowHead(ctx, b.x - ux * 0.32, b.y - uy * 0.32, ux, uy, 0.26, '#f2c14e');
    ctx.restore();
  }

  /** Attacker to target, with a shield on every zone the block stopped. */
  _attackMark(ctx, s) {
    const res = this.view.resolving;
    const attack = res && res.attack;
    if (!attack) return;
    const from = this._posOf('frame', res.frameId);
    const to = this._posOf(attack.targetKind, attack.targetId);
    if (!from || !to) return;                 // one of them is hidden from us
    const a = { x: from.x + 0.5, y: from.y + 0.5 };
    const b = { x: to.x + 0.5, y: to.y + 0.5 };
    const reach = Math.max(Math.abs(from.x - to.x), Math.abs(from.y - to.y));
    ctx.save();
    ctx.strokeStyle = '#e0503c';
    ctx.lineWidth = (reach > 1 ? 1.9 : 2.6) / s;
    if (reach > 1) ctx.setLineDash([0.05, 0.06]);   // a shot, not a swing
    const len = Math.hypot(b.x - a.x, b.y - a.y) || 1;
    const ux = (b.x - a.x) / len;
    const uy = (b.y - a.y) / len;
    ctx.beginPath();
    ctx.moveTo(a.x + ux * 0.34, a.y + uy * 0.34);
    ctx.lineTo(b.x - ux * 0.40, b.y - uy * 0.40);
    ctx.stroke();
    ctx.setLineDash([]);
    this._arrowHead(ctx, b.x - ux * 0.38, b.y - uy * 0.38, ux, uy, 0.28, '#e0503c');
    ctx.restore();

    const blocked = attack.blocked || [];
    const zones = attack.zones || {};
    // Stacked down the target's left edge, High at the top -- the same order
    // the zones run in on a card.
    ZONE_ORDER.forEach((zone, i) => {
      if (!blocked.includes(zone) || !zones[zone]) return;
      this._blockShield(ctx, to.x - 0.10, to.y + 0.22 + i * 0.28,
        (zones[zone] || 0) > 1, s);
    });
  }

  /** The printed block marker: the shape from `card_macros.tex`, on canvas.
   *
   *  `\normalblockpath` is a flat top with a pointed bottom; `\superblockpath`
   *  notches the top and pinches the sides, and is drawn wider. Keeping the
   *  same silhouette here means a player who has learned to read the card can
   *  read the board without translating.
   */
  _blockShield(ctx, cx, cy, superBlock, s) {
    const hw = (superBlock ? 0.13 * 1.3 : 0.13);
    const hh = 0.145;
    const path = () => {
      ctx.beginPath();
      if (superBlock) {
        ctx.moveTo(cx - hw, cy - hh);
        ctx.lineTo(cx, cy - 0.66 * hh);
        ctx.lineTo(cx + hw, cy - hh);
        ctx.lineTo(cx + 0.8 * hw, cy + 0.35 * hh);
        ctx.lineTo(cx, cy + hh);
        ctx.lineTo(cx - 0.8 * hw, cy + 0.35 * hh);
      } else {
        ctx.moveTo(cx - hw, cy - hh);
        ctx.lineTo(cx + hw, cy - hh);
        ctx.lineTo(cx + hw, cy + 0.35 * hh);
        ctx.lineTo(cx, cy + hh);
        ctx.lineTo(cx - hw, cy + 0.35 * hh);
      }
      ctx.closePath();
    };
    ctx.save();
    ctx.lineJoin = 'round';
    // Black rim first, behind the fill, exactly as the macro stacks them.
    ctx.strokeStyle = '#05070a';
    ctx.lineWidth = 5 / s;
    path(); ctx.stroke();
    ctx.fillStyle = 'rgba(160,205,255,0.55)';
    path(); ctx.fill();
    ctx.strokeStyle = '#9fd0ff';
    ctx.lineWidth = 2.6 / s;
    path(); ctx.stroke();
    ctx.restore();
  }

  /** Damage that landed: the rulebook's burst, carrying the number of marks. */
  _burst(ctx, hit, s) {
    const pos = this._posOf('frame', hit.id);
    if (!pos) return;
    const i = Math.max(0, ZONE_ORDER.indexOf(hit.zone));
    const cx = pos.x + 1.06;
    const cy = pos.y + 0.24 + i * 0.28;
    ctx.save();
    ctx.beginPath();
    for (let k = 0; k < 16; k++) {
      const r = k % 2 ? 0.075 : 0.165;
      const t = (k / 16) * Math.PI * 2 - Math.PI / 2;
      const px = cx + Math.cos(t) * r;
      const py = cy + Math.sin(t) * r;
      if (k) ctx.lineTo(px, py); else ctx.moveTo(px, py);
    }
    ctx.closePath();
    ctx.fillStyle = '#ff8a2b';
    ctx.fill();
    ctx.strokeStyle = '#7a1d0c';
    ctx.lineWidth = 1.6 / s;
    ctx.stroke();
    ctx.fillStyle = '#22120a';
    ctx.font = `800 ${0.17}px system-ui, sans-serif`;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(String(hit.amount), cx, cy + 0.005);
    ctx.restore();
  }

  /** A frame that died on this beat.
   *
   *  It has no position any more -- the engine takes a destroyed frame off the
   *  board -- so the tile comes from where it was standing when the previous
   *  replay frame was taken.
   */
  _deadMark(ctx, gone, s) {
    const pos = gone && gone.pos;
    if (!pos) return;
    const cx = pos.x + 0.5;
    const cy = pos.y + 0.5;
    ctx.save();
    ctx.strokeStyle = '#ff5d5d';
    ctx.lineWidth = 4 / s;
    ctx.beginPath();
    ctx.arc(cx, cy, 0.46, 0, Math.PI * 2);
    ctx.moveTo(cx - 0.3, cy - 0.3); ctx.lineTo(cx + 0.3, cy + 0.3);
    ctx.moveTo(cx + 0.3, cy - 0.3); ctx.lineTo(cx - 0.3, cy + 0.3);
    ctx.stroke();
    ctx.restore();
  }

  _arrowHead(ctx, x, y, ux, uy, size, colour) {
    const px = -uy;
    const py = ux;
    ctx.beginPath();
    ctx.moveTo(x + ux * size, y + uy * size);
    ctx.lineTo(x - px * size * 0.42, y - py * size * 0.42);
    ctx.lineTo(x + px * size * 0.42, y + py * size * 0.42);
    ctx.closePath();
    ctx.fillStyle = colour;
    ctx.fill();
  }

  /** The tile a frame or token is on, or `null` when this seat cannot see it. */
  _posOf(kind, id) {
    const source = kind === 'token' ? (this.view.tokens || []) : (this.view.frames || []);
    const found = source.find((e) => e.id === id);
    return found && found.pos ? found.pos : null;
  }

  /** The mech itself, standing on its tile, on a seat-coloured base. */
  _drawStandee(ctx, f, art, s, mine) {
    const { x, y } = f.pos;
    // The base does the work the counter used to: it says whose it is, and it
    // keeps the frame findable when the standee is a dark silhouette against
    // dark terrain.
    ctx.save();
    ctx.beginPath();
    ctx.ellipse(x + 0.5, y + 0.80, 0.38, 0.15, 0, 0, Math.PI * 2);
    ctx.fillStyle = mine ? 'rgba(29,90,143,0.85)' : 'rgba(143,38,38,0.85)';
    ctx.fill();
    ctx.lineWidth = 2 / s;
    ctx.strokeStyle = mine ? '#3fa7ff' : '#ff5d5d';
    ctx.stroke();

    // Fit the art into 1.15 tiles tall, standing on the base, never wider than
    // the tile -- a wide mech must not cover its neighbours' tiles. The height
    // cap is what keeps the *tall, thin* designs in proportion: they are the
    // ones the width cap never bites on, so a generous cap let them tower over
    // the squat mechs beside them for no reason but their silhouette.
    const maxH = 1.15;
    const maxW = 1.0;
    const ratio = art.naturalWidth / art.naturalHeight;
    let h = maxH;
    let w = h * ratio;
    if (w > maxW) { w = maxW; h = w / ratio; }
    ctx.shadowColor = 'rgba(0,0,0,0.55)';
    ctx.shadowBlur = 6;
    ctx.shadowOffsetY = 1;
    ctx.drawImage(art, x + 0.5 - w / 2, y + 0.86 - h, w, h);
    ctx.restore();
  }

  /** What is running on this frame, as pips along the top edge of its tile.
   *
   *  Statuses and the cards still in play in front of it. A status is a
   *  number the player has to hold in their head otherwise, and a persistent
   *  card -- Utter darkness, Fog of war -- changes what can be done to the
   *  frame with nothing on the board to say so.
   */
  /** The bomb, on whoever is running it in.
   *
   *  Dome Campus picks a carrier at setup and scores when *that* frame is on
   *  the site at the end of a turn -- so which of six frames it is decides the
   *  objective, and the board said nothing about it. The badge goes bottom
   *  right, the one corner a frame leaves free: the ordinal is top left, the
   *  status pips top right, the damage strip down the right edge and the tile's
   *  elevation bottom left.
   */
  _drawCarrying(ctx, f, s) {
    if (s < 22 || !this._carriers().has(f.id)) return;
    const { x, y } = f.pos;
    ctx.save();
    ctx.fillStyle = 'rgba(24,9,9,0.9)';
    this._roundRect(ctx, x + 1 - 0.31, y + 1 - 0.28, 0.26, 0.23, 0.05);
    ctx.fill();
    ctx.strokeStyle = '#ff8f5c';
    ctx.lineWidth = 1.4 / s;
    this._roundRect(ctx, x + 1 - 0.31, y + 1 - 0.28, 0.26, 0.23, 0.05);
    ctx.stroke();
    ctx.fillStyle = '#ffd2b8';
    ctx.font = `800 ${0.18}px system-ui, sans-serif`;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText('B', x + 1 - 0.18, y + 1 - 0.165);
    ctx.restore();
  }

  /** Frame ids an objective has attached itself to, as a set. */
  _carriers() {
    const objectives = (this.view.board || {}).objectives || [];
    return new Set(objectives.map((o) => o.carrier).filter(Boolean));
  }

  _drawStatusPips(ctx, f, s) {
    if (s < 20) return;
    const pips = [];
    for (const [name, turns] of Object.entries(f.statuses || {})) {
      const pip = STATUS_PIPS[name];
      if (pip && turns > 0) pips.push({ ...pip, n: turns });
    }
    const aside = (f.aside || []).length;
    if (aside) pips.push({ ...PERSIST_PIP, n: aside });
    if (!pips.length) return;

    const { x, y } = f.pos;
    // Along the top edge, right to left, clear of the ordinal badge top-left.
    let cx = x + 1 - PIP_W / 2 - 0.03;
    ctx.save();
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    for (const pip of pips.slice(0, 4)) {
      const cy = y + 0.03 + PIP_W / 2;
      ctx.beginPath();
      ctx.arc(cx, cy, PIP_W / 2, 0, Math.PI * 2);
      ctx.fillStyle = 'rgba(9,13,19,0.9)';
      ctx.fill();
      ctx.strokeStyle = pip.css;
      ctx.lineWidth = 1.6 / s;
      ctx.stroke();
      if (s > 30) {
        ctx.fillStyle = pip.css;
        ctx.font = `800 ${0.13}px system-ui, sans-serif`;
        ctx.fillText(pip.mark, cx, cy + 0.005);
      } else {
        ctx.beginPath();
        ctx.arc(cx, cy, PIP_W / 4, 0, Math.PI * 2);
        ctx.fillStyle = pip.css;
        ctx.fill();
      }
      cx -= PIP_W + 0.02;
      if (cx < x + 0.34) break;         // the ordinal badge lives here
    }
    ctx.restore();
  }

  /** The ordinal that tells one Kuwagata from the other, top-left of the tile. */
  _drawFrameMark(ctx, f, s) {
    const mark = frameMark(f.id);
    if (!mark || s < 16) return;
    const { x, y } = f.pos;
    ctx.save();
    ctx.fillStyle = 'rgba(9,13,19,0.88)';
    this._roundRect(ctx, x + 0.04, y + 0.04, 0.30, 0.24, 0.06);
    ctx.fill();
    ctx.strokeStyle = 'rgba(242,193,78,0.9)';
    ctx.lineWidth = 1.4 / s;
    this._roundRect(ctx, x + 0.04, y + 0.04, 0.30, 0.24, 0.06);
    ctx.stroke();
    ctx.fillStyle = '#ffe6a8';
    ctx.font = `800 ${0.19}px system-ui, sans-serif`;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(mark, x + 0.19, y + 0.17);
    ctx.restore();
  }

  _drawMinimap(ctx, w, h) {
    const pad = 8;
    const maxW = 78;
    const cell = Math.min(maxW / this.w, 120 / this.h);
    const mw = this.w * cell;
    const mh = this.h * cell;
    const ox = w - mw - pad;
    const oy = h - mh - pad;
    ctx.save();
    ctx.globalAlpha = 0.92;
    ctx.fillStyle = 'rgba(10,13,18,0.9)';
    this._roundRect(ctx, ox - 4, oy - 4, mw + 8, mh + 8, 6);
    ctx.fill();
    ctx.strokeStyle = '#263041';
    ctx.lineWidth = 1;
    ctx.stroke();

    ctx.fillStyle = '#1b2531';
    ctx.fillRect(ox, oy, mw, mh);
    for (const [key, t] of this.tiles) {
      const [x, y] = key.split(',').map(Number);
      if (t.impassable) ctx.fillStyle = '#0a0e13';
      else if (t.elev > 0) ctx.fillStyle = ELEV_FLAT[Math.min(3, t.elev)];
      else continue;
      ctx.fillRect(ox + x * cell, oy + y * cell, cell, cell);
    }
    // A minimap cell is a few pixels -- too small for the card's hatch, so
    // the objective tiles get its colour as a flat block instead.
    for (const [key] of this.objectiveTiles) {
      const [x, y] = key.split(',').map(Number);
      ctx.fillStyle = 'rgba(0,255,0,0.6)';
      ctx.fillRect(ox + x * cell, oy + y * cell, cell, cell);
    }
    for (const f of this.view.frames || []) {
      if (!f.pos || !f.alive) continue;
      ctx.fillStyle = f.seat === this.seat ? '#3fa7ff' : '#ff5d5d';
      ctx.fillRect(ox + f.pos.x * cell - 0.5, oy + f.pos.y * cell - 0.5, cell + 1, cell + 1);
    }
    const tl = this.toBoard(0, 0);
    const br = this.toBoard(w, h);
    ctx.strokeStyle = '#e6edf3';
    ctx.lineWidth = 1.2;
    ctx.strokeRect(
      ox + Math.max(0, tl.x) * cell,
      oy + Math.max(0, tl.y) * cell,
      Math.min(this.w, br.x - Math.max(0, tl.x)) * cell,
      Math.min(this.h, br.y - Math.max(0, tl.y)) * cell,
    );
    ctx.restore();
  }

  _roundRect(ctx, x, y, w, h, r) {
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.arcTo(x + w, y, x + w, y + h, r);
    ctx.arcTo(x + w, y + h, x, y + h, r);
    ctx.arcTo(x, y + h, x, y, r);
    ctx.arcTo(x, y, x + w, y, r);
    ctx.closePath();
  }
}

export function abbrev(name) {
  const parts = String(name || '').split(/[\s-]+/).filter(Boolean);
  if (!parts.length) return '?';
  if (parts.length === 1) return parts[0].slice(0, 3).toUpperCase();
  return (parts[0][0] + parts[1][0] + (parts[1][1] || '')).toUpperCase();
}
