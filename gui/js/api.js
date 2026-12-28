/**
 * API communication module
 */
const API = {
    baseUrl: '',

    async _readJson(url, errMsg, opts) {
        const res = await fetch(url, Object.assign({ cache: 'no-store' }, opts || {}));
        if (!res.ok) throw new Error((errMsg || '请求失败') + ' (HTTP ' + res.status + ')');
        return res.json();
    },

    async getConfig() {
        return this._readJson('/api/config', '加载配置失败');
    },

    /** 服务端当前配置的快照，用于计算增量（只提交改过的键） */
    _snapshot: null,

    setSnapshot(cfg) {
        try { this._snapshot = JSON.parse(JSON.stringify(cfg || {})); }
        catch (e) { this._snapshot = null; }
    },

    /** 递归比较两份配置，输出 [{path, value}] */
    _diff(prev, next, prefix, out) {
        out = out || [];
        const isObj = (v) => v && typeof v === 'object' && !Array.isArray(v);
        if (isObj(prev) && isObj(next)) {
            Object.keys(next).forEach((k) => {
                this._diff(prev[k], next[k], prefix ? prefix + '.' + k : k, out);
            });
            Object.keys(prev).forEach((k) => {
                if (!(k in next)) out.push({ path: prefix ? prefix + '.' + k : k, value: null });
            });
        } else if (JSON.stringify(prev) !== JSON.stringify(next)) {
            out.push({ path: prefix, value: next });
        }
        return out;
    },

    /**
     * 保存配置。有快照时只提交改动过的路径（/api/config/patch，服务端深合并）；
     * 没有快照（异常情况）才退回整份提交。
     */
    async saveConfig(config) {
        if (this._snapshot) {
            const updates = this._diff(this._snapshot, config);
            if (!updates.length) return { status: 'ok', hot_reload: 'unchanged', changed: 0 };
            const res = await fetch('/api/config/patch', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ updates })
            });
            if (!res.ok) throw new Error('Failed to save config');
            this.setSnapshot(config);
            return res.json();
        }
        const res = await fetch('/api/config', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(config)
        });
        if (!res.ok) throw new Error('Failed to save config');
        return res.json();
    },

    async getMeowLLMConfig() {
        const res = await fetch('/api/meowllm/config');
        if (!res.ok) throw new Error('Failed to load meowllm config');
        return res.json();
    },

    async saveMeowLLMConfig(data) {
        const res = await fetch('/api/meowllm/config', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ data })
        });
        if (!res.ok) throw new Error('Failed to save meowllm config');
        return res.json();
    },

    async getPlugins() {
        return this._readJson('/api/plugins', '加载插件列表失败');
    },

    async getPluginConfig(id) {
        return this._readJson('/api/plugins/' + encodeURIComponent(id) + '/config', '加载插件配置失败');
    },

    async savePluginConfig(id, cfg) {
        const res = await fetch('/api/plugins/' + encodeURIComponent(id) + '/config', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(cfg)
        });
        if (!res.ok) throw new Error('Failed to save plugin config');
        return res.json();
    },

    async uploadPluginSprite(id, asset, file) {
        const res = await fetch(`/api/plugins/${encodeURIComponent(id)}/sprite?asset=${encodeURIComponent(asset)}`, {
            method: 'POST',
            headers: { 'Content-Type': 'image/png' },
            body: file,
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || data.ok !== true) {
            throw new Error(data.reason || data.message || ('HTTP ' + res.status));
        }
        return data;
    },

    async runPluginAction(id, payload) {
        const res = await fetch(`/api/plugins/${encodeURIComponent(id)}/action`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload || {}),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.message || ('HTTP ' + res.status));
        return data;
    },

    async getFluxAssets(force) {
        const url = '/api/flux_assets' + (force ? '?force=1' : '');
        const data = await this._readJson(url, '扫描绘画模型与 LoRA 失败');
        if (data && data.ok === false) throw new Error(data.message || '扫描失败');
        return data;
    },

    async getRewards() {
        return this._readJson('/api/rewards', '读取奖励失败');
    },

    async postReward(payload) {
        const res = await fetch('/api/rewards', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload || {})
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || data.status !== 'ok') {
            throw new Error(data.message || ('操作失败: HTTP ' + res.status));
        }
        return data;
    },

    async getWebdriverStatus() {
        return this._readJson('/api/webdriver/status', '查询浏览器驱动状态失败');
    },

    async installWebdriver() {
        const res = await fetch('/api/webdriver/install', { method: 'POST' });
        if (!res.ok) throw new Error('下载驱动失败 (HTTP ' + res.status + ')');
        return res.json();
    },

    async getCatpawsSign() {
        const res = await fetch('/api/catpaws/sign', { cache: 'no-store' });
        if (res.status === 404) throw new Error('接口未就绪：重启一次 GUI');
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.message || ('HTTP ' + res.status));
        return data;
    },

    async applyCatpawsSign() {
        const res = await fetch('/api/catpaws/sign/apply', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: '{}'
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.message || ('HTTP ' + res.status));
        return data;
    },

    async getTtsConfig() {
        return this._readJson('/api/tts_config', '读取 TTS 配置失败');
    },

    async saveTtsConfig(cfg) {
        const res = await fetch('/api/tts_config', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(cfg)
        });
        if (!res.ok) throw new Error('Failed to save TTS config');
        return res.json();
    },

    async startMain() {
        const res = await fetch('/api/start_main', { method: 'POST' });
        if (!res.ok) throw new Error('Failed to start main');
        return res.json();
    },

    async startSovits() {
        const res = await fetch('/api/start_sovits', { method: 'POST' });
        if (!res.ok) throw new Error('Failed to start SoVITS');
        return res.json();
    },

    async startSensevoice() {
        const res = await fetch('/api/start_sensevoice', { method: 'POST' });
        if (!res.ok) throw new Error('Failed to start SenseVoice');
        return res.json();
    },

    async startPainting() {
        const res = await fetch('/api/start_painting_comfy', { method: 'POST' });
        if (!res.ok) throw new Error('Failed to start painting engine');
        return res.json();
    },

    async stopPainting() {
        const res = await fetch('/api/stop_painting_comfy', { method: 'POST' });
        if (!res.ok) throw new Error('Failed to stop painting engine');
        return res.json();
    },

    async paintingStatus() {
        const res = await fetch('/api/painting_comfy_status');
        if (!res.ok) return { running: false };
        return res.json();
    },

    async toggleMic() {
        const res = await fetch('/api/mic', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({})
        });
        if (!res.ok) throw new Error('Failed to toggle mic');
        return res.json();
    },

    async getAudioConfig() {
        return this._readJson('/api/audio', '读取音频配置失败');
    },

    async saveAudioConfig(cfg) {
        const res = await fetch('/api/audio', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(cfg)
        });
        if (!res.ok) throw new Error('Failed to save audio config');
        return res.json();
    },

    async startNapcat() {
        const res = await fetch('/api/start_napcat', { method: 'POST' });
        if (!res.ok) throw new Error('Failed to start NapCat');
        return res.json();
    },

    async startNetease() {
        const res = await fetch('/api/start_netease', { method: 'POST' });
        if (!res.ok) throw new Error('Failed to start Netease');
        return res.json();
    },

    async startRvc() {
        const res = await fetch('/api/start_rvc', { method: 'POST' });
        if (!res.ok) throw new Error('Failed to start RVC');
        return res.json();
    },

    async startDesktopet() {
        const res = await fetch('/api/start_desktopet', { method: 'POST' });
        if (!res.ok) throw new Error('Failed to start desktopet');
        return res.json();
    },

    async startPhone() {
        const res = await fetch('/api/start_phone', { method: 'POST' });
        if (!res.ok) throw new Error('Failed to start phone');
        return res.json();
    },

    async startCatpaw() {
        const res = await fetch('/api/start_catpaw', { method: 'POST' });
        if (!res.ok) throw new Error('Failed to start CatPaws');
        return res.json();
    },

    async getCatpawsConfig() {
        const res = await fetch('/api/catpaws/config', { cache: 'no-store' });
        if (!res.ok) throw new Error('Failed to load CatPaws config');
        const data = await res.json();
        return (data && data.config) || {};
    },

    async saveCatpawsConfig(config) {
        const res = await fetch('/api/catpaws/config', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ config })
        });
        if (!res.ok) throw new Error('Failed to save CatPaws config');
        return res.json();
    },

    async getCatpawsStatus() {
        const res = await fetch('/api/catpaws/status', { cache: 'no-store' });
        if (!res.ok) throw new Error('Failed to load CatPaws status');
        return res.json();
    },

    async startCatpawsLauncher() {
        const res = await fetch('/api/catpaws/launcher', { method: 'POST' });
        if (!res.ok) throw new Error('Failed to launch catpaws-launcher');
        return res.json();
    },

    async getCharacterCard(file) {
        const res = await fetch('/api/character_card?file=' + encodeURIComponent(file || 'prompt'));
        if (!res.ok) throw new Error('Failed to load character card');
        return res.json();
    },

    async getCharacterCards() {
        return this._readJson('/api/character_cards', '读取角色卡列表失败');
    },

    async saveCharacterCard(file, data) {
        const res = await fetch('/api/character_card', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ file, data })
        });
        if (!res.ok) throw new Error('Failed to save character card');
        return res.json();
    },

    async getRefAudio() {
        const res = await fetch('/api/ref_audio');
        // ⚠️ 读失败绝不能静默返回 {}：面板会渲染成"一条参考音频都没有"，
        // 用户一按保存就用 {} 覆盖掉 character/ref_audio/config.json（真丢数据）。
        if (!res.ok) throw new Error('读取参考音频配置失败: ' + res.status);
        return res.json();
    },

    async saveRefAudio(data) {
        const res = await fetch('/api/ref_audio', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(data)
        });
        if (!res.ok) throw new Error('Failed to save ref audio');
        return res.json();
    },

    async getSovitsModels() {
        const res = await fetch('/api/sovits_models');
        if (!res.ok) return { ckpt: [], pth: [] };
        return res.json();
    },

    async getRvcModels() {
        const res = await fetch('/api/rvc_models');
        if (!res.ok) return { models: [], indices: [] };
        return res.json();
    },

    async getFrontPrompt() {
        return this._readJson('/api/front_prompt', '读取前置词失败');
    },

    async saveFrontPrompt(data) {
        const res = await fetch('/api/front_prompt', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(data)
        });
        if (!res.ok) throw new Error('Failed to save front prompt');
        return res.json();
    },

    async getArmorPrompt() {
        return this._readJson('/api/armor_prompt', '读取原则词失败');
    },

    async saveArmorPrompt(data) {
        const res = await fetch('/api/armor_prompt', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(data)
        });
        if (!res.ok) throw new Error('Failed to save armor prompt');
        return res.json();
    },

    async getSpeakers() {
        const res = await fetch('/api/speakers');
        if (!res.ok) return [];
        return res.json();
    },

    async toggleSpeaker(name, enabled) {
        const res = await fetch('/api/speakers/toggle', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name, enabled })
        });
        if (!res.ok) throw new Error('Failed to toggle speaker');
        return res.json();
    },

    async buildAllSpeakers() {
        const res = await fetch('/api/speakers/build_all', { method: 'POST' });
        if (!res.ok) throw new Error('Failed to start build');
        return res.json();
    },

    async getBuildStatus() {
        const res = await fetch('/api/speakers/build_status');
        if (!res.ok) return { running: false, progress: '' };
        return res.json();
    },

    async createSpeaker(nickname, wavFile, uid, kind) {
        const formData = new FormData();
        formData.append('nickname', nickname);
        formData.append('id', uid || '');
        formData.append('kind', kind || 'speech');
        formData.append('wav', wavFile);
        const res = await fetch('/api/speakers/create', {
            method: 'POST',
            body: formData
        });
        if (!res.ok) throw new Error('Failed to create speaker');
        return res.json();
    },

    async uploadSpeakerAudio(name, kind, wavFile) {
        const formData = new FormData();
        formData.append('name', name);
        formData.append('kind', kind || 'speech');
        formData.append('wav', wavFile);
        const res = await fetch('/api/speakers/upload', {
            method: 'POST',
            body: formData
        });
        if (!res.ok) throw new Error('Failed to upload speaker audio');
        return res.json();
    },

    async verifySite(site, query) {
        const res = await fetch('/api/verify_site', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ site, query: query || '测试' })
        });
        if (!res.ok) throw new Error('Failed to verify site');
        return res.json();
    },

    async startDbPrefill(payload) {
        const res = await fetch('/api/db_prefill/start', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload || {})
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            data.ok = false;
            data.message = data.message || ('启动失败: ' + res.status);
        }
        return data;
    },

    async getDbPrefillConfig() {
        return this._readJson('/api/db_prefill_config', '读取预填充配置失败');
    },

    async saveDbPrefillConfig(cfg) {
        const res = await fetch('/api/db_prefill_config', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(cfg || {})
        });
        if (!res.ok) throw new Error('Failed to save db prefill config');
        return res.json();
    },

    async getDbPrefillStatus() {
        const res = await fetch('/api/db_prefill/status');
        if (!res.ok) return { running: false, done: false, result: 0, error: '' };
        return res.json();
    },

    async verifySessdata(sessdata) {
        const res = await fetch('/api/verify_sessdata', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ sessdata })
        });
        if (!res.ok) throw new Error('Failed to verify SESSDATA');
        return res.json();
    },

    async startBiliLogin(target) {
        const res = await fetch('/api/bili_login/start', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ target: target || 'danmaku' })
        });
        if (!res.ok) throw new Error('Failed to start B站扫码登录');
        return res.json();
    },

    async checkBiliLogin(qrcodeKey, target) {
        const res = await fetch('/api/bili_login/check', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ qrcode_key: qrcodeKey || '', target: target || 'danmaku' })
        });
        if (!res.ok) throw new Error('Failed to check B站扫码登录');
        return res.json();
    },

    async getBacklogUsers() {
        return this._readJson('/api/backlog/users', '读取待办用户列表失败');
    },

    async getBacklog(user) {
        return this._readJson('/api/backlog?user=' + encodeURIComponent(user || ''), '读取待办失败');
    },

    async getVtsParameters() {
        const res = await fetch('/api/vts/parameters');
        if (!res.ok) return { ok: false, data: '请求失败: ' + res.status };
        return res.json();
    },

    async saveBacklog(user, data) {
        const payload = Object.assign({ username: user }, data || {});
        const res = await fetch('/api/backlog', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        if (!res.ok) throw new Error('Failed to save backlog');
        return res.json();
    },

    async getWebBrowseStatus() {
        const res = await fetch('/api/web_browse/status');
        if (!res.ok) return { enabled: false, interval: 600, max_cache: 5, cache_count: 0, is_full: false };
        return res.json();
    },

    async getWebBrowseCache() {
        const res = await fetch('/api/web_browse/cache');
        if (!res.ok) return [];
        return res.json();
    },

    async getWebBrowseCollected() {
        const res = await fetch('/api/web_browse/collected');
        if (!res.ok) return [];
        return res.json();
    },

    async getPrompt() {
        try {
            const res = await fetch('/api/prompt');
            if (!res.ok) return '';
            return res.text();
        } catch {
            return '';
        }
    },

    async savePrompt(text) {
        await fetch('/api/prompt', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ text })
        });
    }
};
