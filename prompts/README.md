# 漫剧提示词系统（通用，不绑定任何 IDE）

四个独立提示词模块 + 一个零依赖路由器。任何语言/环境都能直接读取模块文档或调用路由器：
本地脚本、后端服务、其他 Agent、CodeBuddy、CI 均可。

```
prompts/
├── config.json                # 引擎→模块映射、别名、禁用词、长度约束
├── router.py                  # 路由 + 模板渲染 + 校验（仅标准库）
├── modules/
│   ├── seedance-video.md      # 云端 Seedance 2.0 Fast 15s
│   ├── seedream-image.md      # 云端 Seedream 5.0 Flash
│   ├── h3-video.md            # 本地 MiniMax H3（tela，连续长镜头/首尾帧）
│   └── h3-image.md            # 本地 MiniMax H3-Image（NVFP4）
└── templates/                 # 可直接 str.format 的提示词模板
```

## 路由规则（关键：避免本地/云端混用）

| 任务 | 判定条件 | 选用模块 |
|---|---|---|
| 视频 | provider=doubao/cloud 或 video_model 含 seedance | `seedance-video` |
| 视频 | provider=local 或引擎为 tela/h3 | `h3-video` |
| 图片 | image_provider=doubao/cloud | `seedream-image` |
| 图片 | 本地 tela H3-Image | `h3-image` |

路由器还做**软校验**：长度区间、禁用词（本地视频禁止"切至/镜头2"，云端视频禁止精确时间戳，
图片禁止"字幕/水印/logo"），并给出问题列表。

## 三种使用方式

### 1) 读取模块文档（任何模型/Agent 都能用）
直接 `cat modules/h3-video.md`，把"模型特性 + 输入槽位 + 输出规范"作为系统提示。

### 2) CLI（跨环境，无依赖）
```bash
python3 router.py --list
python3 router.py --engine tela --task video --slots slots.json
python3 router.py --media /path/to/config.json --task image      # 自动判定引擎
python3 router.py --engine h3-video --task video --validate "提示词文本…"
```

### 3) Python 调用
```python
from router import detect_engine, resolve, render, validate
engine = detect_engine(cfg, "video")        # cfg 为工作台 config.json
mod = resolve(engine)                        # 模块路径/长度约束/禁用词
prompt = render(engine, {"subject": "…", "start": "…"}, "video")
assert validate(engine, prompt, "video")["ok"]
```

## 与工作流集成

- `autodrama/apps/manju-studio/app/media.py` 已接入：生成前用 `detect_engine` 判定模块并记录；
  本地视频自动追加连续性约束，云端按 Seedance 语法保留 `{} <> ()`。
- 提示词书写以各模块 `modules/*.md` 为准；`templates/*.txt` 只负责排版，不承载知识。
