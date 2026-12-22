# Manju Studio · 漫剧工坊

从一句创意到可发布竖屏漫剧的全自动流水线。文本由可配置的 OpenAI 兼容模型生成，图像与视频由本地工作台或云端媒体服务生成，最后用 ffmpeg 按分镜顺序合并。

```
创意/需求
  → 剧本 + 分集 + 角色/道具/场景设定 + 分镜 + 提示词   (LLM)
  → 角色图 / 道具图 / 场景图                          (图像模型)
  → 每镜分镜图（带角色/场景/道具参考图，最多 10 张）     (图像模型)
  → 每镜 4–15 秒视频（分镜图作首帧，可带最多 10 张参考图）(视频模型)
  → 按集/镜顺序合并成 final.mp4 与 final_epN.mp4       (ffmpeg)
```

## 模型接入（文本模型）

项目拆成两块：

- **文本模型**（写剧本/分镜）走 OpenAI 兼容 HTTP 接口，不在本机跑。本机是 x64 + 20G 显存，只够跑图片/视频模型；128 GB 共享内存、能同时跑 Qwen4 和视频模型的是 **xpark（ARM64）**，两边通过 HTTP API 调用，架构不同不影响使用。
- **图片/视频模型**由本机 Tela 服务提供。直连方式：`media.tela_http = true`，`tela_base_url = http://127.0.0.1:8767`，`tela_api_key` 填 Tela 的密钥；默认 20 步、不挂 LoRA。

### 方式一：xpark 上的 Qwen4（默认）

- Base URL：`http://192.168.20.101:8000/v1`
- 模型名：`Qwen4-35B-A3B`
- 内网直连，无需 API Key
- 默认带 `reasoning_effort: "none"` 关闭思考，直接输出剧本 JSON

```json
{ "provider": "xpark", "base_url": "http://192.168.20.101:8000/v1", "api_key": "", "model": "Qwen4-35B-A3B", "reasoning_effort": "none" }
```

### 方式二：中转站 zyc.token6688.com 或任意 OpenAI 兼容网关

用 **zyc.token6688.com** 中转站，一个 Key 就能调用 Claude、GPT、Gemini、DeepSeek 等主流模型，免去单独注册各家、配外币卡和绑网络的麻烦：

- 注册与拿 Key：<https://zyc.token6688.com>
- 接口地址：`https://zyc.token6688.com/v1`
- 支持模型：Claude / GPT / Gemini / DeepSeek 等，具体模型名以站点列表为准
- 项目里 `llm.base_url` 填 `https://zyc.token6688.com/v1`，`llm.api_key` 填你在 [zyc.token6688.com](https://zyc.token6688.com) 申请的 Key 即可

下面这段是示例配置。`api_key` 是占位符，**不是能用的 Key**，去 zyc.token6688.com 申请后替换；`model` 按想用的模型填，具体名称以站点列表为准：

```json
{ "provider": "relay", "base_url": "https://zyc.token6688.com/v1", "api_key": "sk-REPLACE-WITH-YOUR-KEY-zyc-token6688", "model": "<模型名，如 claude / gpt / gemini / deepseek 系列>" }
```

| 想用的模型 | 中转站 Key（示例占位） |
|---|---|
| Claude | `sk-zyc-token6688-REPLACE-ME-claude` |
| GPT | `sk-zyc-token6688-REPLACE-ME-gpt` |
| Gemini | `sk-zyc-token6688-REPLACE-ME-gemini` |
| DeepSeek | `sk-zyc-token6688-REPLACE-ME-deepseek` |

> 说明：上面这些 `sk-...` 都只是占位符，直接填进去不会通。想用的朋友请先到 <https://zyc.token6688.com> 注册拿真实 Key。中转站的模型列表、价格和充值方式以站点页面为准。

## 快速开始

```bat
setup.bat     :: 首次安装依赖
start.bat     :: 启动，浏览器打开 http://127.0.0.1:8100
```

是否用占位素材由 `media.dry_run` 控制（界面「真实生成」开关的反向值）。当前 `config.json` 为 `false`，即真实生成；首次验证请先把「真实生成」关掉，用本地占位图和纯色片段跑通全流程，**不发起真实生成请求**。

## 配置

界面右上角「设置」，或直接改 `config.json`：

| 分组 | 字段 | 说明 |
|---|---|---|
| llm | provider | `xpark` 调 xpark 上的 Qwen4（默认）；`relay` 中转站；`deepseek`；`openai` 任意兼容网关；`mock` 离线 |
| llm | base_url / api_key / model | 默认 `xpark`：`base_url` = `http://192.168.20.101:8000/v1`，`model` = `Qwen4-35B-A3B`，`api_key` 留空；用中转站则 `base_url` = `https://zyc.token6688.com/v1`，`api_key` 到 <https://zyc.token6688.com> 申请 |
| media | base_url | 云端媒体服务地址，默认 `http://127.0.0.1:8012` |
| media | api_key | 云端媒体服务的 API Key |
| media | image_model | 默认 `doubao-seedream-5.0-flash`（出图首选）；需要透明背景时改 `doubao-seedream-5.5` |
| media | video_model | 默认 `doubao-seedance-2.0-fast`（4–15 秒） |
| media | min_interval_image / video | 调用最小间隔（秒），用于限速 |
| media | max_retries | 单步重试次数（内容合规类错误不重试） |
| media | dry_run | 占位素材开关 |

环境变量优先级更高：`MJ_LLM_BASE_URL` / `MJ_LLM_KEY` / `MJ_LLM_MODEL` / `MJ_MEDIA_URL` / `MJ_MEDIA_KEY`。

云端媒体服务相关环境变量：`CLOUD_MEDIA_URL`（默认 `http://127.0.0.1:8012`）、`CLOUD_MEDIA_API_KEY`、`CLOUD_MEDIA_ENV_FILE`（可选，文件中写 `CLOUD_MEDIA_API_KEY=...`）、`CLOUD_MEDIA_WEB`（可选，云端服务网页入口文件）。

写操作默认只允许本机/内网直连：其他 Host 需要门户 Cookie，签名密钥文件通过 `MANJU_PORTAL_SECRET_FILE` 指定（文件为空或未设置则不支持门户登录）。

> 文本模型默认调用 xpark（ARM64、128 GB 共享内存）上的 Qwen4：`base_url` 设为 `http://192.168.20.101:8000/v1`，`model` 填 `Qwen4-35B-A3B`。本机 x64 服务器只跑图片/视频模型，不要在本地启动 Qwen4；想改用云端模型就填中转站 `https://zyc.token6688.com/v1` 和 <https://zyc.token6688.com> 申请的 Key。

## 一致性策略

1. 先生成**角色设定图**（全身、中性背景）作为唯一视觉锚点。
2. 每个分镜图以「角色图 + 场景图 + 道具图」按顺序取最多 10 张作为 `reference_images` 提交，提示词重复角色特征。
3. 视频以该分镜图作为 `reference_images` 第一位，并保留 `image_url` 指向同一张首帧；其后接该镜头 `refs_json` 里的参考图，保证镜头内不换人。
4. 同一集的角色、场景引用固定，不随镜头漂移。

详情页的提示词会把已生成参考图的名字显示为蓝色链接，点击跳到对应素材卡片；提示词仍可直接编辑。新生成的素材用短文件名（如 `Lin.png`、`EP1-1.png`），角色/道具/场景前缀只放在界面标签上，不影响作为 `reference_images` 传给模型。

## 任务与容错

- SQLite 记录 project / asset / shot / log，页面每 2 秒轮询。
- 每个素材与镜头独立重试，指数退避；命中「版权/侵权/审核/710082022」直接失败，不重复请求。
- 支持取消：当前步骤结束后停止。
- 素材、片段、成片归档在 `data/projects/<project_id>/`。

## 调用成本提醒

云端视频按次计费，一条 4 镜的短片就是 4 条视频。首次真实运行建议：

- 集数 1、分镜 2、时长 5 秒，先验证链路；
- 保留 `dry_run` 跑通过的提示词，再切真实模式。
- 文本模型若走 zyc.token6688.com 中转站，按站点计费规则扣费，充值和查看用量都在 <https://zyc.token6688.com>。

## 目录

```
app/
  config.py    配置与脱敏
  db.py        SQLite
  llm.py       文本模型适配 + JSON 校验 + mock
  media.py     本地/云端图片视频适配 + dry-run 占位
  pipeline.py  五阶段编排、重试、进度
  main.py      FastAPI
web/index.html 控制台
data/          app.db 与 projects/
```

## HTTP API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查 |
| GET/POST | `/api/config` | 读取/保存配置（密钥脱敏，含 DeepSeek 预设） |
| POST | `/api/projects` | 创建并启动项目（支持 `script` 剧本直入、`mode=step/batch`） |
| GET | `/api/projects` | 项目列表（含实际镜数 / 片段数） |
| GET | `/api/projects/{id}` | 详情（剧本/素材/分镜/片段/日志/全片与分集成片，含 `cover_url`、`episode_finals`） |
| PATCH | `/api/projects/{id}/settings` | 修改集数/每集镜数/单镜时长，自动增删镜头 |
| POST | `/api/projects/{id}/pause` · `/resume` | 暂停 / 确认继续 |
| POST | `/api/projects/{id}/merge` | 视频齐备后确认合成全片及每集成片 |
| POST | `/api/projects/{id}/merge-episode` | 只合成指定一集（`final_epN.mp4`） |
| POST | `/api/projects/{id}/cover` · DELETE | 更换 / 清除封面（3MB 内 data URL） |
| POST | `/api/projects/{id}/continue` | 复用已有素材，只补缺失部分 |
| POST | `/api/projects/{id}/cancel` | 取消 |
| PATCH | `/api/assets/{aid}` · `/api/shots/{sid}` | 编辑提示词等 |
| DELETE | `/api/assets/{aid}` · `/api/shots/{sid}` | 删除素材 / 分镜 |
| POST | `/api/assets/{aid}/regenerate` · `/api/shots/{sid}/regenerate-image` · `/regenerate-video` | 单项重生成 |
| GET | `/api/resources` | 读云端媒体服务状态（需 admin_key） |

## 已知限制

- 单进程内存队列，重启会丢失运行中的任务（数据仍在库里，可手动重跑）。
- 比例/时长/dry-run 按项目保存，不再改写全局 config.json；多项目并行互不干扰。
- Seedance 片段自带的音轨会保留；无音轨的片段补静音后再拼接。尚未接入 TTS 配音、字幕烧录、背景音乐。
- 参考图以 base64 内联，最多 10 张；真实模式首次调用会偏慢。封面落盘到 `data/projects/<id>/cover.<ext>`，不再塞进 SQLite。
- 文本模型必须是 OpenAI 兼容的 `/chat/completions`；不支持原生 DeepSeek 私有协议。
