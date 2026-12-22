#!/usr/bin/env python3
"""Overnight batch: 16 x 15s H3 clips, one at a time, varied genres."""
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

WB = "http://127.0.0.1:8100/gw"
LOGS_DIR = Path(__file__).resolve().parent.parent / "logs"
LOG = str(LOGS_DIR / "night_queue.log")
MANIFEST = str(LOGS_DIR / "night_queue.json")

JOBS = [
    ("东方玄幻·云海仙宫",
     "3D超写实东方玄幻：白衣仙子立于悬浮仙宫的石阶上，身后金色符阵缓缓旋转，脚下云海翻涌，"
     "一群仙鹤掠过云层，远处雷光隐现；镜头从低角度环绕上升，穿过飘散的灵光粒子，"
     "最后定格在仙子侧脸与翻飞的衣带。体积光、浅景深、慢动作、HDR，虚幻引擎5质感，8K细节。"),
    ("赛博朋克·雨夜追逐",
     "3D超写实赛博朋克：改装摩托在积水街道疾驰，霓虹招牌在湿漉漉的路面拉出倒影，"
     "全息广告在雨幕中闪烁，轮胎掀起水花与火花；镜头低角度贴地跟拍，随后快速摇到骑手背影，"
     "再俯冲到前方十字路口。电影级雨夜灯光、镜头光晕、粒子水雾，8K细节。"),
    ("武侠·竹林剑雨",
     "3D超写实武侠：黑衣剑客在雨夜竹林中拔剑，剑气将竹叶切成碎片，雨滴在慢镜头中悬停，"
     "剑身反射冷光；镜头快速推近到剑锋，再环绕到背后，竹叶与雨珠爆散。"
     "体积光、高速摄影、景深、HDR，东方电影质感，8K细节。"),
    ("废土·沙暴机甲",
     "3D超写实末日废土：锈蚀的巨型机甲从沙暴中踏出，装甲缝隙闪着电弧，液压关节喷出蒸汽，"
     "沙粒高速击打镜头；镜头仰拍缓慢后拉，再穿过机甲腿间缝隙，露出远处残破的城市轮廓。"
     "沙尘体积光、热浪扭曲、粒子飞散，虚幻引擎5质感，8K细节。"),
    ("深海·巨兽与潜水器",
     "3D超写实深海：潜水器探照灯刺破黑暗，巨大触手从深渊缓缓展开，吸附在岩壁上的发光浮游生物被惊起，"
     "气泡上升；镜头贴著潜水器外壳缓慢下潜，再拉开到深渊全景，巨兽眼睛在黑暗中亮起。"
     "体积光、水体散射、悬浮颗粒，8K细节。"),
    ("太空歌剧·星舰跃迁",
     "3D超写实太空歌剧：庞大舰队在彩色星云前启动跃迁，蓝色能量环一圈圈扩散，舰体表面细节清晰，"
     "星光被拉成丝线；镜头贴着舰体装甲滑行，穿过引擎喷口的强光，最后拉远到整支舰队。"
     "体积光、镜头光晕、粒子拖尾，科幻电影质感，8K细节。"),
    ("民国·老上海灵异",
     "3D超写实民国灵异：雨夜老上海弄堂，旗袍女子撑油纸伞回头，路灯忽明忽暗，纸钱灰在积水中打转，"
     "远处传来黄包车铃声；镜头手持跟拍她的背影，再绕到正面，伞下露出半张苍白的脸。"
     "湿冷体积光、雨丝、胶片颗粒，8K细节。"),
    ("西部·沙尘暴枪手",
     "3D超写实西部片：牛仔独自站在沙尘暴前，风衣被狂风撕扯，手按左轮枪柄，闪电照亮身后的枯树；"
     "镜头低机位环绕，尘土掠过靴子，随后快速推到被帽檐遮住的眼睛。"
     "暖色夕阳与冷色闪电对撞、飞沙粒子、HDR，8K细节。"),
    ("暗黑童话·迷雾森林",
     "3D超写实暗黑童话：提灯少女走进迷雾森林，扭曲的巨树高耸入云，萤火与黑影在树间游走，"
     "灯笼照亮地面的苔藓与蘑菇；镜头低机位跟随脚步，再升高越过树冠，露出林间一轮血月。"
     "体积雾、丁达尔光、粒子萤火，8K细节。"),
    ("机甲·都市废墟战",
     "3D超写实机甲战斗：破损机甲在倒塌的楼宇间开火，弹壳与玻璃碎片四散，混凝土粉尘弥漫，"
     "敌方无人机群从烟尘中俯冲；镜头穿过钢筋缝隙跟拍，再急速上升到街区全景。"
     "火光、体积烟尘、镜头震动、HDR，8K细节。"),
    ("神话·山海经异兽",
     "3D超写实东方神话：九尾狐踏着火焰行走在火山口边缘，赤色符文在身周环绕，火山灰与火星升腾，"
     "远处雷云翻涌；镜头仰视环绕，九条尾巴依次展开，最后推近到金色竖瞳。"
     "体积光、火焰粒子、热浪扭曲，史诗电影质感，8K细节。"),
    ("都市异能·天台雷暴",
     "3D超写实都市异能：少年站在高楼天台，雷云压顶，蓝色电弧缠绕手臂，雨水在身周逆流悬浮，"
     "霓虹城市在脚下铺开；镜头从脚边急速上升到仰拍，再环绕到正面，电弧炸开照亮整片天台。"
     "体积光、电光粒子、镜头光晕，8K细节。"),
    ("极地·冰崩与极光",
     "3D超写实极地：巨大冰川崩裂坠入黑色海面，激起数十米高的水墙，绿色极光在天幕流动，"
     "雪粒被狂风卷起；镜头航拍俯冲贴着冰壁，再拉升到极光下的全景。"
     "冷色体积光、水雾、冰晶粒子，8K细节。"),
    ("沙漠·商队与海市蜃楼",
     "3D超写实沙漠：驼队缓缓翻越金色沙丘，远处热浪中浮现悬浮古城的幻影，沙粒被风卷成细线，"
     "商人抬头望向幻影；镜头长焦压缩空间，再缓慢横移，幻影在热浪中闪烁。"
     "暖色体积光、热浪扭曲、沙尘粒子，8K细节。"),
    ("雨林·遗迹探险",
     "3D超写实雨林探险：探险者拨开藤蔓走进石砌遗迹，巨大石像的眼睛突然亮起金光，"
     "金色尘埃与飞虫在光柱中漂浮，地面积水倒映穹顶；镜头穿过水汽跟拍，再仰视石像。"
     "丁达尔光、体积雾、粒子，8K细节。"),
    ("哥特·古堡吸血鬼",
     "3D超写实哥特：雷雨夜的古堡塔楼，成群蝙蝠掠过满月，红瞳贵族缓缓回眸，烛火摇曳，"
     "窗帘被狂风掀起；镜头快速升降穿过拱窗，再推到脖颈与獠牙特写。"
     "冷月光与暖烛光对撞、体积雾、雨丝，8K细节。"),
]

PARAMS = {"width": 1344, "height": 768, "duration": 15, "steps": 20,
          "turbo": False, "sparse_tau": 1.3, "engine": "h3", "mode": "t2v"}


def post(path, payload):
    req = urllib.request.Request(WB + path, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())


def get(path):
    with urllib.request.urlopen(WB + path, timeout=30) as r:
        return json.loads(r.read().decode())


def log(msg):
    line = f"{time.strftime('%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


def main():
    os.makedirs(os.path.dirname(MANIFEST), exist_ok=True)
    json.dump({"params": PARAMS, "jobs": [{"title": t, "prompt": p,
                                          "seed": 2026120101 + i} for i, (t, p) in enumerate(JOBS)]},
              open(MANIFEST, "w"), ensure_ascii=False, indent=1)
    log(f"START batch n={len(JOBS)} 1344x768 15s 20steps")
    t_all = time.time()
    for i, (title, prompt) in enumerate(JOBS):
        seed = 2026120101 + i
        payload = dict(PARAMS, prompt=prompt, seed=seed)
        t0 = time.time()
        try:
            pid = post("/api/generate", payload)["prompt_id"]
        except Exception as exc:  # noqa: BLE001
            log(f"[{i+1:02d}/{len(JOBS)}] {title} SUBMIT_FAIL {exc}")
            time.sleep(60)
            continue
        log(f"[{i+1:02d}/{len(JOBS)}] {title} submit {pid} seed={seed}")
        last = time.time()
        while True:
            time.sleep(15)
            try:
                jobs = {j["id"]: j for j in get("/api/jobs")["jobs"]}
            except Exception:  # noqa: BLE001
                continue
            j = jobs.get(pid, {})
            st = j.get("status")
            if time.time() - last > 300:
                last = time.time()
                pr = j.get("progress") or {}
                log(f"    ... {title} {st} {pr.get('value','-')}/{pr.get('max','-')} "
                    f"{time.time()-t0:.0f}s")
            if st == "done":
                log(f"[{i+1:02d}/{len(JOBS)}] DONE {title} {time.time()-t0:.0f}s "
                    f"{(j.get('outputs') or [{}])[0].get('filename','')}")
                break
            if st == "error":
                log(f"[{i+1:02d}/{len(JOBS)}] ERROR {title} {time.time()-t0:.0f}s "
                    f"{(j.get('error') or '')[:200]}")
                break
        time.sleep(5)
    log(f"ALL_DONE total={time.time()-t_all:.0f}s")


if __name__ == "__main__":
    main()
