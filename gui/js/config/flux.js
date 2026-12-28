/**
 * Flux 绘画配置面板（独立自 app/toolbox.js）
 *
 * - 统一从 /api/flux_assets 读取底模与 LoRA（无硬编码默认清单）
 * - 单一底模真值：flux_painter.unet_model（选 MOSS 时同步写入 hidden moss.unet_model）
 * - 切换底模 / 工作流家族时原地重绘并保留未保存草稿与展开状态
 * - LoRA 编辑器复用 window.LoraEditor（与 plugins.js 同源）
 * - 全部字段通过标准 data-path / data-json / data-lines-kv 保存，无 monkey-patch
 */
(function () {
    'use strict';

    const SAMPLERS = (window.LoraEditor && window.LoraEditor.SAMPLERS) || ['euler'];
    const SCHEDULERS = (window.LoraEditor && window.LoraEditor.SCHEDULERS) || ['simple'];
    const samplerOpts = SAMPLERS.map(v => ({ value: v, label: v }));
    const schedulerOpts = SCHEDULERS.map(v => ({ value: v, label: v }));

    const FluxChips = {
        norm(v) {
            let list = [];
            if (Array.isArray(v)) list = v.map(String);
            else if (typeof v === 'string') list = v.split(/[\s,，;；]+/);
            else return [];
            return list.map(s => {
                const m = String(s).trim().match(/^(\d+)\s*[xX*]\s*(\d+)$/);
                return m ? (m[1] + 'x' + m[2]) : '';
            }).filter(Boolean);
        },
        sync(scope) {
            const root = scope || (window.Modal && Modal.activeBody ? Modal.activeBody() : document);
            const box = root.querySelector('[data-flux-canvas-chips]');
            const hid = root.querySelector('[data-path="flux_painter.canvas_sizes"]');
            if (!box || !hid) return;
            hid.value = Array.from(box.querySelectorAll('.split-tag')).map(s => s.dataset.v).join(' ');
        },
        add(input) {
            const t = (input.value || '').trim();
            const m = t.match(/^(\d+)\s*[xX*]\s*(\d+)$/);
            input.value = '';
            if (!m) return;
            const v = m[1] + 'x' + m[2];
            const scope = input.closest('#modalBody, #advBody') || document;
            const box = scope.querySelector('[data-flux-canvas-chips]');
            if (!box) return;
            const exists = Array.from(box.querySelectorAll('.split-tag')).some(s => s.dataset.v === v);
            if (!exists) {
                box.insertAdjacentHTML('beforeend',
                    `<span class="split-tag" data-v="${v}">${v}<button type="button" class="split-tag-remove" data-flux-chip-remove>&times;</button></span>`);
            }
            FluxChips.sync(scope);
        },
    };
    window.FluxChips = FluxChips;

    const MOSS_PRESETS = {
        dmd8: {
            label: '8 步 DMD（cfg 1）',
            values: { 'flux_painter.moss.dmd_steps': 8, 'flux_painter.moss.dmd_cfg': 1, 'flux_painter.moss.fast_use_dmd': true, 'flux_painter.moss.fast_slg': false, 'flux_painter.moss.sampler_name': 'euler', 'flux_painter.moss.scheduler': 'sgm_uniform', 'flux_painter.moss.shift': 5 },
        },
        slg16: {
            label: '16 步 SLG（cfg 3.5）',
            values: { 'flux_painter.moss.dmd_steps': 16, 'flux_painter.moss.dmd_cfg': 3.5, 'flux_painter.moss.fast_use_dmd': false, 'flux_painter.moss.fast_slg': true, 'flux_painter.moss.slg_layers': '22', 'flux_painter.moss.sampler_name': 'euler', 'flux_painter.moss.scheduler': 'sgm_uniform', 'flux_painter.moss.shift': 5 },
        },
        sft50: {
            label: '50 步原版（cfg 3.5）',
            values: { 'flux_painter.moss.sft_steps': 50, 'flux_painter.moss.sft_cfg': 3.5, 'flux_painter.moss.fast_use_dmd': false, 'flux_painter.moss.slg_layers': '22', 'flux_painter.moss.sampler_name': 'euler', 'flux_painter.moss.scheduler': 'sgm_uniform', 'flux_painter.moss.shift': 5 },
        },
    };

    const cloneObj = (o) => {
        try { return JSON.parse(JSON.stringify(o || {})); } catch (e) { return {}; }
    };

    const FluxPanel = {
        /** 原地重绘当前 Flux 面板（保留未保存草稿、展开折叠与滚动位置） */
        rerender(triggerEl) {
            const wrap = triggerEl && triggerEl.closest ? triggerEl.closest('[data-flux-view]') : null;
            if (!wrap) return;
            const view = wrap.getAttribute('data-flux-view');
            const scope = wrap.closest('#modalBody, #advBody') || document;
            const scrollTop = scope.scrollTop || 0;
            const openKeys = Array.from(wrap.querySelectorAll('details[open][data-fold-key]'))
                .map(d => d.getAttribute('data-fold-key'));

            const draft = cloneObj(Config.cfg || (window.App && App.config) || {});
            const updates = Config.collectValues(scope);
            Config.applyUpdates(updates, draft);

            // 若切换到 MOSS 底模，同步内部 moss.unet_model，避免双真值打架
            const chosenUnet = (((draft.flux_painter || {}).unet_model) || '').toLowerCase();
            if (chosenUnet.indexOf('moss') >= 0) {
                draft.flux_painter = draft.flux_painter || {};
                draft.flux_painter.moss = draft.flux_painter.moss || {};
                draft.flux_painter.moss.unet_model = draft.flux_painter.unet_model;
            }

            const backup = Config.cfg;
            Config.cfg = draft;
            let html = '';
            try {
                if (view === 'model') html = Config.fluxPainterModel();
                else if (view === 'prompt') html = Config.fluxPainterPrompt();
                else if (view === 'workflow') html = Config.fluxPainterWorkflow();
                else if (view === 'service') html = Config.fluxPainterService();
                else html = Config.fluxPainter();
            } finally {
                Config.cfg = backup;
            }

            const tmp = document.createElement('div');
            tmp.innerHTML = html;
            const nextWrap = tmp.querySelector('[data-flux-view]') || tmp.firstElementChild;
            if (nextWrap) {
                openKeys.forEach(k => {
                    const el = nextWrap.querySelector(`details[data-fold-key="${k}"]`);
                    if (el) el.open = true;
                });
                wrap.replaceWith(nextWrap);
                if (window.App && App.bindWordTagEditor) App.bindWordTagEditor(scope);
                if (window.Modal && Modal.initAutoGrow) Modal.initAutoGrow(scope);
            }
            scope.scrollTop = scrollTop;
        },

        bindOnce() {
            if (window.__fluxPanelBound) return;
            window.__fluxPanelBound = true;

            document.addEventListener('change', (e) => {
                const el = e.target;
                if (!el || !el.matches) return;
                if (el.matches('select[data-path="flux_painter.model_family"], select[data-path="flux_painter.unet_model"]')) {
                    const scope = el.closest('#modalBody, #advBody') || document;
                    const unetEl = scope.querySelector('[data-path="flux_painter.unet_model"]');
                    const mossUnet = scope.querySelector('[data-path="flux_painter.moss.unet_model"]');
                    if (mossUnet && unetEl && String(unetEl.value || '').toLowerCase().indexOf('moss') >= 0) {
                        mossUnet.value = unetEl.value;
                    }
                    this.rerender(el);
                }
            });

            document.addEventListener('click', (e) => {
                const removeChip = e.target && e.target.closest ? e.target.closest('[data-flux-chip-remove]') : null;
                if (removeChip) {
                    const scope = removeChip.closest('#modalBody, #advBody') || document;
                    const span = removeChip.closest('.split-tag');
                    if (span) span.remove();
                    FluxChips.sync(scope);
                    return;
                }
                const presetBtn = e.target && e.target.closest ? e.target.closest('[data-moss-preset]') : null;
                if (presetBtn) {
                    const def = MOSS_PRESETS[presetBtn.getAttribute('data-moss-preset')];
                    if (!def) return;
                    const scope = presetBtn.closest('#modalBody, #advBody') || document;
                    Object.keys(def.values).forEach(path => {
                        const target = scope.querySelector(`[data-path="${path}"]`);
                        if (!target) return;
                        if (target.type === 'checkbox') target.checked = !!def.values[path];
                        else target.value = def.values[path];
                    });
                    if (window.App && App.showToast) {
                        App.showToast(window._t('已填入预设：{name}（保存后生效）', { name: window._t(def.label) }));
                    }
                }
            });

            document.addEventListener('keydown', (e) => {
                const input = e.target && e.target.closest ? e.target.closest('[data-flux-canvas-input]') : null;
                if (!input) return;
                if (e.key === 'Enter' || e.key === ',' || e.key === '，') {
                    e.preventDefault();
                    FluxChips.add(input);
                }
            });

            // LoRA 勾选变化时实时刷新工作流折叠标题上的「当前启用 N 条」
            document.addEventListener('lora-editor:change', (e) => {
                const d = e.detail || {};
                const scope = e.target && e.target.closest ? e.target.closest('#modalBody, #advBody') : document;
                const badge = scope && scope.querySelector('[data-flux-lora-summary]');
                if (badge && (d.path === 'flux_painter.moss.loras' || d.path === 'flux_painter.lora_chain')) {
                    badge.textContent = window._t('LoRA 链 · 当前启用 {n} 条', { n: d.enabledCount });
                }
            });
        },
    };
    FluxPanel.bindOnce();
    window.FluxPanel = FluxPanel;

    if (typeof Config === 'undefined' || !Config) return;

    Object.assign(Config, {
        fluxAssets: null,

        /** 当前底模家族（与后端 dialects.resolve_family 同规则）：'anima' | 'moss' */
        fluxFamily() {
            const want = String(this._val('flux_painter.model_family', 'auto') || 'auto').toLowerCase();
            if (want === 'anima' || want === 'moss') return want;
            const name = String(this._val('flux_painter.unet_model', '') || '').toLowerCase();
            return name.indexOf('moss') >= 0 ? 'moss' : 'anima';
        },

        _cfgFold(title, inner, open, key) {
            const kAttr = key ? ` data-fold-key="${this._escAttr(key)}"` : '';
            return `<details class="cfg-fold"${kAttr}${open ? ' open' : ''}>
                <summary>${this._t(title)}</summary>
                <div class="cfg-fold-body">${inner}</div></details>`;
        },

        _node(code, title, inner, open, key, summaryAttr) {
            const kAttr = key ? ` data-fold-key="${this._escAttr(key)}"` : '';
            return `<details class="cfg-fold node-fold"${kAttr}${open ? ' open' : ''}>
                <summary><span class="node-code">${code}</span><span${summaryAttr ? ' ' + summaryAttr : ''}>${this._t(title)}</span></summary>
                <div class="cfg-fold-body">${inner}</div></details>`;
        },

        _fluxUnetOptions() {
            const scanned = (this.fluxAssets && Array.isArray(this.fluxAssets.models)) ? this.fluxAssets.models : [];
            const opts = scanned.map(m => ({
                value: m.name,
                label: (m.display_name || m.name) + (m.size_mb ? ` (${m.size_mb} MB)` : ''),
            }));
            const cur = String(this._val('flux_painter.unet_model', 'miaomiaoHarem_anima16.safetensors') || '');
            if (cur && !opts.some(o => o.value === cur)) {
                const low = cur.toLowerCase();
                const pfx = low.indexOf('moss') >= 0 ? '[Moss] ' : (low.indexOf('anima') >= 0 || low.indexOf('miaomiao') >= 0 ? '[Anima] ' : '');
                opts.unshift({ value: cur, label: pfx + cur });
            }
            if (!opts.length) {
                opts.push(
                    { value: 'miaomiaoHarem_anima16.safetensors', label: '[Anima] miaomiaoHarem_anima16.safetensors' },
                    { value: 'moss_image_sft_bf16.safetensors', label: '[Moss] moss_image_sft_bf16.safetensors' },
                );
            }
            return opts;
        },

        _fluxStatusBar() {
            const fam = this.fluxFamily();
            const isMoss = fam === 'moss';
            const assets = this.fluxAssets;
            const nModels = assets && Array.isArray(assets.models) ? assets.models.length : 0;
            const nLoras = assets && Array.isArray(assets.loras) ? assets.loras.length : 0;
            return `<div class="flux-status-bar">
                <span class="lora-badge ${isMoss ? 'is-moss' : 'is-anima'}">${isMoss ? '[Moss]' : '[Anima]'}</span>
                <span>${this._t('当前判定：')}${isMoss ? 'MOSS-Image' : 'Anima'}</span>
                ${assets ? `<span class="flux-status-meta">${this._t('已识别底模 {m} / LoRA {l}', { m: nModels, l: nLoras })}</span>`
                    : `<span class="flux-status-meta">${this._t('尚未扫描目录')}</span>`}
            </div>`;
        },

        fluxPainter() { return `<div data-flux-view="all">${this._fluxInnerService()}${this._fluxInnerModel()}${this._fluxInnerPrompt()}${this._fluxInnerWorkflow()}</div>`; },
        fluxPainterService() { return `<div data-flux-view="service">${this._fluxInnerService()}</div>`; },
        fluxPainterModel() { return `<div data-flux-view="model">${this._fluxInnerModel()}</div>`; },
        fluxPainterPrompt() { return `<div data-flux-view="prompt">${this._fluxInnerPrompt()}</div>`; },
        fluxPainterWorkflow() { return `<div data-flux-view="workflow">${this._fluxInnerWorkflow()}</div>`; },

        _fluxInnerService() {
            return this._section('绘画引擎服务') +
                this._check('启用绘画', 'flux_painter.enabled', true) +
                this._select('绘图引擎', 'flux_painter.comfy.mode', [
                    { value: 'internal', label: '内置' },
                    { value: 'external', label: '外部' },
                ], 'internal') +
                this._text('监听地址', 'flux_painter.comfy.host', '127.0.0.1') +
                this._num('HTTP 端口', 'flux_painter.http_port', 8090, 1, 65535, 1) +
                this._num('WebSocket 端口', 'flux_painter.ws_port', 8767, 1, 65535, 1) +
                this._num('ComfyUI 端口', 'flux_painter.comfy.port', 8188, 1, 65535, 1) +
                this._check('独立引擎窗口', 'flux_painter.comfy.engine_window', true) +
                this._check('画板实时进度（阶段/百分比/步进）', 'flux_painter.progress_detail', true) +
                this._section('运行环境与路径（改后需重启绘画引擎）') +
                this._text('内核目录', 'flux_painter.comfy.comfy_node_dir', '.vendor/.ComfyNode') +
                this._text('输出目录', 'flux_painter.comfy.output_dir', '.vendor/.ComfyNode/output') +
                this._text('内核解释器（须指向装了 torch 的 python）', 'flux_painter.comfy.internal_python', '') +
                this._text('内核 main.py（备用，当前版本固定用 .vendor/.ComfyNode/ComfyUI/main.py）', 'flux_painter.comfy.internal_main', '') +
                this._section('记忆与归档') +
                this._check('记录绘画记忆', 'flux_painter.memory_enabled', true) +
                this._num('记忆轮数', 'flux_painter.memory_rounds', 10, 1, 50, 1) +
                this._num('仅保留最近会话', 'flux_painter.keep_last_sessions', 0, 0, 9999, 1) +
                this._text('记忆类型', 'flux_painter.memory_type', 'painting') +
                this._text('归档目录', 'flux_painter.backup_dir', 'character/paints') +
                this._text('临时目录', 'flux_painter.temp_dir', '.temp/flux_paint') +
                this._text('语音来源', 'flux_painter.tts_source', 'toolbox_painting');
        },

        _fluxInnerModel() {
            const family = this.fluxFamily();
            const moss = family === 'moss';
            const curUnet = String(this._val('flux_painter.unet_model', 'miaomiaoHarem_anima16.safetensors') || '');
            const syncedMossUnet = (curUnet.toLowerCase().indexOf('moss') >= 0)
                ? curUnet
                : String(this._val('flux_painter.moss.unet_model', 'moss_image_sft_bf16.safetensors') || '');

            let h = this._fluxStatusBar() +
                this._section('模型选择') +
                this._select('底模', 'flux_painter.unet_model', this._fluxUnetOptions(),
                    'miaomiaoHarem_anima16.safetensors',
                    '切换后立即刷新下方参数区；保存并重启绘画引擎后生效') +
                `<input type="hidden" data-path="flux_painter.moss.unet_model" value="${this._escAttr(syncedMossUnet)}">` +
                this._select('工作流家族', 'flux_painter.model_family', [
                    { value: 'auto', label: '自动（按底模名判断）' },
                    { value: 'anima', label: 'Anima（fast / pro 四段）' },
                    { value: 'moss', label: 'MOSS-Image（8 步 DMD / 50 步跳层）' },
                ], 'auto');

            if (moss) {
                h += this._section('MOSS 编码器与 VAE') +
                    this._text('文本编码器', 'flux_painter.moss.clip_model', 'qwen3.5_9b_w4a8_gptq.safetensors',
                        '类型固定 moss_image；w4a8 量化版适合 8GB 显存') +
                    this._text('VAE', 'flux_painter.moss.vae_model', 'flux2-vae.safetensors') +
                    this._select('文本编码器位置', 'flux_painter.moss.clip_device', [
                        { value: 'default', label: 'default（自动）' },
                        { value: 'cpu', label: 'cpu（8GB 显存推荐）' },
                    ], 'default');
            }

            const loraPath = moss ? 'flux_painter.moss.loras' : 'flux_painter.lora_chain';
            const loraVal = this._val(loraPath, []);
            const loraHelp = moss
                ? '自动按权重头识别 [Anima] / [Moss] 前缀（不改原文件）；DMD 蒸馏件请在工作流卡开关。点 ⚙ 可为每条 LoRA 调配生图参数。'
                : '自动按权重头识别 [Anima] / [Moss] 前缀（不改原文件）；支持触发词与每条 LoRA 的生图参数调配（⚙）。';

            h += this._section('LoRA 链与参数调配') +
                window.LoraEditor.render({
                    path: loraPath,
                    label: moss ? 'MOSS LoRA 链' : 'Anima LoRA 链',
                    family: moss ? 'moss' : 'anima',
                    items: loraVal,
                    excludeDmd: moss,
                    showPreset: true,
                    showFilter: true,
                    autoAppend: true,
                    help: loraHelp,
                });
            return h;
        },

        _fluxInnerPrompt() {
            const moss = this.fluxFamily() === 'moss';
            const qpPath = moss ? 'flux_painter.moss.quality_prefix' : 'flux_painter.quality_prefix';
            const negPath = moss ? 'flux_painter.moss.negative_prompt' : 'flux_painter.negative_prompt';
            const srcRaw = this._val('flux_painter.artist_sources', []);
            const srcCur = this._esc(Array.isArray(srcRaw)
                ? srcRaw.map(x => `${(x && x.name) || ''} | ${(x && x.url) || ''}`).join('\n')
                : String(srcRaw || ''));

            let h = this._fluxStatusBar() +
                this._section('提示词模型') +
                this._select('生效平台', 'flux_painter.llm_type', [
                    { value: 'deepseek', label: 'DeepSeek' },
                    { value: 'aliyun', label: '阿里云 Qwen' },
                ], 'deepseek') +
                this._text('DeepSeek 模型', 'flux_painter.deepseek.model', 'deepseek-v4-flash') +
                this._text('阿里云模型', 'flux_painter.aliyun.model', 'qwen3.7-flash') +
                this._check('深度思考', 'flux_painter.thinking_enabled', true) +
                this._num('max_tokens', 'flux_painter.max_tokens', 8192, 256, 32768, 256) +
                this._num('温度', 'flux_painter.temperature', 0.8, 0, 2, 0.1) +
                this._section('提示词') +
                this._area('质量前缀', qpPath, '') +
                this._area('负面提示词', negPath, '');

            if (moss) {
                h += this._select('提示词形态', 'flux_painter.moss.prompt_mode', [
                    { value: 'caption', label: 'caption（英文长描述，推荐）' },
                    { value: 'json', label: 'json（官方 Layout JSON 控制排版）' },
                ], 'caption', 'json 模式下模型必须产出 summary+items+bbox 布局 JSON，缺失会被打回重写');
            } else {
                h += this._section('局部提示词（手部区域）') +
                    this._area('局部正向', 'flux_painter.pro.pos_hand', '') +
                    this._area('局部负向', 'flux_painter.pro.neg_hand', '');
            }

            let roles = this._check('萌娘百科查证', 'flux_painter.moegirl_lookup', true,
                '按角色名查萌百资料；失败自动跳过');
            if (!moss) {
                roles += this._check('danbooru 查 tag', 'flux_painter.danbooru_lookup', true,
                    'LLM 可调用 danbooru_tag 工具查角色 tag 的准确写法；连不上就跳过') +
                    this._num('danbooru 超时(秒)', 'flux_painter.danbooru_timeout', 8, 3, 60, 1);
            }
            roles += this._wordTagEditor('风格化触发词（回车添加，空=不限制）', 'flux_painter.style_on_keywords', [],
                '需求里出现这些词时，从画师库随机抽 1 个画师') +
                `<div class="form-group"><label>${this._t('画师站列表（每行：名称 | URL）')}</label>
                    <textarea class="auto-grow" data-path="flux_painter.artist_sources" data-lines-kv="1" rows="3">${srcCur}</textarea></div>`;

            h += this._section('角色与画师') + roles +
                this._section('破甲') +
                this._check('破甲模式(成年向边界)', 'flux_painter.adult_mode', true);
            return h;
        },

        _fluxWorkflowCommon(qualityModeSelect) {
            const canvasVals = FluxChips.norm(this._val('flux_painter.canvas_sizes', ['1024x1024', '1080x1960']));
            const chipsHtml = canvasVals.map(v =>
                `<span class="split-tag" data-v="${v}">${v}<button type="button" class="split-tag-remove" data-flux-chip-remove>&times;</button></span>`).join('');
            return qualityModeSelect +
                `<div class="form-group"><label>${this._t('画布尺寸')}</label>
                    <div class="split-tags" data-flux-canvas-chips>${chipsHtml}</div>
                    <input type="hidden" data-path="flux_painter.canvas_sizes" value="${canvasVals.join(' ')}">
                    <input type="text" data-flux-canvas-input placeholder="${this._t('输入一个尺寸后回车添加')}">
                    <div class="help-text">${this._t('宽高须为 16 的倍数；MOSS 建议总像素 1M~2M')}</div>
                </div>` +
                this._num('单次出图等待上限(秒)', 'flux_painter.wait_timeout', 5400, 60, 21600, 60);
        },

        _fluxWorkflowImg2Img() {
            return this._section('改图与图生图') +
                this._check('启用改图判定', 'flux_painter.edit_followup.enabled', true) +
                this._num('改图等待窗口(秒)', 'flux_painter.edit_followup.window', 120, 10, 3600, 10) +
                this._check('启用图生图', 'flux_painter.img2img.enabled', true,
                    '带图说「照这张画」直接走图生图；没图时模型可截屏取景') +
                this._num('参考强度 denoise', 'flux_painter.img2img.denoise', 0.75, 0.05, 0.95, 0.05,
                    '越高越偏离参考图');
        },

        _fluxWorkflowReview() {
            const moss = this.fluxFamily() === 'moss';
            let inner = this._check('开启审查', 'flux_painter.review_enabled', false) +
                this._select('审查方式', 'flux_painter.review_mode', [
                    { value: 'onnx', label: 'ONNX 自动（NudeNet）' },
                    { value: 'manual', label: '人工按钮' },
                ], 'onnx');
            if (moss) {
                inner += this._check('启用 MOSS 裸露判定', 'flux_painter.moss.nsfw.enabled', false) +
                    this._num('MOSS 判定阈值', 'flux_painter.moss.nsfw.threshold', 0.5, 0, 1, 0.01) +
                    this._select('模型异常时', 'flux_painter.moss.nsfw.fail_action', [
                        { value: 'dm', label: 'dm（保守）' },
                        { value: 'pass', label: 'pass（放行）' },
                    ], 'dm');
            } else {
                inner += this._check('启用裸露模型', 'flux_painter.nsfw_check.enabled', false) +
                    this._num('判定阈值', 'flux_painter.nsfw_check.threshold', 0.45, 0, 1, 0.01) +
                    this._select('模型异常时', 'flux_painter.nsfw_check.fail_action', [
                        { value: 'dm', label: 'dm（保守）' },
                        { value: 'pass', label: 'pass（放行）' },
                    ], 'dm') +
                    this._text('检测模式名', 'flux_painter.nsfw_check.mode', 'nudenet') +
                    this._text('模型路径', 'flux_painter.nsfw_check.model_path', '.vendor/.ComfyNode/nsfw/nudenet.onnx');
            }
            return this._section('审查') + inner;
        },

        _fluxInnerWorkflow() {
            return this._fluxStatusBar() + (this.fluxFamily() === 'moss' ? this._fluxWorkflowMoss() : this._fluxWorkflowAnima());
        },

        _fluxWorkflowAnima() {
            const optOf = (arr) => arr.map(v => ({ value: v, label: v }));
            let h = this._section('选择与画布') + this._fluxWorkflowCommon(
                this._select('画质档位', 'flux_painter.quality_mode', [
                    { value: 'fast', label: '快速（单段采样）' },
                    { value: 'pro', label: '清晰（放大+分块重绘+局部细化）' },
                ], 'fast'));

            h += this._section('节点参数');
            h += this._node('04', 'KSampler · 基础采样',
                this._select('采样器', 'flux_painter.sampler_name', samplerOpts, 'er_sde') +
                this._select('调度器', 'flux_painter.sampler_scheduler', schedulerOpts, 'simple') +
                this._num('cfg', 'flux_painter.sampler_cfg', 5, 0, 30, 0.1) +
                this._num('步数', 'flux_painter.sampler_steps', 30, 1, 200, 1) +
                this._num('shift', 'flux_painter.sampler_shift', 3, 0, 30, 0.1, '0 = 不挂 ModelSamplingAuraFlow'),
                false, 'anima_04');

            const hires = this._check('启用放大', 'flux_painter.pro.hires.enabled', true) +
                this._text('放大模型', 'flux_painter.pro.hires.upscale_model', '4x-AnimeSharp.pth') +
                this._num('放大倍率', 'flux_painter.pro.hires.scale', 2, 1, 4, 0.05) +
                this._select('缩放算法', 'flux_painter.pro.hires.resize', [
                    { value: 'lanczos', label: 'lanczos（推荐）' }, ...optOf(['bicubic', 'bilinear', 'area', 'nearest-exact']),
                ], 'lanczos') +
                this._section('基础采样（pro）') +
                this._check('Pro 档位启用', 'flux_painter.pro.enabled', true) +
                this._check('允许第三方插件', 'flux_painter.pro.allow_custom_nodes', true) +
                this._num('基础 cfg', 'flux_painter.pro.base_cfg', 4, 0, 30, 0.1) +
                this._num('基础步数', 'flux_painter.pro.base_steps', 30, 1, 200, 1);
            h += this._node('05', '放大（pro）', hires, false, 'anima_05');

            let usdu = this._check('启用分块重绘', 'flux_painter.pro.usdu.enabled', true) +
                this._select('采样器', 'flux_painter.pro.usdu.sampler', samplerOpts, 'euler') +
                this._select('调度器', 'flux_painter.pro.usdu.scheduler', schedulerOpts, 'simple') +
                this._select('分块模式', 'flux_painter.pro.usdu.mode_type', optOf(['Linear', 'Chess', 'None']), 'Linear') +
                this._select('接缝修复', 'flux_painter.pro.usdu.seam_fix_mode', optOf(['None', 'Band Pass', 'Half Tile', 'Half Tile + Intersections']), 'None');
            [['denoise', 'denoise', 0.15, 0, 1, 0.01], ['steps', '步数', 20, 1, 200, 1],
             ['cfg', 'cfg', 8, 0, 30, 0.1], ['tile_width', '分块宽', 512, 64, 2048, 64],
             ['tile_height', '分块高', 512, 64, 2048, 64], ['mask_blur', '遮罩模糊', 32, 0, 64, 1],
             ['tile_padding', '分块重叠', 256, 0, 1024, 16], ['seam_fix_denoise', '接缝 denoise', 1, 0, 1, 0.05],
             ['seam_fix_width', '接缝宽', 64, 0, 1024, 8], ['seam_fix_mask_blur', '接缝模糊', 8, 0, 64, 1],
             ['seam_fix_padding', '接缝重叠', 16, 0, 512, 8],
            ].forEach(t => { usdu += this._num(t[1], `flux_painter.pro.usdu.${t[0]}`, t[2], t[3], t[4], t[5]); });
            usdu += this._check('强制统一分块', 'flux_painter.pro.usdu.force_uniform_tiles', true) +
                this._check('分块解码(tiled_decode)', 'flux_painter.pro.usdu.tiled_decode', false);
            h += this._node('06', '分块重绘（pro）', usdu, false, 'anima_06');

            let det = '';
            [
                { key: 'hand', label: '手部', det: 'bbox/hand_yolov8s.pt', d: 0.28, s: 14, c: 3 },
                { key: 'face', label: '面部', det: 'bbox/face_yolov8m.pt', d: 0.24, s: 14, c: 3 },
                { key: 'eye', label: '眼脸', det: 'bbox/face_yolov8m.pt', d: 0.18, s: 12, c: 2.8 },
            ].forEach(x => {
                const p = `flux_painter.pro.detailers.${x.key}.`;
                det += this._section(x.label) + this._check('启用', p + 'enabled', true) +
                    this._text('检测器', p + 'detector', x.det) +
                    this._num('denoise', p + 'denoise', x.d, 0, 1, 0.01) +
                    this._num('步数', p + 'steps', x.s, 1, 100, 1) +
                    this._num('cfg', p + 'cfg', x.c, 0, 30, 0.1) +
                    this._num('guide_size', p + 'guide_size', 768, 64, 4096, 16) +
                    this._num('max_size', p + 'max_size', 1280, 64, 4096, 16) +
                    this._num('羽化 feather', p + 'feather', 8, 0, 100, 1) +
                    this._num('检测阈值', p + 'bbox_threshold', 0.35, 0, 1, 0.01) +
                    this._num('框膨胀', p + 'bbox_dilation', 16, -512, 512, 1) +
                    this._num('裁剪系数', p + 'bbox_crop_factor', 2.5, 1, 10, 0.1) +
                    this._check('noise_mask', p + 'noise_mask', true) +
                    this._check('force_inpaint', p + 'force_inpaint', true);
            });
            det += this._section('SAM 参数') +
                this._text('SAM 模型', 'flux_painter.pro.sam_model', 'sam_vit_b_01ec64.pth') +
                this._select('SAM 检测提示', 'flux_painter.pro.sam.sam_detection_hint',
                    optOf(['center-1', 'horizontal-2', 'vertical-2', 'rect-4', 'diamond-4', 'mask-area']), 'center-1');
            [['sam_threshold', 'SAM 阈值', 0.93, 0, 1, 0.01], ['sam_dilation', 'SAM 膨胀', 0, -512, 512, 1],
             ['sam_bbox_expansion', 'SAM 框扩展', 0, 0, 1000, 1], ['sam_mask_hint_threshold', 'SAM 提示阈值', 0.7, 0, 1, 0.01],
             ['drop_size', '丢弃最小尺寸', 10, 1, 1024, 1], ['cycle', '循环次数', 1, 1, 10, 1],
             ['noise_mask_feather', '遮罩羽化', 20, 0, 100, 1],
            ].forEach(t => { det += this._num(t[1], `flux_painter.pro.sam.${t[0]}`, t[2], t[3], t[4], t[5]); });
            h += this._node('07', '局部细化（pro）', det, false, 'anima_07');
            return h + this._fluxWorkflowImg2Img() + this._fluxWorkflowReview();
        },

        _fluxWorkflowMoss() {
            const presetPills = `<div class="flux-preset-pills">
                <span class="help-text">${this._t('快速预设：')}</span>
                ${Object.keys(MOSS_PRESETS).map(k =>
                    `<button type="button" class="btn btn-secondary btn-mini" data-moss-preset="${k}">${this._t(MOSS_PRESETS[k].label)}</button>`
                ).join('')}
            </div>`;
            const mossLoraCount = window.LoraEditor
                .norm(this._val('flux_painter.moss.loras', [])).filter(x => x.enabled).length;

            let h = this._section('选择与画布') + this._fluxWorkflowCommon(
                this._select('画质档位', 'flux_painter.quality_mode', [
                    { value: 'fast', label: '快速（8 步 DMD，cfg 1）' },
                    { value: 'pro', label: '清晰（50 步原版，cfg 3 + 跳层 22）' },
                ], 'fast'));

            h += this._section('节点参数');
            h += this._node('07', 'KSampler · 采样',
                presetPills +
                this._select('采样器', 'flux_painter.moss.sampler_name', samplerOpts, 'euler') +
                this._select('调度器', 'flux_painter.moss.scheduler', schedulerOpts, 'sgm_uniform') +
                this._num('快速档步数', 'flux_painter.moss.dmd_steps', 16, 1, 60, 1,
                    '对齐 animafast 工作流：16 步（8 步会拟合不足）') +
                this._num('快速档 cfg', 'flux_painter.moss.dmd_cfg', 3.5, 0, 20, 0.1,
                    '必须 >1，负向词才会生效（animafast 用 3.5）') +
                this._check('快速档挂 DMD 蒸馏件', 'flux_painter.moss.fast_use_dmd', false,
                    'DMD 只在 8 步 + cfg 1 成立；开它就要把步数/cfg 改回 8/1') +
                this._check('快速档开跳层 SLG', 'flux_painter.moss.fast_slg', true,
                    '少步数下靠跳层稳住结构（animafast 同源做法）') +
                this._num('清晰档步数', 'flux_painter.moss.sft_steps', 50, 1, 200, 1) +
                this._num('清晰档 cfg', 'flux_painter.moss.sft_cfg', 3.5, 0, 30, 0.1,
                    'animafast 用 3.5（官方范围 3~6）'), true, 'moss_07');

            h += this._node('10', 'ModelSamplingAuraFlow · 位移',
                this._num('shift', 'flux_painter.moss.shift', 5, 0, 30, 0.1, '官方默认 5.0') +
                this._select('位移模式', 'flux_painter.moss.sampling', [
                    { value: 'flow', label: 'flow（官方默认）' },
                    { value: 'img_to_img_velocity', label: 'img_to_img_velocity' },
                ], 'flow'), false, 'moss_10');

            h += this._node('13', 'SkipLayerGuidance · 跳层（快速/清晰档共用）',
                this._text('跳层 single_layers', 'flux_painter.moss.slg_layers', '22',
                    'animafast 工作流跳 22；留空=不跳层') +
                this._text('跳层 double_layers', 'flux_painter.moss.slg_double_layers', '',
                    '单流 DiT 一般只跳 single；留空即可') +
                this._num('SLG 起始比例', 'flux_painter.moss.slg_start', 0, 0, 1, 0.01) +
                this._num('SLG 结束比例', 'flux_painter.moss.slg_end', 1, 0, 1, 0.01), false, 'moss_13');

            h += this._node('21', this._t('LoRA 链 · 当前启用 {n} 条', { n: mossLoraCount }),
                `<div class="help-text">${this._t('串在底模之后、位移之前；在「模型」卡的额外 LoRA 链里编辑。')}</div>` +
                this._text('DMD LoRA 文件', 'flux_painter.moss.dmd_lora', 'MOSS-Image-SFT-8-steps-dmd.safetensors') +
                this._num('DMD 强度', 'flux_painter.moss.dmd_strength', 0.7, 0, 2, 0.05,
                    '仅当「快速档挂 DMD」打开时生效') +
                this._text('编辑 LoRA 文件名', 'flux_painter.moss.edit_lora', '',
                    '留空=不加载；官方 moss_image_edit_lora_rank_64_bf16 放进 models/loras 后填文件名，带参考图时自动叠加') +
                this._num('编辑 LoRA 强度', 'flux_painter.moss.edit_lora_strength', 0.9, 0, 2, 0.05),
                false, 'moss_21', 'data-flux-lora-summary');

            h += this._node('→', '图生图 · denoise',
                this._num('参考强度 denoise', 'flux_painter.moss.img2img_denoise', 0.55, 0.05, 0.95, 0.05,
                    '16 步档：0.45~0.65 比较合适') +
                this._num('denoise 下限', 'flux_painter.moss.img2img_denoise_min', 0.35, 0.05, 0.9, 0.05) +
                this._num('denoise 上限', 'flux_painter.moss.img2img_denoise_max', 0.8, 0.1, 0.95, 0.05),
                false, 'moss_i2i');

            return h + this._fluxWorkflowImg2Img() + this._fluxWorkflowReview();
        },
    });
})();
