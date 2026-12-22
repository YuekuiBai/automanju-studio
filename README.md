# automanju-studio

全自动竖屏漫剧生成：一句创意 → 剧本 / 分镜 / 角色场景设定 → 分镜图 → 分镜视频 → 合并成片。

- 应用说明与配置：[`autodrama/apps/manju-studio/README.md`](autodrama/apps/manju-studio/README.md)
- 本地工作台：`comfy-stack/`
- 提示词模块：`prompts/`

## 部署架构

- 文本模型和**图片/视频模型**分开部署，两边只通过 HTTP 接口通信，架构不同也能配合。
- 文本模型是可替换的：局域网推理服务、云端 API、任意 OpenAI 兼容网关都可以。

## 文本模型接入

设置页提供三种服务商：`xpark`（局域网推理，默认）、`deepseek`（DeepSeek 官方）、`openai`（自定义 OpenAI 兼容网关）。

### 方式一：局域网推理服务（默认 `xpark`）

- Base URL：`http://<文本模型地址>:8000/v1`
- 模型名：按实际部署填写
- 内网直连通常不需要 API Key
- 配置示例（`reasoning_effort: none` 关闭思考，直接输出剧本 JSON）：

```json
{ "provider": "xpark", "base_url": "http://<文本模型地址>:8000/v1", "api_key": "", "model": "<模型名>", "reasoning_effort": "none" }
```

### 方式二：云端 OpenAI 兼容模型

- DeepSeek 官方：`provider` 选 `deepseek`，内置 `https://api.deepseek.com` 与模型 `deepseek-flash`，填 API Key。
- 其他网关：`provider` 选 `openai`，填网关地址、API Key 与模型名。

```json
{ "provider": "openai", "base_url": "https://<你的网关>/v1", "api_key": "sk-<你的 Key>", "model": "<模型名>" }
```

更多配置见 [应用说明](autodrama/apps/manju-studio/README.md#模型接入文本模型)。
