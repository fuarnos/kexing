# 本地小模型：QLoRA 风格微调

用**本人自己的**微信聊天记录，给 Qwen3-4B-Instruct-2507 做 4-bit QLoRA，学「可幸」怎么说话。

这个目录**只有脚本**：没有聊天原文、清洗后的数据、adapter 或模型权重。数据全部留在本机，不要提交到仓库。

```
WeFlow 导出（ChatLab JSONL）
   → clean.py       清洗 + 配对      → clean_train.jsonl / clean_val.jsonl
   → filter_len.py  按 token 长度筛    → train_fit.jsonl / val_fit.jsonl
   → train_lora.py  4-bit QLoRA        → runs/lora_v1/（adapter）
   → 合并、量化、本地推理（尚未包含在本目录）
```

## 0. 需要准备

- Python 3.12，一块 ≥16GB 显存的 NVIDIA 卡（本机测试：RTX 3080 Laptop 16GB，驱动 555.97）
- 用 [WeFlow](https://github.com/WeFlow) 之类的工具导出的 ChatLab JSONL：每个会话一个 `.jsonl`，里面有 `_type` 为 `header` / `member` / `message` 的行
- 基座模型下到 `finetune/models/Qwen3-4B-Instruct-2507/`（Hugging Face 的 `Qwen/Qwen3-4B-Instruct-2507`）
- 依赖装在 venv 里：

```bash
pip install torch==2.6.0 --index-url https://download.pytorch.org/whl/cu124
pip install -r requirements.txt
```

`requirements.txt` 是 2026-12 实测过的版本（transformers 5.27 / trl 1.20 / peft 0.22 / bitsandbytes 0.51）。

## 1. clean.py：清洗 + 配对

```bash
python clean.py --base "D:\weflow-export" --out .
```

`--base` 默认 `~/Documents/weflow-export`，也可用环境变量 `WEFLOW_EXPORT`。
本人身份自动识别：**在最多不同会话里发过言的那个 sender** 就是本人；要指定可以传 `--self-id`（一个或多个 id）。

规则（都可改）：

- **只学本人说的话**：`type 0` 文本、`type 25` 引用回复的正文（`\n引用：…` 之前那部分）、`type 5` 动画表情。别人的话只当上下文
- 图片 / 语音 / 视频 / 文件 / 链接 / 位置 / 红包 / 转账 / 拍一拍 / 通话 / 小程序 / 聊天记录 / 名片 → 只在上下文里变成 `[图片]` 这类占位符，不当学习目标
- 本人消息超过 200 字、带 URL、或像系统提示的不当目标（长文多来自复制粘贴或 AI 文案，会把文风带偏）
- type 80 / 99 的系统消息（撤回提示、入群提示等）不进对话流
- 30 分钟没消息就切一个新会话段；同一侧连续发的消息并成一个 turn，多条气泡用换行连接
- 每条样本 = `system` + 本段上下文（最多 20 个 turn / 1600 字符）+ 本轮 assistant 回复；段首没有上下文的不成样本
- 完全相同的回复最多保留 150 次（固定种子随机抽），防止「？」「好的」这类高频句把模型训成复读机
- 手机号、邮箱、18 位身份证号替换成占位符 `[手机号]` / `[邮箱]` / `[证件号]`
- 按时间切最后 3% 做验证集

产出（都在 `--out` 目录）：

| 文件 | 内容 |
|---|---|
| `clean_train.jsonl` / `clean_val.jsonl` | 对话样本 `{"messages": [...], "ts", "chat", "chat_type", "reply"}`，含原文，**不要提交** |
| `clean_report.md` | 数量、丢弃原因、高频回复等统计 |
| `clean_preview.txt` | 几条抽样，**含原文**，不要提交 |

本机一次实跑（只报数量）：434 个会话、332,733 条消息，其中本人 143,743 条；清洗配对后 60,539 条样本（train 58,723 / val 1,816）。被过滤掉的本人消息：URL 324、超 200 字 224、系统类 167。

## 2. filter_len.py：按 token 长度筛

```bash
python filter_len.py --model models/Qwen3-4B-Instruct-2507 --max-len 1024
```

用 Qwen 的 tokenizer 算整条样本的长度，**超过 1024 token 的直接丢掉**，不做右截断（右截断会把要学的回复截掉）。

实跑：train 留 58,462（丢 261 条），val 1,816 条全留；中位 257 token，P90 422，P99 797。

产出 `train_fit.jsonl` / `val_fit.jsonl`（只有 `messages` 列）和 `token_len_report.json`。

## 3. train_lora.py：QLoRA

```bash
# 先冒烟：200 条训练样本、2 条 val、4 步
python train_lora.py --out runs/smoke --limit-train 200 --limit-val 32 \
  --max-steps 4 --bs 1 --grad-accum 2 --eval-steps 4 --save-steps 4

# 正式（建议的显存/速度折中）
python train_lora.py --out runs/lora_v1 --bs 4 --grad-accum 4
```

默认配置：

- 4-bit NF4 双重量化，计算 dtype bf16，`attn_implementation="sdpa"`，`device_map={"": 0}`
- LoRA `r=16`、`alpha=32`、`dropout=0.05`，挂在 `q_proj k_proj v_proj o_proj gate_proj up_proj down_proj`
- 1 epoch，lr `1e-4`，cosine，warmup 3%，`adamw_torch`，grad clip 1.0
- `max_length=1024`，`assistant_only_loss=True`（只在 assistant 的 token 上算 loss），不打包
- bf16，gradient checkpointing（`--no-grad-ckpt` 可关，换速度少显存）
- 默认 `--bs 1 --grad-accum 16`；实测 `--bs 4 --grad-accum 4` 更快

实测（RTX 3080 Laptop 16GB）：4-bit 加载后显存约 2.7GB；`--bs 4` 约 2.4 秒完成 4 条样本的一个 step（~0.6 秒/条），全量 5.8 万条一轮粗估约 10 小时。冒烟跑通的 adapter 在 `runs/smoke/`。**正式全量一轮还没跑过**，训练时间和最终效果以实际为准。

产出：`--out` 下的 `adapter_config.json`、`adapter_model.safetensors`、`log_history.json`，每 `--save-steps` 存一个 checkpoint（默认保留 3 个）。

### Windows 上踩过的坑

- transformers 5.x 会自动拉 hub kernel（liger 等），缺 triton 会报错；脚本开头已设 `USE_HUB_KERNELS=NO`
- `datasets` 缓存默认在 `%USERPROFILE%\.cache\huggingface`，若遇到权限或长路径报错，把 `HF_HOME`、`HF_DATASETS_CACHE` 指到一个短的可写目录再跑
- pip 在这台机器上会卡（换了 uv 才装上依赖）；装包慢可以用 `uv pip install`

## 4. 看进度：progress_server.py

训练跑起来后，另开一个终端（或双击 `看训练进度.cmd`）：

```bash
python progress_server.py            # 自动找最近写过进度的 run
python progress_server.py --run runs/lora_v1 --port 8765
```

浏览器会打开 `http://127.0.0.1:8765/`，每 2 秒抓一次 `/api/progress`。显示状态（还没开始 / 训练中 / 训练完成 / 已停止 / 超过 5 分钟没更新）、step / 总步数、进度条、最新 loss、滑动平均、学习率、epoch、速度、已用时间、预计剩余，以及 loss 曲线（含 eval_loss 点和最近记录表）。

数据来自 `train_lora.py` 里的 `ProgressCallback`：每写一次训练日志就往 `<run>/progress.jsonl` 追加一行，`<run>/progress_meta.json` 里是总步数、batch 等配置。不依赖额外包（只用标准库），页面也只在 `127.0.0.1` 上。

## 5. 本地聊天窗口：chat_app.py（桌面版）/ chat_ui.py（浏览器版）

训练完（或只跑到某个 checkpoint）之后，双击 `打开聊天窗口.cmd`，或者：

```bash
python chat_app.py         # 独立 Tkinter 窗口，不需要浏览器
```

左边的「模型」列表是自动发现的：

- `models/Qwen3-4B-Instruct-2507` → 基座（未微调）
- `runs/` 下每个带 `adapter_config.json` 的目录 → 一个 QLoRA adapter，包括 `checkpoint-*`；`progress.jsonl` 里有对应 step 的 eval_loss 的话会标在卡片上，最低的那个标「推荐」
- `models/` 下其它完整的模型目录也会列出来

点一下卡片就切换：卸掉旧的，把新的按 4-bit 装进显存，通常 7–20 秒。对话支持多轮、清空、设置里改系统提示词（默认是训练时那句）和温度 / top_p / 最多 token；每个模型各自留一份对话（在内存里，关掉就没了）。全程只读本机文件，不联网。

浏览器版：`python chat_ui.py`，默认 `http://127.0.0.1:8766/`，功能相同，只监听本机。不想开浏览器就用 `chat_app.py`。

## 6. 合并与命令行聊天

```bash
python merge_lora.py --adapter runs/lora_v1 --out models/kexing-v1-merged
python chat_local.py --model models/kexing-v1-merged
python chat_local.py --adapter runs/lora_v1 --once "在吗"
```

- `merge_lora.py`：把 LoRA `merge_and_unload()` 回基座，存成独立的 bf16 模型（约 8GB）。
- `chat_local.py`：命令行版，交互或 `--once`。

## 之后

- 转 GGUF（Q4/Q8）给 Ollama 或 llama.cpp 本地跑——这一部分还没写进仓库
- 这是**风格**微调：学的是怎么接话，不保证记得具体经历；要记事实最好另做原文检索
- 不接微信自动回复别人
