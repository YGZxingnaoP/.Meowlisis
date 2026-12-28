/**
 * 应用控制器 - tts 模块
 * 由 app.js 拆分而来，统一挂载到全局 App 对象
 */

Object.assign(App, {
    async openTtsPanel() {
        try {
            const [refAudio, ttsModel, sovitsModels] = await Promise.all([
                API.getRefAudio(),
                API.getTtsConfig(),
                API.getSovitsModels()
            ]);
            const html = Config.tts();
            Modal.show('TTS 设置', html, async () => {
                try {
                    const updates = Config.collectValues();
                    Config.applyUpdates(updates, this.config);
                    await API.saveConfig(this.config);
                    await API.saveRefAudio(Config.collectRefAudio());
                    await API.saveTtsConfig(Config.collectTtsModel());
                    this.showToast('TTS 配置已保存');
                } catch (e) {
                    this.showToast('保存失败: ' + e.message, true);
                }
            });

            const scope = (window.Modal && Modal.activeBody) ? Modal.activeBody() : document;
            const refPanel = scope.querySelector('#refAudioPanel');
            if (refPanel) {
                refPanel.innerHTML = Config.refAudioPanel(refAudio);
                Modal.initAutoGrow(refPanel);
            }
            const modelPanel = scope.querySelector('#ttsModelPanel');
            if (modelPanel) modelPanel.innerHTML = Config.ttsModelPanel(ttsModel, sovitsModels);
        } catch (e) {
            console.error('Error rendering tts panel:', e);
            this.showToast('面板渲染失败: ' + e.message, true);
        }
    },

    // ============ TTS 子球：模型配置 ============
    async openTtsModelPanel() {
        try {
            const [ttsModel, sovitsModels, refAudio] = await Promise.all([
                API.getTtsConfig(),
                API.getSovitsModels(),
                API.getRefAudio()
            ]);
            const html = Config.tts_model_panel(ttsModel, sovitsModels);
            Modal.show('TTS 模型配置', html, async () => {
                try {
                    const updates = Config.collectValues();
                    Config.applyUpdates(updates, this.config);
                    await API.saveConfig(this.config);
                    await API.saveRefAudio(Config.collectRefAudio());
                    await API.saveTtsConfig(Config.collectTtsModel());
                    this.showToast('模型配置已保存');
                } catch (e) {
                    this.showToast('保存失败: ' + e.message, true);
                }
            });

            const scope = (window.Modal && Modal.activeBody) ? Modal.activeBody() : document;
            const refPanel = scope.querySelector('#refAudioPanel');
            if (refPanel) {
                refPanel.innerHTML = Config.refAudioPanel(refAudio);
                Modal.initAutoGrow(refPanel);
            }
        } catch (e) {
            console.error('Error rendering tts model panel:', e);
            this.showToast('面板渲染失败: ' + e.message, true);
        }
    },
});
