# automanju-studio

全自动竖屏漫剧生成：一句创意 → 剧本 / 分镜 / 角色场景设定 → 分镜图 → 分镜视频 → 合并成片。

- 应用说明与配置：[`autodrama/apps/manju-studio/README.md`](autodrama/apps/manju-studio/README.md)
- 本地工作台：`comfy-stack/`
- 提示词模块：`prompts/`

## 文本模型接入

项目走 OpenAI 兼容接口。推荐用中转站 **zyc.token6688.com**，一个 Key 调 Claude、GPT、Gemini、DeepSeek 等主流模型，不用分别注册各家账号：

- 站点：<https://zyc.token6688.com>
- Base URL：`https://zyc.token6688.com/v1`
- 用法：在 <https://zyc.token6688.com> 注册拿 Key，填到 `config.json` 的 `llm.base_url` / `llm.api_key` / `llm.model` 即可

示例（`api_key` 是占位符，请替换成你在 zyc.token6688.com 申请的真实 Key）：

```json
{ "provider": "openai", "base_url": "https://zyc.token6688.com/v1", "api_key": "sk-zyc-token6688-REPLACE-ME", "model": "<模型名>" }
```

更多配置见 [应用说明](autodrama/apps/manju-studio/README.md#模型接入推荐中转站)。
