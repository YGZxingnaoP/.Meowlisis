# 第一次把模型开源到 HuggingFace（Windows 逐步版）

目标：把本插件的两个模型传到 HuggingFace，**不误传游戏资产/存档/日志/API Key**。

- `Meowlisis/stardew-wt-v3.1-lora`：WT v3.1 的 LoRA adapter（133 MB）+ GGUF LoRA（133 MB）
- `Meowlisis/stardew-md-v3`：MD v3 的 ONNX（0.38 MB）+ split / acceptance

> 仓库名里的 `Meowlisis` 可以换成你的 HuggingFace 用户名或组织名；下文所有命令同步替换。

## 0. 先准备

1. 注册 <https://huggingface.co> 并验证邮箱。
2. 打开 <https://huggingface.co/settings/tokens> → **New token** → 名称随意、权限选 **Write** → 复制 token（只显示一次）。
3. 在网页上建两个 **Model** 仓库（New → Model）：
   - `stardew-wt-v3.1-lora`
   - `stardew-md-v3`
   先建空仓库即可，后面上传文件。
4. 本机装上传工具（用工作区自带 Python，不要用系统 Python）：

```powershell
cd D:\.Meowlisis
runtime\311\python.exe -m pip install -U huggingface_hub
```

网络直连 HuggingFace 不稳定时，先设镜像（可选）：

```powershell
$env:HF_ENDPOINT = "https://hf-mirror.com"
```

## 1. 登录（第一次只需要一次）

```powershell
runtime\311\python.exe -c "from huggingface_hub import login; login()"
```

粘贴刚才的 token，回车。看到 `Login successful` 即可。token 会保存在本机 `~/.cache/huggingface/token`，不要把这个文件提交到 git。

## 2. 整理要上传的文件（只挑允许公开的）

**WT 仓库**：在临时目录建一个 staging 文件夹，只复制下面这些：

```powershell
$wt = Join-Path $env:TEMP 'hf_wt_v31'
New-Item -ItemType Directory -Force $wt | Out-Null

$src = 'D:\.Meowlisis\plugins\stardew_embodiment\checkpoints\wt_v31_lora_cloud\model'
Copy-Item "$src\wt_v31_sft_final\adapter_model.safetensors" $wt
Copy-Item "$src\wt_v31_sft_final\adapter_config.json" $wt
Copy-Item "$src\wt_v31_sft_final\tokenizer.json" $wt
Copy-Item "$src\wt_v31_sft_final\tokenizer_config.json" $wt
Copy-Item "$src\wt_v31_sft_final\vocab.json" $wt
Copy-Item "$src\wt_v31_sft_final\merges.txt" $wt
Copy-Item "$src\wt_v31_sft_final\special_tokens_map.json" $wt
Copy-Item "$src\wt_v31_sft_final\added_tokens.json" $wt
Copy-Item "$src\wt_v31_sft_final\chat_template.jinja" $wt
Copy-Item "$src\wt31-lora.gguf" $wt
```

**MD 仓库**：

```powershell
$md = Join-Path $env:TEMP 'hf_md_v3'
New-Item -ItemType Directory -Force $md | Out-Null
$src2 = 'D:\.Meowlisis\plugins\stardew_embodiment\checkpoints\movedecision_v3'
Copy-Item "$src2\movedecision_2d.onnx" $md
Copy-Item "$src2\split.json" $md
Copy-Item "$src2\local_acceptance.json" $md
```

**不要复制**：

- `checkpoints\Qwen3-1.7B-GGUF\`（1.75 GB 基座，让用户从 Qwen 官方仓库下载）
- `datasets\real_world\`、`maps\`、XNB 解包、存档、日志、`config.yml`、token
- 训练集原文件（含游戏内文本/资产）；只发布 `manifest.json` + 生成脚本

## 3. 写模型卡片 `README.md`

HuggingFace 仓库根目录的 `README.md` 就是模型卡片；YAML 头必须放在第一段。

WT 的 `$wt\README.md`：

````markdown
---
license: apache-2.0
base_model: Qwen/Qwen3-1.7B
library_name: peft
pipeline_tag: text-generation
language:
  - zh
  - en
tags:
  - stardew-valley
  - world-model
  - lora
  - gguf
  - game-agent
---

# Stardew WT v3.1（Qwen3-1.7B + LoRA）

星露谷数字人的本地语义接地模型：输入一条宏观计划 + 玩家状态 + 真实世界索引，
输出严格 JSON（四态接地 / 目的地 / 到达原语）。

## 训练
- 基座：Qwen/Qwen3-1.7B（Apache-2.0）
- LoRA：r=32 / alpha=64 / 7 个 target module，34,865,152 可训练参数（1.99%）
- 纯 SFT（KL_ALPHA=0），续训 2 epoch
- 数据：36,220 条合成意图（train 25,358 / val 5,438 / test 5,424）
- 门禁：JSON 100%、validate_output 99.5%、location_hint 98.46%、原语最小 F1 1.0

## 用法
本地用 `llama-server` 加载基座 GGUF 和本仓库的 `wt31-lora.gguf`：

```bash
llama-server -m Qwen3-1.7B-Q8_0.gguf \
  --lora wt31-lora.gguf \
  --host 127.0.0.1 --port 8089 -ngl 99 -c 4096 --parallel 1 \
  --reasoning-budget 0 --alias world-translator-v3
```

插件开始游玩时会自动拉起同一条命令；需要换后端时配置 `model.wt_launch_command`。

## 许可证
适配器基于 Qwen3-1.7B（Apache-2.0）；使用时请同时遵守基座模型许可证。
````

MD 的 `$md\README.md`：

```markdown
---
license: mit
library_name: onnx
tags:
  - stardew-valley
  - navigation
  - onnx
---

# Stardew MoveDecision v3

星露谷数字人的本地运动模型：21×21 网格 × 11 通道 + 8 flags，输出单步移动动作。

- 训练：BC + DAgger（7 类场景 × 400 episode）
- 产物：movedecision_2d.onnx（约 0.38 MB）+ split.json + local_acceptance.json
- 验收：21–50 格纯模型自主率 ≥85%、违规破障 0、误踩非目标 Warp 0
- 用法：插件配置 `model.md_onnx_path` 指向本 ONNX。

MIT License。
```

许可证文件：WT 仓库放一份 `LICENSE`（Apache-2.0 全文）+ `NOTICE`（写明基座 Qwen/Qwen3-1.7B）；
MD 仓库放 MIT 全文。第一次可以直接从
<https://www.apache.org/licenses/LICENSE-2.0.txt> 和 <https://opensource.org/license/mit> 复制。

## 4. 上传

用 Python API（比记 CLI 参数稳）：

```powershell
$env:HF_ENDPOINT = "https://hf-mirror.com"   # 直连没问题就不用设

runtime\311\python.exe -c "from huggingface_hub import upload_folder; upload_folder(repo_id='Meowlisis/stardew-wt-v3.1-lora', folder_path=r'C:\Users\你的用户名\AppData\Local\Temp\hf_wt_v31', repo_type='model')"
```

路径用第 2 步 `$wt` 的实际路径（`echo $wt` 可以看到）。MD 同理：

```powershell
runtime\311\python.exe -c "from huggingface_hub import upload_folder; upload_folder(repo_id='Meowlisis/stardew-md-v3', folder_path=r'C:\Users\你的用户名\AppData\Local\Temp\hf_md_v3', repo_type='model')"
```

如果已经装了 `huggingface-cli`，等价命令是：

```powershell
huggingface-cli upload Meowlisis/stardew-wt-v3.1-lora "C:\...\hf_wt_v31" . --repo-type model
```

大文件会自动走 LFS，第一次上传 133 MB 需要几分钟；不要中断。

## 5. 验证（别只看网页“成功”）

```powershell
runtime\311\python.exe -c "from huggingface_hub import list_repo_files; print('\n'.join(list_repo_files('Meowlisis/stardew-wt-v3.1-lora', repo_type='model')))"
```

确认至少有：`adapter_model.safetensors`、`adapter_config.json`、`tokenizer.json`、`wt31-lora.gguf`、`README.md`。

再下载回来比对一次：

```powershell
$dl = Join-Path $env:TEMP 'hf_wt_check'
runtime\311\python.exe -c "from huggingface_hub import snapshot_download; snapshot_download(repo_id='Meowlisis/stardew-wt-v3.1-lora', local_dir=r'$dl', repo_type='model')"
Get-FileHash "$dl\adapter_model.safetensors" -Algorithm SHA256
```

和本地 `checkpoints\...\adapter_model.safetensors` 的 SHA256 对比，一致即可。

## 6. 打 tag、写回 GitHub

- 在 HuggingFace 网页仓库 → **Files and versions** → 提交历史右侧可以创建 tag（例如 `v3.1.0`）；
  或命令行 `huggingface-cli repo tag Meowlisis/stardew-wt-v3.1-lora v3.1.0`（不同版本命令名可能不同，网页操作最稳）。
- 把两个 HF 链接写进 GitHub 的 [README](../README.md)「模型权重与开源」一节和 [docs/TRAINING.md](TRAINING.md)。
- 建议加 badge：
  ```markdown
  [![WT v3.1](https://img.shields.io/badge/%F0%9F%A4%97-WT%20v3.1-yellow)](https://huggingface.co/Meowlisis/stardew-wt-v3.1-lora)
  [![MD v3](https://img.shields.io/badge/%F0%9F%A4%97-MD%20v3-yellow)](https://huggingface.co/Meowlisis/stardew-md-v3)
  ```

## 7. 常见错误

| 现象 | 原因 / 解决 |
|---|---|
| `401 Unauthorized` | token 没登录或权限不是 Write；重新 `login()` |
| `403 Forbidden` | 仓库名写错/不属于你；先在网页建仓库 |
| 上传卡住/超时 | 设 `HF_ENDPOINT=https://hf-mirror.com`，或换网络重试 |
| 网页上文件是 0 字节 | 上传中断；删掉仓库里的坏文件重传 |
| `Repository Not Found` | 仓库类型不对；`repo_type='model'` |
| 误传了 `config.yml`/日志 | 立即在网页删除该文件，并更换泄露过的 API Key |

## 8. 发布前检查清单

- [ ] token 只在本机，没有写进任何文件
- [ ] 没有上传基座 GGUF、游戏地图/XNB、存档、日志、`config.yml`
- [ ] WT 仓库有 Apache-2.0 LICENSE + NOTICE；MD 仓库有 MIT LICENSE
- [ ] 模型卡片有基座、数据来源、门禁数字、已知 0.5% 残留错误、用法
- [ ] 下载回来 SHA256 与本地一致
- [ ] GitHub README 已加 HF 链接与版本 tag
