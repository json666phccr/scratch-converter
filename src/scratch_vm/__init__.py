# -*- coding: utf-8 -*-
"""Scratch VM：读取 sb3、解释执行、命令行与可视化调试。

基本用法::

    from scratch_vm import run_project
    result = run_project("game.sb3", headless=True, max_frames=60)
    print(result["variables"])

命令行::

    python -m scratch_vm game.sb3 --debug
"""

from __future__ import annotations

from typing import Optional

from .debugger import DebugController
from .extensions import ExtensionLoadError
from .interpreter import VMInterpreter
from .loader import LoadedProject, LoadError, load_project
from .module import RuntimeModule, build_module

__version__ = "0.16.0"

__all__ = [
    "run_project",
    "load_project",
    "build_module",
    "VMInterpreter",
    "DebugController",
    "LoadedProject",
    "LoadError",
    "ExtensionLoadError",
    "RuntimeModule",
    "__version__",
]


def run_project(path: str,
                headless: bool = True,
                max_frames: Optional[int] = None,
                max_seconds: Optional[float] = None,
                debug: bool = False,
                overlay: bool = False,
                trace: Optional[int] = None,
                watch: Optional[list] = None,
                *, extensions=None, source_map=None, source_texts=None, breakpoints=(),
                trace_size=2000, trace_print=False, pause_on_start=False, error_output=None,
                **options) -> dict:
    """加载并运行项目，返回运行快照。

    Args:
        path: .sb3/.zip/.json
        headless: 无窗口模式
        max_frames: 运行帧数上限
        max_seconds: 运行秒数上限
        debug: 是否启用交互调试（断点命中时暂停）
        overlay: 是否启用窗口内调试面板（headless 下自动关闭）
        trace: 返回最近 N 条执行记录
        watch: 运行结束后求值的表达式列表（如 ``["score"]``）
        **options: 透传给 ``ScratchRuntime`` 的选项

    Returns:
        ``{"frames", "elapsed", "stats", "variables", "errors"}``
        （指定 ``trace`` / ``watch`` 时额外包含 ``"trace"`` / ``"watches"``）
    """
    with load_project(path, source_map=source_map, source_texts=source_texts) as loaded:
        module = build_module(loaded.project, loaded.assets_dir)
        runtime = module.create_runtime(
            headless=headless, assets_dir=loaded.assets_dir, **options)
        controller = None
        try:
            interpreter = VMInterpreter(loaded.project, module, runtime,
                                        extensions=extensions)
            controller = DebugController(interpreter, runtime, loaded.project,
                                         trace_size=trace_size, trace_print=trace_print,
                                         source_map=loaded.source_map,
                                         source_texts=loaded.source_texts, error_output=error_output)
            controller.interactive = bool(debug)
            interpreter.debug = controller
            for kind, value in breakpoints:
                controller.add_breakpoint(kind, value)
            for expression in (watch or []):
                controller.add_watch(expression)

            panel = None
            if overlay and not headless:
                from .overlay import DebugOverlay
                panel = DebugOverlay(runtime, controller, enabled=True)
            module.create_sprites(runtime)
            if pause_on_start:
                controller.pause()
            if debug:
                from .cli import CommandShell
                CommandShell(controller, runtime, panel).start()
            runtime.start(max_frames=max_frames, max_seconds=max_seconds)
        finally:
            if controller is not None:
                controller.shutdown()
            runtime.shutdown()
        result = {
            "frames": runtime.frame,
            "elapsed": runtime.elapsed(),
            "stats": controller.stats_report(),
            "variables": controller.dump_variables(),
            "errors": list(controller.errors),
        }
        if trace:
            result["trace"] = controller.recent_trace(trace)
        if watch:
            result["watches"] = controller.eval_watches()
        return result
