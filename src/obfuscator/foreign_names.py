# -*- coding: utf-8 -*-
"""动态收集外部对象的方法名，防止类方法重命名撞名。

构建时导入 pygame 与标准库，收集其模块与常用类的全部公开属性名。
这些名字一律不参与类方法重命名，避免 `rect.move()`、`mixer.pause()`、
`cond.wait()` 这类外部对象调用被改名后崩溃。

导入 pygame 会连带触发 pkg_resources 扫描整个 site-packages（数秒），
因此结果按「解释器版本 + pygame 版本」缓存到临时目录，重复构建不再
重复支付这笔开销。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
from typing import Optional, Set

_IDENT = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')

_CACHE: Optional[Set[str]] = None


def _pygame_stamp() -> str:
    """pygame 安装戳（包入口大小 + 修改时间）。

    用 find_spec + stat 取戳（几十毫秒），避免 importlib.metadata 首次
    导入的 0.5s 开销；升级 pygame 后戳变化即缓存失效。
    """
    try:
        from importlib.util import find_spec
        spec = find_spec('pygame')
        if spec is None or not spec.origin:
            return 'none'
        info = os.stat(spec.origin)
        return f'{info.st_size}:{info.st_mtime_ns}'
    except Exception:
        return 'none'


def _cache_path() -> str:
    key = hashlib.sha1(
        f"{sys.version_info[:3]}|{_pygame_stamp()}|{sys.prefix}"
        .encode('utf-8')).hexdigest()[:16]
    return os.path.join(tempfile.gettempdir(), 'scratch-converter',
                        f'obf_foreign_names_{key}.json')


def _load_cache(path: str) -> Optional[Set[str]]:
    try:
        with open(path, encoding='utf-8') as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    if isinstance(data, list) and all(isinstance(item, str)
                                      for item in data):
        return set(data)
    return None


def _save_cache(path: str, names: Set[str]) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f'{path}.{os.getpid()}.tmp'
        with open(tmp, 'w', encoding='utf-8') as handle:
            json.dump(sorted(names), handle)
        os.replace(tmp, path)
    except OSError:
        pass


def collect_foreign_method_names() -> Set[str]:
    global _CACHE
    if _CACHE is None:
        path = _cache_path()
        names = _load_cache(path)
        if names is None:
            names = _collect()
            _save_cache(path, names)
        _CACHE = names
    return set(_CACHE)


def _collect() -> Set[str]:
    names: Set[str] = set()

    def absorb(obj) -> None:
        try:
            attrs = dir(obj)
        except Exception:
            return
        for attr in attrs:
            if not attr.startswith('_') and _IDENT.match(attr):
                names.add(attr)

    # 标准库模块与关键类
    modules = [
        'os', 'os.path', 'sys', 're', 'math', 'random', 'time', 'json',
        'io', 'base64', 'argparse', 'threading', 'functools', 'heapq',
        'decimal', 'array', 'hashlib', 'hmac', 'zlib', 'shutil',
        'tempfile', 'atexit', 'builtins', 'collections', 'types',
        'traceback', 'contextlib', 'operator', 'string', 'struct',
        'itertools', 'subprocess', 'socket', 'ssl', 'platform',
    ]
    for mod_name in modules:
        try:
            absorb(__import__(mod_name, fromlist=['*']))
        except Exception:
            pass

    classes = [
        # 标准库对象
        'threading.Thread', 'threading.Condition', 'threading.Event',
        'threading.Lock', 'threading.RLock', 'threading.Timer',
        'threading.local', 're.Pattern', 're.Match',
        'io.BytesIO', 'io.StringIO', 'io.IOBase', 'io.FileIO',
        'os.PathLike', 'argparse.ArgumentParser',
        'collections.deque', 'collections.OrderedDict',
        'decimal.Decimal', 'array.array',
        # pygame 模块与其常用类
        'pygame', 'pygame.mixer', 'pygame.mixer.music', 'pygame.display',
        'pygame.event', 'pygame.key', 'pygame.mouse', 'pygame.joystick',
        'pygame.draw', 'pygame.image', 'pygame.transform', 'pygame.scrap',
        'pygame.time', 'pygame.font', 'pygame.rect', 'pygame.surface',
        'pygame.cursors', 'pygame.midi', 'pygame.touch', 'pygame.freetype',
        'pygame.Rect', 'pygame.Surface', 'pygame.font.Font',
        'pygame.time.Clock', 'pygame.mixer.Sound', 'pygame.mixer.Channel',
        'pygame.joystick.Joystick', 'pygame.event.Event',
        'pygame.sprite.Sprite', 'pygame.sprite.Group',
        'pygame.freetype.Font', 'pygame.math.Vector2',
    ]
    for path in classes:
        try:
            obj = __import__(path, fromlist=['*'])
            absorb(obj)
            # pygame.mixer.music 这类子模块顺便收集
            for sub in ('music', 'Sound', 'Channel', 'Font', 'Clock',
                        'Rect', 'Surface', 'Event', 'Vector2'):
                try:
                    absorb(getattr(obj, sub))
                except Exception:
                    pass
        except Exception:
            pass

    return names
