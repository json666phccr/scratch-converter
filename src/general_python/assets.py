# -*- coding: utf-8 -*-

"""默认造型与背景资源（通用模式生成的最小可运行项目）。"""



import hashlib

from typing import Any, Dict, Tuple



DEFAULT_COSTUME_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" '
    'viewBox="0 0 64 64">'
    '<rect x="4" y="4" width="56" height="56" rx="14" fill="#3b7ddd"/>'
    '<text x="32" y="43" font-family="Arial,Helvetica,sans-serif" '
    'font-size="26" font-weight="bold" fill="#ffffff" '
    'text-anchor="middle">Py</text>'
    '</svg>'
).encode('utf-8')


DEFAULT_BACKDROP_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="480" height="360" '
    'viewBox="0 0 480 360">'
    '<rect width="480" height="360" fill="#ffffff"/>'
    '</svg>'
).encode('utf-8')

def default_costume() -> Tuple[Dict[str, Any], Dict[str, bytes]]:
    """生成一个默认造型（蓝色圆角方块 + Py），并返回需要写入sb3的资源"""
    digest = hashlib.md5(DEFAULT_COSTUME_SVG).hexdigest()
    costume = {
        'name': 'python',
        'assetId': digest,
        'md5ext': f'{digest}.svg',
        'dataFormat': 'svg',
        'bitmapResolution': 1,
        'rotationCenterX': 32,
        'rotationCenterY': 32,
    }
    return costume, {f'{digest}.svg': DEFAULT_COSTUME_SVG}



def default_backdrop() -> Tuple[Dict[str, Any], Dict[str, bytes]]:
    """生成一个纯白默认背景，保证项目在 Scratch 里能正常打开"""
    digest = hashlib.md5(DEFAULT_BACKDROP_SVG).hexdigest()
    costume = {
        'name': 'backdrop1',
        'assetId': digest,
        'md5ext': f'{digest}.svg',
        'dataFormat': 'svg',
        'bitmapResolution': 1,
        'rotationCenterX': 240,
        'rotationCenterY': 180,
    }
    return costume, {f'{digest}.svg': DEFAULT_BACKDROP_SVG}

