/**
 * 应用控制器 - audio 模块
 * 由 app.js 拆分而来，统一挂载到全局 App 对象
 */

Object.assign(App, {
    async openAudioPanel() {
        try {
            const html = Config.audio();
            Modal.show('音频采集设置', html, async () => {
                const updates = Config.collectValues();
                Config.applyUpdates(updates, this.config);
                try {
                    await API.saveAudioConfig(this.config.audio || {});
                    this.showToast('配置已保存');
                } catch (e) {
                    this.showToast('保存失败: ' + e.message, true);
                }
            });
        } catch (e) {
            console.error('Error rendering audio panel:', e);
            this.showToast('面板渲染失败: ' + e.message, true);
        }
    },

    // ============ 静默（闭麦）面板 ============,
    async openSilencePanel() {
        try {
            const html = Config.silence();
            Modal.show('静默（闭麦）设置', html, async () => {
                const updates = Config.collectValues();
                Config.applyUpdates(updates, this.config);
                try {
                    await API.saveConfig(this.config);
                    this.showToast('配置已保存');
                } catch (e) {
                    this.showToast('保存失败: ' + e.message, true);
                }
            });
            const scope = (window.Modal && Modal.activeBody) ? Modal.activeBody() : document;
            this.bindWordTagEditor(scope);
        } catch (e) {
            console.error('Error rendering silence panel:', e);
            this.showToast('面板渲染失败: ' + e.message, true);
        }
    },

    // ============ SenseVoice 面板（含声纹管理） ============,
    async openSensevoicePanel() {
        try {
            const html = Config.sensevoice() + Config.speakerManager();
            Modal.show('SenseVoice 设置', html, async () => {
                const updates = Config.collectValues();
                Config.applyUpdates(updates, this.config);
                // 易错词替换规则（dict 结构单独收集）
                this.config.sensevoice = this.config.sensevoice || {};
                this.config.sensevoice.replace_rules = Config.collectReplaceRules();
                try {
                    await API.saveConfig(this.config);
                    this.showToast('配置已保存');
                } catch (e) {
                    this.showToast('保存失败: ' + e.message, true);
                }
            });

            // 渲染易错词替换规则
            const scope = (window.Modal && Modal.activeBody) ? Modal.activeBody() : document;
            const rulesEl = scope.querySelector('#replaceRulesList');
            if (rulesEl) {
                const rules = (this.config.sensevoice && this.config.sensevoice.replace_rules) || {};
                rulesEl.innerHTML = Config.replaceRulesPanel(rules);
            }
            this.bindReplaceRuleEvents(scope);

            await this.loadSpeakers(scope);
            this.bindSpeakerEvents(scope);
        } catch (e) {
            console.error('Error rendering sensevoice panel:', e);
            this.showToast('面板渲染失败: ' + e.message, true);
        }
    },
    bindReplaceRuleEvents(scope) {
        const root = this._scope(scope);
        const addBtn = root.querySelector('#addReplaceRuleBtn');
        const list = root.querySelector('#replaceRulesList');
        if (addBtn && list && addBtn.dataset.bound !== '1') {
            addBtn.dataset.bound = '1';
            addBtn.addEventListener('click', () => {
                const empty = list.querySelector('.help-text');
                if (empty) empty.remove();
                list.insertAdjacentHTML('beforeend', Config.replaceRuleRow('', []));
            });
        }
        if (!list || list.dataset.bound === '1') return;
        list.dataset.bound = '1';

        // 错误词输入：回车添加 tag
        list.addEventListener('keydown', (e) => {
            const input = e.target.closest('.replace-wrong-input');
            if (!input || e.key !== 'Enter') return;
            e.preventDefault();
            const w = input.value.trim();
            if (!w) return;
            const tags = input.closest('.replace-wrong-editor').querySelector('.replace-wrong-tags');
            if (tags.querySelector(`[data-wrong="${w}"]`)) {
                input.value = '';
                return;
            }
            const tag = document.createElement('span');
            tag.className = 'split-tag';
            tag.dataset.wrong = w;
            tag.textContent = w;
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'split-tag-remove';
            btn.innerHTML = '&times;';
            tag.appendChild(btn);
            tags.appendChild(tag);
            input.value = '';
        });

        // 错误词 tag：点击 × 删除
        list.addEventListener('click', (e) => {
            const btn = e.target.closest('.split-tag-remove');
            if (btn) btn.closest('.split-tag').remove();
        });
    },
    async loadSpeakers(scope) {
        const root = this._scope(scope);
        try {
            const speakers = await API.getSpeakers();
            this.renderSpeakerList(speakers, root);
        } catch (e) {
            const list = root.querySelector('#speakerList');
            if (list) list.innerHTML = '<div class="help-text">' + this._t('加载声纹列表失败') + '</div>';
        }
    },
    renderSpeakerList(speakers, scope) {
        const root = this._scope(scope);
        const container = root.querySelector('#speakerList');
        if (!container) return;
        if (!speakers.length) {
            container.innerHTML = '<div class="help-text">' + this._t('暂无声纹用户，请新建或一键生成') + '</div>';
            return;
        }
        container.innerHTML = speakers.map(s => `
            <div class="speaker-item">
                <input type="checkbox" id="spk_${this._escAttr(s.name)}" ${s.enabled ? 'checked' : ''} data-speaker-name="${this._escAttr(s.name)}">
                <div class="speaker-name-block">
                    <label for="spk_${this._escAttr(s.name)}">${this._esc(s.nickname || this._t('未设昵称'))}</label>
                    <div class="uid-sub">${this._t('编号')} ${this._esc(s.id || this._t('未填'))}</div>
                </div>
                <div class="speaker-voices">
                    ${this._speakerVoiceRow(s, 'speech')}
                    ${this._speakerVoiceRow(s, 'sing')}
                </div>
            </div>
        `).join('');
        container.querySelectorAll('input[data-speaker-name]').forEach(cb => {
            cb.addEventListener('change', async () => {
                try {
                    await API.toggleSpeaker(cb.dataset.speakerName, cb.checked);
                    this.showToast('声纹状态已更新');
                } catch (e) {
                    this.showToast('更新失败: ' + e.message, true);
                }
            });
        });
        // 上传走事件委托：列表每次重渲染都不会重复绑定
        container.onclick = (e) => {
            const btn = e.target.closest('[data-spk-upload]');
            if (!btn) return;
            this._pickSpeakerWav(btn.dataset.spkUpload, btn.dataset.spkKind);
        };
    },
    _speakerVoiceRow(s, kind) {
        const has = kind === 'sing' ? s.has_sing : s.has_speech;
        const label = kind === 'sing' ? '哼唱语音' : '说话语音';
        const file = s.name + (kind === 'sing' ? '-sing.wav' : '.wav');
        return `<div class="spk-voice-row">
            <span class="spk-voice-label">${this._t(label)}</span>
            <span class="spk-voice-state ${has ? 'ok' : 'miss'}">${has ? this._t('已录入') : this._t('未录入')}</span>
            <button type="button" class="btn btn-secondary btn-mini" data-spk-upload="${this._escAttr(s.name)}" data-spk-kind="${kind}">${has ? this._t('重新上传') : this._t('上传')}</button>
            <span class="spk-voice-file">${this._esc(file)}</span>
        </div>`;
    },
    _pickSpeakerWav(name, kind) {
        let inp = document.getElementById('spkVoiceFileInput');
        if (!inp) {
            inp = document.createElement('input');
            inp.type = 'file';
            inp.id = 'spkVoiceFileInput';
            inp.accept = '.wav,audio/wav';
            inp.style.display = 'none';
            document.body.appendChild(inp);
        }
        inp.onchange = async () => {
            const f = inp.files && inp.files[0];
            inp.value = '';
            if (!f) return;
            try {
                const r = await API.uploadSpeakerAudio(name, kind, f);
                if (r.status === 'ok') {
                    this.showToast(kind === 'sing' ? '哼唱语音已更新' : '说话语音已更新');
                    await this.loadSpeakers();
                } else {
                    this.showToast('上传失败: ' + (r.message || ''), true);
                }
            } catch (e) {
                this.showToast('上传失败: ' + e.message, true);
            }
        };
        inp.click();
    },
    bindSpeakerEvents(scope) {
        const root = this._scope(scope);
        const buildBtn = root.querySelector('#speakerBuildBtn');
        if (buildBtn && buildBtn.dataset.bound !== '1') {
            buildBtn.dataset.bound = '1';
            buildBtn.addEventListener('click', async () => {
                try {
                    await API.buildAllSpeakers();
                    this.showToast('开始生成声纹...');
                    this.pollBuildStatus();
                } catch (e) {
                    this.showToast('启动失败: ' + e.message, true);
                }
            });
        }

        const createBtn = root.querySelector('#speakerCreateBtn');
        if (createBtn && createBtn.dataset.bound !== '1') {
            createBtn.dataset.bound = '1';
            createBtn.addEventListener('click', () => {
                this.showCreateSpeakerForm();
            });
        }
    },
    showCreateSpeakerForm() {
        const list = document.getElementById('speakerList');
        if (!list) return;
        const formHtml = `
            <div class="char-card" id="createSpeakerForm">
                <div class="char-card-title">${this._t('新建声纹用户')}</div>
                <div class="form-group"><label>${this._t('昵称')}</label>
                    <input type="text" id="newSpeakerName" placeholder="${this._t('输入昵称')}"></div>
                <div class="form-group"><label>${this._t('编号')}</label>
                    <input type="text" id="newSpeakerId" placeholder="${this._t('填 6 位编号，例如 000001')}">
                    <div class="help-text">${this._t('wav 文件名就用这个编号，语音识别靠它认人；昵称只用来显示')}</div></div>
                <div class="form-group">
                    <label>${this._t('拖拽 wav 文件到下方区域')}</label>
                    <div class="drop-zone" id="dropZone">
                        <input type="file" id="wavFileInput" accept=".wav" style="display:none;">
                        <span id="dropZoneText">${this._t('点击或拖拽 wav 文件到此处')}</span>
                    </div>
                    <div class="help-text">${this._t('这里录入说话语音；哼唱语音在用户条目里单独上传（xxx-sing.wav）')}</div>
                </div>
                <div class="speaker-actions">
                    <button class="btn btn-primary" id="submitSpeakerBtn">${this._t('提交')}</button>
                    <button class="btn btn-secondary" id="cancelSpeakerBtn">${this._t('取消')}</button>
                </div>
            </div>`;
        list.insertAdjacentHTML('afterend', formHtml);

        const dropZone = document.getElementById('dropZone');
        const fileInput = document.getElementById('wavFileInput');
        const dropText = document.getElementById('dropZoneText');
        let selectedFile = null;

        dropZone.addEventListener('click', () => fileInput.click());
        fileInput.addEventListener('change', () => {
            selectedFile = fileInput.files[0];
            if (selectedFile) dropText.textContent = selectedFile.name;
        });
        dropZone.addEventListener('dragover', (e) => { e.preventDefault(); dropZone.classList.add('dragover'); });
        dropZone.addEventListener('dragleave', () => dropZone.classList.remove('dragover'));
        dropZone.addEventListener('drop', (e) => {
            e.preventDefault();
            dropZone.classList.remove('dragover');
            selectedFile = e.dataTransfer.files[0];
            if (selectedFile) dropText.textContent = selectedFile.name;
        });

        document.getElementById('cancelSpeakerBtn').addEventListener('click', () => {
            const form = document.getElementById('createSpeakerForm');
            if (form) form.remove();
        });

        document.getElementById('submitSpeakerBtn').addEventListener('click', async () => {
            const name = document.getElementById('newSpeakerName').value.trim();
            const uid = (document.getElementById('newSpeakerId').value || '').trim();
            if (!name) { this.showToast('请输入昵称', true); return; }
            if (!/^\d{6}$/.test(uid)) { this.showToast('编号要填 6 位数字，例如 000001（wav 文件名用它）', true); return; }
            if (!selectedFile) { this.showToast('请选择 wav 文件', true); return; }
            try {
                const result = await API.createSpeaker(name, selectedFile, uid, 'speech');
                if (result.status === 'ok') {
                    this.showToast('声纹用户已创建');
                    const form = document.getElementById('createSpeakerForm');
                    if (form) form.remove();
                    await this.loadSpeakers();
                } else {
                    this.showToast('创建失败: ' + (result.message || ''), true);
                }
            } catch (e) {
                this.showToast('创建失败: ' + e.message, true);
            }
        });
    },
    async pollBuildStatus() {
        const progressEl = document.getElementById('speakerBuildProgress');
        // 同一个面板重复触发时先清掉上一轮，避免多个 interval 叠加着打接口
        clearInterval(this._speakerPoll);
        this._speakerPoll = setInterval(async () => {
            // 面板已经被换掉/关掉 → 立刻停（原来关掉面板还会每 1.5s 打一次接口）
            if (!progressEl || !document.body.contains(progressEl)) {
                clearInterval(this._speakerPoll);
                this._speakerPoll = null;
                return;
            }
            try {
                const status = await API.getBuildStatus();
                progressEl.textContent = status.progress || '生成中...';
                // 后端 running=false 已经包含"完成 / 失败 / 未找到 wav"三种收尾，
                // 只看它，不再靠文案 includes() 猜（失败那条会导致永远不停）
                if (!status.running) {
                    clearInterval(this._speakerPoll);
                    this._speakerPoll = null;
                    this.showToast('声纹生成完成');
                    await this.loadSpeakers();
                }
            } catch (e) {
                clearInterval(this._speakerPoll);
                this._speakerPoll = null;
            }
        }, 1500);
    },

    // ============ TTS 面板（含参考音频 + 模型） ============,
});
