/**
 * 应用控制器 - llm 模块
 * 由 app.js 拆分而来，统一挂载到全局 App 对象
 */

Object.assign(App, {
    async openActiveConfigPanel() {
        const html = Config.llm_active();
        Modal.show('主动回复配置', html, async () => {
            try {
                const updates = Config.collectValues();
                Config.applyUpdates(updates, this.config);
                await API.saveConfig(this.config);
                this.showToast('主动回复配置已保存');
            } catch (e) {
                this.showToast('保存失败: ' + e.message, true);
            }
        });
        const scope = (window.Modal && Modal.activeBody) ? Modal.activeBody() : document;
        this.bindTabs();
        this.bindSplitFlagEditor(scope);
        this.bindWordTagEditor(scope);
        this.bindDictEditors(scope);
        this.bindSessdataVerify(scope);
        this.bindBiliLogin(scope);
    },

    // ============ 主动回复子球：浏览 ============,
    async openActiveBrowsePanel() {
        let cache = [];
        let collected = [];
        try {
            [cache, collected] = await Promise.all([
                API.getWebBrowseCache(),
                API.getWebBrowseCollected()
            ]);
        } catch (e) {
            console.warn('加载浏览数据失败:', e);
        }
        const html = Config.webBrowsePanel({}, cache, collected);
        Modal.show('B站内容浏览', html, async () => {
            try {
                const updates = Config.collectValues();
                Config.applyUpdates(updates, this.config);
                await API.saveConfig(this.config);
                this.showToast('B站浏览配置已保存');
            } catch (e) {
                this.showToast('保存失败: ' + e.message, true);
            }
        });
        const scope = (window.Modal && Modal.activeBody) ? Modal.activeBody() : document;
        this.bindBiliLogin(scope);
        this.bindWebBrowseRefresh(scope);
    },
    bindWebBrowseRefresh(scope) {
        const root = this._scope(scope);
        const btn = root.querySelector('.webbrowse-refresh-btn');
        if (!btn || btn.dataset.bound === '1') return;
        btn.dataset.bound = '1';
        btn.addEventListener('click', async () => {
            btn.disabled = true;
            try {
                const [cache, collected] = await Promise.all([
                    API.getWebBrowseCache(),
                    API.getWebBrowseCollected()
                ]);
                const cacheEl = root.querySelector('#webBrowseCacheList');
                const collectedEl = root.querySelector('#webBrowseCollectedList');
                if (cacheEl) cacheEl.innerHTML = Config._videoList(cache, false);
                if (collectedEl) collectedEl.innerHTML = Config._videoList(collected, true);
                this.showToast('列表已刷新');
            } catch (e) {
                this.showToast('刷新失败: ' + e.message, true);
            } finally {
                btn.disabled = false;
            }
        });
    },

    // ============ Toolbox 子视图 ============,
    bindSessdataVerify(scope) {
        const root = this._scope(scope);
        const btn = root.querySelector('.sessdata-verify-btn');
        if (!btn || btn.dataset.bound === '1') return;
        btn.dataset.bound = '1';
        btn.addEventListener('click', async () => {
            const input = root.querySelector('input[data-path="danmaku.blivedm.sessdata"]');
            const resultEl = root.querySelector('.sessdata-verify-result');
            const sessdata = (input && input.value || '').trim();
            if (!sessdata) {
                if (resultEl) resultEl.textContent = '请先输入 SESSDATA';
                return;
            }
            if (resultEl) resultEl.textContent = '验证中...';
            try {
                const r = await API.verifySessdata(sessdata);
                if (resultEl) resultEl.textContent = (r.ok ? '✓ ' : '✗ ') + (r.message || '');
            } catch (err) {
                if (resultEl) resultEl.textContent = '验证失败: ' + err.message;
            }
        });
    },
    bindBiliLogin(scope) {
        const root = this._scope(scope);
        root.querySelectorAll('.bili-login-btn').forEach(btn => {
            if (btn.dataset.bound === '1') return;
            btn.dataset.bound = '1';
            const target = btn.dataset.target || 'danmaku';
            btn.addEventListener('click', () => this.openBiliLogin(target));
        });
    },
    openBiliLogin(target) {
        target = target || 'danmaku';
        // 独立的扫码登录弹窗（不复用配置 Modal，避免「保存」语义冲突）
        const overlay = document.createElement('div');
        overlay.className = 'bili-login-overlay';
        overlay.innerHTML = `
            <div class="bili-login-box">
                <div class="bili-login-header">
                    <span>${this._t('B站扫码登录')}</span>
                    <button type="button" class="bili-login-close">&times;</button>
                </div>
                <div class="bili-login-body">
                    <div class="bili-login-qr-wrap">
                        <img class="bili-login-qr" alt="登录二维码" src="">
                    </div>
                    <div class="bili-login-status">${this._t('正在生成二维码...')}</div>
                </div>
            </div>
        `;
        document.body.appendChild(overlay);

        const img = overlay.querySelector('.bili-login-qr');
        const statusEl = overlay.querySelector('.bili-login-status');
        const closeBtn = overlay.querySelector('.bili-login-close');
        let timer = null;

        const close = () => {
            if (timer) clearInterval(timer);
            overlay.remove();
        };
        closeBtn.addEventListener('click', close);
        overlay.addEventListener('click', (e) => { if (e.target === overlay) close(); });

        const fillBack = (sessdata, biliJct, mid) => {
            // 回填到对应配置面板的输入框 + 内存 config 对象
            const pathOf = (target === 'web_browse')
                ? ['llm_active.web_browse.sessdata', 'llm_active.web_browse.bili_jct']
                : (target === 'identity')
                    ? ['identity.sessdata', 'identity.bili_jct']
                    : ['danmaku.blivedm.sessdata', 'danmaku.blivedm.bili_jct'];
            const sPath = pathOf[0];
            const jPath = pathOf[1];
            const sInput = document.querySelector(`input[data-path="${sPath}"]`);
            const jInput = document.querySelector(`input[data-path="${jPath}"]`);
            if (sInput) sInput.value = sessdata || '';
            if (jInput) jInput.value = biliJct || '';
            if (mid) {
                const mInput = document.querySelector('input[data-path="llm_active.web_browse.mid"]');
                if (mInput) mInput.value = mid;
            }
            if (this.config) {
                if (target === 'web_browse') {
                    this.config.llm_active = this.config.llm_active || {};
                    this.config.llm_active.web_browse = this.config.llm_active.web_browse || {};
                    this.config.llm_active.web_browse.sessdata = sessdata || '';
                    this.config.llm_active.web_browse.bili_jct = biliJct || '';
                    if (mid) this.config.llm_active.web_browse.mid = mid;
                } else if (target === 'identity') {
                    this.config.identity = this.config.identity || {};
                    this.config.identity.sessdata = sessdata || '';
                    this.config.identity.bili_jct = biliJct || '';
                } else {
                    this.config.danmaku = this.config.danmaku || {};
                    this.config.danmaku.blivedm = this.config.danmaku.blivedm || {};
                    this.config.danmaku.blivedm.sessdata = sessdata || '';
                    this.config.danmaku.blivedm.bili_jct = biliJct || '';
                }
            }
        };

        const poll = async (qrcodeKey) => {
            try {
                const r = await API.checkBiliLogin(qrcodeKey, target);
                if (r && r.status === 'success') {
                    statusEl.textContent = '✓ ' + (r.message || '登录成功');
                    statusEl.classList.add('success');
                    fillBack(r.sessdata, r.bili_jct, r.mid);
                    clearInterval(timer);
                    setTimeout(close, 1200);
                    return true;
                }
                if (r && (r.status === 'expired' || (r.ok === false && r.status === 'error'))) {
                    statusEl.textContent = '✗ ' + (r.message || '登录失败');
                    statusEl.classList.add('error');
                    clearInterval(timer);
                    return true;
                }
                statusEl.textContent = (r && r.message) ? r.message : '等待扫码...';
            } catch (err) {
                statusEl.textContent = '轮询失败: ' + err.message;
                clearInterval(timer);
            }
            return false;
        };

        API.startBiliLogin(target).then(r => {
            if (!r || !r.ok) {
                statusEl.textContent = '✗ ' + (r.message || '生成二维码失败');
                statusEl.classList.add('error');
                return;
            }
            img.src = r.qrcode;
            statusEl.textContent = '请用手机 B站 App 扫码，并确认登录';
            timer = setInterval(() => poll(r.qrcode_key), 2000);
        }).catch(err => {
            statusEl.textContent = '生成二维码失败: ' + err.message;
            statusEl.classList.add('error');
        });
    },

    async openLlmPromptPanel() {
        try {
            const frontData = await API.getFrontPrompt() || {};
            const html = Config.llm_prompt(frontData);
            Modal.show('LLM 提示词设置', html, async () => {
                try {
                    const scope = (window.Modal && Modal.activeBody) ? Modal.activeBody() : document;
                    const front = {
                        prompt: scope.querySelector('#frontPromptInput')?.value || '',
                        prompt_active: scope.querySelector('#activeFrontPromptInput')?.value || '',
                        prompt_napcat: scope.querySelector('#napcatFrontPromptInput')?.value || '',
                        post_prompt: scope.querySelector('#postPromptInput')?.value || ''
                    };
                    await API.saveFrontPrompt(front);
                    this.showToast('提示词已保存');
                } catch (e) {
                    this.showToast('保存失败: ' + e.message, true);
                }
            });
        } catch (e) {
            console.error('Error rendering llm prompt panel:', e);
            this.showToast('面板渲染失败: ' + e.message, true);
        }
    },
    async openRulesBreakPanel() {
        try {
            const armorData = await API.getArmorPrompt() || {};
            const html = Config.catbrain_rulesbreak(armorData);
            Modal.show('原则词配置', html, async () => {
                try {
                    const scope = (window.Modal && Modal.activeBody) ? Modal.activeBody() : document;
                    const armor = {
                        prompt: scope.querySelector('#armorPromptInput')?.value || '',
                        prompt_napcat: scope.querySelector('#armorNapcatPromptInput')?.value || '',
                        nsfw_personality: scope.querySelector('#armorNsfwInput')?.value || '',
                        nsfw_hobby: scope.querySelector('#armorNsfwHobbyInput')?.value || '',
                        nsfw_favorite: scope.querySelector('#armorNsfwFavoriteInput')?.value || '',
                        nsfw_word_norm: scope.querySelector('#armorNsfwWordNormInput')?.value || ''
                    };
                    await API.saveArmorPrompt(armor);
                    const updates = Config.collectValues(scope);
                    Config.applyUpdates(updates, this.config);
                    await API.saveConfig(this.config);
                    this.showToast('原则词配置已保存');
                } catch (e) {
                    this.showToast('保存失败: ' + e.message, true);
                }
            });
        } catch (e) {
            console.error('Error rendering rulesbreak panel:', e);
            this.showToast('面板渲染失败: ' + e.message, true);
        }
    },
    async openLlmAlgorithmPanel() {
        try {
            const html = Config.llm_algorithm();
            Modal.show('LLM 算法设置', html, async () => {
                try {
                    const updates = Config.collectValues();
                    Config.applyUpdates(updates, this.config);
                    await API.saveConfig(this.config);
                    this.showToast('算法配置已保存');
                } catch (e) {
                    this.showToast('保存失败: ' + e.message, true);
                }
            });
        } catch (e) {
            console.error('Error rendering llm algorithm panel:', e);
            this.showToast('面板渲染失败: ' + e.message, true);
        }
    },

    // ============ 角色卡面板 ============
    async openCharacterPanel(overrideFile) {
        try {
            const cardFile = overrideFile || Config._val('character_card.card_file', 'prompt');
            const [files, data] = await Promise.all([
                API.getCharacterCards(),
                API.getCharacterCard(cardFile)
            ]);

            const html = Config.characterCardConfig(files) + Config.characterCardData(data);
            Modal.show('角色卡配置', html, async () => {
                try {
                    const scope = (window.Modal && Modal.activeBody) ? Modal.activeBody() : document;
                    const charData = Config.collectCharacterCard(scope);
                    const selEl = scope.querySelector('#cardFileSelect');
                    const newCardFile = (selEl && selEl.value) || cardFile;
                    await API.saveCharacterCard(newCardFile, charData);

                    const updates = Config.collectValues(scope);
                    Config.applyUpdates(updates, this.config);
                    if (charData.characters && charData.characters[0] && charData.characters[0].name) {
                        this.config.character_card = this.config.character_card || {};
                        this.config.character_card.select = charData.characters[0].name;
                    }
                    await API.saveConfig(this.config);
                    this._charDirty = false;
                    this.showToast('角色卡已保存');
                } catch (e) {
                    this.showToast('角色卡保存失败: ' + e.message, true);
                }
            });

            const scope = (window.Modal && Modal.activeBody) ? Modal.activeBody() : document;
            const selEl = scope.querySelector('#cardFileSelect');
            if (selEl && overrideFile) selEl.value = overrideFile;
            this._charDirty = false;
            this.bindCharacterEvents(scope, cardFile);
        } catch (e) {
            console.error('Error loading character card:', e);
            this.showToast('加载角色卡失败: ' + e.message, true);
        }
    },
    bindCharacterEvents(scope, curFile) {
        const root = this._scope(scope);
        root.addEventListener('input', (e) => {
            if (e.target && e.target.id !== 'cardFileSelect') this._charDirty = true;
        });
        const addSetting = root.querySelector('#addSettingBtn');
        if (addSetting) {
            addSetting.addEventListener('click', () => {
                const list = root.querySelector('#settingList');
                const idx = list.querySelectorAll('.dict-row').length;
                list.insertAdjacentHTML('beforeend', Config._settingRow(idx, 'setting' + (idx + 1), ''));
                this._charDirty = true;
            });
        }
        const addPersonality = root.querySelector('#addPersonalityBtn');
        if (addPersonality) {
            addPersonality.addEventListener('click', () => {
                const list = root.querySelector('#personalityList');
                const idx = list.querySelectorAll('.dict-row').length;
                list.insertAdjacentHTML('beforeend', Config._personalityRow(idx, '', ''));
                this._charDirty = true;
            });
        }
        const newCard = root.querySelector('#newCardBtn');
        if (newCard) {
            newCard.addEventListener('click', async () => {
                const name = prompt('请输入新角色卡文件名（不含 .json）：');
                if (!name) return;
                try {
                    const empty = { characters: [{ name: '', nickname: '', personality: {}, setting: {}, appearance: '', birthday: '', id_card: '', qq: '', phone: '', mbti: '', favorite: '', hobbies: '', dislikes: '', relationships: '' }] };
                    await API.saveCharacterCard(name, empty);
                    this.showToast('角色卡已创建');
                    await this.openCharacterPanel(name);
                } catch (e) {
                    this.showToast('创建失败: ' + e.message, true);
                }
            });
        }
        const cardSelect = root.querySelector('#cardFileSelect');
        if (cardSelect) {
            cardSelect.addEventListener('change', async () => {
                if (this._charDirty && !confirm(this._t('当前角色卡有未保存修改，切换会丢弃这些修改，继续吗？'))) {
                    cardSelect.value = curFile;
                    return;
                }
                await this.openCharacterPanel(cardSelect.value);
            });
        }
    },

    // ============ 音频采集面板 ============,
});
