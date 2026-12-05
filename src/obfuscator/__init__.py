# -*- coding: utf-8 -*-
"""SB3 -> 混淆 Python 单向转换器。

流程：

1. 读取 SB3 与资产；
2. IR 常量折叠（可选）；
3. 生成常规 Python；
4. AST 混淆（重命名、属性派发表、字符串加密表、垃圾代码、函数簇拆分）；
5. 编译成 code object；
6. 与资产一起 marshal -> zlib -> 分段 HMAC-SHA256 -> 密钥流异或 -> base85；
7. 生成极小加载器：密钥分裂 + 反调试探针 + 函数簇懒加载 +
   虚拟资产文件系统（内嵌模式不落盘）。

注意：任何纯 Python 本地混淆都无法做到“不可破解”。本工具的目标是显著提高
阅读、搜索与直接复用源码的成本，同时保持项目可正常运行。终极强度请配合
原生编译（Cython/Nuitka）与许可证体系（见 docs/obfuscator-hardening.md）。
"""

from __future__ import annotations

import ast
import hashlib
import os
import random
from dataclasses import dataclass
from typing import Dict, Optional, Set

from ir import ProjectIR
from python_generator import PythonGenerator
from scratch_vm import load_project

from .ast_obf import obfuscate_module
from .folding import fold_project
from .foreign_names import collect_foreign_method_names
from .payload import build_payload, compile_module, loader_source

__version__ = "3.3.0"


class ObfuscationError(Exception):
    """混淆导出失败"""


@dataclass
class ObfuscationResult:
    output: str
    asset_count: int
    embedded_assets: bool
    size: int
    folded: bool
    clusters: int
    strings: int
    decoy_clusters: int = 0


def _asset_names(project: ProjectIR) -> Set[str]:
    names = set()
    for sprite in project.sprites:
        for costume in sprite.costumes or ():
            name = costume.get('md5ext')
            if name:
                names.add(os.path.basename(name))
        for sound in sprite.sounds or ():
            name = sound.get('md5ext')
            if name:
                names.add(os.path.basename(name))
    return names


def _read_assets(assets_dir: str, names: Set[str]) -> Dict[str, bytes]:
    assets = {}
    for name in sorted(names):
        path = os.path.join(assets_dir, name)
        if not os.path.isfile(path):
            raise ObfuscationError(f"缺少资产文件: {name}")
        with open(path, 'rb') as handle:
            assets[name] = handle.read()
    return assets


def _mangle_assets(assets: Dict[str, bytes], seed) -> Dict[str, bytes]:
    """资产内容重构：语义等价但字节与原始文件不一致。

    - SVG: XML 规范化重序列化（属性排序、文本规范化）；
    - PNG: 在 IHDR 后插入随机内容的 tEXt 块；
    - WAV: 在末尾追加随机 LIST/INFO 块；
    - MP3: 追加 ID3v1 标签。

    解析失败的格式回退为原始字节，保证运行不受影响。
    """
    rng = random.Random(seed)

    def png(data: bytes) -> bytes:
        import struct
        import zlib
        if not data.startswith(b'\x89PNG\r\n\x1a\n'):
            return data
        # IHDR 固定长度 13，data 块总长 4+4+13+4
        ihdr_end = 8 + 25
        if len(data) < ihdr_end or data[12:16] != b'IHDR':
            return data
        text = f"generator:{rng.randrange(16 ** 16):016x}".encode('ascii')
        chunk = (struct.pack('>I', len(text)) + b'tEXt' + text
                 + struct.pack('>I', zlib.crc32(b'tEXt' + text) & 0xFFFFFFFF))
        return data[:ihdr_end] + chunk + data[ihdr_end:]

    def svg(data: bytes) -> bytes:
        import xml.etree.ElementTree as ET
        try:
            return ET.canonicalize(
                data.decode('utf-8'), strip_text=True).encode('utf-8')
        except Exception:
            return data

    def wav(data: bytes) -> bytes:
        if len(data) < 44 or data[:4] != b'RIFF' or data[8:12] != b'WAVE':
            return data
        info = (f"INFOICMT\x1a\x00\x00\x00converter{rng.randrange(16 ** 16):016x}"
                .encode('ascii'))
        return data + b'LIST' + len(info).to_bytes(4, 'little') + info

    def mp3(data: bytes) -> bytes:
        if len(data) < 128:
            return data
        tag = bytearray(128)
        tag[:3] = b'TAG'
        title = f"c{rng.randrange(16 ** 12):012x}".encode('ascii')[:30]
        tag[3:3 + len(title)] = title
        return data + bytes(tag)

    handlers = {'png': png, 'svg': svg, 'wav': wav, 'mp3': mp3}
    result: Dict[str, bytes] = {}
    for name, data in assets.items():
        handler = handlers.get(name.rsplit('.', 1)[-1].lower())
        if handler:
            try:
                result[name] = handler(data)
            except Exception:
                result[name] = data
        else:
            result[name] = data
    return result


def _rename_assets(project: ProjectIR, assets: Dict[str, bytes],
                   seed) -> Dict[str, bytes]:
    """把 md5ext 资产名替换为 a_<hex>.<ext>，抹除资产身份"""
    rng = random.Random(seed)
    mapping: Dict[str, str] = {}
    renamed: Dict[str, bytes] = {}
    used = set()
    for old in sorted(assets):
        extension = old.rsplit('.', 1)[-1]
        while True:
            new = f"a_{rng.randrange(16 ** 10):010x}.{extension}"
            if new not in used:
                used.add(new)
                break
        mapping[old] = new
        renamed[new] = assets[old]
    if mapping:
        for sprite in project.sprites:
            for costume in sprite.costumes or ():
                old = costume.get('md5ext')
                if old in mapping:
                    costume['md5ext'] = mapping[old]
                    costume['assetId'] = mapping[old].rsplit('.', 1)[0]
            for sound in sprite.sounds or ():
                old = sound.get('md5ext')
                if old in mapping:
                    sound['md5ext'] = mapping[old]
                    sound['assetId'] = mapping[old].rsplit('.', 1)[0]
    return renamed


def _scrub_runtime_labels(code: str) -> str:
    """只替换运行时自己的标识，不碰用户字符串"""
    replacements = (
        ('Scratch 3.0 Runtime ', 'Studio Runtime '),
        ('[runtime] Scratch 3 运行时 v', '[runtime] 运行时 v'),
        ("'Scratch 3.0 runtime'", "'runtime'"),
        ('Scratch 3.0 / TurboWarp -> Python 转换代码', ''),
        ('由 scratch-converter 自动生成', ''),
        ('TurboWarp高级选项', '高级选项'),
    )
    for old, new in replacements:
        code = code.replace(old, new)
    # 混淆版不提供 --trace，避免运行时打印原始脚本/自制积木名
    code = code.replace(
        "    parser.add_argument('--trace', action='store_true', "
        "help='打印事件/脚本/过程调用')\n", "")
    code = code.replace("trace=args.trace", "trace=False")
    return code


def _load_license_binding(license_file: str, license_pubkey: str,
                          license_fp: str) -> Tuple[bytes, bytes, bytes]:
    """读取并验签许可证文件，结合目标机器指纹返回绑定三元组。

    指纹**不在许可证里**（0.13.4 起由构建参数传入，开发者保管）——
    产物与许可证均可公开分发，离线复算 K' 因缺少 fp 而不可行。
    生成端用清晰报错（这是开发者操作，不是攻击现场）。
    """
    from .license import LicenseError, verify_license, check_expiry
    with open(license_file, encoding='ascii') as handle:
        text = handle.read()
    pubkey_bytes = bytes.fromhex(license_pubkey)
    try:
        data, payload, sig = verify_license(pubkey_bytes, text)
    except LicenseError as exc:
        raise ObfuscationError(f"许可证无效: {exc}") from exc
    try:
        check_expiry(data)
    except LicenseError as exc:
        raise ObfuscationError(f"许可证无效: {exc}") from exc
    try:
        fp_bytes = bytes.fromhex(license_fp)
        if len(fp_bytes) != 32:
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise ObfuscationError(
            "--license-fp 必须是 64 位十六进制字符（用 obfuscator.license "
            "fingerprint 在目标机上获取）") from exc
    return payload, sig, fp_bytes


def obfuscate_sb3(input_path: str,
                  output_path: Optional[str] = None,
                  embed_assets: bool = True,
                  fold: bool = True,
                  seed: Optional[int] = None,
                  license_file: Optional[str] = None,
                  license_pubkey: Optional[str] = None,
                  license_fp: Optional[str] = None,
                  native: bool = False) -> ObfuscationResult:
    """把 .sb3 转换为混淆后的单文件 Python。

    Args:
        input_path: .sb3/.json 输入
        output_path: 输出 .py；默认 <输入名>_obf.py（native 模式为目录）
        embed_assets: True 时资产写入加密载荷，运行时通过虚拟文件系统
            按需解密（不落盘）；False 时导出到 <输出名>_assets/
        fold: 是否进行常量折叠与恒定条件简化
        seed: 混淆随机种子（None 表示每次不同）
        license_file: Tier 2 许可证文件路径（b64(payload).b64(sig)）；
            提供 license_file 时必须同时提供 license_pubkey 与 license_fp
        license_pubkey: Ed25519 公钥 hex；许可证内容与机器指纹参与主密钥
            派生，机器/许可证不对则产物无法运行。指纹不在许可证与产物中
            （离线复算 K' 不可行），由开发者构建时提供
        license_fp: 目标机器指纹 hex（obfuscator.license fingerprint 输出），
            与许可证文件分离保管，勿随产物分发
        native: Tier 2 原生编译模式——loader 用 Cython 编译为 .pyd，
            输出 <输出名>_native/ 目录（main.py 壳 + core 扩展）

    Returns:
        ObfuscationResult（native 模式 output 为目录）
    """
    input_path = os.path.abspath(input_path)
    if not os.path.exists(input_path):
        raise ObfuscationError(f"输入文件不存在: {input_path}")
    if license_file is None:
        if license_pubkey is not None or license_fp is not None:
            raise ObfuscationError(
                "license_file、license_pubkey 与 license_fp 必须同时提供")
        license_binding = None
    else:
        if license_pubkey is None or license_fp is None:
            raise ObfuscationError(
                "license_file、license_pubkey 与 license_fp 必须同时提供")
        license_binding = _load_license_binding(
            os.path.abspath(license_file), license_pubkey, license_fp)
    if output_path is None:
        stem = os.path.splitext(os.path.basename(input_path))[0]
        suffix = '_obf_native' if native else '_obf'
        output_path = os.path.join(os.path.dirname(input_path),
                                   stem + suffix)
    output_path = os.path.abspath(output_path)

    loaded = load_project(input_path)
    try:
        project = loaded.project
        if fold:
            fold_project(project)

        names = _asset_names(project)
        raw_assets = _read_assets(loaded.assets_dir, names)
        if embed_assets:
            payload_assets = _rename_assets(
                project, _mangle_assets(raw_assets, seed), seed)
        else:
            payload_assets = {}

        code = PythonGenerator().generate_project(project)
        code = _scrub_runtime_labels(code)
        try:
            tree = ast.parse(code, filename='<generated>')
        except SyntaxError as error:
            raise ObfuscationError(f"生成代码语法错误: {error}") from error

        # 第一层：源码级预混淆——抹装饰器、恒定折叠/内联、局部变量名
        # 混淆（含运行时模板）、注入假结构。进入后续管线的已经不是
        # 原始生成的 Python。
        from .first_pass import pre_obfuscate
        pre_obfuscate(tree, seed)

        result = obfuscate_module(tree, seed,
                                  foreign_names=collect_foreign_method_names())
        # D4：native 下 stage1 与真簇直接编译进 game 扩展，不再生成
        # marshal 字节码段。
        stage1_code = None if native else compile_module(result.tree, seed)

        spec = build_payload(
            stage1_code,
            [] if native else result.clusters,
            result.str_entries, payload_assets, seed,
            license=license_binding,
            tokens=result.str_tokens,
            native=native)
        asset_dir_name = (
            os.path.splitext(os.path.basename(output_path))[0] + '_assets')
        source = loader_source(
            spec,
            main_name=result.main_name,
            strtable_name=result.strtable_name,
            cluster_helper=result.cluster_helper,
            asset_helper='__al__',
            embed_assets=embed_assets,
            asset_dir=asset_dir_name,
            seed=seed,
            frame_check=not native,
            self_hash=not native,
            selfcheck_salt=spec.recipe.license_bind or b'',
            decoy_entries=() if native else result.decoy_entries,
            native=native)

        if native:
            from .native import (assemble_game_source, build_native,
                                 game_preamble)
            # D4：stage1 已含全部函数/类，只需把簇里的真实 main 追加
            # 覆盖 trampoline；诱饵簇含随机打乱基类的类定义，且其判据
            # 在 native 下不适用，不参与编译。
            game_body = assemble_game_source(
                ast.unparse(result.tree), result.clusters, result.main_name)
            # Cython 需要显式知道运行期由加载器注入/纯 Python 才解析的
            # 全局名（strtable、cluster_helper 等），并恢复被隐藏的模块
            # import；前缀只影响编译期的名字解析。
            game_source = game_preamble(game_body) + "\n" + game_body
            build_dir = build_native(source, output_path, seed,
                                     game_source=game_source)
            return ObfuscationResult(
                output=build_dir,
                asset_count=len(names),
                embedded_assets=embed_assets and bool(raw_assets),
                size=sum(os.path.getsize(os.path.join(root, f))
                         for root, _, files in os.walk(build_dir)
                         for f in files),
                folded=fold,
                clusters=len(result.clusters),
                strings=len(result.str_entries),
            )

        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        with open(output_path, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(source)

        if not embed_assets and raw_assets:
            target_dir = os.path.join(os.path.dirname(output_path),
                                      asset_dir_name)
            os.makedirs(target_dir, exist_ok=True)
            for name, content in raw_assets.items():
                with open(os.path.join(target_dir, name), 'wb') as handle:
                    handle.write(content)

        return ObfuscationResult(
            output=output_path,
            asset_count=len(names),
            embedded_assets=embed_assets and bool(raw_assets),
            size=os.path.getsize(output_path),
            folded=fold,
            clusters=len(result.clusters),
            strings=len(result.str_entries),
            decoy_clusters=result.decoy_count,
        )
    finally:
        loaded.close()


__all__ = [
    "obfuscate_sb3",
    "ObfuscationResult",
    "ObfuscationError",
    "__version__",
]
