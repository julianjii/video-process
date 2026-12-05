# -*- coding: utf-8 -*-
"""任务调度中心：每个功能页各自一个 TaskRunner，日志与进度按发起页路由。

主窗口与单功能窗口各持有一个 TaskHub。不同功能页的任务可以**并行执行**
（例如「音频批量转字幕」在跑时仍可执行「时间线计算器」），
同一功能页同时只允许一个任务（重复点击会被拒绝）；
后台线程产生的日志、进度与结果都回传给**发起任务的功能页**。
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional

from PyQt6.QtCore import QObject

from ..core.models import LogLevel, ProgressInfo, Settings, TaskResult
from ..param_spec import ToolDefinition
from .tasks import TaskRunner

#: 兜底日志回调：(message, level) -> None，通常写到系统日志
LogCallback = Callable[[str, LogLevel], None]


class _Slot:
    """一个在跑的任务：执行器 + 发起页。"""

    __slots__ = ("runner", "owner")

    def __init__(self, runner: TaskRunner, owner: object) -> None:
        self.runner = runner
        self.owner = owner


class TaskHub(QObject):
    """管理多个并行后台任务，并把输出路由到各自的发起页。"""

    def __init__(
        self,
        log_fallback: Optional[LogCallback] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._fallback: LogCallback = log_fallback or (lambda _m, _l: None)
        #: id(runner) -> 在跑的任务
        self._slots: Dict[int, _Slot] = {}
        #: 已占位但还没启动（或同步执行中）的功能页
        self._reserved: List[object] = []

    # ------------------------------------------------------------------
    # 状态查询
    # ------------------------------------------------------------------
    @property
    def running(self) -> bool:
        return bool(self._slots)

    @property
    def running_count(self) -> int:
        return len(self._slots)

    @property
    def running_titles(self) -> List[str]:
        titles: List[str] = []
        for slot in self._slots.values():
            title = getattr(
                getattr(slot.owner, "definition", None), "title", ""
            )
            if title:
                titles.append(title)
        return titles

    @property
    def running_label(self) -> str:
        """状态栏显示的运行摘要。"""
        titles = self.running_titles
        if not titles:
            return ""
        if len(titles) == 1:
            return titles[0]
        return f"{titles[0]} 等 {len(titles)} 个任务"

    @property
    def owners(self) -> List[object]:
        """正在运行的任务的发起页。"""
        return [
            slot.owner for slot in self._slots.values()
            if slot.owner is not None
        ]

    def has_task(self, page: object) -> bool:
        """该功能页是否有后台任务在跑。"""
        return any(slot.owner is page for slot in self._slots.values())

    def is_cancelled(self, page: Optional[object] = None) -> bool:
        """page 为 None 时任一任务被请求停止即返回 True。"""
        for slot in self._slots.values():
            if page is not None and slot.owner is not page:
                continue
            if slot.runner.is_cancelled():
                return True
        return False

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def reserve(self, page: object) -> bool:
        """占位：同一功能页已有任务在跑时返回 False。"""
        if any(item is page for item in self._reserved):
            return False
        self._reserved.append(page)
        return True

    def release(self, page: object) -> None:
        """释放占位（同步任务结束或启动失败时调用）。"""
        self._reserved = [item for item in self._reserved if item is not page]

    def start(
        self,
        page: object,
        definition: ToolDefinition,
        values: Dict[str, Any],
        settings: Settings,
    ) -> bool:
        """启动后台任务；启动失败时释放占位。"""
        slot = _Slot(TaskRunner(self), page)
        runner = slot.runner
        runner.logRequested.connect(
            lambda message, level, s=slot: self._on_log(s, message, level)
        )
        runner.progressChanged.connect(
            lambda info, s=slot: self._on_progress(s, info)
        )
        runner.linkAdded.connect(lambda link, s=slot: self._on_link(s, link))
        runner.finished.connect(
            lambda result, s=slot: self._on_finished(s, result)
        )

        self._slots[id(runner)] = slot
        if runner.start(definition, values, settings):
            return True
        self._slots.pop(id(runner), None)
        runner.deleteLater()
        self.release(page)
        return False

    def cancel(self, page: Optional[object] = None) -> int:
        """请求停止：page 为 None 时停止全部任务；返回受影响的任务数。"""
        count = 0
        for slot in self._slots.values():
            if page is not None and slot.owner is not page:
                continue
            slot.runner.cancel()
            count += 1
        return count

    def wait(self, msecs: int = 3000) -> None:
        """等待所有后台线程退出（关闭窗口前调用，避免留下 ffmpeg 孤儿进程）。"""
        deadline = time.monotonic() + max(0, msecs) / 1000
        for slot in list(self._slots.values()):
            remaining = int(max(0.0, deadline - time.monotonic()) * 1000)
            slot.runner.wait(remaining)

    # ------------------------------------------------------------------
    # 信号路由
    # ------------------------------------------------------------------
    def _on_log(self, slot: _Slot, message: str, level: LogLevel) -> None:
        owner = slot.owner
        if owner is not None:
            owner.log_message(message, level)  # type: ignore[attr-defined]
        else:
            self._fallback(str(message), level)

    def _on_progress(self, slot: _Slot, info: ProgressInfo) -> None:
        owner = slot.owner
        if owner is not None:
            owner.update_progress(info)  # type: ignore[attr-defined]

    def _on_link(self, slot: _Slot, link: str) -> None:
        """实时链接直接交给发起页的面板追加显示。"""
        owner = slot.owner
        if owner is not None:
            owner.add_link(link)  # type: ignore[attr-defined]

    def _on_finished(self, slot: _Slot, result: TaskResult) -> None:
        self._slots.pop(id(slot.runner), None)
        owner = slot.owner
        if owner is not None:
            owner.finish_task(result)  # type: ignore[attr-defined]
            return
        level = LogLevel.SUCCESS if result.success else LogLevel.ERROR
        if result.message:
            self._fallback(result.message, level)
