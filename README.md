# automanju-studio

全自动竖屏漫剧生成：一句创意 → 剧本 / 分镜 / 角色场景设定 → 分镜图 → 分镜视频 → 合并成片。

- 应用说明与配置：[`autodrama/apps/manju-studio/README.md`](autodrama/apps/manju-studio/README.md)
- 本地工作台：`comfy-stack/`
- 提示词模块：`prompts/`

## 部署架构（当前 x64 服务器）

- 本机是 x64 架构、RTX 3080 20G 显存，**只跑图片和视频模型**（Tela 常驻，Manju Studio 通过媒体接口调用），不加载文本模型。
- 文本模型放在 **xpark** 上：xpark 是 ARM64 主机、128 GB 共享内存，可以同时跑 Qwen4 和视频模型。两边只通过 HTTP API 通信，架构不同没关系，也不要把 xpark 上 ARM64 的二进制搬到本机。
- 也可以不用 xpark，换成任何 OpenAI 兼容网关（例如下面的中转站）。

## 文本模型接入

### 方式一：xpark 上的 Qwen4（默认）

- Base URL：`http://192.168.20.101:8000/v1`
- 模型名：`Qwen4-35B-A3B`
- 内网直连，无需 API Key
- 配置示例（`reasoning_effort: none` 关闭思考，直接输出剧本 JSON）：

```json
{ "provider": "xpark", "base_url": "http://192.168.20.101:8000/v1", "api_key": "", "model": "Qwen4-35B-A3B", "reasoning_effort": "none" }
```

### 方式二：中转站 zyc.token6688.com（或任意 OpenAI 兼容网关）

一个 Key 调 Claude、GPT、Gemini、DeepSeek 等主流模型，不用分别注册各家账号：

- 站点：<https://zyc.token6688.com>
- Base URL：`https://zyc.token6688.com/v1`
- 用法：在 <https://zyc.token6688.com> 注册拿 Key，填到 `config.json` 的 `llm.base_url` / `llm.api_key` / `llm.model` 即可

示例（`api_key` 是占位符，请替换成你在 zyc.token6688.com 申请的真实 Key）：

```json
{ "provider": "relay", "base_url": "https://zyc.token6688.com/v1", "api_key": "sk-zyc-token6688-REPLACE-ME", "model": "<模型名>" }
```

更多配置见 [应用说明](autodrama/apps/manju-studio/README.md#模型接入文本模型)。
