/**
 * 统一 LoRA 列表编辑器（绘画卡 Anima / MOSS 与插件面板共用）
 *
 * 特性：
 * - 虚拟前缀徽章：[Anima] / [Moss] / [未知]（不改动磁盘文件名），悬停查看识别依据
 * - 附加标记：[DMD] / [LoKr] / [DoRA] / [缺失]
 * - 刷新合并保活：拉取 /api/flux_assets?force=1 后保留既有开关、权重、触发词与生图参数覆盖
 * - 筛选栏：全部 / 当前家族 / 已启用
 * - 触发词建议一键填入（来自 safetensors 元数据，不覆盖手填值）
 * - 每行折叠式生图参数调配抽屉（⚙）：可随 LoRA 开关覆盖，也可一键「应用到全局」
 */
(function () {
    'use strict';

    const SAMPLERS = 'euler,euler_cfg_pp,euler_ancestral,euler_ancestral_cfg_pp,heun,heunpp2,exp_heun_2_x0,exp_heun_2_x0_sde,dpm_2,dpm_2_ancestral,lms,dpm_fast,dpm_adaptive,dpmpp_2s_ancestral,dpmpp_2s_ancestral_cfg_pp,dpmpp_sde,dpmpp_sde_gpu,dpmpp_2m,dpmpp_2m_cfg_pp,dpmpp_2m_sde,dpmpp_2m_sde_gpu,dpmpp_2m_sde_heun,dpmpp_2m_sde_heun_gpu,dpmpp_3m_sde,dpmpp_3m_sde_gpu,ddpm,lcm,ipndm,ipndm_v,deis,res_multistep,res_multistep_cfg_pp,res_multistep_ancestral,res_multistep_ancestral_cfg_pp,gradient_estimation,gradient_estimation_cfg_pp,er_sde,seeds_2,seeds_3,sa_solver,sa_solver_pece'.split(',');
    const SCHEDULERS = 'simple,sgm_uniform,karras,exponential,ddim_uniform,beta,normal,linear_quadratic,kl_optimal'.split(',');
    const PREFIX_MAP = { anima: '[Anima]', moss: '[Moss]', unknown: '[未知]' };

    const _t = (s, vars) => (typeof window._t === 'function' ? window._t(s, vars) : s);
    const esc = (v) => String(v == null ? '' : v)
        .replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

    const LoraEditor = {
        SAMPLERS, SCHEDULERS, _assets: null, _uid: 0,
        setAssets(assets) { if (assets && Array.isArray(assets.loras)) this._assets = assets; },
        getAssets() { return this._assets; },

        assetMap() {
            const map = new Map();
            const list = (this._assets && Array.isArray(this._assets.loras)) ? this._assets.loras : [];
            list.forEach(item => { if (item && item.name) map.set(String(item.name), item); });
            return map;
        },

        norm(v) {
            if (v == null || v === '') return [];
            let arr = v;
            if (typeof v === 'string') {
                try { arr = JSON.parse(v); } catch (e) { return []; }
            }
            if (!Array.isArray(arr)) return [];
            return arr
                .filter(x => x && String(x.name || '').trim())
                .map(x => ({
                    name: String(x.name).trim(),
                    strength: (x.strength === '' || x.strength == null || isNaN(Number(x.strength)))
                        ? 0.8 : Number(x.strength),
                    enabled: x.enabled !== false,
                    trigger: String(x.trigger || ''),
                    preset_enabled: !!x.preset_enabled,
                    preset: (x.preset && typeof x.preset === 'object' && !Array.isArray(x.preset))
                        ? Object.assign({}, x.preset) : {},
                }));
        },

        /** 合并磁盘扫描结果与当前已配置条目（保留既有开关/权重/触发词/preset）。 */
        mergeWithAssets(items, opts) {
            opts = opts || {};
            const family = String(opts.family || 'all').toLowerCase();
            const excludeDmd = !!opts.excludeDmd;
            const autoAppend = opts.autoAppend !== false;
            const list = this.norm(items);
            const seen = new Set(list.map(x => x.name));
            const scanned = (this._assets && Array.isArray(this._assets.loras)) ? this._assets.loras : [];
            let added = 0;

            if (autoAppend && scanned.length) {
                scanned.forEach(info => {
                    if (!info || !info.name || seen.has(info.name)) return;
                    if (excludeDmd && info.is_dmd) return;
                    if (family !== 'all' && info.family !== family) return;
                    list.push({
                        name: info.name,
                        strength: (info.suggested_strength != null ? info.suggested_strength : 0.8),
                        enabled: false,
                        trigger: '',
                        preset_enabled: false,
                        preset: {},
                    });
                    seen.add(info.name);
                    added += 1;
                });
            }
            const missing = this._assets
                ? list.filter(x => !this.assetMap().has(x.name)).length
                : 0;
            return { items: list, added, missing };
        },

        _badgeInfo(name, meta, hasScan) {
            const low = String(name || '').toLowerCase();
            const family = meta ? meta.family
                : (low.indexOf('moss') >= 0 ? 'moss'
                    : (low.indexOf('anima') >= 0 ? 'anima' : 'unknown'));
            const prefix = (meta && meta.prefix) || PREFIX_MAP[family] || '[未知]';
            const cls = family === 'moss' ? 'is-moss' : (family === 'anima' ? 'is-anima' : 'is-unknown');
            const tipParts = [];
            if (meta && meta.reason) tipParts.push(_t('识别依据：') + meta.reason);
            if (meta && meta.size_mb != null) tipParts.push(meta.size_mb + ' MB');
            if (meta && meta.tensor_count) tipParts.push(meta.tensor_count + ' tensors');
            if (!meta && hasScan) tipParts.push(_t('磁盘未找到该文件，出图时将自动跳过'));
            return { family, prefix, cls, missing: hasScan && !meta, tip: tipParts.join(' · ') };
        },

        _datalistHtml(id, family, excludeDmd) {
            const list = (this._assets && Array.isArray(this._assets.loras)) ? this._assets.loras : [];
            const sorted = list.slice().filter(x => !(excludeDmd && x.is_dmd)).sort((a, b) => {
                const am = (family === 'all' || a.family === family) ? 0 : 1;
                const bm = (family === 'all' || b.family === family) ? 0 : 1;
                return am - bm || a.name.localeCompare(b.name);
            });
            const opts = sorted.map(x =>
                `<option value="${esc(x.name)}">${esc(x.display_name || x.name)}</option>`
            ).join('');
            return `<datalist id="${esc(id)}">${opts}</datalist>`;
        },

        _presetDrawerHtml(item, family) {
            const p = item.preset || {};
            const isMoss = family === 'moss';
            const optHtml = (arr, cur) => `<option value="">${esc(_t('跟随全局'))}</option>` +
                arr.map(v => `<option value="${v}"${String(cur || '') === v ? ' selected' : ''}>${v}</option>`).join('');
            const triHtml = (cur) =>
                `<option value=""${cur === undefined || cur === '' ? ' selected' : ''}>${esc(_t('跟随全局'))}</option>` +
                `<option value="true"${cur === true || cur === 'true' ? ' selected' : ''}>${esc(_t('开启'))}</option>` +
                `<option value="false"${cur === false || cur === 'false' ? ' selected' : ''}>${esc(_t('关闭'))}</option>`;
            return `<div class="lora-preset-drawer" hidden>
                <div class="lora-preset-head">
                    <label class="lora-preset-toggle">
                        <input type="checkbox" data-lora-preset-enabled ${item.preset_enabled ? 'checked' : ''}>
                        <span>${esc(_t('启用该 LoRA 时自动覆盖以下生图参数'))}</span>
                    </label>
                    <button type="button" class="btn btn-secondary btn-mini" data-lora-apply-global>${esc(_t('应用到全局'))}</button>
                </div>
                <div class="lora-preset-grid">
                    <label><span>${esc(_t('步数'))}</span>
                        <input type="number" data-lora-preset="steps" min="1" max="200" step="1" placeholder="${esc(_t('全局'))}" value="${esc(p.steps != null ? p.steps : '')}"></label>
                    <label><span>cfg</span>
                        <input type="number" data-lora-preset="cfg" min="0" max="30" step="0.1" placeholder="${esc(_t('全局'))}" value="${esc(p.cfg != null ? p.cfg : '')}"></label>
                    <label><span>shift</span>
                        <input type="number" data-lora-preset="shift" min="0" max="30" step="0.1" placeholder="${esc(_t('全局'))}" value="${esc(p.shift != null ? p.shift : '')}"></label>
                    <label><span>${esc(_t('采样器'))}</span>
                        <select data-lora-preset="sampler_name">${optHtml(SAMPLERS, p.sampler_name)}</select></label>
                    <label><span>${esc(_t('调度器'))}</span>
                        <select data-lora-preset="scheduler">${optHtml(SCHEDULERS, p.scheduler)}</select></label>
                    ${isMoss ? `
                    <label><span>${esc(_t('SLG 跳层'))}</span>
                        <input type="text" data-lora-preset="slg_layers" placeholder="22" value="${esc(p.slg_layers != null ? p.slg_layers : '')}"></label>
                    <label><span>${esc(_t('快速档 DMD'))}</span>
                        <select data-lora-preset="fast_use_dmd">${triHtml(p.fast_use_dmd)}</select></label>
                    <label><span>${esc(_t('快速档 SLG'))}</span>
                        <select data-lora-preset="fast_slg">${triHtml(p.fast_slg)}</select></label>
                    ` : ''}
                </div>
            </div>`;
        },

        _badgesHtml(meta, info, mismatch) {
            const out = [`<span class="lora-badge ${info.cls}" title="${esc(info.tip)}">${esc(info.prefix)}</span>`];
            if (meta && meta.is_dmd) out.push('<span class="lora-badge is-dmd">DMD</span>');
            if (meta && meta.arch && meta.arch !== 'lora' && meta.arch !== 'unknown') {
                out.push(`<span class="lora-badge is-arch">${esc(meta.arch.toUpperCase())}</span>`);
            }
            if (info.missing) out.push(`<span class="lora-badge is-missing" title="${esc(info.tip)}">${esc(_t('缺失'))}</span>`);
            if (mismatch) out.push(`<span class="lora-badge is-missing" title="${esc(_t('与当前底模家族不匹配'))}">${esc(_t('异家族'))}</span>`);
            return out.join('');
        },

        rowHtml(item, opts) {
            opts = opts || {};
            item = item || { name: '', strength: 0.8, enabled: true, trigger: '', preset_enabled: false, preset: {} };
            const family = String(opts.family || 'all').toLowerCase();
            const showPreset = opts.showPreset !== false;
            const listId = opts.listId || '';
            const hasScan = !!(this._assets && Array.isArray(this._assets.loras));
            const meta = this.assetMap().get(item.name) || null;
            const info = this._badgeInfo(item.name, meta, hasScan);
            const isMismatch = (family !== 'all' && info.family !== 'unknown' && info.family !== family);
            const hasPresetVals = !!(item.preset && Object.keys(item.preset).some(k => item.preset[k] !== '' && item.preset[k] != null));
            const suggs = (meta && Array.isArray(meta.suggested_triggers) ? meta.suggested_triggers : [])
                .filter(t => t && String(item.trigger || '').indexOf(t) < 0);
            const initFilter = opts.initFilter || 'all';
            const visible = (initFilter === 'enabled') ? !!item.enabled
                : (initFilter === 'match' && family !== 'all'
                    ? (info.family === family || info.family === 'unknown' || !!item.enabled) : true);
            const cardCls = `lora-row-card${item.enabled ? ' is-on' : ' is-off'}${info.missing ? ' is-missing' : ''}${item.preset_enabled ? ' has-preset' : ''}`;

            return `<div class="${cardCls}"${visible ? '' : ' style="display:none"'}
                         data-lora-family="${esc(info.family)}" data-lora-enabled-state="${item.enabled ? '1' : '0'}">
                <div class="lora-row-main">
                    <input type="checkbox" data-lora-enabled title="${esc(_t('启用'))}" ${item.enabled ? 'checked' : ''}>
                    <div class="lora-badges">${this._badgesHtml(meta, info, isMismatch)}</div>
                    <input type="text" data-lora-name value="${esc(item.name)}" ${listId ? `list="${esc(listId)}"` : ''}
                           placeholder="${esc(_t('lora 文件名（models/loras 内）'))}" class="lora-name-input">
                    <input type="number" data-lora-strength value="${item.strength != null ? item.strength : 0.8}"
                           min="-5" max="2" step="0.05" title="${esc(_t('权重'))}" class="lora-weight-input">
                    <input type="text" data-lora-trigger value="${esc(item.trigger)}"
                           placeholder="${esc(_t('触发词'))}" title="${esc(_t('触发词（会拼进正向提示词）'))}" class="lora-trigger-input">
                    ${showPreset ? `<button type="button" class="lora-icon-btn${(item.preset_enabled || hasPresetVals) ? ' has-preset' : ''}"
                        data-lora-preset-toggle-btn title="${esc(_t('展开/收起生图参数调配'))}">⚙</button>` : ''}
                    <button type="button" class="kv-remove" data-lora-remove title="${esc(_t('删除该 LoRA'))}">&times;</button>
                </div>
                ${this._suggRowHtml(suggs)}
                ${showPreset ? this._presetDrawerHtml(item, family === 'all' ? info.family : family) : ''}
            </div>`;
        },

        _suggRowHtml(suggs) {
            if (!suggs || !suggs.length) return '';
            return `<div class="lora-sugg-row">${suggs.map(s =>
                `<button type="button" class="lora-sugg-chip" data-lora-suggest="${esc(s)}" title="${esc(_t('点击填入触发词'))}">+ ${esc(s)}</button>`
            ).join('')}</div>`;
        },

        _activeTriggersText(list) {
            const trigs = [];
            (list || []).forEach(x => {
                if (!x || !x.enabled) return;
                const t = String(x.trigger || '').trim();
                if (t && trigs.indexOf(t) < 0) trigs.push(t);
            });
            return trigs.length ? (_t('生效触发词：') + trigs.join(', ')) : _t('生效触发词：无');
        },

        render(opts) {
            opts = opts || {};
            const path = opts.path || 'flux_painter.lora_chain';
            const label = opts.label || 'LoRA 链';
            const help = opts.help || '';
            const family = String(opts.family || 'all').toLowerCase();
            const excludeDmd = !!opts.excludeDmd;
            const showPreset = opts.showPreset !== false;
            const showFilter = opts.showFilter !== false;
            const autoAppend = opts.autoAppend !== false;

            const merged = this.mergeWithAssets(opts.items, { family, excludeDmd, autoAppend });
            const list = merged.items;
            const uid = 'lora-dl-' + (++this._uid);
            const enabledCount = list.filter(x => x.enabled).length;
            const initFilter = (family !== 'all') ? 'match' : 'all';
            const rowsHtml = list.length
                ? list.map(x => this.rowHtml(x, { family, showPreset, listId: uid, initFilter })).join('')
                : `<div class="help-text lora-empty">${esc(_t('暂无 LoRA，点击「刷新」扫描目录或「添加 LoRA」手动录入'))}</div>`;
            const json = JSON.stringify(list).replace(/&/g, '&amp;').replace(/</g, '&lt;')
                .replace(/>/g, '&gt;').replace(/'/g, '&#39;');

            return `<div class="form-group lora-editor-group">
                <div class="lora-editor-head">
                    <label>${esc(_t(label))}</label>
                    <span class="lora-count-pill" data-lora-count>${esc(_t('启用 {n}/{m}', { n: enabledCount, m: list.length }))}</span>
                </div>
                <div class="lora-editor"
                     data-lora-editor
                     data-lora-path="${esc(path)}"
                     data-lora-family="${esc(family)}"
                     data-lora-exclude-dmd="${excludeDmd ? '1' : '0'}"
                     data-lora-show-preset="${showPreset ? '1' : '0'}"
                     data-lora-auto-append="${autoAppend ? '1' : '0'}"
                     data-lora-list-id="${esc(uid)}"
                     data-lora-filter="${initFilter}">
                    <div class="lora-toolbar">
                        ${showFilter ? `<div class="lora-filters">
                            <button type="button" class="lora-filter-btn${initFilter === 'all' ? ' active' : ''}" data-lora-filter-btn="all">${esc(_t('全部'))}</button>
                            ${family !== 'all' ? `<button type="button" class="lora-filter-btn${initFilter === 'match' ? ' active' : ''}" data-lora-filter-btn="match">${esc(_t('匹配当前'))}</button>` : ''}
                            <button type="button" class="lora-filter-btn" data-lora-filter-btn="enabled">${esc(_t('已启用'))}</button>
                        </div>` : '<span></span>'}
                        <div class="lora-toolbar-actions">
                            <button type="button" class="btn btn-secondary btn-mini" data-lora-fill-triggers title="${esc(_t('仅为触发词为空的 LoRA 填入建议词'))}">${esc(_t('补全触发词'))}</button>
                            <button type="button" class="btn btn-secondary btn-mini" data-lora-refresh>↻ ${esc(_t('刷新识别'))}</button>
                            <button type="button" class="btn btn-secondary btn-mini" data-lora-add>+ ${esc(_t('添加 LoRA'))}</button>
                        </div>
                    </div>
                    <div class="lora-trigger-preview" data-lora-trigger-preview>${esc(this._activeTriggersText(list))}</div>
                    <div class="lora-rows" data-lora-rows>${rowsHtml}</div>
                    ${this._datalistHtml(uid, family, excludeDmd)}
                    <input type="hidden" data-path="${esc(path)}" data-json="1" data-lora-hidden value='${json}'>
                </div>
                ${help ? `<div class="help-text">${esc(_t(help))}</div>` : ''}
            </div>`;
        },

        collect(editor) {
            if (!editor) return [];
            const out = [];
            editor.querySelectorAll('.lora-row-card').forEach(row => {
                const nameEl = row.querySelector('[data-lora-name]');
                const name = ((nameEl && nameEl.value) || '').trim();
                if (!name) return;
                const sEl = row.querySelector('[data-lora-strength]');
                const strength = parseFloat(sEl && sEl.value);
                const tEl = row.querySelector('[data-lora-trigger]');
                const peEl = row.querySelector('[data-lora-preset-enabled]');
                const preset = {};
                row.querySelectorAll('[data-lora-preset]').forEach(el => {
                    const key = el.getAttribute('data-lora-preset');
                    const raw = String(el.value == null ? '' : el.value).trim();
                    if (!raw) return;
                    if (key === 'steps') {
                        const n = parseInt(raw, 10);
                        if (!isNaN(n)) preset[key] = n;
                    } else if (key === 'cfg' || key === 'shift') {
                        const n = parseFloat(raw);
                        if (!isNaN(n)) preset[key] = n;
                    } else if (key === 'fast_use_dmd' || key === 'fast_slg') {
                        preset[key] = (raw === 'true');
                    } else {
                        preset[key] = raw;
                    }
                });
                out.push({
                    name,
                    strength: isNaN(strength) ? 0.8 : strength,
                    enabled: !!(row.querySelector('[data-lora-enabled]') || {}).checked,
                    trigger: ((tEl && tEl.value) || '').trim(),
                    preset_enabled: !!(peEl && peEl.checked),
                    preset,
                });
            });
            return out;
        },

        sync(editor) {
            if (!editor) return;
            const list = this.collect(editor);
            const hid = editor.querySelector('[data-lora-hidden]');
            if (hid) hid.value = JSON.stringify(list);
            const enabledCount = list.filter(x => x.enabled).length;
            const group = editor.closest('.lora-editor-group');
            const pill = group && group.querySelector('[data-lora-count]');
            if (pill) pill.textContent = _t('启用 {n}/{m}', { n: enabledCount, m: list.length });
            const prev = editor.querySelector('[data-lora-trigger-preview]');
            if (prev) prev.textContent = this._activeTriggersText(list);
            editor.querySelectorAll('.lora-row-card').forEach(row => {
                const on = !!(row.querySelector('[data-lora-enabled]') || {}).checked;
                const pe = !!(row.querySelector('[data-lora-preset-enabled]') || {}).checked;
                row.classList.toggle('is-on', on);
                row.classList.toggle('is-off', !on);
                row.classList.toggle('has-preset', pe);
                row.setAttribute('data-lora-enabled-state', on ? '1' : '0');
                const gear = row.querySelector('[data-lora-preset-toggle-btn]');
                if (gear) {
                    const anyVal = Array.from(row.querySelectorAll('[data-lora-preset]'))
                        .some(el => String(el.value || '').trim() !== '');
                    gear.classList.toggle('has-preset', pe || anyVal);
                }
            });
            this.applyFilter(editor);
            editor.dispatchEvent(new CustomEvent('lora-editor:change', {
                bubbles: true,
                detail: { path: editor.getAttribute('data-lora-path'), enabledCount, total: list.length, items: list },
            }));
        },

        applyFilter(editor) {
            if (!editor) return;
            const mode = editor.getAttribute('data-lora-filter') || 'all';
            const family = editor.getAttribute('data-lora-family') || 'all';
            editor.querySelectorAll('.lora-row-card').forEach(row => {
                const rf = row.getAttribute('data-lora-family') || 'unknown';
                const on = row.getAttribute('data-lora-enabled-state') === '1';
                let show = true;
                if (mode === 'enabled') show = on;
                else if (mode === 'match' && family !== 'all') show = (rf === family || rf === 'unknown' || on);
                row.style.display = show ? '' : 'none';
            });
        },

        _refreshRowBadge(row, editor) {
            const name = ((row.querySelector('[data-lora-name]') || {}).value || '').trim();
            const family = editor.getAttribute('data-lora-family') || 'all';
            const hasScan = !!(this._assets && Array.isArray(this._assets.loras));
            const meta = this.assetMap().get(name) || null;
            const info = this._badgeInfo(name, meta, hasScan);
            row.setAttribute('data-lora-family', info.family);
            row.classList.toggle('is-missing', info.missing);
            const box = row.querySelector('.lora-badges');
            if (!box) return;
            const mismatch = (family !== 'all' && info.family !== 'unknown' && info.family !== family);
            box.innerHTML = this._badgesHtml(meta, info, mismatch);
            const curTrig = ((row.querySelector('[data-lora-trigger]') || {}).value || '').trim();
            const suggs = (meta && Array.isArray(meta.suggested_triggers) ? meta.suggested_triggers : [])
                .filter(t => t && curTrig.indexOf(t) < 0);
            const oldSugg = row.querySelector('.lora-sugg-row');
            if (oldSugg) oldSugg.remove();
            if (suggs.length) {
                const main = row.querySelector('.lora-row-main');
                if (main) main.insertAdjacentHTML('afterend', this._suggRowHtml(suggs));
            }
        },

        fillSuggestedTriggers(editor) {
            if (!editor) return;
            const map = this.assetMap();
            let filled = 0;
            editor.querySelectorAll('.lora-row-card').forEach(row => {
                const name = ((row.querySelector('[data-lora-name]') || {}).value || '').trim();
                const trigEl = row.querySelector('[data-lora-trigger]');
                if (!name || !trigEl || trigEl.value.trim()) return;
                const meta = map.get(name);
                const suggs = (meta && Array.isArray(meta.suggested_triggers)) ? meta.suggested_triggers : [];
                if (!suggs.length) return;
                trigEl.value = suggs.join(', ');
                const oldSugg = row.querySelector('.lora-sugg-row');
                if (oldSugg) oldSugg.remove();
                filled += 1;
            });
            this.sync(editor);
            if (window.App && App.showToast) {
                App.showToast(filled ? _t('已补全 {n} 条建议触发词（保存后生效）', { n: filled }) : _t('没有可补全的空触发词'));
            }
        },

        async refresh(editor, btn) {
            if (!editor) return;
            if (btn) btn.disabled = true;
            try {
                const assets = await API.getFluxAssets(true);
                this.setAssets(assets);
                if (typeof Config !== 'undefined') Config.fluxAssets = assets;
                const family = editor.getAttribute('data-lora-family') || 'all';
                const excludeDmd = editor.getAttribute('data-lora-exclude-dmd') === '1';
                const showPreset = editor.getAttribute('data-lora-show-preset') === '1';
                const autoAppend = editor.getAttribute('data-lora-auto-append') === '1';
                const listId = editor.getAttribute('data-lora-list-id') || '';

                const cur = this.collect(editor);
                const merged = this.mergeWithAssets(cur, { family, excludeDmd, autoAppend });
                const rowsEl = editor.querySelector('[data-lora-rows]');
                if (rowsEl) {
                    rowsEl.innerHTML = merged.items.length
                        ? merged.items.map(x => this.rowHtml(x, { family, showPreset, listId })).join('')
                        : `<div class="help-text lora-empty">${esc(_t('暂无 LoRA，点击「刷新」扫描目录或「添加 LoRA」手动录入'))}</div>`;
                }
                const dl = listId && document.getElementById(listId);
                if (dl) {
                    const tmp = document.createElement('div');
                    tmp.innerHTML = this._datalistHtml(listId, family, excludeDmd);
                    if (tmp.firstChild) dl.replaceWith(tmp.firstChild);
                }
                this.sync(editor);
                if (window.App && App.showToast) {
                    if (merged.added || merged.missing) {
                        App.showToast(_t('已刷新：新增 {a} / 缺失 {m} / 共 {t}',
                            { a: merged.added, m: merged.missing, t: merged.items.length }));
                    } else {
                        App.showToast(_t('LoRA 列表无变化（共 {t}）', { t: merged.items.length }));
                    }
                }
                editor.dispatchEvent(new CustomEvent('lora-editor:refreshed', { bubbles: true, detail: assets }));
            } catch (e) {
                if (window.App && App.showToast) {
                    App.showToast(_t('刷新 LoRA 失败: {msg}', { msg: e.message }), true);
                }
            } finally {
                if (btn) btn.disabled = false;
            }
        },

        _applyPresetToGlobal(row, editor) {
            const scope = editor.closest('#modalBody, #advBody') || document;
            const family = editor.getAttribute('data-lora-family') || 'all';
            const isMoss = family === 'moss' || (row.getAttribute('data-lora-family') === 'moss');
            const map = isMoss ? {
                steps: 'flux_painter.moss.dmd_steps',
                cfg: 'flux_painter.moss.dmd_cfg',
                shift: 'flux_painter.moss.shift',
                sampler_name: 'flux_painter.moss.sampler_name',
                scheduler: 'flux_painter.moss.scheduler',
                slg_layers: 'flux_painter.moss.slg_layers',
                fast_use_dmd: 'flux_painter.moss.fast_use_dmd',
                fast_slg: 'flux_painter.moss.fast_slg',
            } : {
                steps: 'flux_painter.sampler_steps',
                cfg: 'flux_painter.sampler_cfg',
                shift: 'flux_painter.sampler_shift',
                sampler_name: 'flux_painter.sampler_name',
                scheduler: 'flux_painter.sampler_scheduler',
            };
            let applied = 0;
            row.querySelectorAll('[data-lora-preset]').forEach(el => {
                const key = el.getAttribute('data-lora-preset');
                const val = String(el.value == null ? '' : el.value).trim();
                const targetPath = map[key];
                if (!val || !targetPath) return;
                const target = scope.querySelector(`[data-path="${targetPath}"]`);
                if (target) {
                    if (target.type === 'checkbox') target.checked = (val === 'true');
                    else target.value = val;
                    applied += 1;
                } else if (window.App && App.config) {
                    const parts = targetPath.split('.');
                    let node = App.config;
                    for (let i = 0; i < parts.length - 1; i++) {
                        if (!node[parts[i]] || typeof node[parts[i]] !== 'object') node[parts[i]] = {};
                        node = node[parts[i]];
                    }
                    const last = parts[parts.length - 1];
                    if (key === 'steps') node[last] = parseInt(val, 10);
                    else if (key === 'cfg' || key === 'shift') node[last] = parseFloat(val);
                    else if (key === 'fast_use_dmd' || key === 'fast_slg') node[last] = (val === 'true');
                    else node[last] = val;
                    applied += 1;
                }
            });
            if (window.App && App.showToast) {
                App.showToast(applied ? _t('已应用 {n} 项预设参数（保存后生效）', { n: applied }) : _t('当前没有可应用的预设值'));
            }
        },

        bindOnce() {
            if (window.__loraEditorBound) return;
            window.__loraEditorBound = true;

            document.addEventListener('click', (e) => {
                const editor = e.target && e.target.closest ? e.target.closest('[data-lora-editor]') : null;
                if (!editor) return;

                const filterBtn = e.target.closest('[data-lora-filter-btn]');
                if (filterBtn) {
                    editor.setAttribute('data-lora-filter', filterBtn.getAttribute('data-lora-filter-btn'));
                    editor.querySelectorAll('[data-lora-filter-btn]').forEach(b => b.classList.toggle('active', b === filterBtn));
                    this.applyFilter(editor);
                    return;
                }
                const fillBtn = e.target.closest('[data-lora-fill-triggers]');
                if (fillBtn) {
                    this.fillSuggestedTriggers(editor);
                    return;
                }
                const refreshBtn = e.target.closest('[data-lora-refresh]');
                if (refreshBtn) {
                    this.refresh(editor, refreshBtn);
                    return;
                }
                const addBtn = e.target.closest('[data-lora-add]');
                if (addBtn) {
                    const rowsEl = editor.querySelector('[data-lora-rows]');
                    if (!rowsEl) return;
                    const empty = rowsEl.querySelector('.lora-empty');
                    if (empty) empty.remove();
                    rowsEl.insertAdjacentHTML('beforeend', this.rowHtml(null, {
                        family: editor.getAttribute('data-lora-family') || 'all',
                        showPreset: editor.getAttribute('data-lora-show-preset') === '1',
                        listId: editor.getAttribute('data-lora-list-id') || '',
                    }));
                    this.sync(editor);
                    return;
                }
                const removeBtn = e.target.closest('[data-lora-remove]');
                if (removeBtn) {
                    const row = removeBtn.closest('.lora-row-card');
                    if (row) row.remove();
                    this.sync(editor);
                    return;
                }
                const toggleBtn = e.target.closest('[data-lora-preset-toggle-btn]');
                if (toggleBtn) {
                    const row = toggleBtn.closest('.lora-row-card');
                    const drawer = row && row.querySelector('.lora-preset-drawer');
                    if (drawer) drawer.hidden = !drawer.hidden;
                    return;
                }
                const suggBtn = e.target.closest('[data-lora-suggest]');
                if (suggBtn) {
                    const row = suggBtn.closest('.lora-row-card');
                    const inp = row && row.querySelector('[data-lora-trigger]');
                    const word = suggBtn.getAttribute('data-lora-suggest') || '';
                    if (inp && word) {
                        const cur = inp.value.trim();
                        inp.value = cur ? (cur + ', ' + word) : word;
                        suggBtn.remove();
                        this.sync(editor);
                    }
                    return;
                }
                const applyBtn = e.target.closest('[data-lora-apply-global]');
                if (applyBtn) {
                    const row = applyBtn.closest('.lora-row-card');
                    if (row) this._applyPresetToGlobal(row, editor);
                }
            });

            const onMutate = (e) => {
                const editor = e.target && e.target.closest ? e.target.closest('[data-lora-editor]') : null;
                if (!editor) return;
                if (e.target.matches('[data-lora-name]')) {
                    const row = e.target.closest('.lora-row-card');
                    if (row) this._refreshRowBadge(row, editor);
                }
                if (e.target.matches('[data-lora-enabled], [data-lora-name], [data-lora-strength], [data-lora-trigger], [data-lora-preset-enabled], [data-lora-preset]')) {
                    this.sync(editor);
                }
            };
            document.addEventListener('input', onMutate);
            document.addEventListener('change', onMutate);
        },
    };

    LoraEditor.bindOnce();
    window.LoraEditor = LoraEditor;
})();
