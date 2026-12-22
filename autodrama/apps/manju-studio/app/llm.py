"""文本模型适配器：OpenAI 兼容网关 + 离线 mock。

默认模型名 deepseek-v4.1-flash；任何 OpenAI 兼容网关（含 WorkBuddy 提供的入口）都能接。
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from typing import Any

import httpx

from . import config

SYSTEM = (
    "你是竖屏 AI 漫剧的总编剧。故事要在前三秒抓住观众，每集只有一个明确主角，"
    "并保证跨镜头角色一致性。你只输出严格的 JSON，不要输出其他文字。"
    "所有提示词字段必须用中文书写。"
)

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
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def _extract_json(text: str) -> dict:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?", "", text).strip()
    text = re.sub(r"```$", "", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    return json.loads(text)


def _llm_alive(base_url: str, timeout: float = 3.0) -> bool:
    try:
        with httpx.Client(timeout=timeout) as client:
            return client.get(base_url.rstrip("/") + "/models").status_code == 200
    except Exception:  # noqa: BLE001
        return False


def ensure_local_llm(llm: dict) -> None:
    """本地文本模型是常驻服务：掉线时自动拉起容器，避免整条流水线卡住等人。"""
    base = str(llm.get("base_url") or "").rstrip("/")
    if not base or _llm_alive(base):
        return
    container = str(llm.get("autostart_container") or "").strip()
    if not container:
        raise RuntimeError(f"本地文本模型未就绪：{base}")
    docker = shutil.which("docker")
    if not docker:
        raise RuntimeError(f"本地文本模型未就绪，且找不到 docker，无法自动拉起 {container}")
    print(f"[llm] 本地文本模型未响应，尝试启动容器 {container}", flush=True)
    try:
        subprocess.run([docker, "start", container], capture_output=True, text=True, timeout=180)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"启动本地文本模型容器失败：{exc}")
    deadline = time.time() + float(llm.get("start_timeout") or 600)
    while time.time() < deadline:
        if _llm_alive(base):
            print("[llm] 本地文本模型已就绪", flush=True)
            return
        time.sleep(5)
    raise RuntimeError(f"本地文本模型启动超时（{container}）")


def generate_story(cfg: dict, idea: str, style: str, lang: str,
                   episodes: int, shots: int, duration: int = 15) -> dict:
    llm = cfg["llm"]
    if llm.get("provider") == "mock" or not llm.get("base_url"):
        return _mock_story(idea, style, lang, episodes, shots)
    if llm.get("provider") == "local":
        ensure_local_llm(llm)

    url = llm["base_url"].rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if llm.get("api_key"):
        headers["Authorization"] = "Bearer " + llm["api_key"]
    payload: dict[str, Any] = {
        "model": llm.get("model") or "deepseek-v4.1-flash",
        "messages": build_messages(idea, style, lang, episodes, shots, duration),
        "temperature": float(llm.get("temperature") or 0.85),
        "response_format": {"type": "json_object"},
    }
    timeout = float(llm.get("timeout") or 180)
    last_err = None
    for attempt in range(2):
        try:
            with httpx.Client(timeout=timeout) as client:
                r = client.post(url, headers=headers, json=payload)
                if r.status_code == 400 and attempt == 0:
                    payload.pop("response_format", None)  # 网关不支持 json mode
                    continue
                r.raise_for_status()
                data = r.json()
                text = data["choices"][0]["message"]["content"]
                return _normalize(_extract_json(text), episodes, shots)
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            time.sleep(1.5)
    raise RuntimeError(f"文本模型调用失败：{last_err}")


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


def _mock_story(idea: str, style: str, lang: str, episodes: int, shots: int) -> dict:
    base = (idea or "a girl finds a glowing seed").strip()
    scene_pool = [
        ("Rain Alley", "空镜，夜晚霓虹小巷，湿润柏油路面，粉蓝双色招牌，电影级布光"),
        ("Rooftop", "空镜，霓虹城市上空的天台，黎明光线，天线林立，广角"),
        ("Old Bookshop", "空镜，落满灰尘的旧书店，暖色台灯，浮尘，书架"),
    ]
    shots_tpl = [
        ("The protagonist steps into frame and notices something glowing.",
         "medium shot, slow push in",
         "image_prompt: 主角站在{scene}中，地面有发光物体，电影级主光，中景",
         "video_prompt: 她缓缓蹲下伸手去够发光物，镜头缓慢推近，尘埃浮动"),
        ("The glow reacts and reveals a hidden symbol.",
         "close up, slight orbit",
         "image_prompt: 她掌心的发光物特写，符号光芒映在脸上，近景",
         "video_prompt: 光芒脉动，符号缓缓旋转，镜头轻微环绕，火花飞散"),
        ("She looks up as the world shifts around her.",
         "wide shot, crane up",
         "image_prompt: 主角位于{scene}中央，环境被光带扭曲，广角",
         "video_prompt: 环境向外泛起涟漪，镜头升高，光粒上升"),
        ("A cliffhanger beat: someone is watching.",
         "over the shoulder, static",
         "image_prompt: {scene}远处有剪影注视着主角，浅景深，过肩镜头",
         "video_prompt: 剪影微微侧头，前景主角愣住，镜头缓慢推近"),
    ]
    scenes = [{"name": n, "prompt": p} for n, p in scene_pool[:2]]
    chars = [
        {"name": "Lin", "role": "protagonist",
         "appearance": "18-year-old girl, silver bob hair, amber eyes, black techwear jacket",
         "personality": "curious, stubborn",
         "prompt": "电影感动漫风格，18 岁东亚少女，银灰色短发，琥珀色眼睛，黑色机能夹克带反光条，全身像，纯灰色背景，边缘光，无文字"},
        {"name": "The Watcher", "role": "antagonist",
         "appearance": "tall figure in a long dark coat, face hidden by a wide hat",
         "personality": "silent, patient",
         "prompt": "电影感动漫风格，高个身影穿深色长风衣戴宽檐帽，面部在阴影中，全身像，纯灰色背景，无文字"},
    ]
    props = [
        {"name": "Glowing Seed", "prompt": "电影感动漫风格，小型种子状晶体发出暖色微光，悬浮，深色纯色背景，无文字"},
        {"name": "Old Compass", "prompt": "电影感动漫风格，黄铜指南针，玻璃有裂痕，俯视角度，纯色背景，无文字"},
    ]
    eps = []
    for e in range(1, max(1, episodes) + 1):
        items = []
        for s in range(max(1, shots)):
            t = shots_tpl[s % len(shots_tpl)]
            sc = scenes[s % len(scenes)]["name"]
            items.append({
                "description": f"EP{e}-{s+1}: {t[0]}",
                "camera": t[1],
                "dialogue": ("This can't be real..." if s == 0 else ""),
                "image_prompt": f"{style}，{t[2].format(scene=sc)}，角色 Lin 与参考图保持一致",
                "video_prompt": t[3],
            })
        eps.append({"index": e, "title": f"Episode {e}: {base[:24]}",
                    "summary": base, "shots": items})
    return {"title": base[:40] or "Neon Seed", "logline": base,
            "characters": chars, "props": props, "scenes": scenes, "episodes": eps}
