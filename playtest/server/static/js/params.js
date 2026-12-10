// AI parameter and two-level policy controls, built from `GET /api/ai/params`.
//
// `ParamForm` renders the team-level presets and tunable numeric weights
// (grouped into Team strategy vs Base frame weights using `p.scope`).
// `FramePolicyEditor` renders per-frame role selectors (Default baseline,
// named tactical roles, Learned policies) plus optional per-frame weight
// tuning and "Save as learned" persistence for future GA/tuning workflows.

import { escapeHtml } from './cards.js';

export class ParamForm {
  /**
   * @param {HTMLElement} host        where the controls go
   * @param {HTMLElement} presetHost  where preset chips go (may be null)
   * @param {object}      [opts]      optional { modelHost, modelDescEl }
   */
  constructor(host, presetHost, opts = {}) {
    this.host = host;
    this.presetHost = presetHost;
    this.modelHost = opts.modelHost || null;
    this.modelDescEl = opts.modelDescEl || null;
    this.schema = { params: [], presets: {}, models: [] };
    this.values = {};
    this.preset = null;
    this.model = 'heuristic';
    this.onChange = () => {};
  }

  setSchema(schema) {
    this.schema = schema || { params: [], presets: {}, models: [] };
    this.values = {};
    for (const p of this.schema.params || []) {
      if (p.default !== undefined && p.default !== null) this.values[p.name] = p.default;
    }
    this.preset = this.schema.defaultPreset || null;
    this.model = this.schema.defaultModel || (this.schema.models && this.schema.models[0] ? this.schema.models[0].id : 'heuristic');
    this.render();
  }

  /** Hydrate form values from an existing `aiParams` object (e.g. live game). */
  setFromPayload(payload) {
    if (!payload || typeof payload !== 'object') return;
    if (payload.model) {
      this.model = String(payload.model);
    } else if (payload.aiModel) {
      this.model = String(payload.aiModel);
    }
    const presetName = payload.preset && (this.schema.presets || {})[payload.preset] !== undefined
      ? payload.preset
      : null;
    this.preset = presetName;
    const presetValues = presetName ? ((this.schema.presets || {})[presetName] || {}) : {};
    for (const p of this.schema.params || []) {
      if (payload[p.name] !== undefined) {
        this.values[p.name] = payload[p.name];
      } else if (presetValues[p.name] !== undefined) {
        this.values[p.name] = presetValues[p.name];
      } else if (p.default !== undefined && p.default !== null) {
        this.values[p.name] = p.default;
      }
    }
    this.render();
  }

  /** Exactly what to POST as `aiParams` (team/base portion). */
  payload() {
    const out = { ...this.values };
    if (this.preset) out.preset = this.preset;
    if (this.model) out.model = this.model;
    return out;
  }

  selectModel(modelId) {
    this.model = String(modelId);
    this.render();
    this.onChange(this.payload());
  }

  applyPreset(name) {
    this.preset = name;
    const values = (this.schema.presets || {})[name] || {};
    for (const p of this.schema.params || []) {
      const fromPreset = values[p.name];
      this.values[p.name] = fromPreset !== undefined ? fromPreset : p.default;
    }
    this.render();
    this.onChange(this.payload());
  }

  render() {
    if (this.modelHost) {
      this.modelHost.innerHTML = '';
      const models = this.schema.models || [];
      let activeSpec = null;
      for (const m of models) {
        const chip = document.createElement('button');
        chip.type = 'button';
        chip.className = 'preset';
        chip.textContent = m.name || m.id;
        chip.title = m.description || '';
        if (m.id === this.model) {
          chip.dataset.on = '1';
          activeSpec = m;
        }
        chip.addEventListener('click', () => this.selectModel(m.id));
        this.modelHost.appendChild(chip);
      }
      this.modelHost.hidden = models.length === 0;
      if (this.modelDescEl) {
        this.modelDescEl.textContent = activeSpec ? (activeSpec.description || '') : '';
        this.modelDescEl.hidden = !activeSpec || !activeSpec.description;
      }
    }

    if (this.presetHost) {
      this.presetHost.innerHTML = '';
      const names = Object.keys(this.schema.presets || {});
      for (const name of names) {
        const chip = document.createElement('button');
        chip.type = 'button';
        chip.className = 'preset';
        chip.textContent = name;
        if (name === this.preset) chip.dataset.on = '1';
        chip.addEventListener('click', () => this.applyPreset(name));
        this.presetHost.appendChild(chip);
      }
      this.presetHost.hidden = names.length === 0;
    }

    this.host.innerHTML = '';
    const all = this.schema.params || [];
    if (!all.length) {
      const empty = document.createElement('p');
      empty.className = 'hint';
      empty.textContent = 'The AI exposes no tunable parameters.';
      this.host.appendChild(empty);
      return;
    }

    const teamParams = all.filter((p) => p.scope === 'team');
    const frameParams = all.filter((p) => p.scope === 'frame');
    const otherParams = all.filter((p) => p.scope !== 'team' && p.scope !== 'frame');

    if (teamParams.length && frameParams.length) {
      this._renderGroup('Team strategy & budget', teamParams);
      this._renderGroup('Base frame weights (before role scaling)', frameParams);
      if (otherParams.length) this._renderGroup('Other', otherParams);
    } else {
      for (const p of all) this.host.appendChild(this._control(p));
    }
  }

  _renderGroup(title, list) {
    const head = document.createElement('div');
    head.className = 'param-group-head';
    head.textContent = title;
    this.host.appendChild(head);
    for (const p of list) this.host.appendChild(this._control(p));
  }

  _control(p) {
    const wrap = document.createElement('div');
    wrap.className = 'param';
    const value = this.values[p.name];

    const top = document.createElement('div');
    top.className = 'param-top';
    top.innerHTML = `<b>${escapeHtml(p.label || p.name)}</b>
                     <span class="param-val"></span>`;
    const readout = top.querySelector('.param-val');
    wrap.appendChild(top);

    const commit = (v) => {
      this.values[p.name] = v;
      this.preset = null;                    // a hand-tweaked set is not a preset
      if (this.presetHost) {
        for (const chip of this.presetHost.children) delete chip.dataset.on;
      }
      this.onChange(this.payload());
    };

    if (p.type === 'bool') {
      const label = document.createElement('label');
      label.className = 'toggle';
      const box = document.createElement('input');
      box.type = 'checkbox';
      box.checked = !!value;
      box.addEventListener('change', () => { commit(box.checked); readout.textContent = box.checked ? 'on' : 'off'; });
      label.append(box, document.createTextNode(p.help || ''));
      readout.textContent = value ? 'on' : 'off';
      wrap.appendChild(label);
      return wrap;
    }

    if (p.type === 'choice' && Array.isArray(p.options)) {
      const select = document.createElement('select');
      for (const option of p.options) {
        const el = document.createElement('option');
        el.value = String(option);
        el.textContent = String(option);
        if (String(option) === String(value)) el.selected = true;
        select.appendChild(el);
      }
      select.addEventListener('change', () => { commit(select.value); readout.textContent = select.value; });
      readout.textContent = value === undefined ? '' : String(value);
      wrap.appendChild(select);
      if (p.help) wrap.appendChild(help(p.help));
      return wrap;
    }

    if (p.min === undefined || p.max === undefined) {
      const input = document.createElement('input');
      input.type = 'text';
      input.value = value === undefined ? '' : String(value);
      input.addEventListener('change', () => {
        const num = Number(input.value);
        commit(Number.isFinite(num) && input.value.trim() !== '' ? num : input.value);
        readout.textContent = input.value;
      });
      readout.textContent = value === undefined ? '' : String(value);
      wrap.appendChild(input);
      if (p.help) wrap.appendChild(help(p.help));
      return wrap;
    }

    const isInt = p.type === 'int';
    const slider = document.createElement('input');
    slider.type = 'range';
    slider.min = String(p.min);
    slider.max = String(p.max);
    slider.step = String(p.step || (isInt ? 1 : 0.05));
    slider.value = String(value === undefined ? p.min : value);
    const show = () => {
      const num = Number(slider.value);
      readout.textContent = isInt ? String(Math.round(num)) : num.toFixed(2);
    };
    slider.addEventListener('input', show);
    slider.addEventListener('change', () => {
      const num = Number(slider.value);
      commit(isInt ? Math.round(num) : num);
    });
    show();
    wrap.appendChild(slider);
    if (p.help) wrap.appendChild(help(p.help));
    return wrap;
  }
}

/**
 * Per-frame policy selector & tuner.
 *
 * Each slot describes one AI frame (`{ deck, frame, label, imageUrl }`) and
 * holds `{ role: 'default' | 'learned' | <roleId>, params: {...}, open: bool }`.
 */
export class FramePolicyEditor {
  constructor(host, opts = {}) {
    this.host = host;
    this.schema = { params: [], roles: [], deckBaselines: {}, frameDefaultRoles: {}, learnedPolicies: { frames: {} } };
    this.slots = [];
    this.policies = [];
    this.getTeamBase = opts.getTeamBase || (() => ({}));
    this.onChange = opts.onChange || (() => {});
    this.onSaveLearned = opts.onSaveLearned || null;
  }

  setSchema(schema) {
    this.schema = schema || this.schema;
    this.render();
  }

  /**
   * Sync slots to the currently selected AI squad, preserving role/custom
   * overrides for slots whose deck/frame hasn't changed.
   */
  setSlots(slots, explicitPolicies = null) {
    const nextSlots = (slots || []).map((s) => ({ ...s }));
    const nextPolicies = nextSlots.map((slot, i) => {
      if (Array.isArray(explicitPolicies) && explicitPolicies[i]) {
        const ep = explicitPolicies[i];
        return {
          role: String(ep.role || 'default'),
          params: ep.params ? { ...ep.params } : {},
          open: false,
        };
      }
      const prevSlot = this.slots[i];
      const prevPol = this.policies[i];
      if (prevSlot && prevPol && prevSlot.deck === slot.deck && prevSlot.frame === slot.frame) {
        return prevPol;
      }
      return { role: 'default', params: {}, open: false };
    });
    this.slots = nextSlots;
    this.policies = nextPolicies;
    this.render();
  }

  payload() {
    return this.policies.map((pol) => {
      const out = { role: pol.role || 'default' };
      if (pol.params && Object.keys(pol.params).length > 0) {
        out.params = { ...pol.params };
      }
      return out;
    });
  }

  _roleById(id) {
    return (this.schema.roles || []).find((r) => r.id === id) || null;
  }

  _baselineFor(slot) {
    const baselines = this.schema.deckBaselines || {};
    if (slot.deck && baselines[slot.deck]) return baselines[slot.deck];
    const defaults = this.schema.frameDefaultRoles || {};
    const roleId = (slot.frame && defaults[slot.frame]) || 'balanced';
    return { deck: slot.deck || '', frame: slot.frame || '', role: roleId, notes: '', scales: {}, deltas: {} };
  }

  _learnedFor(slot) {
    const frames = (this.schema.learnedPolicies && this.schema.learnedPolicies.frames) || {};
    if (slot.deck && frames[slot.deck]) return { key: slot.deck, entry: frames[slot.deck] };
    if (slot.frame && frames[slot.frame]) return { key: slot.frame, entry: frames[slot.frame] };
    return null;
  }

  _effectiveFrameParams(slot, pol) {
    const base = { ...(this.schema.defaults || {}), ...(this.getTeamBase() || {}) };
    const baseline = this._baselineFor(slot);
    const learned = this._learnedFor(slot);
    const frameParamSpecs = (this.schema.params || []).filter((p) => p.scope === 'frame');
    const bounds = new Map(frameParamSpecs.map((p) => [p.name, p]));

    const clamp = (name, val) => {
      const spec = bounds.get(name);
      if (!spec) return val;
      const n = Math.max(Number(spec.min), Math.min(Number(spec.max), Number(val)));
      return spec.type === 'int' ? Math.round(n) : Math.round(n * 1000) / 1000;
    };

    const applyAdj = (target, scales, deltas) => {
      const dScale = Number(base.temperature || 0) >= 2.5 ? 0.25 : 1.0;
      for (const [k, m] of Object.entries(scales || {})) {
        if (target[k] !== undefined) target[k] = clamp(k, Number(target[k]) * Number(m));
      }
      for (const [k, d] of Object.entries(deltas || {})) {
        if (target[k] !== undefined) target[k] = clamp(k, Number(target[k]) + Number(d) * dScale);
      }
    };

    const out = { ...base };
    let roleId = pol.role || 'default';
    if (roleId === 'learned' && learned) {
      for (const [k, v] of Object.entries(learned.entry.params || {})) {
        out[k] = clamp(k, v);
      }
    } else if (roleId === 'default') {
      const roleSpec = this._roleById(baseline.role);
      if (roleSpec) applyAdj(out, roleSpec.scales, roleSpec.deltas);
      applyAdj(out, baseline.scales, baseline.deltas);
    } else if (roleId !== 'custom') {
      const roleSpec = this._roleById(roleId);
      if (roleSpec) applyAdj(out, roleSpec.scales, roleSpec.deltas);
    }

    for (const [k, v] of Object.entries(pol.params || {})) {
      out[k] = clamp(k, v);
    }
    return out;
  }

  render() {
    if (!this.host) return;
    this.host.innerHTML = '';
    if (!this.slots.length) {
      const empty = document.createElement('p');
      empty.className = 'hint';
      empty.textContent = 'Pick opposing decks above to configure per-frame roles.';
      this.host.appendChild(empty);
      return;
    }

    const roles = this.schema.roles || [];
    const frameParamSpecs = (this.schema.params || []).filter((p) => p.scope === 'frame');

    this.slots.forEach((slot, idx) => {
      const pol = this.policies[idx] || { role: 'default', params: {}, open: false };
      const baseline = this._baselineFor(slot);
      const baselineRole = this._roleById(baseline.role);
      const learned = this._learnedFor(slot);
      const customCount = Object.keys(pol.params || {}).length;

      const card = document.createElement('div');
      card.className = 'fp-row';
      if (customCount > 0) card.dataset.custom = '1';

      const head = document.createElement('div');
      head.className = 'fp-row-head';

      if (slot.imageUrl) {
        const img = document.createElement('img');
        img.className = 'fp-row-img';
        img.src = slot.imageUrl;
        img.alt = '';
        img.addEventListener('error', () => img.remove(), { once: true });
        head.appendChild(img);
      }

      const info = document.createElement('div');
      info.className = 'fp-row-info';
      const metaText = pol.role === 'learned' && learned
        ? _learnedMetaText(learned.entry)
        : (pol.role === 'default'
          ? (baseline.notes || `Baseline: ${baselineRole ? baselineRole.label : baseline.role}`)
          : ((this._roleById(pol.role) || {}).description || ''));
      const customBadge = customCount > 0
        ? `<span class="fp-badge custom">${customCount} custom</span>`
        : (pol.role === 'learned' && learned ? '<span class="fp-badge learned">learned</span>' : '');
      info.innerHTML = `<div class="fp-row-title"><b>${escapeHtml(slot.label || slot.frame || slot.deck)}</b>${customBadge}</div>
        <div class="fp-row-desc">${escapeHtml(metaText)}</div>`;
      head.appendChild(info);

      const controls = document.createElement('div');
      controls.className = 'fp-row-controls';

      const select = document.createElement('select');
      select.className = 'fp-role-select';
      select.setAttribute('aria-label', `Role for ${slot.label || slot.frame}`);

      const defOpt = document.createElement('option');
      defOpt.value = 'default';
      defOpt.textContent = `Default (${baselineRole ? baselineRole.shortLabel || baselineRole.label : baseline.role})`;
      if (pol.role === 'default') defOpt.selected = true;
      select.appendChild(defOpt);

      if (learned) {
        const lOpt = document.createElement('option');
        lOpt.value = 'learned';
        lOpt.textContent = `Learned (${learned.key === slot.deck ? 'deck' : 'frame'})`;
        if (pol.role === 'learned') lOpt.selected = true;
        select.appendChild(lOpt);
      }

      for (const r of roles) {
        const opt = document.createElement('option');
        opt.value = r.id;
        opt.textContent = r.label;
        if (pol.role === r.id) opt.selected = true;
        select.appendChild(opt);
      }

      select.addEventListener('change', () => {
        pol.role = select.value;
        pol.params = {};
        this.render();
        this.onChange(this.payload());
      });
      controls.appendChild(select);

      const tuneBtn = document.createElement('button');
      tuneBtn.type = 'button';
      tuneBtn.className = 'btn ghost sm fp-tune-btn';
      tuneBtn.textContent = pol.open ? 'Done' : 'Tune';
      if (customCount > 0) tuneBtn.dataset.custom = '1';
      tuneBtn.addEventListener('click', () => {
        pol.open = !pol.open;
        this.render();
      });
      controls.appendChild(tuneBtn);

      head.appendChild(controls);
      card.appendChild(head);

      if (pol.open && frameParamSpecs.length) {
        const body = document.createElement('div');
        body.className = 'fp-tune-body';

        const effective = this._effectiveFrameParams(slot, pol);
        const actions = document.createElement('div');
        actions.className = 'fp-tune-actions';

        const resetBtn = document.createElement('button');
        resetBtn.type = 'button';
        resetBtn.className = 'btn ghost sm';
        resetBtn.textContent = 'Reset overrides';
        resetBtn.disabled = customCount === 0;
        resetBtn.addEventListener('click', () => {
          pol.params = {};
          this.render();
          this.onChange(this.payload());
        });
        actions.appendChild(resetBtn);

        if (this.onSaveLearned) {
          const saveBtn = document.createElement('button');
          saveBtn.type = 'button';
          saveBtn.className = 'btn ghost sm';
          saveBtn.textContent = 'Save as learned';
          saveBtn.title = 'Save these per-frame weights to learned_policies.json for this deck';
          saveBtn.addEventListener('click', () => {
            const key = slot.deck || slot.frame;
            const resolvedRole = (pol.role === 'default' || pol.role === 'learned' || pol.role === 'custom')
              ? baseline.role
              : pol.role;
            const frameOnly = {};
            for (const p of frameParamSpecs) frameOnly[p.name] = effective[p.name];
            this.onSaveLearned({
              key,
              role: resolvedRole,
              params: frameOnly,
              slotIndex: idx,
              meta: { source: 'ui' },
            });
          });
          actions.appendChild(saveBtn);
        }
        body.appendChild(actions);

        for (const p of frameParamSpecs) {
          const wrap = document.createElement('div');
          wrap.className = 'param compact';
          const isOverridden = Object.prototype.hasOwnProperty.call(pol.params || {}, p.name);
          const curVal = effective[p.name] !== undefined ? effective[p.name] : p.default;

          const top = document.createElement('div');
          top.className = 'param-top';
          top.innerHTML = `<b>${escapeHtml(p.label || p.name)}${isOverridden ? ' <em>*</em>' : ''}</b>
                           <span class="param-val"></span>`;
          const readout = top.querySelector('.param-val');
          wrap.appendChild(top);

          const isInt = p.type === 'int';
          const slider = document.createElement('input');
          slider.type = 'range';
          slider.min = String(p.min);
          slider.max = String(p.max);
          slider.step = String(p.step || (isInt ? 1 : 0.05));
          slider.value = String(curVal);
          const show = () => {
            const num = Number(slider.value);
            readout.textContent = isInt ? String(Math.round(num)) : num.toFixed(2);
          };
          slider.addEventListener('input', show);
          slider.addEventListener('change', () => {
            const num = Number(slider.value);
            pol.params = { ...(pol.params || {}), [p.name]: isInt ? Math.round(num) : num };
            this.onChange(this.payload());
            this.render();
          });
          show();
          wrap.appendChild(slider);
          body.appendChild(wrap);
        }

        card.appendChild(body);
      }

      this.host.appendChild(card);
    });
  }
}

function _learnedMetaText(entry) {
  const meta = (entry && entry.meta) || {};
  const parts = [];
  if (meta.source) parts.push(`source: ${meta.source}`);
  if (meta.generation !== undefined) parts.push(`gen ${meta.generation}`);
  if (meta.fitness !== undefined) parts.push(`fitness ${meta.fitness}`);
  const count = Object.keys((entry && entry.params) || {}).length;
  parts.push(`${count} learned weight${count === 1 ? '' : 's'}`);
  return `Learned policy (${parts.join(' · ')})`;
}

function help(text) {
  const el = document.createElement('div');
  el.className = 'help';
  el.textContent = text;
  return el;
}
