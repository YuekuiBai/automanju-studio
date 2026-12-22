"""本地生图/生视频的全局排队：同一张卡串行执行，给前端提供排队位置与等待预估。"""
from __future__ import annotations

import itertools
import threading
import time

_COND = threading.Condition()
_seq = itertools.count(1)
_queue: list[dict] = []
_run: dict | None = None
# 单任务平均耗时（秒）：按实测起步，之后用指数滑动平均随机器负载收敛
_avg = {"image": 18.0, "video": 380.0}
_ALPHA = 0.3


class Abandoned(RuntimeError):
    """项目在排队期间被取消：直接踢出队列，不再白占一次 GPU。"""


def abandon(pid: str) -> int:
    """取消某个项目还在排队的票据；已经在跑的由流水线自己在检查点退出。"""
    global _run
    if not pid:
        return 0
    with _COND:
        kept = [t for t in _queue if t["pid"] != pid]
        dropped = len(_queue) - len(kept)
        for t in _queue:
            if t["pid"] == pid:
                t["cancelled"] = True
        _queue[:] = kept
        if _run and _run["ticket"]["pid"] == pid:
            _run["ticket"]["cancelled"] = True
        _COND.notify_all()
    return dropped


def acquire(kind: str, pid: str = "", label: str = "") -> dict:
    """排队等 GPU；返回票据，调用方必须在 finally 里 release。"""
    global _run
    ticket = {"id": next(_seq), "kind": kind, "pid": pid, "label": label, "at": time.time()}
    with _COND:
        _queue.append(ticket)
        while True:
            if ticket.get("cancelled"):
                if ticket in _queue:
                    _queue.remove(ticket)
                _COND.notify_all()
                raise Abandoned("已取消")
            if _run is None and _queue and _queue[0]["id"] == ticket["id"]:
                break
            _COND.wait()
        _queue.pop(0)
        _run = {"ticket": ticket, "start": time.time()}
    return ticket


def release(kind: str) -> None:
    global _run
    with _COND:
        if _run:
            elapsed = time.time() - _run["start"]
            if elapsed >= 3:
                _avg[kind] = round((1 - _ALPHA) * _avg[kind] + _ALPHA * elapsed, 1)
            _run = None
        _COND.notify_all()


def _remain(now: float) -> float:
    """当前在跑任务还剩多久（超过均值就按 0 算，避免估时无限膨胀）。"""
    if not _run:
        return 0.0
    kind = _run["ticket"]["kind"]
    return max(0.0, _avg[kind] - (now - _run["start"]))


def snapshot(pid: str = "") -> dict:
    """全局队列快照；带 pid 时额外给出该项目的排队位置与预计等待秒数。"""
    now = time.time()
    waiting = {"image": 0, "video": 0}
    for t in _queue:
        waiting[t["kind"]] = waiting.get(t["kind"], 0) + 1
    data: dict = {
        "running": ({"kind": _run["ticket"]["kind"], "pid": _run["ticket"]["pid"],
                     "label": _run["ticket"]["label"],
                     "for": round(now - _run["start"], 1)} if _run else None),
        "waiting": len(_queue),
        "waiting_by_kind": waiting,
        "avg": dict(_avg),
        "eta": round(_remain(now) + sum(_avg[t["kind"]] for t in _queue), 1),
    }
    if pid:
        project: dict = {"ahead": None, "eta": None, "running": False,
                         "ahead_image": 0, "ahead_video": 0}
        if _run and _run["ticket"]["pid"] == pid:
            project.update(ahead=0, eta=round(_remain(now), 1), running=True,
                           kind=_run["ticket"]["kind"])
        else:
            ticket = next((t for t in _queue if t["pid"] == pid), None)
            if ticket:
                idx = _queue.index(ticket)
                ahead_tasks = _queue[:idx] + ([_run["ticket"]] if _run else [])
                project.update(
                    ahead=idx + (1 if _run else 0),
                    ahead_image=sum(1 for t in ahead_tasks if t["kind"] == "image"),
                    ahead_video=sum(1 for t in ahead_tasks if t["kind"] == "video"),
                    eta=round(_remain(now) + sum(_avg[t["kind"]] for t in _queue[:idx]), 1),
                    kind=ticket["kind"],
                )
        data["project"] = project
    return data
