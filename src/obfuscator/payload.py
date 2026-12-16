# -*- coding: utf-8 -*-
"""混淆载荷与加载器生成 v2.4（多态壳 + 反形状解析）。

与 v2.0/v2.1 的本质区别：**每次导出的加密配方都不同**。压缩算法、编码、
哈希族、密钥派生形式、密钥流布局、段标识、分段表形态、片段算术混合全部
逐次随机，加载器按同一配方生成。通用解包脚本依赖的固定结构特征
（8 个整型片段常量、固定 sid 锚点、固定算法组合）不复存在——逆向者
必须逐个产物分析其加载器，无法一份脚本通吃。

v2.4 追加（对抗"表达式形状解析器"——解析 `fromhex/getattr/decompress`
等结构提取配方的那类工具）：

- **字符串常量运行时构造**：加载器内所有字符串一律 `chr` 码 join，
  不再出现 `bytes.fromhex('...')` 形状；
- **KDF 10 形态 / 密钥流 4 布局 / 字符串链 4 拼接 / 片段两种混合式**；
- **sid 长度随机化**；
- **源码前缀自校验**：探针与密钥派生所在的加载器前缀参与哈希比对，
  patch 即 Silent Corrupt（Tier 1）；
- **SCRATCH_OBF_DEBUG=1** 输出诊断（区分工具自身故障与攻击腐蚀）。

安全结构：

- **密钥分裂 + 算术混合**：8 个 64 位片段中若干由其他片段派生；
- **多态配方**：压缩 zlib/bz2/lzma、编码 b85/b64、哈希族 6 种；
- **随机段标识**：段名每次导出随机化，无固定锚点；
- **段密钥链式派生**：key_i = KDF(prev_plain_digest, sid_i)；
- **分段 HMAC**：每段独立 salt + HMAC 完整性标签；
- **builtins 完整性探针**：exec/compile/__import__/marshal.loads
  被 Python 层替换即 Silent Corrupt；
- **函数簇懒加载**：类与 main 入末簇；
- **虚拟资产文件系统** + 字符串表 tuple 化；
- **D3 防御状态参与密钥派生**：探针/版本/自校验/内存摘要汇总为
  `_okv()` 字节串，参与根密钥最终化，删除检查即密钥错误；
- **D4 native 全量编译**：stage1 与簇里的真实 main 拼成 game 扩展，
  加载器导入后注入 Vault/命名空间；
- **D6 逐调用点令牌**：字符串引用为 `(idx, token)`，每个调用点独立
  派生密钥流，同一字符串多处出现即多份密文。
"""

from __future__ import annotations

import base64
import bz2
import hashlib
import hmac
import lzma
import marshal
import os
import random
import sys
import zlib
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

_DEBUG_MODULES = ('pdb', 'pydevd', 'ptvsd', 'debugpy', 'frida')
_INJECTED_MODULES = (
    'math', 'time', 'random', 're', 'array', 'decimal', 'os', 'io',
    'base64', 'argparse', 'threading', 'json', 'functools', 'heapq',
    '_thread', 'pygame',
)
# 只用 CPython `_hashlib`（OpenSSL C 绑定）可提供的哈希族：加载器直调
# C 级构造函数，Python 层对 hashlib 的 monkeypatch 钩子拿不到密钥输入。
# blake2b 不在 _hashlib 中（会回落到可被钩子的 hashlib），故移除。
_HASHES = ('sha256', 'sha384', 'sha512', 'sha3_256', 'sha3_512')
# v3.1（F-16）：解密路径不再调用 zlib/bz2/lzma 的 Python 函数。
# 这些函数可被 Python 层包装成任意输入输出；体积换掉一个 Critical
# 钩子面是划算的。载荷因此比压缩版大 1.5~3 倍。
_COMPRESSION = ('none',)
# 只用 base64：运行端走 binascii.a2b_base64（C 级），Python 层
# base64.b64decode/b85decode 的钩子不在解密路径上。
_ENCODERS = ('b64',)
_FLIP_XORS = (0x37, 0x5A, 0xA7, 0x91, 0x6C, 0xB3, 0xE2)
_SID_ALPHABET = 'abcdefghijklmnopqrstuvwxyz0123456789'
_MASK64 = (1 << 64) - 1


def _hash_fn(name: str):
    return getattr(hashlib, name)


def _digest_code(code, hash_fn) -> bytes:
    """递归摘要 code object（构建端；运行端生成同构函数）。

    只覆盖 co_code / 名字表 / 参数计数，**不含 co_consts 的值**：
    期望摘要本身就是一个常量，包含它会形成自指。
    """
    parts = [
        code.co_code,
        repr(code.co_names).encode('utf-8'),
        repr(code.co_varnames).encode('utf-8'),
        str(code.co_argcount).encode('ascii'),
        str(code.co_kwonlyargcount).encode('ascii'),
        str(getattr(code, 'co_posonlyargcount', 0)).encode('ascii'),
    ]
    for const in code.co_consts:
        if hasattr(const, 'co_code'):
            parts.append(_digest_code(const, hash_fn))
    return hash_fn(b''.join(parts)).digest()


_XOR_CHUNK = 1 << 20


def _xor(data: bytes, key: bytes) -> bytes:
    """逐字节异或（data[i] ^ key[i % len(key)]）。

    走大整数异或（C 级）而非逐字节生成器；分块处理以限制超大资产的
    峰值内存，分块时按偏移旋转密钥保证相位连续。
    """
    size = len(data)
    if size == 0 or not key:
        return bytes(data)
    klen = len(key)
    out = bytearray(size)
    for start in range(0, size, _XOR_CHUNK):
        block = data[start:start + _XOR_CHUNK]
        length = len(block)
        offset = start % klen
        rotated = key[offset:] + key[:offset]
        stream = (rotated * (length // klen + 1))[:length]
        out[start:start + length] = (
            int.from_bytes(block, 'big')
            ^ int.from_bytes(stream, 'big')).to_bytes(length, 'big')
    return bytes(out)


@dataclass
class Recipe:
    """一次导出的加密配方（生成端与加载器共同遵守）。"""
    hash_name: str          # 主哈希族（kroot / KDF / 段摘要 / tag）
    ks_hash_name: str       # 密钥流哈希族（可与主哈希不同）
    comp: str               # 压缩算法
    enc: str                # 密文文本编码
    kdf: int                # 段密钥派生形式 0..9
    ks_seed_order: int      # 解密时 seed = key+salt / salt+key
    ks_layout: int          # 块 = f(seed,ctr) 4 种布局（含 seed 预哈希）
    ks_width: int           # 计数器字节宽
    ks_endian: str          # 计数器字节序
    ks_start: int           # 计数器起点
    flip_idx: int           # tag 校验失败时翻转的字节下标
    flip_xor: int           # 翻转异或值
    corrupt_idx: int        # Silent Corrupt 翻转的字节下标
    corrupt_xor: int        # Silent Corrupt 异或值
    table_form: int         # 分段表形态 0=字典 / 1=行列表
    fragments: List[int]    # 8 个片段的实际值
    derived: List[Tuple[int, int, int, int, int, int]]
    # (idx, parent, mult, add, xor_c, form)  form 0: (P*M+C)  1: ((P^C1)*M+C)
    str_sid: str
    main_sid: str
    cluster_sids: List[str] = field(default_factory=list)
    asset_sids: Dict[str, str] = field(default_factory=dict)
    # 许可证绑定（Tier 2）：payload/sig 以 b64 嵌入 loader，
    # 运行端 machine_fp 参与主密钥派生——fp 不对即解密失败
    license_payload_b64: Optional[str] = None
    license_sig_b64: Optional[str] = None
    license_expires: Optional[int] = None
    # 只在生成端使用：把许可证 binding 摘要作为自校验盐（不落盘）
    license_bind: Optional[bytes] = None

    # ---- 生成端密码学 ----
    def kroot(self) -> bytes:
        return _hash_fn(self.hash_name)(b''.join(
            f.to_bytes(8, 'big') for f in self.fragments)).digest()

    def derive_key(self, prev: bytes, sid: bytes) -> bytes:
        h = _hash_fn(self.hash_name)
        hd = h(prev).digest()
        sd = h(sid).digest()
        if self.kdf == 0:
            return hmac.new(prev, sid, self.hash_name).digest()
        if self.kdf == 1:
            return hmac.new(sid, prev, self.hash_name).digest()
        if self.kdf == 2:
            return h(prev + sid).digest()
        if self.kdf == 3:
            return h(sid + prev).digest()
        if self.kdf == 4:
            return h(hd + sid).digest()
        if self.kdf == 5:
            return h(prev + sd).digest()
        if self.kdf == 6:
            return hmac.new(prev, sd, self.hash_name).digest()
        if self.kdf == 7:
            return hmac.new(hd, sid, self.hash_name).digest()
        if self.kdf == 8:
            return h(sd + prev).digest()
        return h(sid + hd).digest()

    def keystream(self, seed: bytes, length: int) -> bytes:
        h = _hash_fn(self.ks_hash_name)
        output = bytearray()
        counter = self.ks_start
        pre = h(seed).digest() if self.ks_layout >= 2 else None
        while len(output) < length:
            block_seed = counter.to_bytes(self.ks_width, self.ks_endian)
            if self.ks_layout == 0:
                output.extend(h(seed + block_seed).digest())
            elif self.ks_layout == 1:
                output.extend(h(block_seed + seed).digest())
            elif self.ks_layout == 2:
                output.extend(h(pre + block_seed).digest())
            else:
                output.extend(h(block_seed + pre).digest())
            counter += 1
        return bytes(output[:length])

    def compress(self, data: bytes) -> bytes:
        # 不压缩：避免 zlib/bz2/lzma 成为可替换的解密原语
        return data

    def encode_text(self, data: bytes) -> str:
        return base64.b64encode(data).decode('ascii')

    def prev_digest(self, plain: bytes) -> bytes:
        return _hash_fn(self.hash_name)(plain).digest()


def make_recipe(rng: random.Random, cluster_count: int,
                asset_names: List[str]) -> Recipe:
    def sid_token() -> str:
        while True:
            token = ''.join(rng.choice(_SID_ALPHABET)
                            for _ in range(rng.randrange(10, 17)))
            if token[0].isalpha():
                return token

    fragments = [rng.getrandbits(64) for _ in range(8)]
    derived_count = rng.choice((1, 2, 3))
    candidate_idx = list(range(1, 8))
    rng.shuffle(candidate_idx)
    specs: List[Tuple[int, int, int, int, int, int]] = []
    for idx in candidate_idx[:derived_count]:
        parent = rng.randrange(idx)
        mult = (rng.getrandbits(32) | 1)
        add = rng.getrandbits(48)
        xor_c = rng.getrandbits(16)
        form = rng.randrange(2)
        specs.append((idx, parent, mult, add, xor_c, form))
    # D10 修复：派生必须按 idx 升序计算（父先于子）。此前按 shuffle 序
    # 计算而加载器按 index 序发射，子片段先于父处理时两端 K_root 分歧，
    # 约 12.8% 的种子产物自砖。
    specs.sort()
    derived: List[Tuple[int, int, int, int, int, int]] = []
    for idx, parent, mult, add, xor_c, form in specs:
        base = (fragments[parent] ^ xor_c) if form else fragments[parent]
        fragments[idx] = (base * mult + add) & _MASK64
        derived.append((idx, parent, mult, add, xor_c, form))

    return Recipe(
        hash_name=rng.choice(_HASHES),
        ks_hash_name=rng.choice(_HASHES),
        comp=rng.choice(_COMPRESSION),
        enc=rng.choice(_ENCODERS),
        kdf=rng.randrange(10),
        ks_seed_order=rng.randrange(2),
        ks_layout=rng.randrange(4),
        ks_width=rng.choice((4, 8)),
        ks_endian=rng.choice(('big', 'little')),
        ks_start=rng.choice((0, 1)),
        flip_idx=rng.randrange(32),
        flip_xor=rng.choice(_FLIP_XORS),
        corrupt_idx=rng.randrange(32),
        corrupt_xor=rng.choice(_FLIP_XORS),
        table_form=rng.randrange(2),
        fragments=fragments,
        derived=derived,
        str_sid=sid_token(),
        main_sid=sid_token(),
        cluster_sids=[sid_token() for _ in range(cluster_count)],
        asset_sids={name: sid_token() for name in asset_names},
    )


@dataclass
class PayloadSpec:
    recipe: Recipe
    segments: Dict[str, Tuple[bytes, bytes, bytes]]  # sid_hex -> (salt, tag, ct)
    version: Tuple[int, int]
    # 构建端完整版本号：内存代码摘要只在与构建解释器完全一致时校验，
    # 避免不同 patch 版本的字节码差异造成误判
    build_version: Tuple[int, int, int] = field(
        default_factory=lambda: tuple(sys.version_info[:3]))


def build_payload(stage1_code, cluster_sources: List[str],
                  str_entries: List[str], assets: Dict[str, bytes],
                  seed=None,
                  license: Optional[Tuple[bytes, bytes, bytes]] = None,
                  tokens: Optional[Sequence[Tuple[int, int]]] = None,
                  native: bool = False) -> PayloadSpec:
    rng = random.Random(seed)
    recipe = make_recipe(rng, len(cluster_sources), sorted(assets))
    kroot = recipe.kroot()
    # D3：防御状态参与根密钥派生。构建端假定运行环境健康（b'1'）；
    # 运行端由 _okv 汇总探针/版本/自校验/内存摘要，任一失败即得到不同
    # 的绑定字节，后续所有段解密自然失败——防御不再是可删掉的独立语句。
    defense_bind = _hash_fn(recipe.hash_name)(
        b'ok|' + bytes(sys.version_info[:2]) + b'1').digest()
    kroot = _hash_fn(recipe.hash_name)(kroot + defense_bind).digest()

    if license is not None:
        # Tier 2 许可证绑定：binding = H(payload || sig || machine_fp)
        # machine_fp 为签发机器指纹；运行端 fp 不符 -> binding 错 -> 垃圾。
        # payload/sig 嵌入 loader 供运行端重算 binding。
        payload_bytes, sig_bytes, fp_bytes = license
        binding = recipe.prev_digest(
            payload_bytes + sig_bytes + fp_bytes)
        kroot = _hash_fn(recipe.hash_name)(kroot + binding).digest()
        recipe.license_payload_b64 = base64.b64encode(
            payload_bytes).decode('ascii')
        recipe.license_sig_b64 = base64.b64encode(sig_bytes).decode('ascii')
        recipe.license_bind = binding
        try:
            import json
            data = json.loads(payload_bytes.decode('utf-8'))
            recipe.license_expires = data.get('expires_at')
        except (ValueError, UnicodeDecodeError):
            recipe.license_expires = None

    segments: Dict[str, Tuple[bytes, bytes, bytes]] = {}

    def encrypt(sid: str, plain: bytes, prev_digest: bytes) -> bytes:
        """链式段加密：段密钥 = KDF(prev_digest, sid)。

        返回明文摘要，作为下一段密钥派生的输入——批量解密必须按
        链条顺序进行，无法乱序/并行静态求解。
        """
        salt = os.urandom(16)
        key = recipe.derive_key(prev_digest, sid.encode())
        compressed = recipe.compress(plain)
        seed = key + salt if recipe.ks_seed_order == 0 else salt + key
        ciphertext = _xor(compressed,
                          recipe.keystream(seed, len(compressed)))
        tag = hmac.new(key, ciphertext, recipe.hash_name).digest()
        segments[sid.encode().hex()] = (salt, tag, ciphertext)
        return recipe.prev_digest(plain)

    # 字符串表：逐调用点 (idx, token) 独立派生密钥流。同一字符串在
    # 不同调用点产生不同密文，找到表密文后也无法用一把密钥循环解出。
    # 格式不走 marshal（F-21：包装 marshal.loads 看不到串表密文）。
    if tokens is None:
        tokens = [(index, 0) for index in range(len(str_entries))]
    str_plain = _pack_entries(
        _encode_tokens(recipe, str_entries, tokens, kroot), tokens)
    digest_str = encrypt(recipe.str_sid, str_plain, kroot)

    if native:
        # D4：stage1 与真簇会被 Cython 编译进 game 扩展，不再以
        # marshal 字节码形式分发；资产链从字符串表段继续。
        asset_prev = digest_str
    else:
        digest_main = encrypt(
            recipe.main_sid, marshal.dumps({'c': stage1_code}), digest_str)
        for index, source in enumerate(cluster_sources):
            code = compile(source, f"<{rng.randrange(16 ** 12):012x}>",
                           'exec', dont_inherit=True)
            encrypt(recipe.cluster_sids[index],
                    marshal.dumps(code), digest_main)
        # 诱饵簇已在 ast_obf 阶段与真簇随机交织（v2.8/A12），此处按
        # 统一簇序加密——加载器只按下标取段，不区分真假。
        asset_prev = digest_main

    for name, data in assets.items():
        encrypt(recipe.asset_sids[name], data, asset_prev)

    return PayloadSpec(
        recipe=recipe,
        segments=segments,
        version=tuple(sys.version_info[:2]),
    )


def _encode_tokens(recipe: Recipe, str_entries: List[str],
                   tokens: Sequence[Tuple[int, int]], root: bytes
                   ) -> List[bytes]:
    """D6：每个调用点独立派生密钥流，同一字符串多次出现即多份密文。"""
    entry_cts = []
    for index, token in tokens:
        raw = str_entries[index].encode('utf-8')
        seed = (root + index.to_bytes(4, 'big')
                + token.to_bytes(4, 'big'))
        entry_cts.append(_xor(raw, recipe.keystream(seed, len(raw))))
    return entry_cts


def _pack_entries(entries: List[bytes],
                  tokens: Sequence[Tuple[int, int]]) -> bytes:
    """字符串表二进制格式（逐调用点）:

    [4B count] + N * ([4B idx][4B token][4B len][bytes])
    """
    out = bytearray(len(entries).to_bytes(4, 'big'))
    for (index, token), entry in zip(tokens, entries):
        out += index.to_bytes(4, 'big')
        out += token.to_bytes(4, 'big')
        out += len(entry).to_bytes(4, 'big')
        out += entry
    return bytes(out)


def _chunks(data: bytes, size: int = 2048) -> List[str]:
    text = data
    return [text[i:i + size] for i in range(0, len(text), size)]


def _sid_hex(sid: str) -> str:
    return sid.encode().hex()


def _pack_rows(segments: Dict[str, Tuple[bytes, bytes, bytes]],
               encoder) -> bytes:
    """把分段表压成单一二进制 blob（无 Python 容器结构）。

    字段：sidlen/sid-hex/saltlen/salt/taglen/tag/ctlen/ct-ascii。
    sid/tag/ct 长度均 <256，ct 用 4 字节大端长度。
    """
    out = bytearray()
    for sid, (salt, tag, ct) in segments.items():
        sid_b = sid.encode('ascii')
        ct_b = encoder(ct).encode('ascii')
        out.append(len(sid_b))
        out += sid_b
        out.append(len(salt))
        out += salt
        out.append(len(tag))
        out += tag
        out += len(ct_b).to_bytes(4, 'big')
        out += ct_b
    return bytes(out)


def loader_source(spec: PayloadSpec, *, main_name: str,
                  strtable_name: str, cluster_helper: str,
                  asset_helper: str, embed_assets: bool,
                  asset_dir: str = 'assets', seed=None,
                  frame_check: bool = True,
                  self_hash: bool = True,
                  selfcheck_salt: bytes = b'',
                  decoy_entries: Sequence[str] = (),
                  native: bool = False) -> str:
    rng = random.Random(seed)
    rec = spec.recipe
    used: set = set()

    def name(prefix='v'):
        while True:
            value = f"_{prefix}{rng.randrange(16 ** 6):06x}"
            if value not in used:
                used.add(value)
                return value

    # ---- 随机化标识符 ----
    n_imp = name('i')
    n_hex = name('x')
    mod_names = {mod: name('m') for mod in
                 ('os', 'sys', 'hashlib', 'hmac', 'marshal',
                  'binascii', 'threading', 'io')}
    n_os = mod_names['os']
    n_sys = mod_names['sys']
    n_hash = mod_names['hashlib']
    n_hmac = mod_names['hmac']
    n_mar = mod_names['marshal']
    n_bin = mod_names['binascii']
    n_thr = mod_names['threading']
    n_io = mod_names['io']
    n_bi = name('b')
    n_ex = name('e')
    n_k = name('k')
    n_hf = name('h')
    n_kh = name('h')
    n_hnew = name('h')
    n_vault = name('V')
    n_segs = name('s')
    n_ksf = name('k')
    n_dec = name('d')
    n_pd = name('p')
    n_cr = name('c')
    n_L = name('s')
    n_sk = name('k')
    n_ns = name('n')
    n_clh = name('c')
    n_csid = name('q')
    n_amap = name('a')
    n_acache = name('a')
    n_alh = name('a')
    n_pt = name('p')
    n_vdir = name('v')
    n_exw = name('e')
    n_opw = name('o')
    n_ilw0 = name('i')
    n_ilw = name('i')
    n_snd0 = name('s')
    n_sndw = name('s')
    n_mainc = name('m')
    n_pd2 = name('p')
    n_md = name('m')
    n_sp = name('s')
    n_mp = name('m')
    n_pg = name('p')
    n_rows = name('r')
    n_lpb = name('l')
    n_lsb = name('l')
    n_fpv = name('f')
    n_fpf = name('f')
    n_h256 = name('h')
    n_cf = name('c')
    n_ph = name('h')
    n_tx = name('t')
    n_schk = name('k')
    n_dbg = name('g')
    n_boot = name('b')
    n_bind = name('b')
    n_lib = name('h')       # _hashlib（C 级 OpenSSL 绑定）
    n_bad = name('b')       # 运行时插桩检测标志
    n_fb = name('f')        # 64 字节片段 blob
    n_tbl = name('t')       # 分段表二进制 blob
    n_rc = name('r')
    n_i = name('i')
    n_sn = name('s')
    n_sx = name('s')
    n_sl = name('s')
    n_tl = name('t')
    n_cl = name('c')
    n_ag = name('a')        # 审计钩子守卫
    n_ae = name('s')        # 审计事件名（循环外预构造）
    n_cd = name('d')        # code object 摘要函数
    n_cdh = name('c')       # 期望摘要
    n_cdv = name('v')       # 构建端版本号
    n_ckd = name('c')       # 内存摘要布尔校验
    n_okv = name('o')       # 防御状态绑定字节
    v_ok = name('v')        # 健康状态累积变量
    n_noop = name('n')      # native game 簇跳板占位
    n_gm = name('g')        # native game 扩展模块
    v_gf = name('v')        # game.__file__
    v_gd = name('v')        # game 扩展所在目录
    p_ev = name('p')        # 审计事件名
    p_ar = name('p')        # 审计参数
    p_c = name('p')         # 待摘要的 code object
    v_cp = name('v')        # 摘要片段列表
    v_ck = name('v')        # 摘要遍历变量
    n_dr = name('r')        # 诱饵执行器
    p_dn = name('p')        # 诱饵入口名参数
    v_df = name('v')        # 诱饵函数
    v_dn = name('v')        # 诱饵循环变量
    v_dt = name('v')        # 诱饵线程
    v_di = name('v')        # 诱饵簇下标
    p_di = name('p')        # 诱饵簇下标参数
    v_dg = name('v')        # 诱饵隔离命名空间

    str_sid_hex = _sid_hex(rec.str_sid)
    main_sid_hex = _sid_hex(rec.main_sid)
    cluster_sid_hexes = [_sid_hex(s) for s in rec.cluster_sids]
    # 只用 binascii 的 C 级 base64 解码：Python 层对
    # base64.b64decode/b85decode 的钩子不再位于解密路径上。
    dec_attr = 'a2b_base64'

    # ---- 生成期辅助：字符串常量一律运行时由 chr 码构造 ----
    # （不再出现 bytes.fromhex('...') 形态：依赖该形状的静态解析器
    #   无法提取模块名/哈希族名，同时避免原生编译时常量折叠落盘）
    # 掩码 n_vm 是运行时值（&0 恒为 0 但无法被编译器常量折叠），
    # 阻断 Cython 把 chr 构造折叠回明文字符串（W4）
    n_vm = name('m')

    def H(value: str) -> str:
        # join 直接吃生成器，不再经 tuple()：既少一次中间容器分配，
        # 也避免 GC 轮询线程下 CPython 3.11 的 tuple 构建竞争。
        codes = ", ".join(str(byte ^ 0x5A)
                          for byte in value.encode('utf-8'))
        return (f"''.join(chr(x ^ 0x5A ^ {n_vm}) "
                f"for x in ({codes},))")

    L: List[str] = []

    def add(line: str = '') -> None:
        L.append(line)

    def emit_blob(var: str, text: str, chunk: int) -> None:
        """把 base85 文本拆成随机命名的小块，打乱赋值序、按原序拼接。

        Cython 压缩字符串表按源码出现序存放常量；攻击者从 .rodata
        解压后只能看到一串无序小块，必须分析巨大的 init 函数才能还原
        拼接顺序。纯 Python 下源码可读（本来就不防），但通用正则/长串
        定位失效。
        """
        pieces = [text[i:i + chunk] for i in range(0, len(text), chunk)]
        names = [name('s') for _ in pieces]
        order = list(range(len(pieces)))
        rng.shuffle(order)
        for index in order:
            add(f"{names[index]} = {pieces[index]!r}")
        add(f"{var} = getattr({n_bin}, {H('a2b_base64')})(''.join((")
        for start in range(0, len(names), 8):
            add("    " + ", ".join(names[start:start + 8]) + ",")
        add(")))")

    # ---- imports（字符串常量运行时构造）----
    add(f"{n_imp} = __import__")
    add(f"{n_hex} = bytes.fromhex")
    add(f"{n_vm} = len(__name__) & 0")
    for mod, binding in mod_names.items():
        add(f"{binding} = {n_imp}({H(mod)})")
    add(f"{n_bi} = {n_imp}({H('builtins')})")
    add(f"{n_ex} = getattr({n_bi}, {H('exec')})")
    # 哈希优先走 _hashlib 的 C 级 OpenSSL 构造函数：Python 层对
    # hashlib.sha256 的 monkeypatch（A13b 钩子）拿不到任何密钥输入。
    add("try:")
    add(f"    {n_lib} = {n_imp}({H('_hashlib')})")
    add("except Exception:")
    add(f"    {n_lib} = None")
    for var, hname in ((n_hf, rec.hash_name), (n_kh, rec.ks_hash_name),
                       (n_h256, 'sha256')):
        add(f"{var} = getattr({n_lib}, {H('openssl_' + hname)}, None) "
            f"if {n_lib} is not None else None")
        add(f"if {var} is None:")
        add(f"    {var} = getattr({n_hash}, {H(hname)})")
    # HMAC 直调 _hashlib.hmac_new（C 级）：Python 层对 hmac.new 的
    # 包装不再位于解密路径上。仅在 OpenSSL 绑定缺失时回落到 hmac 模块。
    add(f"{n_hnew} = getattr({n_lib}, {H('hmac_new')}, None) "
        f"if {n_lib} is not None else None")
    add(f"if {n_hnew} is None:")
    add(f"    {n_hnew} = {n_hmac}.new")
    # 反插桩只覆盖**实际解密原语**（F-20：不再检查 sys.exit 这类
    # 与解密无关的宿主可调用对象，避免 pytest/IPython 误伤）：
    # 哈希 / HMAC 必须是 C 级 builtin；解压函数用 builtin 类型或
    # 模块归属校验；marshal.loads 必须是 C 级。SCRATCH_OBF_DEV=1
    # 可跳过（宿主兼容/测试）。
    add(f"{n_bad} = (type({n_hnew}) is not type({n_bi}.len) or")
    add(f"    type({n_hf}) is not type({n_bi}.len) or")
    add(f"    type({n_kh}) is not type({n_bi}.len) or")
    add(f"    type({n_h256}) is not type({n_bi}.len) or")
    add(f"    type(getattr({n_bin}, {H('a2b_base64')})) "
        f"is not type({n_bi}.len))")
    add(f"{n_cf} = False")
    add(f"{n_bind} = b''")
    # 命名空间最小化：这些名字由 _boot 赋值、由 _clh/_alh/_pt 读取，
    # 先在外层入口函数中占位（nonlocal 绑定），使数据成为闭包局部变量
    # 而不是模块属性（A13：import 后 vars(core) 不再暴露）。
    add(f"{n_L} = {n_sk} = {n_sp} = {n_pd2} = {n_ns} = "
        f"{n_mainc} = {n_md} = None")
    if self_hash:
        ph_index = len(L)
    add()

    # ---- 密钥片段：单一不透明 blob ----
    # 不再以 8 个整数赋值/派生公式出现（A11b 的整数扫描、S3 的 LE64/
    # base-32 提取均失去锚点）。派生公式只在生成端使用，运行端只看到
    # 一段 base85 文本；解出的 64 字节再按大端切分。
    frag_blob = b''.join(f.to_bytes(8, 'big') for f in rec.fragments)
    frag_b85 = base64.b64encode(frag_blob).decode('ascii')
    emit_blob(n_fb, frag_b85, 24)
    add(f"{n_k} = bytearray({n_hf}("
        f"bytes(64) if {n_bad} else {n_fb}).digest())")
    # _cr/_dbg 必须先于许可证块定义（过期/时钟回拨检查会调用 _cr）。
    dbg_msg = 'obfuscator: integrity/license binding failure'
    add(f"def {n_dbg}():")
    add("    try:")
    add(f"        if {n_os}.environ.get({H('SCRATCH_OBF_DEBUG')}):")
    add(f"            print({H(dbg_msg)}, file={n_sys}.stderr)")
    add("    except Exception:")
    add("        pass")
    add(f"def {n_cr}():")
    add(f"    nonlocal {n_cf}")
    add(f"    {n_cf} = True")
    add("    try:")
    add(f"        {n_k}[{rec.corrupt_idx}] ^= 0x{rec.corrupt_xor:X}")
    add("    except Exception:")
    add("        pass")
    add(f"    {n_dbg}()")
    add()

    # ---- 许可证绑定（Tier 2）：fp 参与主密钥派生 ----
    if rec.license_payload_b64 is not None:
        # 插桩环境下不读取/哈希机器指纹（避免 fp 经 hashlib 钩子外泄），
        # 许可证绑定整体跳过，后续 dec 也会因 n_bad 直接返回空。
        lic_start = len(L)
        reg_path = 'SOFTWARE\\Microsoft\\Cryptography'
        add(f"{n_lpb} = getattr({n_bin}, {H('a2b_base64')})("
            f"{rec.license_payload_b64!r})")
        add(f"{n_lsb} = getattr({n_bin}, {H('a2b_base64')})("
            f"{rec.license_sig_b64!r})")
        v_parts = name('v')
        v_rg = name('v')
        v_tk = name('v')
        v_vv = name('v')
        v_tf = name('v')
        v_mid = name('v')
        v_mac = name('v')
        v_node = name('v')
        v_dmi = name('v')
        v_anc = name('v')
        v_now = name('v')
        v_prev = name('v')
        add(f"def {n_fpf}():")
        # 与 license.machine_fingerprint 逐槽一致：
        # tag / machine-id / MAC / DMI UUID / 架构（缺失槽位为空）
        add(f"    {v_parts} = [b'fp2']")
        add(f"    {v_mid} = b''")
        add("    try:")
        add(f"        if {n_sys}.platform == {H('win32')}:")
        add(f"            {v_rg} = {n_imp}({H('winreg')})")
        add(f"            {v_tk} = {v_rg}.OpenKey({v_rg}.HKEY_LOCAL_MACHINE, "
            f"{H(reg_path)})")
        add(f"            {v_vv}, _ = {v_rg}.QueryValueEx({v_tk}, "
            f"{H('MachineGuid')})")
        add(f"            {v_mid} = str({v_vv}).encode('utf-8')")
        add("        else:")
        add(f"            for {v_tk} in (" + ", ".join(
            H(p) for p in ('/etc/machine-id',
                           '/var/lib/dbus/machine-id')) + "):")
        add("                try:")
        add(f"                    with open({v_tk}, {H('r')}, "
            f"encoding={H('utf-8')}) as {v_tf}:")
        add(f"                        {v_mid} = "
            f"{v_tf}.read().strip().encode('utf-8')")
        add("                    break")
        add("                except Exception:")
        add("                    pass")
        add("    except Exception:")
        add("        pass")
        add(f"    {v_parts}.append({v_mid})")
        add(f"    {v_mac} = b''")
        add("    try:")
        add(f"        {v_node} = {n_imp}({H('uuid')}).getnode()")
        # 多播位置 1 表示 uuid 的随机兜底值，不稳定，视为不可用
        add(f"        if {v_node} and not ({v_node} >> 40) & 1:")
        add(f"            {v_mac} = ('%012x' % {v_node}).encode('ascii')")
        add("    except Exception:")
        add("        pass")
        add(f"    {v_parts}.append({v_mac})")
        add(f"    {v_dmi} = b''")
        add("    try:")
        add(f"        with open({H('/sys/class/dmi/id/product_uuid')}, "
            f"{H('r')}, encoding={H('utf-8')}) as {v_tf}:")
        add(f"            {v_dmi} = {v_tf}.read().strip().encode('utf-8')")
        add("    except Exception:")
        add("        pass")
        add(f"    {v_parts}.append({v_dmi})")
        add(f"    {v_parts}.append("
            f"{n_imp}({H('platform')}).machine().encode('utf-8'))")
        add(f"    return {n_h256}(b'|'.join({v_parts})).digest()")
        add(f"{n_fpv} = {n_fpf}()")
        # n_bind 只作为密钥最终化的一项；真正叠加在 _okv 汇总之后，
        # 这样许可证失败与防御失败走同一条“密钥错误”路径。
        add(f"{n_bind} = {n_hf}({n_lpb} + {n_lsb} + {n_fpv}).digest()")
        # ---- 过期检查 + 单调时间锚点（D8：回拨系统时钟）----
        # 在临时目录记录“见过的最大时间”；当前时间显著小于它即视为
        # 回拨并 Silent Corrupt。锚点文件可删除，属提高成本而非绝对。
        add(f"{v_now} = 0.0")
        add("try:")
        add(f"    {v_now} = {n_imp}({H('time')}).time()")
        add(f"    {v_anc} = {n_os}.path.join("
            f"{n_imp}({H('tempfile')}).gettempdir(), "
            f"'.' + {n_h256}({n_lpb}).hexdigest()[:16])")
        add(f"    {v_prev} = 0.0")
        add("    try:")
        add(f"        with open({v_anc}, {H('r')}, "
            f"encoding={H('utf-8')}) as {v_tf}:")
        add(f"            {v_prev} = float({v_tf}.read().strip() or 0)")
        add("    except Exception:")
        add("        pass")
        add(f"    if {v_now} + 86400.0 < {v_prev}:")
        add(f"        {n_cr}()")
        add(f"    elif {v_now} > {v_prev}:")
        add("        try:")
        add(f"            with open({v_anc}, {H('w')}, "
            f"encoding={H('utf-8')}) as {v_tf}:")
        add(f"                {v_tf}.write(repr({v_now}))")
        add("        except Exception:")
        add("            pass")
        add("except Exception:")
        add("    pass")
        if rec.license_expires is not None:
            add(f"if {v_now} > {rec.license_expires}:")
            add(f"    {n_cr}()")
        add()
        for _idx in range(lic_start, len(L)):
            if L[_idx]:
                L[_idx] = '    ' + L[_idx]
        L.insert(lic_start, f"if not {n_bad}:")

    # ---- 反调试探针（含 builtins 完整性检查）----
    # 函数内参数/局部名一律随机化：Cython 编译后函数签名存于 code object，
    # 语义名（sidhex/salt/plain 等）会构成词汇泄露面
    v_m = name('v')
    v_t = name('v')
    v_ms = name('v')
    add(f"def {n_pd}():")
    add("    try:")
    add(f"        if {n_sys}.gettrace() is not None:")
    add("            return True")
    add(f"        if {n_sys}.getprofile() is not None:")
    add("            return True")
    add("    except Exception:")
    add("        pass")
    add("    try:")
    add(f"        {v_m} = getattr({n_sys}, {H('monitoring')}, None)")
    add(f"        if {v_m} is not None:")
    add(f"            for {v_t} in range(6):")
    add("                try:")
    add(f"                    if {v_m}.get_tool({v_t}) is not None:")
    add("                        return True")
    add("                except Exception:")
    add("                    pass")
    add("    except Exception:")
    add("        pass")
    add(f"    {v_ms} = {n_sys}.modules")
    add(f"    for {v_t} in ({', '.join(H(mod) for mod in _DEBUG_MODULES)},):")
    add(f"        if {v_t} in {v_ms}:")
    add("            return True")
    # builtins 完整性：Python 层替换 exec/compile/__import__ 的 hook
    # （类型为 'function'）与原生内建类型不符。v3.1 起不再检查
    # marshal.loads（F-20：pytest/调试宿主会合法包装它；且字符串表已
    # 不在 marshal 结果中以明文容器存在）。
    add(f"    for {v_t} in (" + ", ".join(
        H(nm) for nm in ('exec', 'compile', '__import__')) + "):")
    add(f"        if type(getattr({n_bi}, {v_t})) is not "
        f"type(getattr({n_bi}, {H('len')})):")
    add("            return True")
    add("    return False")
    # ---- 审计钩子守卫（D1）----
    # CPython 无法枚举/移除已注册的审计钩子，但之后每次 addaudithook
    # 都会触发 'sys.addaudithook' 审计事件。注册自身不会触发该事件
    # （事件在钩子加入前发出），因此只拦截“运行期新增钩子”。
    # 启动前已装钩子的场景需要更强的边界（见文档 P0-3）。
    # 事件名在钩子外预构造：钩子会被 sys._getframe 等高频事件反复调用，
    # 每次用 H() 造字符串会产生 tuple(generator)，既慢又会撞上 CPython
    # 在 GC 轮询下的 tuple 构建竞争。
    add(f"{n_ae} = {H('sys.addaudithook')}")
    add("try:")
    add(f"    def {n_ag}({p_ev}, {p_ar}):")
    add(f"        if {p_ev} == {n_ae}:")
    add(f"            {n_cr}()")
    add(f"    {n_sys}.addaudithook({n_ag})")
    add("except Exception:")
    add("    pass")
    # ---- 源码完整性自校验（覆盖到 EOF，哈希与许可证 binding 耦合）----
    # ph 行之外的**全部**源码参与哈希；且哈希输入追加 n_bind：
    # 许可证产物下 n_bind 含机器指纹（不在分发物中），攻击者无法重算 ph
    # ——追加/删行/改行即 Silent Corrupt，重算哈希在无 fp 时不可行。
    # 无许可证产物 n_bind = b''（Tier 1 边界：可重算，如实文档化）。
    # D3：校验不再自行调用 _cr，而是返回布尔值，由 _okv 汇总进密钥派生。
    if self_hash:
        add(f"def {n_schk}():")
        add("    try:")
        add(f"        {n_tx} = open(__file__, {H('rb')}).read()"
            f".decode({H('utf-8')})")
        add(r"        " + f"{n_tx} = {n_tx}.replace('\\r\\n', '\\n')"
            f".replace('\\r', '\\n')")
        add(f"        {n_tx} = '\\n'.join(x for x in {n_tx}.split('\\n') "
            f"if {H('#obf-ichk')} not in x)")
        add(f"        return {n_hf}({n_tx}.encode({H('utf-8')}) + {n_bind})"
            f".digest() == {n_ph}")
        add("    except Exception:")
        add("        return False")
        # ---- 内存 code object 摘要（D2）----
        # 磁盘自校验保护的是 __file__；攻击者可以保留原文件、在内存中
        # 执行改写版。这里对**入口函数**的 code object 递归求摘要再比对，
        # 注入/替换语句会改变 co_code/名字表而被发现。
        # 只在构建解释器版本完全一致时校验，避免字节码差异误伤。
        add(f"{n_cdv} = {spec.build_version!r}")
        add(f"{n_cdh} = b'__OBF_CODE_DIGEST__'")
        add(f"def {n_cd}({p_c}):")
        add(f"    {v_cp} = [{p_c}.co_code,")
        add(f"        repr({p_c}.co_names).encode(),")
        add(f"        repr({p_c}.co_varnames).encode(),")
        add(f"        str({p_c}.co_argcount).encode(),")
        add(f"        str({p_c}.co_kwonlyargcount).encode(),")
        add(f"        str(getattr({p_c}, "
            f"{H('co_posonlyargcount')}, 0)).encode()]")
        add(f"    for {v_ck} in {p_c}.co_consts:")
        add(f"        if hasattr({v_ck}, {H('co_code')}):")
        add(f"            {v_cp}.append({n_cd}({v_ck}))")
        add(f"    return {n_hf}(b''.join({v_cp})).digest()")
        add(f"def {n_ckd}({p_c}):")
        add(f"    if {n_sys}.version_info[:3] != {n_cdv}:")
        add("        return True")
        add(f"    return {n_cd}({p_c}) == {n_cdh}")

    # ---- D3：防御状态绑定进根密钥 ----
    # 探针、版本、磁盘自校验、内存摘要全部汇总成一个字节串再参与密钥
    # 最终化。任一失败 -> 绑定字节不同 -> 所有段解密失败。删除这些
    # 检查不再等于“跳过破坏”，而是等于“密钥错误”。
    add(f"def {n_okv}({p_c}):")
    add(f"    {v_ok} = (not {n_bad}) and (not {n_cf})")
    add(f"    {v_ok} = {v_ok} and "
        f"{n_sys}.version_info[:2] == {spec.version!r}")
    add(f"    {v_ok} = {v_ok} and not {n_pd}()")
    if self_hash:
        add(f"    {v_ok} = {v_ok} and {n_schk}() and {n_ckd}({p_c})")
    add(f"    return {n_hf}(b'ok|' + bytes({n_sys}.version_info[:2]) + "
        f"(b'1' if {v_ok} else b'0')).digest()")
    # native 下无内存摘要检查，也不依赖 Python 帧（Cython 语义不同）
    ok_arg = (f"{n_sys}._getframe(0).f_code" if self_hash else "None")
    if rec.license_payload_b64 is not None:
        # 与 build_payload 同序：先叠 defense_bind，再叠许可证 binding
        add(f"{n_k} = bytearray({n_hf}({n_hf}(bytes({n_k}) + "
            f"{n_okv}({ok_arg})).digest() + {n_bind}).digest())")
    else:
        add(f"{n_k} = bytearray({n_hf}(bytes({n_k}) + "
            f"{n_okv}({ok_arg})).digest())")
    add()

    # ---- 分段表：单一二进制 blob ----
    # 不再生成 {sid: (salt, tag, ct)} 字典或行列表（A11b/A13b 的
    # literal_eval / gc 行扫描失去锚点）。格式：
    #   [1B sidlen][sid-hex][1B saltlen][salt][1B taglen][tag]
    #   [4B ctlen][ct-ascii]
    # 运行端按 sid 线性查找；61 段量级，dec 仅懒加载调用，成本可忽略。
    tbl_blob = _pack_rows(spec.segments, rec.encode_text)
    tbl_b85 = base64.b64encode(tbl_blob).decode('ascii')
    emit_blob(n_tbl, tbl_b85, 4096)
    acc_variant = rng.randrange(2)
    p_s = name('p')
    p_n = name('p')
    v_o = name('v')
    v_c = name('v')
    v_sd = name('v')
    add(f"def {n_ksf}({p_s}, {p_n}):")
    add(f"    {v_o} = bytearray()")
    add(f"    {v_c} = {rec.ks_start}")
    if rec.ks_layout >= 2:
        add(f"    {v_sd} = {n_kh}({p_s}).digest()")
    add(f"    while len({v_o}) < {p_n}:")
    ctr = f"{v_c}.to_bytes({rec.ks_width}, {rec.ks_endian!r})"
    if rec.ks_layout == 0:
        block = f"{n_kh}({p_s} + {ctr})"
    elif rec.ks_layout == 1:
        block = f"{n_kh}({ctr} + {p_s})"
    elif rec.ks_layout == 2:
        block = f"{n_kh}({v_sd} + {ctr})"
    else:
        block = f"{n_kh}({ctr} + {v_sd})"
    if acc_variant == 0:
        add(f"        {v_o}.extend({block}.digest())")
    else:
        add(f"        {v_o} += {block}.digest()")
    add(f"        {v_c} += 1")
    add(f"    return bytes({v_o}[:{p_n}])")

    # ---- 段解密（KDF 10 形态按配方生成）----
    def kdf_expr(prev: str, sid: str) -> str:
        if rec.kdf == 0:
            return (f"bytearray({n_hnew}(bytes({prev}), "
                    f"{n_hex}({sid}), {H(rec.hash_name)}).digest())")
        if rec.kdf == 1:
            return (f"bytearray({n_hnew}({n_hex}({sid}), "
                    f"bytes({prev}), {H(rec.hash_name)}).digest())")
        if rec.kdf == 2:
            return (f"bytearray({n_hf}(bytes({prev}) + "
                    f"{n_hex}({sid})).digest())")
        if rec.kdf == 3:
            return (f"bytearray({n_hf}({n_hex}({sid}) + "
                    f"bytes({prev})).digest())")
        if rec.kdf == 4:
            return (f"bytearray({n_hf}({n_hf}(bytes({prev})).digest() "
                    f"+ {n_hex}({sid})).digest())")
        if rec.kdf == 5:
            return (f"bytearray({n_hf}(bytes({prev}) + "
                    f"{n_hf}({n_hex}({sid})).digest()).digest())")
        if rec.kdf == 6:
            return (f"bytearray({n_hnew}(bytes({prev}), "
                    f"{n_hf}({n_hex}({sid})).digest(), "
                    f"{H(rec.hash_name)}).digest())")
        if rec.kdf == 7:
            return (f"bytearray({n_hnew}("
                    f"{n_hf}(bytes({prev})).digest(), "
                    f"{n_hex}({sid}), {H(rec.hash_name)}).digest())")
        if rec.kdf == 8:
            return (f"bytearray({n_hf}({n_hf}({n_hex}({sid})).digest() "
                    f"+ bytes({prev})).digest())")
        return (f"bytearray({n_hf}({n_hex}({sid}) + "
                f"{n_hf}(bytes({prev})).digest()).digest())")

    p_sid = name('p')
    p_prev = name('p')
    v_fr = name('v')
    v_sa = name('v')
    v_tg = name('v')
    v_pt = name('v')
    v_sid2 = name('s')
    v_stored = name('s')
    v_ct = name('v')
    v_k2 = name('v')
    v_ks = name('v')
    v_pl = name('v')
    v_tb = name('v')        # 分段表快照（D9：避免退出擦除竞争）
    add(f"def {n_dec}({p_sid}, {p_prev}):")
    add(f"    nonlocal {n_cf}")
    add(f"    if {n_bad}:")
    add("        return b''")
    if frame_check:
        # 调用方校验按**代码对象身份**（不是名字）：只允许 _boot/_clh/_alh
        # 三个已知函数的 code object。截断重编译或尾部追加的代码即使
        # co_name 恰为 '<module>'，其 code 对象也不在白名单内 -> 腐蚀。
        add(f"    {v_fr} = {n_sys}._getframe(1)")
        add(f"    if {v_fr} is None or (")
        add(f"            {v_fr}.f_code is not {n_boot}.__code__ and")
        add(f"            {v_fr}.f_code is not {n_clh}.__code__ and")
        add(f"            {v_fr}.f_code is not {n_alh}.__code__):")
        add(f"        {n_cr}()")
    # 从二进制 blob 中按 sid 线性查找一行；不构造 dict/list
    add(f"    {v_sid2} = {p_sid}.encode({H('ascii')})")
    add(f"    {n_i} = 0")
    add(f"    {v_pt} = b''")
    # D9：取分段表快照再遍历。bytes 不可变，退出擦除把 n_tbl 置空不会
    # 影响正在进行的查找，避免游戏线程与 finally 竞争抛 IndexError。
    add(f"    {v_tb} = {n_tbl}")
    add(f"    while {n_i} < len({v_tb}):")
    add(f"        {n_sn} = {v_tb}[{n_i}]")
    add(f"        {n_i} += 1")
    add(f"        {v_stored} = {v_tb}[{n_i}:{n_i} + {n_sn}]")
    add(f"        {n_i} += {n_sn}")
    add(f"        {n_sl} = {v_tb}[{n_i}]")
    add(f"        {n_i} += 1")
    add(f"        {v_sa} = {v_tb}[{n_i}:{n_i} + {n_sl}]")
    add(f"        {n_i} += {n_sl}")
    add(f"        {n_tl} = {v_tb}[{n_i}]")
    add(f"        {n_i} += 1")
    add(f"        {v_tg} = {v_tb}[{n_i}:{n_i} + {n_tl}]")
    add(f"        {n_i} += {n_tl}")
    add(f"        {n_cl} = int.from_bytes("
        f"{v_tb}[{n_i}:{n_i} + 4], {H('big')})")
    add(f"        {n_i} += 4")
    add(f"        if {v_stored} == {v_sid2}:")
    add(f"            {v_pt} = {v_tb}[{n_i}:{n_i} + {n_cl}]")
    add("            break")
    add(f"        {n_i} += {n_cl}")
    add(f"    {v_ct} = getattr({n_bin}, {H(dec_attr)})"
        f"({v_pt}.decode({H('ascii')}))")
    add(f"    {v_k2} = {kdf_expr(p_prev, p_sid)}")
    add(f"    if {n_hnew}(bytes({v_k2}), {v_ct}, "
        f"{H(rec.hash_name)}).digest() != {v_tg}:")
    add(f"        {n_cf} = True")
    add(f"        {n_dbg}()")
    add(f"        {v_k2}[{rec.flip_idx}] ^= 0x{rec.flip_xor:X}")
    # fail-closed：去掉压缩后，错误密钥可能仍能 marshal 出"可执行"的
    # 垃圾对象并进入主循环；标签不符必须立即返回空，让 boot 快速失败。
    add("        return b''")
    if rec.ks_seed_order == 0:
        ks_input = f"bytes({v_k2}) + {v_sa}"
    else:
        ks_input = f"{v_sa} + bytes({v_k2})"
    add(f"    {v_ks} = {n_ksf}({ks_input}, len({v_ct}))")
    add(f"    {v_pl} = bytes(a ^ b for a, b in zip({v_ct}, {v_ks}))")
    add(f"    return {v_pl}")
    add()

    # ---- 启动函数：字符串表 + 命名空间 + 主程序 ----
    # dec 的调用方身份白名单成员之一。把全部解密调用收进已知函数后，
    # 攻击者从自己的代码调用 dec 一律被拒（身份而非名字）。
    v_raw = name('v')
    v_ect = name('v')
    v_cnt = name('v')
    v_ln = name('v')
    v_ix = name('v')
    v_sidx = name('s')      # 字符串条目索引（D6）
    v_stok = name('s')      # 字符串调用点令牌（D6）
    v_sd = name('s')        # 单条目密钥流种子
    v_bo = name('s')        # 预取的字节序字符串（热循环内不再构造）
    v_kb = name('b')        # 根密钥 bytes 快照（热循环内复用）
    kroot_expr = f"bytes({n_k})"
    str_sid_lit = repr(str_sid_hex)
    adir = (asset_dir + '_v') if embed_assets else asset_dir
    asset_map = {aname: _sid_hex(sid)
                 for aname, sid in rec.asset_sids.items()} \
        if embed_assets else {}
    amap_literal = ', '.join(
        f'{aname!r}: {sidhex!r}' for aname, sidhex in asset_map.items())
    # ---- 字符串表 Vault（F-17）----
    # 不在 Python 里保留 tuple[str] 明文表：每个条目以 UTF-8 字节
    # XOR 后拼进单一 bytes blob（bytes 不被 gc 跟踪），按索引现场解密；
    # 构造时立刻把传入列表的条目覆盖为空串。攻击者先 copy 引用也拿不到
    # 一份 1k 条的明文列表；要重建必须逐个调用 __getitem__。
    # F-22：启动期不再构造 list[str] 明文窗口。boot 逐条把解密出的
    # UTF-8 字节直接加密写入 Vault；全程没有明文串列表可被 5ms GC 轮询
    # 抓到。F-17/F-18：__getitem__ 只接受已登记的 code object 调用，
    # 外部（含 C 层 hook 拿到 Vault 后）调用返回空串。
    add(f"class {n_vault}:")
    add("    __slots__ = ('b', 'm', 'k', 'a')")
    add("    def __init__(self, key):")
    add("        self.b = bytearray()")
    add("        self.m = {}")
    add("        self.k = bytes(key)")
    add("        self.a = set()")
    add("    def add(self, raw, idx, token):")
    add("        enc = bytes(c ^ self.k[i % len(self.k)]")
    add("                    for i, c in enumerate(raw))")
    add("        self.m[(idx, token)] = (len(self.b), len(raw))")
    add("        self.b += enc")
    add("    def finish(self):")
    add("        self.b = bytes(self.b)")
    add("    def allow_tree(self, code):")
    add("        stack = [code]")
    add("        while stack:")
    add("            c = stack.pop()")
    add("            if c in self.a:")
    add("                continue")
    add("            self.a.add(c)")
    add("            for k in c.co_consts:")
    add("                if hasattr(k, 'co_code'):")
    add("                    stack.append(k)")
    add("    def __getitem__(self, key):")
    # native 下 Cython 帧语义不同，且 C 层攻击本就绕过此守卫；
    # 纯 Python 保留调用方 code object 白名单（F-17 外部调用阻断）。
    if frame_check:
        add(f"        fr = {n_sys}._getframe(1)")
        add("        if fr is None or fr.f_code not in self.a:")
        add("            return ''")
    add("        start, n = self.m[key]")
    add("        data = self.b[start:start + n]")
    add("        return bytes(c ^ self.k[i % len(self.k)]")
    add("                     for i, c in enumerate(data)).decode('utf-8')")
    add("    def __len__(self):")
    add("        return len(self.m)")
    add("    def corrupt(self):")
    add("        self.b = b''")
    add("        self.k = b'X'")
    add()
    if native:
        # game 模块里的 trampoline 在真实定义覆盖前可能被模块级常量表
        # 捕获；指向空实现后它们会继续调用同名的真实函数。
        add(f"def {n_noop}(*_a, **_k):")
        add("    return None")
        add()
    add(f"def {n_boot}():")
    add(f"    nonlocal {n_L}, {n_sk}, {n_sp}, {n_pd2}, {n_ns}, "
        f"{n_mainc}, {n_md}")
    # 模块导入先于串表逐条解密：pygame 等 C 扩展的 import 对进程状态
    # 敏感（GC 轮询/大分配后更容易在导入期触发解释器级异常），先完成
    # 导入再做数千次小对象分配。
    add(f"    {n_ns} = {{")
    add(f"        {H('__name__')}: 'runtime',")
    add(f"        {H('__file__')}: {n_os}.path.abspath(__file__),")
    add("    }")
    for mod in _INJECTED_MODULES:
        add("    try:")
        add(f"        {n_ns}[{H(mod)}] = {n_imp}({H(mod)})")
        add("    except Exception:")
        add(f"        {n_ns}[{H(mod)}] = None")
    add(f"    {n_sk} = {kdf_expr(kroot_expr, str_sid_lit)}")
    add(f"    {n_L} = {n_vault}({n_sk})")
    add(f"    {n_sp} = {n_dec}({str_sid_lit}, {kroot_expr})")
    # 热循环外预取：逐调用点条目可能上万，把 H()/bytes() 构造成本
    # 从每条目数次降到一次。
    add(f"    {v_bo} = {H('big')}")
    add(f"    {v_kb} = bytes({n_k})")
    add(f"    {v_cnt} = int.from_bytes({n_sp}[0:4], {v_bo})")
    add(f"    {v_ix} = 4")
    add(f"    for _ in range({v_cnt}):")
    add(f"        {v_sidx} = int.from_bytes("
        f"{n_sp}[{v_ix}:{v_ix} + 4], {v_bo})")
    add(f"        {v_ix} += 4")
    add(f"        {v_stok} = int.from_bytes("
        f"{n_sp}[{v_ix}:{v_ix} + 4], {v_bo})")
    add(f"        {v_ix} += 4")
    add(f"        {v_ln} = int.from_bytes("
        f"{n_sp}[{v_ix}:{v_ix} + 4], {v_bo})")
    add(f"        {v_ix} += 4")
    add(f"        {v_ect} = {n_sp}[{v_ix}:{v_ix} + {v_ln}]")
    add(f"        {v_ix} += {v_ln}")
    add(f"        {v_sd} = {v_kb} + "
        f"{v_sidx}.to_bytes(4, {v_bo}) + "
        f"{v_stok}.to_bytes(4, {v_bo})")
    add(f"        {v_raw} = bytes(a ^ b for a, b in zip(")
    add(f"            {v_ect}, {n_ksf}({v_sd}, len({v_ect}))))")
    add(f"        {n_L}.add({v_raw}, {v_sidx}, {v_stok})")
    add(f"    {n_L}.finish()")
    add(f"    {n_pd2} = {n_hf}({n_sp}).digest()")
    add(f"    {n_ns}[{H(strtable_name)}] = {n_L}")
    if native:
        # D4：stage1 与真簇已编译进 game 扩展。game 模块顶层常量会
        # 立即求值字符串表，因此在 import 前把 Vault 临时挂到 builtins，
        # 导入后移入 game 命名空间并删除 builtins 属性。
        # 资产段直接链在字符串表段之后。
        add(f"    {n_md} = {n_pd2}")
        add(f"    setattr({n_bi}, {H(strtable_name)}, {n_L})")
        add("    try:")
        add(f"        {n_gm} = {n_imp}({H('game')})")
        add("    finally:")
        add("        try:")
        add(f"            delattr({n_bi}, {H(strtable_name)})")
        add("        except Exception:")
        add("            pass")
        add(f"    {v_gf} = getattr({n_gm}, {H('__file__')}, '')")
        add(f"    {v_gd} = ({n_os}.path.dirname("
            f"{n_os}.path.abspath({v_gf})) if {v_gf} "
            f"else {n_sys}.path[0])")
        add(f"    setattr({n_gm}, {H(strtable_name)}, {n_L})")
        add(f"    setattr({n_gm}, {H(cluster_helper)}, {n_noop})")
        add(f"    setattr({n_gm}, {H(asset_helper)}, {n_alh})")
        add(f"    setattr({n_gm}, {H('ASSETS_DIR')}, "
            f"{n_os}.path.join({v_gd}, {adir!r}))")
        add(f"    setattr({n_gm}, {H('__name__')}, {H('runtime')})")
        add(f"    setattr({n_gm}, {H('__file__')}, "
            f"{n_os}.path.abspath({v_gf}))")
        add(f"    {n_ns}[{H('ASSETS_DIR')}] = "
            f"{n_os}.path.join({v_gd}, {adir!r})")
        add(f"    {n_ns}[{H(main_name)}] = "
            f"getattr({n_gm}, {H(main_name)})")
    else:
        add(f"    {n_ns}[{H('ASSETS_DIR')}] = {n_os}.path.join(")
        add(f"        {n_os}.path.dirname({n_os}.path.abspath(__file__)), "
            f"{adir!r})")
        add(f"    {n_mp} = {n_dec}({main_sid_hex!r}, {n_pd2})")
        add(f"    {n_mainc} = {n_mar}.loads({n_mp})[{H('c')}]")
        add(f"    {n_md} = {n_hf}({n_mp}).digest()")
        add(f"    {n_L}.allow_tree({n_mainc})")
        add(f"    {n_ex}({n_mainc}, {n_ns})")
    add()

    # ---- 函数簇懒加载 ----
    p_cid = name('p')
    p_g = name('p')
    v_cc = name('v')
    sid_text = ', '.join(repr(h) for h in cluster_sid_hexes)
    add(f"{n_csid} = ({sid_text},)" if sid_text else f"{n_csid} = ()")
    add(f"def {n_clh}({p_cid}, {p_g}):")
    add(f"    {v_cc} = {n_mar}.loads("
        f"{n_dec}({n_csid}[{p_cid}], {n_md}))")
    add(f"    {n_L}.allow_tree({v_cc})")
    add(f"    {n_ex}({v_cc}, {p_g})")
    add()

    # ---- 资产助手（恒定义：dec 白名单成员）----
    p_bn = name('p')
    v_d = name('v')
    add(f"{n_amap} = {{{amap_literal}}}")
    add(f"{n_acache} = {{}}")
    add(f"def {n_alh}({p_bn}):")
    add(f"    {v_d} = {n_acache}.get({p_bn})")
    add(f"    if {v_d} is None:")
    add(f"        {v_d} = {n_dec}({n_amap}[{p_bn}], {n_md})")
    add(f"        {n_acache}[{p_bn}] = {v_d}")
    add(f"    return {v_d}")
    add()

    # ---- 启动 ----
    add(f"{n_boot}()")
    add(f"{n_ns}[{H(cluster_helper)}] = {n_clh}")
    add(f"{n_ns}[{H(asset_helper)}] = {n_alh}")
    # ---- D5：启动时真正执行诱饵簇（动态可达性判据失效）----
    # 诱饵在**隔离的命名空间副本**里 exec 并调用：既让“从不执行”判据
    # 失效，又不会让随机突变的诱饵代码污染主程序命名空间。
    # 全程在守护线程里进行，异常一律吞掉。
    if decoy_entries:
        add(f"def {n_dr}({p_dn}, {p_di}):")
        add("    try:")
        add(f"        {v_dg} = dict({n_ns})")
        add(f"        {n_clh}({p_di}, {v_dg})")
        add(f"        {v_df} = {v_dg}.get({p_dn})")
        add(f"        if {v_df} is not None:")
        add(f"            {v_df}()")
        add("    except Exception:")
        add("        pass")
        add(f"for {v_dn}, {v_di} in ("
            f"{', '.join(repr(tuple(item)) for item in decoy_entries)},):")
        add("    try:")
        add(f"        {v_dt} = {n_thr}.Thread(target={n_dr}, "
            f"args=({v_dn}, {v_di}))")
        add(f"        {v_dt}.daemon = True")
        add(f"        {v_dt}.start()")
        add("    except Exception:")
        add("        pass")
    add()

    # ---- 资产：内嵌虚拟 FS / 外部目录 ----
    if embed_assets:
        add(f"if {n_amap}:")
        add(f"    {n_exw} = {n_os}.path.exists")
        p_p = name('p')
        p_a = name('p')
        p_k = name('p')
        p_f = name('p')
        p_m = name('p')
        add(f"    def _ew({p_p}, *{p_a}, **{p_k}):")
        add("        try:")
        add("            if isinstance(" + f"{p_p}, str) and "
            f"{n_os}.path.basename({p_p}) in {n_amap}:")
        add("                return True")
        add("        except Exception:")
        add("            pass")
        add(f"        return {n_exw}({p_p}, *{p_a}, **{p_k})")
        add(f"    {n_os}.path.exists = _ew")
        add(f"    {n_opw} = {n_bi}.open")
        add(f"    def _ow({p_f}, {p_m}='r', *{p_a}, **{p_k}):")
        add("        try:")
        add("            if isinstance(" + f"{p_f}, str) and "
            f"{n_os}.path.basename({p_f}) in {n_amap}:")
        add(f"                {v_d} = {n_alh}({n_os}.path.basename({p_f}))")
        add(f"                if 'b' in {p_m}:")
        add(f"                    return {n_io}.BytesIO({v_d})")
        add(f"                return {n_io}.StringIO({v_d}.decode('utf-8'))")
        add("        except KeyError:")
        add("            pass")
        add(f"        return {n_opw}({p_f}, {p_m}, *{p_a}, **{p_k})")
        add(f"    {n_bi}.open = _ow")
        add(f"    {n_pg} = {n_ns}.get({H('pygame')})")
        add(f"    if {n_pg} is not None:")
        add(f"        {n_ilw0} = {n_pg}.image.load")
        add(f"        def _il({p_f}, *{p_a}, **{p_k}):")
        add("            try:")
        add("                if isinstance(" + f"{p_f}, str) and "
            f"{n_os}.path.basename({p_f}) in {n_amap}:")
        add(f"                    {p_f} = " + f"{n_io}.BytesIO("
            f"{n_alh}({n_os}.path.basename({p_f})))")
        add("            except KeyError:")
        add("                pass")
        add(f"            return {n_ilw0}({p_f}, *{p_a}, **{p_k})")
        add(f"        {n_pg}.image.load = _il")
        add(f"        {n_snd0} = {n_pg}.mixer.Sound")
        add(f"        def _snd(*{p_a}, **{p_k}):")
        add(f"            {p_f} = {p_a}[0] if {p_a} else "
            f"{p_k}.get('file')")
        add("            try:")
        add("                if isinstance(" + f"{p_f}, str) and "
            f"{n_os}.path.basename({p_f}) in {n_amap}:")
        add(f"                    {p_f} = " + f"{n_io}.BytesIO("
            f"{n_alh}({n_os}.path.basename({p_f})))")
        add(f"                    if {p_a}:")
        add(f"                        {p_a} = ({p_f},) + {p_a}[1:]")
        add("                    else:")
        add(f"                        {p_k}['file'] = {p_f}")
        add("            except KeyError:")
        add("                pass")
        add(f"            return {n_snd0}(*{p_a}, **{p_k})")
        add(f"        {n_pg}.mixer.Sound = _snd")
    add()

    # ---- 周期性反调试探针 ----
    v_i = name('v')
    v_t2 = name('v')
    add(f"def {n_pt}():")
    add(f"    if {n_ns}.get({H(strtable_name)}) is None:")
    add("        return")
    if self_hash:
        add(f"    {n_schk}()")
    add(f"    if {n_pd}():")
    add(f"        {v_i} = {n_ns}.get({H(strtable_name)})")
    add(f"        if hasattr({v_i}, {H('corrupt')}):")
    add(f"            {v_i}.corrupt()")
    add("        return")
    add(f"    {v_t2} = {n_thr}.Timer(17.0, {n_pt})")
    add(f"    {v_t2}.daemon = True")
    add(f"    {v_t2}.start()")
    add(f"{n_pt}()")
    add()

    # ---- 入口：主程序返回后先擦除密钥/表/明文字符串，再退出 ----
    # A13b 在 sys.exit 钩子里扫描 gc：此时 rows/字符串表/kroot 已清空。
    add("try:")
    add(f"    {n_rc} = {n_ns}[{H(main_name)}]()")
    add("finally:")
    add(f"    {n_L} = None")
    add(f"    if hasattr({n_ns}.get({H(strtable_name)}), {H('corrupt')}):")
    add(f"        {n_ns}[{H(strtable_name)}].corrupt()")
    add(f"    {n_ns}[{H(strtable_name)}] = ()")
    add(f"    {n_acache}.clear()")
    add(f"    {n_tbl} = b''")
    add(f"    {n_fb} = b''")
    add(f"    {n_k}[:] = b''")
    add(f"    {n_sk} = None")
    add(f"    {n_sp} = None")
    add(f"    {n_pd2} = None")
    add(f"    {n_mainc} = None")
    add(f"    {n_md} = None")
    add(f"    {n_amap} = {{}}")
    add(f"    {n_bind} = b''")
    add(f"{n_sys}.exit({n_rc})")

    # ---- 命名空间最小化 + ph 行插入 ----
    # 整个加载器收进单一入口函数，模块级只剩 def/<call>/del。A13 在
    # import 后扫描 vars(core) 的手法不再命中：8 片段、分段表、明文字符串
    # 表都是入口函数的局部（闭包）变量，不是模块属性。
    entry_name = name('e')
    if self_hash:
        # 占位行同样带 #obf-ichk：生成端与运行端都把它排除出哈希。
        # 占位必须是 bytes 字面量：回填时保持常量类型/条数不变，
        # 否则 co_consts 的去重顺序会变，进而改变 LOAD_CONST 下标与
        # co_code，使内存摘要失效。
        L.insert(ph_index, f"{n_ph} = b'__PH_PLACEHOLDER__'  #obf-ichk")
    body: List[str] = [f"def {entry_name}():"]
    for line in L:
        body.append(("    " + line) if line else "")
    # 入口在 try/finally 中调用：即使 sys.exit 抛出 SystemExit 或被插桩
    # 侧提前异常，也会删除入口函数名，避免通过 `__code__.co_consts`
    # 反查载荷材料。
    body.append("try:")
    body.append(f"    {entry_name}()")
    body.append("finally:")
    body.append(f"    del {entry_name}")

    # ---- ph / 内存摘要：全部源码（除本行）+ binding 盐参与 n_schk 哈希 ----
    # 生成端与运行端以相同规则过滤 #obf-ichk 行后求哈希；盐值
    # （许可证 binding，含机器指纹）只用于生成端计算 ph，不写入文件。
    source = "\n".join(body) + "\n"
    if self_hash:
        # 先用占位摘要编译一次，回填入口 code object 的递归摘要。
        # 回填只换常量值，co_code / co_names 不变，摘要仍然成立。
        module_code = compile(source, '<obf-loader>', 'exec')
        entry_code = next(
            const for const in module_code.co_consts
            if getattr(const, 'co_name', '') == entry_name)
        code_digest = _digest_code(entry_code, _hash_fn(rec.hash_name))
        source = source.replace("b'__OBF_CODE_DIGEST__'", repr(code_digest))
        filtered = '\n'.join(
            x for x in source.split('\n') if '#obf-ichk' not in x)
        ph = _hash_fn(rec.hash_name)(
            filtered.encode('utf-8') + selfcheck_salt).digest()
        source = source.replace(
            f"{n_ph} = b'__PH_PLACEHOLDER__'  #obf-ichk",
            f"{n_ph} = {ph!r}  #obf-ichk")
    return source


def compile_module(tree, seed=None):
    rng = random.Random(seed)
    filename = f"<{rng.randrange(16 ** 12):012x}>"
    return compile(tree, filename, 'exec', dont_inherit=True)
