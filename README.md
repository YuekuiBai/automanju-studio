# automanju-studio

全自动竖屏漫剧生成：一句创意 → 剧本 / 分镜 / 角色场景设定 → 分镜图 → 分镜视频 → 合并成片。

- 应用说明与配置：[`autodrama/apps/manju-studio/README.md`](autodrama/apps/manju-studio/README.md)
- 本地工作台：`comfy-stack/`
- 提示词模块：`prompts/`

## 部署架构

- 建议把**文本模型**和**图片/视频模型**分开部署，两边只通过 HTTP 接口通信，架构不同也能配合。
- 文本模型是可替换的：本地推理服务、局域网主机、云端 API、任意 OpenAI 兼容网关都可以。

## 文本模型接入

### 方式一：自建或局域网推理服务（默认）

- Base URL：`http://<文本模型地址>:8000/v1`
- 模型名：按实际部署填写
- 内网直连通常不需要 API Key
- 配置示例（`reasoning_effort: none` 关闭思考，直接输出剧本 JSON）：

```json
{ "provider": "local", "base_url": "http://<文本模型地址>:8000/v1", "api_key": "", "model": "<模型名>", "reasoning_effort": "none" }
```

### 方式二：云端 OpenAI 兼容网关

一个 Key 就能调用 Claude、GPT、Gemini、DeepSeek 等主流模型，不想在本地跑推理时最省事。
下面以 `zyc.token6688.com` 为例，任何 OpenAI 兼容网关的填法都一样：

```json
{ "provider": "relay", "base_url": "https://zyc.token6688.com/v1", "api_key": "sk-REPLACE-WITH-YOUR-KEY", "model": "<模型名>" }
```

更多配置见 [应用说明](autodrama/apps/manju-studio/README.md#模型接入文本模型)。
