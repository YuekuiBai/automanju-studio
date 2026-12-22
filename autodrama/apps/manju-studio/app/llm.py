"""文本模型适配器：OpenAI 兼容 HTTP 网关。

默认调用局域网或另一台机器上的文本模型（地址与模型名可配）；
也可以换成 DeepSeek 官方或任意 OpenAI 兼容网关。本机不加载文本模型。
"""
from __future__ import annotations

import json
import re
import time
from typing import Any

import httpx

from . import config

SYSTEM = (
    "你是竖屏 AI 漫剧的总编剧。故事要在前三秒抓住观众，每集只有一个明确主角，"
    "并保证跨镜头角色一致性。你只输出严格的 JSON，不要输出其他文字。"
    "所有提示词字段必须用中文书写。"
)

# 编剧规则模块：prompts/modules/drama-craft.md，缺失时静默跳过，不影响出片
_CRAFT_PATH = config.ROOT.parents[2] / "prompts" / "modules" / "drama-craft.md"
_CRAFT_MAX = 4000
_craft_text: str | None = None


def drama_craft() -> str:
    """读取竖屏漫剧编剧规则（只读一次，超长截断，避免挤占上下文）。"""
    global _craft_text
    if _craft_text is None:
        try:
            _craft_text = _CRAFT_PATH.read_text(encoding="utf-8").strip()[:_CRAFT_MAX]
        except OSError:
            _craft_text = ""
    return _craft_text


SCHEMA_HINT = """只返回一个 JSON 对象，字段结构如下：
{
  "title": "剧名",
  "logline": "一句话梗概",
  "characters": [
    {"name":"角色名", "role":"protagonist|antagonist|support", "appearance":"固定的外貌特征：发色发型、眼睛、服装、年龄、体态", "personality":"性格", "prompt":"中文绘画提示词：2×2 四宫格角色设定图，十字分割均分且无文字无边框标签，左上正面全身、右上侧面全身、左下背面全身、右下正脸特写；同一人同一服装同一光照，纯色背景"}
  ],
  "props": [
    {"name":"道具名", "prompt":"中文绘画提示词：2×2 四宫格道具设定图，十字分割均分且无文字，左上正面、右上侧面、左下背面、右下材质细节特写；单件物品、同一光照、纯色背景"}
  ],
  "scenes": [
    {"name":"场景名", "prompt":"中文绘画提示词：3×3 九宫格场景设定图，九格均分且无人物无文字，依次为大全景、反向机位全景、低机位中景、左侧机位中景、右侧机位中景、主光位细节、黄昏光版本、关键道具特写、俯视空间关系；同一空间布局与色调"}
  ],
  "episodes": [
    {"index":1, "title":"", "summary":"",
     "shots":[
       {"description":"这 15 秒发生了什么",
        "camera":"景别与运镜",
        "dialogue":"短台词或留空",
        "image_prompt":"中文分镜画面提示词：写清角色、场景、构图与光影",
        "video_prompt":"中文视频动态提示词：120~180字，写清该镜台词、人物动作、运镜与光影，点名参考角色与场景，不引入新角色，不切镜"}
     ]}
  ]
}
规则：
- 全剧 2~4 个角色、2~4 个道具、2~4 个场景。
- 每集恰好 {shots} 个镜头，每镜 {duration} 秒。
- 一个镜头只做一件事，镜头内不切场景。
- image_prompt 必须写出角色名和场景名，保证参考图一致。
- video_prompt {video_len}：{video_segments}；有台词必须原样写入对白，并补充动作、表情、运镜与光影细节，避免画面漂移；不要写新角色。
- 所有提示词字段必须用中文；台词语言为 {lang}。
"""


def build_messages(idea: str, style: str, lang: str, episodes: int, shots: int,
                   duration: int = 15) -> list[dict]:
    long_take = int(duration) >= 30
    video_len = "约 280~320 字" if long_take else "120~180 字（不得少于 100 字）"
    video_segments = (
        "按 0-5 / 5-10 / 10-15 / 15-20 / 20-25 / 25-30 秒六段写动作变化，每段都要有动作、镜头或声音"
        if long_take else "按 0-5 / 5-10 / 10-15 秒三段写动作变化"
    )
    hint = (SCHEMA_HINT.replace("{shots}", str(shots)).replace("{lang}", lang)
            .replace("{duration}", str(duration)).replace("{video_len}", video_len)
            .replace("{video_segments}", video_segments))
    user = (
        f"Creative brief:\n{idea}\n\n"
        f"Visual style: {style}\n"
        f"Dialogue language: {lang}\n"
        f"Episodes: {episodes}\n\n"
        + hint
    )
    system = SYSTEM
    craft = drama_craft()
    if craft:
        system = SYSTEM + "\n\n" + craft
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _extract_json(text: str) -> dict:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?", "", text).strip()
    text = re.sub(r"```$", "", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    return json.loads(text)


def generate_story(cfg: dict, idea: str, style: str, lang: str,
                   episodes: int, shots: int, duration: int = 15) -> dict:
    llm = cfg["llm"]
    if not llm.get("base_url"):
        raise RuntimeError("未配置文本模型服务地址")

    url = llm["base_url"].rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if llm.get("api_key"):
        headers["Authorization"] = "Bearer " + llm["api_key"]
    payload: dict[str, Any] = {
        "model": llm.get("model") or "Qwen4-35B-A3B",
        "messages": build_messages(idea, style, lang, episodes, shots, duration),
        "temperature": float(llm.get("temperature") or 0.85),
        "response_format": {"type": "json_object"},
    }
    # 自建推理服务（vLLM 等）默认会开思考，剧本 JSON 会变慢且可能被思考占满；
    # 传 reasoning_effort=none 直接输出答案。其它网关不带这个字段。
    if llm.get("provider") == "local":
        payload["reasoning_effort"] = str(llm.get("reasoning_effort") or "none")
    timeout = float(llm.get("timeout") or 180)
    last_err = None
    for _attempt in range(3):
        try:
            with httpx.Client(timeout=timeout) as client:
                r = client.post(url, headers=headers, json=payload)
                if r.status_code == 400 and payload.get("reasoning_effort") and "reasoning_effort" in r.text:
                    payload.pop("reasoning_effort", None)
                    continue
                if r.status_code == 400 and "response_format" in payload:
                    payload.pop("response_format", None)  # 网关不支持 json mode
                    continue
                r.raise_for_status()
                data = r.json()
                text = data["choices"][0]["message"]["content"]
                if not text:
                    raise RuntimeError("文本模型返回内容为空")
                return _normalize(_extract_json(text), episodes, shots)
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            time.sleep(1.5)
    raise RuntimeError(f"文本模型调用失败（{url}）：{last_err}")


def load_story(text: str, episodes: int, shots: int) -> dict:
    """手写剧本直入：解析并归一化，跳过文本模型。

    用途：已有人工/AI 写好的剧本 JSON（结构同 SCHEMA_HINT）时直接使用，
    避免再花一次模型调用，也方便接入自己的剧本生成服务。
    """
    if not (text or "").strip():
        raise ValueError("剧本为空")
    return _normalize(_extract_json(text), episodes, shots)


def _normalize(story: dict, episodes: int, shots: int) -> dict:
    if not isinstance(story, dict):
        raise ValueError("模型返回的不是 JSON 对象")
    story.setdefault("title", "Untitled")
    story.setdefault("logline", "")
    for key in ("characters", "props", "scenes", "episodes"):
        if not isinstance(story.get(key), list) or not story[key]:
            raise ValueError(f"模型返回缺少 {key}")
    eps_out = []
    for i, ep in enumerate(story["episodes"][:episodes], start=1):
        ep_shots = ep.get("shots") or []
        if not ep_shots:
            raise ValueError(f"第 {i} 集没有分镜")
        eps_out.append({
            "index": i,
            "title": ep.get("title") or f"Episode {i}",
            "summary": ep.get("summary") or "",
            "shots": ep_shots[:shots],
        })
    story["episodes"] = eps_out
    return story
