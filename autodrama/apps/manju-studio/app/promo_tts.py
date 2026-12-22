#!/usr/bin/env python3
"""宣传片旁白：本地 VoxCPM2 逐章生成（由 tts-venv 的 python 执行）。

不放进主进程：VoxCPM2 要独占 torch 与 GPU 显存，独立解释器出完即退，
视频引擎与 Web 服务不受影响。

用法：
  tts-venv/bin/python promo_tts.py --film <project>/film.json --out <project>/vo
输出：vo_<id>.wav（48k 单声道）
"""
import argparse
import json
import os
import shutil
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve()
MODEL = Path(os.environ.get("VOXCPM_MODEL")
             or (HERE.parents[4] / "models" / "VoxCPM2"))
LEAD = 0.8

# 编译缓存必须落在可写目录：~/.triton/cache 可能已被 root 建过，服务进程写不进去
CACHE = Path(os.environ.get("PROMO_CACHE_DIR") or (HERE.parents[1] / "data" / ".cache"))
for key, sub in (("TRITON_CACHE_DIR", "triton"), ("TORCHINDUCTOR_CACHE_DIR", "inductor")):
    os.environ.setdefault(key, str(CACHE / sub))
    Path(os.environ[key]).mkdir(parents=True, exist_ok=True)
# 机器上没有 python3.12 开发头文件，triton 首次编译 driver.c 会失败；VoxCPM2 跑 eager 已够快
os.environ.setdefault("TORCHDYNAMO_DISABLE", "1")
VOICE = ("(一位四十多岁的男声在念纪录片旁白，胸腔共鸣的低沉中音，语速偏慢，"
         "句子之间留出呼吸，情绪克制而温和，不带播音腔的夸张起伏)")


def dur(path: Path) -> float:
    raw = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "default=nw=1:nk=1", str(path)],
                         capture_output=True, text=True, timeout=60).stdout.strip()
    try:
        return float(raw or 0)
    except ValueError:
        return 0.0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--film", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--takes", type=int, default=2, help="每句生成几条候选，按时长拟合度挑一条")
    ap.add_argument("--steps", type=int, default=12)
    ap.add_argument("--cfg", type=float, default=2.0)
    ap.add_argument("--skip-existing", action="store_true")
    a = ap.parse_args()

    film = json.loads(Path(a.film).read_text(encoding="utf-8"))
    out_dir = Path(a.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    chapters = [c for c in (film.get("chapters") or []) if str(c.get("vo") or "").strip()]
    if not chapters:
        print("[tts] 没有旁白文本，跳过")
        return 0
    todo = [c for c in chapters
            if not (a.skip_existing and (out_dir / f"vo_{c['id']}.wav").exists())]
    if not todo:
        print("[tts] 全部旁白已存在，跳过")
        return 0

    import numpy as np
    import soundfile as sf
    from voxcpm import VoxCPM

    if not MODEL.exists():
        print(f"[tts] 模型不存在：{MODEL}")
        return 2
    print(f"[tts] 载入 {MODEL}")
    model = VoxCPM.from_pretrained(str(MODEL), load_denoiser=False)
    sr = model.tts_model.sample_rate
    print(f"[tts] sample_rate={sr}")

    # 第一句靠音色描述定型，之后用第一句成品当参考音，锁住六章音色
    ref = out_dir / "vo_1.wav"
    ref = ref if ref.exists() else None
    for ch in todo:
        length = float(ch.get("seconds") or 10.0)
        room = length - LEAD - 0.5
        best = None
        for k in range(max(1, a.takes)):
            kw = {"reference_wav_path": str(ref)} if ref else {}
            wav = model.generate(str(ch["vo"]) if ref else VOICE + str(ch["vo"]),
                                 cfg_value=a.cfg, inference_timesteps=a.steps, **kw)
            cand = out_dir / f"_cand_{ch['id']}_{k}.wav"
            sf.write(cand, np.asarray(wav), sr)
            d = dur(cand)
            score = abs(d - room * 0.85)   # 填到窗口八成，别太快也别顶到下一章
            if best is None or score < best[0]:
                best = (score, cand, d)
            print(f"  #{ch['id']} take{k} {d:.2f}s")
        _, cand, d = best
        final = out_dir / f"vo_{ch['id']}.wav"
        cand.replace(final)
        for p in out_dir.glob(f"_cand_{ch['id']}_*.wav"):
            p.unlink()
        # 超窗的句子轻微加速（最多 12%），避免句尾被下一章切掉
        if d > room + 0.05 and shutil.which("ffmpeg"):
            speed = min(1.12, d / room)
            fixed = out_dir / f"_fix_{ch['id']}.wav"
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(final),
                            "-filter:a", f"atempo={speed:.3f}", str(fixed)],
                           check=True, timeout=600)
            fixed.replace(final)
            d = dur(final)
        if ref is None:
            ref = final
        fit = "ok" if d <= room else f"超 {d - room:.2f}s"
        print(f"[tts] #{ch['id']} {ch.get('chapter', '')} 人声 {d:.2f}s / 窗口 {room:.2f}s {fit}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
