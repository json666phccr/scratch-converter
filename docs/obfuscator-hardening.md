# 混淆器商业级加固方案

本文针对 `src/obfuscator/` 当前单向转换（SB3 → 混淆 Python）的安全弱点做逐项分析，
并给出分层的商业级加固设计。文档同时是后续实施的蓝图：每一项都标注了改动模块、
实现要点与验证方式。

背景：主流 Scratch→HTML 方案被原生 Scratch VM 限制，产物逻辑透明；
02engine 打包器的混淆也已被破解。我们的产物是**独立可执行的 Python 程序**，
防护上限远高于 HTML 方案，但当前 v1 实现仍有多个单点突破口，必须补齐。

> **v3.0 当前声明（以此为准，历史章节仅作攻防记录）**
>
> - 本工具**不是**加密产品，也不承诺“不可还原 SB3”。破解后仍可恢复
>   **语义级**项目（变量名/opcode/事件结构；资产另取；常量折叠会丢失
>   部分表达式结构）。结构级完全还原不成立。
> - 纯 Python（Tier 1）在**无许可证**时，静态离线还原在原理上可行；适配
>   后的脚本可以恢复载荷。v3.0 的不透明 blob/反插桩/擦除只提高适配成本。
> - 许可证（Tier 2）在**非签发机、未插桩**时离线不可解；但在授权机上做
>   一次运行时插桩/内存读取即可恢复该产物并取得本机指纹。
> - native（Tier 2）让字节码工具失效、反编译摩擦显著增大；**数据提取
>   不需要反编译**，因此 native 不等于加密。
> - 运行时语义恢复（Recorder/事件记录/IR 重建）是客户端可运行性的必然
>   代价；v3.0 增加了注册守卫与 trace/profile 检测，但这是成本，不是不可行。
> - 内容级保密需要外部密钥或服务端授权；当前**不做 Tier 3**。
> - 历史章节中“屏障/无法/完全失效/真假难辨”等表述，若与本声明冲突，
>   以本声明为准（保留它们是为了记录当时的攻防结论）。

---

## 1. 当前实现的弱点清单

按攻击成本从低到高排列。攻击者视角：拿到 `*_obf.py` 后如何还原逻辑。

| # | 弱点 | 现状 | 攻击方式 | 成本 |
|---|------|------|----------|------|
| W1 | **加载器全程明文** | 解密算法、salt、CRC、执行顺序全部可读 | 读 60 行源码即理解整个保护 | 极低 |
| W2 | **密钥就在文件里** | 主密钥 = `SHA256(salt + counter)`，salt 以字面量紧邻密文 | 复制解密函数，离线解出 payload | 极低 |
| W3 | **单点 exec** | 整个程序是一个 code object，一次性 `exec` | hook `builtins.exec` 或 `marshal.loads` 一次，dump 全部代码 | 低 |
| W4 | **字节码可反编译** | Python 3.11 code object 对 pycdc / decompyle3 友好 | dump 后反编译，恢复出接近原始的源码（含缩进与控制流） | 低 |
| W5 | **方法名明文** | 字符串加密只覆盖 `Constant` 字符串；`self.move(x)` 的 `move` 存在于 `co_names` | 反编译结果里 `move/say/broadcast/create_clone` 一目了然，直接映射回 Scratch 积木 | 低 |
| W6 | **一次性整体解密** | 启动时全部代码+资产解密进内存，资产整体落盘 tempdir | 内存 dump 一次拿走全部；tempdir 直接复制资产 | 低 |
| W7 | **CRC 不是防篡改** | CRC32 无密钥，只防损坏 | 改 payload 后重算 CRC 即可通过 | 低 |
| W8 | **无反调试** | `sys.settrace` / `sys.monitoring` / pdb attach 无任何检测 | 挂 trace 跟踪执行流 | 低 |
| W9 | **字符串解码单点** | 单一解码函数 + 明文缓存列表 | hook 解码函数一次，全部字符串（台词/变量名/资源名）泄露 | 低 |
| W10 | **资产名未混淆** | 沿用 `md5ext` 命名，可直接识别 SVG/WAV 并按名引用 | 按 Scratch 资产惯例直接理解资产用途 | 低 |
| W11 | **错误信息助攻** | `unsupported interpreter`、`SystemExit(1)` 等明确指出校验位置 | 按报错定位 patch 点 | 极低 |
| W12 | **无环境绑定** | 任意机器可运行 | 拿到文件即获得永久完整副本 | — |
| W13 | **固定种子可复现** | `--seed` 固定时 AST 噪音完全相同 | 若 seed 泄露，差分两次构建可剥离垃圾代码 | 中 |

**结论**：当前方案防"直接打开读"有效，防"认真逆向"无效。核心缺陷是
**单点解密 + 单点 exec + 明文加载器** 三件套，必须全部消除。

---

## 2. 加固目标与威胁模型

**防御目标（按优先级）**：

1. 使 `hook 一次 exec/marshal → dump → pycdc 反编译` 这条最低成本路径失效；
2. 使静态阅读加载器无法还原解密流程与密钥；
3. 使篡改/补丁加载器或 payload 的成本高于重写；
4. 使内存 dump 只能得到碎片而非全貌；
5. 提供合法分发的授权与机器绑定能力。

**明确不承诺**（诚实边界，写进用户文档）：

- 无法防御能任意操纵解释器运行时的高级攻击者（读内存、C 级 hook）；
- 纯 Python 层无法做到"绝对不可破解"；Tier 2 的原生编译只提高反编译
  与批量复制成本，**不提供**密码学保密（数据提取不需要反编译）。

---

## 3. Tier 1：纯 Python 强化（默认全开，跨平台）

### 3.1 多阶段链式解密（消除 W2/W3/W6 的"一次拿下"）

把"一个大 payload 一次解密"改为 **N 个阶段链式解锁**：

```text
stage0（明文加载器内置）
  ├─ 用 K0 解出 stage1（小型调度器 code object）
stage1
  ├─ 校验自身段哈希
  ├─ 用 K1 = HMAC(K_root, "s1") 解出主程序 code object
  ├─ 主程序按"函数簇"再拆成 M 个子段，各自独立加密
stage2（主程序运行时）
  ├─ 自定义懒加载器：函数簇首次被调用时才解密执行
```

实现要点：

- 生成期用 `ast` 把模块顶层函数分组为 M 个"函数簇"，每簇单独 `compile` 成
  code object 后独立加密；原调用点替换为 trampoline（首调解密+替换全局名）；
- 每个 stage 的密钥由**上一 stage 明文的哈希**派生：不运行到 stage i 就算不出
  i+1 的密钥，静态分析必须逐级跟着跑；
- salt 每段独立随机，互不重复。

效果：hook 一次 `exec` 只能拿到当前正在执行的一个簇；要拿全量必须把每个簇
都触发一遍（而我们可以在簇入口加入调用图检测——见 3.5）。

改动模块：`payload.py` 重写、`ast_obf.py` 增加函数簇拆分。

### 3.2 密钥分裂与加载器自校验（消除 W1/W2/W7/W11）

主密钥 **K_root 不以任何完整形式出现在文件中**：

```text
K_root = SHA256( P1 || P2 || P3 )
P1 = 常量池里 3~5 个看似普通的大整数常量（混在垃圾代码里）
P2 = 加载器关键代码段自身的 SHA256（生成期算好，作为校验段嵌在数据段之后）
P3 = 可选机器指纹 / 许可证字段（Tier 2）
```

- 校验段覆盖数据段：攻击者 patch 任何一处 → P2 变化 → K_root 错 → 解出垃圾；
- 校验失败 **不报清晰错误**：走假解密路径产出垃圾数据，在运行后期随机位置
  以普通 Python 异常崩溃（如 AttributeError/TypeError），让破解者无法定位
  触发点（"Silent Corrupt" 策略）；
- 移除 `unsupported interpreter` 等明文提示，版本不符同样走 Silent Corrupt。

### 3.3 属性访问派发表（消除 W5）

当前字符串加密只处理 `ast.Constant`，方法名在 `co_names` 明文。
新增 AST 变换：

```python
# 变换前
self.move(10)
self._say_text = "hi"

# 变换后
getattr(self, _D(0x1F))(10)
setattr(self, _D(0x22), _S[7])
```

- `_D(idx)` / `_S[idx]` 走加密字符串表；
- 排除名单：Python 语法要求的 dunder、`__dict__`/`__class__` 等
  C 层必须的名字、`runtime`/`sprites` 等被字符串形式引用的名字
  （沿用"属性名出现在字符串常量中则跳过"的规则，该规则已验证可行）；
- 效果：反编译产物里所有 Scratch 方法调用都变成 `getattr(self, _D(...))`，
  无法直接映射回积木。

改动模块：`ast_obf.py` 新增 `_DispatchTableTransformer`。

### 3.4 链式加密字符串表（消除 W9）

```text
entry_i = XOR(plaintext_i, KS_i)
KS_i    = SHA256(K_root || i || digest(entry_{i-1}))
```

- 必须按顺序解码，无法单独 hook 某一条；
- 解码器拆成 3~4 个小函数 + 乱序跳转表，没有单一 hook 点；
- 表内混入 20%~30% **假条目**（随机乱码字符串），解码缓存按访问热度淘汰；
- 解码函数本身被 3.1 的函数簇机制保护。

### 3.5 反调试与反 hook（消除 W8）

启动时与运行中抽查（全部命中后走 Silent Corrupt，不报错）：

| 检测项 | 方法 |
|--------|------|
| 系统级 trace | `sys.gettrace() is not None`、`sys.monitoring` 回调探测（3.12+） |
| 外来栈帧 | `inspect.currentframe()` 回溯，统计非白名单文件名的帧 |
| builtins 被换 | 生成期记录 `id(type(exec))` 等指纹？不行（ASLR）——改为校验 `repr(type(marshal.loads)).count('built-in')` 与关键 dunder 行为探针（用一次性匿名函数验证语义） |
| gc 中的陌生追踪器 | `gc.get_objects()` 抽样统计自定义 trace 类 |
| 调试器模块 | `sys.modules` 中 `pdb`/`pydevd`/`ptvsd`/`debugpy` 探测 |

注意：检测逻辑本身拆散混入正常代码路径，不做集中式 `if debugger: exit()`。

### 3.6 资产保护（消除 W6/W10）

- **重命名**：资产改为 `a_<序号>`，映射表进加密载荷；
- **不落盘（优先方案）**：pygame 完全支持从内存加载——
  `pygame.image.load(io.BytesIO(data))`、`pygame.mixer.Sound(file=io.BytesIO(...))`；
  通过 `runtime._asset_path` 返回自定义内存对象实现"零落盘"；
  不支持内存加载的极端情况才退回"用时解密、用后即删"的临时文件；
- 每个资产独立密钥（HMAC 派生），解密时机跟随首次使用。

改动模块：`payload.py`、生成器 `_asset_path` 的内存挂钩。

### 3.7 载荷格式升级

```text
magic(4) | version(1) | flags(1) | segment_count(2)
per segment: [salt(16) | len(8) | hmac_tag(32) | ciphertext]
trailer: [loader_check(32) | total_hmac(32)]
```

- HMAC-SHA256 取代 CRC32（密钥防篡改）；
- 分段表支持 3.1 的多阶段结构；
- base85 → 改为分段嵌入多处（每段一个"看似普通"的字节串常量），不再有
  一眼可见的巨型密文块。

---

## 4. Tier 2：构建期原生编译 + 授权（强保护，可选）

### 4.1 Cython 编译关键层

- 把 **stage0/stage1 加载器 + 字符串表 + 解码器** 用 Cython 编译为 `.pyd`；
- 字节码级工具（pycdc 等）对原生扩展失效，反编译需要 IDA/Ghidra 级工具；
  **但数据提取不需要反编译**，反编译摩擦不是保密边界；
- 分发形态：`main.py`（纯 Python 壳）+ `core_<platform>.pyd`；
- 构建矩阵：Windows (MSVC) / macOS (clang) / Linux (gcc)，提供构建脚本；
- 退化路径：无编译器时自动回退 Tier 1 纯 Python。

### 4.2 Nuitka 单文件打包（文档级支持）

- `--onefile` 编译成原生可执行文件，C 层转换全部逻辑；
- 与 4.1 二选一或叠加；提供 `docs` 构建指引。

### 4.3 机器绑定 + Ed25519 许可证

```text
license {
  product_id, machine_fp (SHA256 of machine-id/MAC/CPU/OS),
  expires_at, features[], sig (Ed25519)
}
```

- `P3`（见 3.2）= `HMAC(license_payload, fp)` 参与主密钥派生：
  许可证错误 → 解密失败 → Silent Corrupt，**无需独立校验分支**（防 patch 掉校验）；
- 签名验证用纯 Python Ed25519（~400 行，无第三方依赖）或可选 `cryptography`；
- 离线验证，无网络依赖。

> **已实施（0.13.3）**：见第 9 节。机器指纹直接参与密钥派生
> `binding = H(payload || sig || fp)`——把 fp 比对分支 patch 掉也没用，
> 因为 fp 错 → binding 错 → 密钥错。

### 4.4 防差分（消除 W13）

- 默认禁用固定 seed（`--seed` 仅内部测试保留）；
- 垃圾代码块内容、数量、位置引入时间熵；
- 两次构建的公共子结构最小化。

---

## 5. Tier 3：企业级（远期可选）

| 项 | 说明 |
|----|------|
| 联网激活 | 激活服务器 challenge-response，许可证吊销列表 |
| 心跳上报 | 运行中低频上报指纹哈希，异常实例远程失效 |
| 崩溃遥测 | Silent Corrupt 事件的聚合分析（识别破解尝试模式） |
| 服务端逻辑 | 真正需要保密的核心算法下沉服务端，客户端只留壳 |

---

## 6. 实施计划

| 阶段 | 内容 | 验收 |
|------|------|------|
| P1 | 3.2 密钥分裂 + 自校验 + Silent Corrupt | patch 任一常量/加载器 → 垃圾崩溃；正常路径测试全绿 |
| P2 | 3.3 派发表 + 3.4 链式字符串表 | pycdc 反编译产物中无 `move/say` 等明文方法名 |
| P3 | 3.1 多阶段链式解密 + 函数簇懒加载 | hook 单次 exec 只能拿到单个簇 |
| P4 | 3.5 反调试 + 3.7 载荷格式 | settrace/pdb 命中后 Silent Corrupt；HMAC 防篡改生效 |
| P5 | 3.6 资产内存加载 + 重命名 | 运行全程无资产落盘 |
| P6 | 4.1 Cython 层 + 4.3 许可证 | Windows .pyd 构建通过；错误许可证 → 无法运行 |
| P7 | 4.4 防差分 + 文档 + 测试 | 两次构建差分无有效公共结构；106+ 测试全绿 |

每阶段独立可交付、可回退；P1–P5 为纯 Python 跨平台，P6 起按平台构建。

---

## 7. 测试策略

- **正确性**：混淆产物 headless 运行与明文版行为一致（变量快照对比）；
- **静态泄露扫描**：产物中不得出现 Scratch opcode、方法名、台词、类名；
- **反编译验证**：`marshal` dump + pycdc 流水线作为攻击模拟，断言**未适配
  脚本**不能直接还原（不承诺产物不可读）；
- **篡改验证**：byte 级翻转 payload / patch 加载器常量 → 断言 Silent Corrupt；
- **反调试验证**：子进程挂 `sys.settrace` 运行 → 断言行为异常且无明文报错；
- **性能**：混淆产物帧率与明文版差异 < 5%（Lazy 解密只在首调生效）。

---

## 8. 已验证攻击与 v2.1 对策（实测记录）

用仓库测试辅助构造最小项目（SecretSprite + SVG + 绿旗脚本）实际执行脱壳，
验证 v2.0 的真实防护边界：

### 8.1 实测结论

| 攻击目标 | 结果 |
|---|---|
| 分段解密 | **15/15** 全部解开，HMAC 校验全部通过（密钥在文件里的根本极限） |
| stage1 code object | 成功提取，可 `dis` |
| 函数簇 | **12/12** 全部提取成 `.marshal` |
| 字符串表 | 1086 条，链式解码与运行时一致；'move'/'say'/'green_flag' 均可搜到 |
| 内嵌资产 | 与原始 SVG **字节级一致** |
| `co_names` | 全部随机名，AST 混淆生效 |
| py2scratch 识别 | 失败——DSL 标记被改名，无法当普通 Python 脚本解析 |

**结论**：批量脱壳没有理论障碍（这是纯 Python 本地混淆的极限，见第 2 节诚实边界）；
真正的瓶颈在 code object → 可读代码（Python 3.11 无成熟反编译器，需专用反编译器）。
因此 v2.1 的目标不是"阻止脱壳"，而是**提高脱壳后的成品率门槛**。

### 8.2 v2.1 对策（已实施）

| 对策 | 实现位置 | 效果 |
|---|---|---|
| **段密钥链式派生** | `payload.py::encrypt(sid, plain, prev_digest)`：`key_i = HMAC(prev_plain_digest, sid)`，链条 K_root → str → main → {簇, 资产} | 乱序/并行静态解密失效；解 str 段必须先算 K_root，解簇必须先解 main |
| **类与 main 入末簇** | `ast_obf.py::_split_clusters`：所有 ClassDef + main 移入同一末簇，模块体 stage1 只剩 trampoline 与常量 | hook 一次 exec 拿不到类骨架；main 首次调用时末簇整体解密 |
| **`_dec` 调用栈指纹** | `payload.py`：`sys._getframe(1).f_code.co_filename == abspath(__file__)`，不符则翻钥 | hook `marshal.loads` 等注入式调用会命中指纹 → Silent Corrupt |
| **资产内容重构** | `__init__.py::_mangle_assets`：SVG 规范化重序列化 / PNG 插 tEXt / WAV 追加 LIST/INFO / MP3 追加 ID3v1 | 破坏"资产与原始字节一致"，阻止按原文件比对识别 |

### 8.3 残余风险与 Tier 2 边界

- 逐段跟跑（运行到哪解到哪）依然可行——密钥全在文件里，这是纯 Python 的根本极限；
- code object 反编译无现成工具，攻击者需手写专用反编译器（成本高但非零）；
- 质变只能靠 Tier 2（P6/P7）：Cython 编译加载层 + 许可证密钥参与派生，
  使"没有有效许可证的机器上根本解不出正确密钥"。

### 8.4 v2.2 多态壳（针对"一份脚本通吃"的实测反击）

对方把解包器升级为版本自适应（以 `str` 段为锚点自动识别 flat/chained，
两个版本同一份脚本通吃，全量还原 256 ms）。v2.1 的三项对策被逐条评估为
"+0 成本"。对此 v2.2 不再纠缠密码学细节，而是**消灭"通用"本身**：

| 破解脚本依赖的结构特征 | v2.2 对策 | 实测效果 |
|---|---|---|
| 8 个整型片段常量（`find_fragment_names` 要求全部是 Constant） | 片段算术混合：1~3 个片段由其他片段 `(f_p*M+C) & 2^64-1` 派生 | 解包器第一步即死："片段不是常量" |
| `{sid: (salt, tag, [b85块])}` 模块级字典表 | 表形态随机（字典 / 行列表两种，行列表躲过 `literal_eval` 结构识别） | 表定位失效 |
| 固定 sid 锚点 `'str'`/`'main'`（hex 常量） | 段标识每次导出随机化 | 锚点查表 KeyError |
| zlib + b85 + sha256 + HMAC(prev, sid) 固定算法 | 压缩 zlib/bz2/lzma、编码 b85/b64、哈希族 6 种、KDF 形式 4 种、密钥流布局/计数器编码逐次随机 | 解密公式必须逐产物逆向 |
| 链 B：纯 Python 替换 `builtins.exec` 截获 code object | builtins 完整性探针：`type(exec/compile/__import__/marshal.loads) is not type(len)` → Silent Corrupt | **实测截获失败**：探针识别 hook，翻钥后垃圾在 lzma 阶段自然崩溃 |
| 链 B：globals 中 `list[str] >50` 捕获字符串表 | 字符串表以 `tuple` 存入命名空间 | 按结构特征捕获失效 |

**交叉验证结果**（用对方自己的脚本打 v2.2 产物）：

- `unpack_scratch_obf.py`：第一步"片段不是常量"退出，0 段解密；
- `dump_via_exec_hook.py`：未截获任何 code object，产物在解密阶段
  以 `LZMAError` 崩溃（Silent Corrupt，无指向性报错）；
- 正常路径：8 个不同 seed（覆盖 3 压缩 × 2 编码 × 4 KDF × 多哈希族 ×
  2 表形态组合）全部生成并 headless 运行成功。

**诚实边界不变**：这轮提高的是"逐产物逆向成本"——攻击者无法再维护一份
通用脚本，每次导出都要分析当次的配方与结构；但密钥仍随文件走，
保密性上限仍为 0，量级变化仍需 Tier 2。

---

## 9. Tier 2 已实施：原生编译 + 许可证绑定（0.13.3，P6）

v2.2 收官时明确了残余边界："密钥仍随文件走、解密结果仍必须进同一进程"。
Tier 2 直接打破这两条：

### 9.1 Ed25519 许可证参与密钥派生（`src/obfuscator/license.py`）

- 纯 Python Ed25519（RFC 8032 参考实现，sign+verify，已用官方测试向量验证，
  无第三方依赖）；
- 许可证 = 规范化 JSON（product_id / machine_fp / expires_at / features /
  nonce）+ Ed25519 签名，文件格式 `b64(payload).b64(sig)`；
- 机器指纹：Windows MachineGuid / Linux machine-id / 兜底 MAC+平台；
- **密钥派生**：`K' = H(K_root || H(payload || sig || machine_fp))`
  ——机器不对 → binding 错 → 密钥错 → Silent Corrupt。
  **没有可 patch 的"许可证校验分支"**：fp 比对即密钥派生本身；
- 生成端（开发者操作）清晰报错；运行端（攻击现场）静默腐蚀；
- CLI：`python -m obfuscator.license keygen / issue / show`。

### 9.2 Cython 原生编译层（`src/obfuscator/native.py`）

- `--native` 把多态壳 loader 编译为平台扩展，分发形态
  `main.py + core.cpXXX-win_amd64.pyd`；
- 解密、许可证绑定、builtins 探针、exec 全部在原生代码内——
  marshal dump / pycdc / exec hook 等**字节码级工具完全失效**，
  逆向成本抬升到 IDA/Ghidra 级别；
- 构建矩阵：Windows（MinGW gcc / MSVC）、Linux/macOS（默认编译器）；
  Cython 或编译器缺失时清晰报错，可回退 Tier 1 纯 Python；
- 实测：Cython 3.3.1 + MinGW gcc 构建通过，产物 headless 运行正常。

### 9.3 实测结果

| 场景 | 结果 |
|---|---|
| 本机签发许可证 → 产物运行 | exit 0 |
| 错误机器指纹的合法签名许可证 | Silent Corrupt（非零退出，无明文提示） |
| 篡改许可证签名 | 生成端清晰报错"许可证无效" |
| native 产物本机运行 | exit 0 |
| native + 错误机器许可证 | Silent Corrupt |
| 纯 Python Ed25519 vs RFC 8032 向量 | TEST1/TEST2/TEST3 全部一致 |

### 9.4 边界

- 许可证与密钥派生绑定后，"换证/换机器"必须重新导出产物（binding 已参与
  加密）——按机器分发为默认形态；
- native 产物仍可被 C 级逆向（IDA/Ghidra）分析，但成本从"读 Python"
  抬升了一个数量级；
- 过期许可证在运行端以 time 检查触发 Silent Corrupt（可通过改系统时间
  绕过，如需强过期校验请配合联网激活，见 Tier 3）。

---

## 10. 第三方安全评估修复（0.13.4）

0.13.3 提交后收到一份完整的防御性安全评估（本地沙箱、Ghidra 实测），
暴露 9 项缺陷（D1–D9）与 10 项建议（F1–F10）；同时破解方把 v2.2 的
多态配方升级为**表达式形状解析器**（解析 `fromhex/getattr/decompress`
等结构提取配方，450 行脚本重新通杀）。0.13.4 逐项修复：

| # | 缺陷/攻击 | 修复 | 验证 |
|---|---|---|---|
| **F1/D1** | 许可证指纹哈希两端不一致（license.py 用 sha256，加载器用配方哈希）→ **5/6 概率签发机器自砖** | 加载器指纹函数固定 sha256（`n_h256`）；新增 6-seed 许可证回归测试 | 6 个随机 seed 配方 × 本机指纹全部运行成功 |
| **F2/D2** | native 产物 DWARF 未剥离，`.debug_str` 泄露 `sidhex/prev/salt/plain` 等密码学词汇表 | 构建加 `-g0` + 产物 `strip --strip-debug`；**且全部函数参数/局部名随机化**（Cython 函数签名存于 code object，属词法面） | 扫描 .pyd：`sidhex/salt/plain/prev/decompress/b85decode/MachineGuid` 全部 0 命中 |
| **F4/D3** | 压缩模块名明文落盘（Cython 常量折叠） | 加载器**所有字符串常量改为运行时 chr 码构造**，不再有 `bytes.fromhex('...')` 形状 | .pyd 扫描：压缩族名 0 命中 |
| **F3/D7** | Silent Corrupt 掩盖自身故障（D1 即因此难定位） | `SCRATCH_OBF_DEBUG=1` 时在腐蚀发生点输出诊断；发布模式不变 | 测试断言诊断输出 |
| **F5/D4** | 许可证三输入全在分发物内 → 离线复算 K' 可行 | **指纹移出许可证与产物**：payload 不含 fp，构建时 `--license-fp` 由开发者传入（`obfuscator.license fingerprint` 获取）——fp 只存在开发者手里，**离线复算 K' 在信息论上不可行**（质变） | 测试断言许可证与产物均不含指纹 |
| **F8/A5** | 探针/密钥派生位于明文前缀，可被 patch | **源码前缀自校验**：探针与密钥派生之前的全部加载器源码参与哈希比对，patch 任一行 → Silent Corrupt（Tier 1；native 由原生保护覆盖） | smoke 验证 |
| **A10/形状解析器** | 链 A+：解析表达式形状提取配方，重新通杀 | 见第 11 节 v2.4 反形状解析 | 形状解析器对新产物第一步即死 |
| F6 | 历史攻击回归缺失 | 多 seed 许可证回归 + 105e/105f 静态锚点/exec hook 测试保持 | 10/10 |
| F7/D6 | 70KB 单体模块初始化 | **保持单体**——Ghidra 有真实反编译摩擦，但这不是安全边界（数据提取不需要反编译）；词汇面已由 F2 关闭 | — |
| F10/A8 | 内存 dump 不承诺 | 文档化（见威胁模型） | — |

### 10.1 修复后的威胁模型表述

```
防护目标（按承诺分级）：
P1 路人直接复用/阅读内容          —— 强（实测静态 grep/hook/反编译全防）
P2 字节码级工具与通用 hook        —— 强（builtins 探针 + exec 抵抗实测）
P3 换机器运行/普通分发            —— 强（许可证门禁；指纹不在分发物中，
                                      离线复算 K' 不可行）
P4 中等逆向者静态分析             —— 中偏高（多态配方 + 反形状解析 +
                                      自校验；破解方需逐产物更新解析器）
P5 资深逆向者（逆向 .so/内存 dump）—— 不承诺
明确不承诺：内存读取、C 级 hook、私钥泄露场景、Tier 1 无许可证产物的
离线全量还原（密钥随文件走的根本极限）
```

---

## 11. v2.4：反形状解析器（针对"读配方通杀"）

v2.2 的多态被破解方升级为"读配方"：不再硬编码参数，而是解析加载器里的
**表达式形状**（`bytes.fromhex('..').decode()` 提取模块名、
`getattr(x, H('..'))` 提取哈希族、`k2 = bytearray(X.digest())` 四形态
识别 KDF、`ctr.to_bytes(W,E)` 与 seed 先后识别密钥流布局、片段按
`(P*M+C)` 符号求值），450 行解析器对任意 v2.2 产物 224 ms 通杀。

v2.4 的反击：**消灭可解析的固定形状本身**。

| 解析器依赖 | v2.4 对策 |
|---|---|
| `bytes.fromhex('..').decode()`（hexstr）提取一切字符串 | 全部字符串常量改为运行时 `''.join(map(chr, (...)))` 构造，fromhex 形状消失 |
| `getattr(x, hexstr)` 且值在哈希名单中 → hf/kh | chr 构造后提取失败 |
| KDF 四形态枚举 | **10 种形态**（嵌套哈希/HMAC 复合） |
| 密钥流 `seed+ctr` 两种布局 + `.extend` 累加 | **4 种布局**（含 seed 预哈希）× **2 种累加语句形态** |
| 字符串链 `sk+prev` 两种拼接 | **4 种拼接形态** |
| 片段 `(P*M+C) & mask` 求值 | 新增 `((P^C1)*M+C) & mask` 异或混合形态 |
| sid 固定 12 字符（24 hex）锚点 | sid 长度随机化（10~16 字符） |
| dec 函数以 `.decompress` 属性定位 | `getattr(comp, chr构造)` 调用 |
| b85decode/b64decode 属性识别编码 | 同上 |
| 探针/密钥派生可 patch | 源码前缀自校验（见第 10 节 F8） |

实测：破解方的 `unpack_static_recipe.py` 对 v2.4 产物第一步
（dec 函数定位）即失败退出。配方空间从 v2.2 的
`6 hash × 3 comp × 2 enc × 4 kdf × 2×2 ks × 2 str` 扩大到
`6 × 3 × 2 × 10 × 4×2×2×2 × 4 × 2 × 2^片段形态`——攻击者需要把
解析器改写为"表达式求值器"级别的通用模拟，且每个新形态都要跟进。
这是一场可无限加注的军备（形态库随版本扩充），而对方每轮跟进都是
一次性投入。

---

## 12. v2.6：第三轮攻防修复（0.13.6）

破解方实测指出 v2.5 三类缺陷（链 D 尾部追加全量还原、诱饵三判据切开、
自校验哈希可重算）；第二份评估确认 D1/D2/D4/D7 修复有效并给出 W1–W5。
逐项修复：

| # | 实测缺陷 | 修复 |
|---|---|---|
| **链 D / W2** | 自校验只覆盖 marker 前缀——分段表、dec、exec 点、尾部探针全部在保护外，**追加 164 字节静默通过**、删 11 字节退出码 0 | **自校验覆盖到 EOF**：`n_schk()` 过滤 ph 行（`#obf-ichk` 标记）后对**全部源码**求哈希；启动 + 周期探针（每 17s 重读文件重校验）双重校验。追加/删行/改行任一变化即 Silent Corrupt。回归测试 OBF-2g 覆盖三种 patch 形态 |
| **W1** | ph 常量可重算绕过 | 如实文档化（Tier 1 根本边界）；代价已抬高：patch 需理解机制 + 重算 + 周期探针会再校验。质变路径仍是许可证（fp 不在分发物中）与 native |
| **链 D-指纹** | dec 栈指纹只比 co_filename，同文件追加天然放行 | **调用方白名单**：co_filename + `co_name ∈ {模块帧, clh, alh}`（随机名），追加代码的调用方名字不匹配即腐蚀 |
| **W5 / 链 D-诱饵** | 诱饵三判据零成本切开（`_dc` 前缀 / 固定 9 code object / sid 不可达） | **诱饵簇改为克隆真实簇函数**（真实形态、真实常量、随机 `_q` 名、code object 数随机）；**诱饵 trampoline 注入 stage1**（`helper(csid 下标)` 引用使诱饵 sid 与真簇同样可达），引用计数与可达性判据失效 |
| **链 D-字符串诱饵** | 诱饵全部连续位于尾部（占比 2.75%），切下标即可分离 | **诱饵均匀混入 + 全表随机置换**：先收集真实条目再混入诱饵并 shuffle，代码中的引用下标整体重写（置换一致性由断言验证：4327 处引用 0 漏改） |
| **W4** | native 下 Cython 把 chr 构造常量折叠回 `zlib` 明文 | chr 码改存 **`c ^ 0x5A`** 并以运行时掩码 `n_vm = len(__name__) & 0` 异或还原——表达式含运行时值，Cython 无法折叠。实测 .pyd 扫描：压缩族名/`MachineGuid`/`decompress`/`b85decode` 全部 0 命中 |
| 附加 | 反形状解析器单点（`.decompress` 属性形状） | 属性/解码调用全部经 chr 运行时构造（Python 层 + native 层一致） |

### 12.1 实测验证

| 场景 | 结果 |
|---|---|
| 尾部追加 / 删行 / 探针 nop（OBF-2g 三形态） | 全部 Silent Corrupt（非零退出，无明文提示，DEBUG 模式有诊断） |
| 字符串置换一致性 | 4327 处引用重写，0 漏改、0 越界 |
| native 词汇扫描 | `zlib/bz2/lzma/MachineGuid/decompress/b85decode` 全部 0 命中（`bz2` 命中经证实为密文 3 字节碰撞） |
| 正常运行（纯 Python + native） | exit 0 |
| 全量测试 | 114 项全绿（新增 OBF-2g） |

### 12.2 仍成立的边界

- Tier 1 自校验哈希可重算（W1 残余）：patch 者重算 ph 即可通过——
  这是"密钥在文件里"的根本极限的一部分，只有许可证绑定（fp 在
  攻击者机器上不可得）与 native 提供质变；
- 链 A+ 的"常量求值 + 按语义定位"思路对任何明文加载器都适用——
  形状对抗只能抬高一次性解析成本，不能终结；
- 内存 dump / C 级 hook 仍不承诺。

---

## 13. v2.7：第四轮攻防修复（0.13.7）

两份报告分别指出：**(a) D10 严重功能缺陷**（派生片段顺序分歧，约 12.8%
种子产物自砖）、**(b) 三处 v2.6 修补被同层语义绕过**（调用方白名单比名字、
自校验比自指常量、诱饵比"看不出来"）、**(c) A11 静态离线还原**（加载器
是明文 Python，含全部解密要素）。逐项处理：

| # | 报告缺陷 | 修复 | 验证 |
|---|---|---|---|
| **D10【严重·功能】** | `make_recipe` 按 shuffle 序计算派生片段，加载器按 index 升序发射——子先于父时两端 K_root 分歧，`s9/s12` 等种子运行即 `Invalid data stream`（模拟 12.83%） | 派生规格先收集、**按 index 升序计算**（父先于子），`derived` 与计算顺序一致 | OBF-2h：**2000 个种子**逐一模拟加载器语义，0 不一致 |
| **白名单比名字** | 白名单含 `<module>`，截断重编译/追加代码的 `co_name` 天生是 `<module>`，改 1 行即通 | **dec 调用方改为代码对象身份**：只接受 `_boot.__code__` / `_clh.__code__` / `_alh.__code__`。为此把字符串表、命名空间、主程序解密全部收进 `_boot()`——**模块级不再有 dec 调用**，攻击者自己的帧无论名字如何都不在白名单 | OBF-2i：外部 exec 后调用 dec → 触发腐蚀（DEBUG 可见 integrity） |
| **自校验自指** | ph 常量 + 规则都在文件里，追加后重算即过（seed 11 sha256 / seed 22 sha3_256，6 次候选命中） | **哈希与许可证 binding 耦合**：`ph = H(源码 + binding)`，binding 含机器指纹（不在分发物中）。**许可证产物下攻击者无 fp 无法重算**；无许可证产物保持明文哈希（Tier 1 边界，如实文档化） | 许可证产物：正常运行 exit 0、尾部追加仍 Silent Corrupt；产物与许可证均不含 fp |
| **诱饵零引用** | v2.6 诱饵 trampoline 用的是随机名，诱饵导出名不在 stage1，集合求交即分 12 真 / 2 诱饵 | **整簇克隆 + 入口名注入 stage1**：克隆真实簇全部函数（code object 数/常量池/字符串表引用同分布），**trampoline 名 = 克隆簇入口函数名**，导出名出现在 stage1 的 `co_names/co_consts`；`nonlocal/global` 声明名随改名同步 | 冒烟断言：每个诱饵入口名在 stage1 可见 |
| **A11 静态离线还原** | 加载器明文，离线可解全部段并中和探针 | **部分缓解 + 如实定界**：许可证产物**离线/未插桩**不可行（K' 需 fp）；native 把 A11 变成 A13（运行时 dump），不是“不适用”；无许可证产物接受该边界，CLI 明确提示，文档列入"明确不承诺" | CLI 提示 + §13.1 |
| 附：测试抖动 | 95/96/98 随机失败（`_run` 时间盒 0.6s 截断） | 提升至 1.5s | — |

### 13.1 四条路径的实际强度（对外分发选择）

| 路径 | 静态离线还原（A11） | 换机运行 | 适用 |
|---|---|---|---|
| 纯 Python 无许可证 | ❌ 可行（Tier 1 根本边界） | ❌ 可复制 | 内部/低价值 |
| 纯 Python + 许可证 | ✅ 离线/未插桩不可行（fp 不在分发物中，无法算 K'）；授权机插桩仍可恢复 | ✅ 门禁 | **推荐：商业分发** |
| native | ⚠️ 需 C 级逆向（IDA/Ghidra） | ❌ 可复制 | 推荐：高性能场景 |
| native + 许可证 | ⚠️ 当前最强组合；授权机插桩仍可恢复，非密码学保密 | ✅ 门禁 | 高价值付费产品 |

**结论不变**：纯 Python 产物的"可被完整还原"是语言层边界，不可通过
加壳消除；防护价值集中在**授权与分发侧**（许可证/native）以及**抬高
逐产物逆向的一次性成本**（多态 + 反形状 + 自校验 + 诱饵）。

---

## 14. v2.8：第五轮复测修复（0.13.8）

第五轮报告结论：D10 已修（6/6 种子正常）；**A11 静态离线还原仍然全破**
（3 脚本、参数化、对 v2.4-v2.7 无许可证产物通用）；去保护化 6 处全命中；
身份白名单因 dec 本体被整体替换而失效；binding 对静态还原无增益；
**新增 A12：诱饵簇可被结构指纹唯一识别**（3/3 全中、0 误报）。

### 14.1 A12 修复（F5）：诱饵从"深拷贝"改为"拼接 + 扰变 + 乱序"

| 层 | v2.7 | v2.8 |
|---|---|---|
| 诱饵来源 | 深拷贝**单个**真簇 | 从 2~3 个真簇**各取等量顶层成员拼接**（类会带入其方法；单一真簇贡献不超过 1/2~1/3） |
| 函数结构 | 原样（仅改名）→ `co_code` 完全一致 | 每个函数注入**按簇序编码**的运算链死赋值：真簇 serial=0..n-1、诱饵 serial=n..，**互不重叠**；`co_code`/`co_consts`/`co_nlocals` 均改变 |
| 嵌套代码对象 | lambda / listcomp / genexpr / dictcomp 原样克隆（Csq 实测仍凑出 60% 重叠） | lambda 返回值改 `(原值, pad)[0]`；推导式追加恒真过滤 `abs(pad + 2^20) >= 0`；pad 形态按簇序编码 |
| 死代码放置 | — | 只插在首个顶层 `return/raise` 之前（CPython 不发射 return 之后的语句，插末尾会从 `co_code` 消失——本轮实测踩到并修正） |
| 簇发射序 | 真簇 0..n-1，诱饵追加在尾部 | **真假簇统一 shuffle**，trampoline 下标同步重映射；诱饵 trampoline 插到随机真实 trampoline 之后，**不再集中在模块尾部** |
| 判据结果 | 克隆对 3/3 命中（100%/70% 重叠） | 攻击方 `decoy_fingerprint.py` 对 seed1/seed4 与 Csq 大工程（14 簇）均输出**未发现克隆对** |

> 说明：A12 修复让"克隆指纹"这一**具体判据**失效；若攻击者进一步写
> 归一化器剥离死代码再比较，仍属人工分析成本，不承诺不可识别。它也不改变
> "诱饵永不执行"的事实——调用图/可达性分析仍可把未被调用的簇标出来
> （与真实代码中未调用函数混在一起）。

### 14.2 A11 / 去保护化 / 白名单：如实定界

| 发现 | 定性 | 本轮处理 |
|---|---|---|
| A11 静态离线还原（3 脚本通用） | **Tier 1 语言层边界**：解密要素在明文 Python 中，任何运行时防御都不参与离线解密 | 不新增同层防御；native 路径下加载器本就编译进 `core` 扩展（F1 的可用形态），许可证路径下 K' 需 fp（非签发机不可行）；纯 Python 无证产物接受边界，已在 CLI 与 §13.1 说明 |
| 去保护化 6 处全命中 | 语义定位 + 整体替换，白名单/自校验/探针都不执行 | 同上；白名单仅保留对"截断重编译注入 dec 调用"这一类浅攻击的阻挡，不作为静态还原防线 |
| binding 对 A11 无增益 | A11 不需要 ph，直接解段 + 中和自校验 | 文档同步，避免把 binding 宣传为抗还原手段 |
| 测试 36（颜色旋转） | pygame 2.6.1 环境敏感项，v2.6 同样复现 | 非回归，不改断言 |

**结论（与报告一致）**：v2.7 已修 D10，v2.8 修掉 A12 这个"可被自动化判据
利用"的具体缺陷；A11/A13 不会因 native 而消失——native 只提高反编译与
批量复制成本；要改变离线保密性，需要外部密钥（许可证指纹出文件）或
服务端授权（当前不做 Tier 3）。纯 Python 侧的定位仍是"抬高一次性逆向
成本"，不是"内容不可还原"。

### 14.3 验证

- OBF-2j：12 个种子，复刻攻击方结构指纹（`co_code` + 参数形状 + 常量
  类型结构，忽略标识符/常量值）的多重集比较，任意两簇重叠 <55%；
- 回归冒烟：seed 1/2/4/7/11/22 构建 + headless 运行全部 rc=0；
- 攻击方脚本复测：`static_recover.py`（A11 仍可解，预期）+ 
  `decoy_fingerprint.py` → **未发现克隆对**（seed1、seed4、Csq 14 簇）；
- Csq 计算器（1184 字符串 / 14 簇 / 2 资产）构建 + headless 运行 rc=0。

---

## 15. v2.9：native 数据泄露面处理（0.13.9）

第六轮（A7 补充）结论：native 的 Ghidra 摩擦真实存在（PyInit thunk 21ms；
172KB 单体 init 120s 反编译超时），但**数据提取不需要逆向代码**：

| 面 | 实测 | 定性 |
|---|---|---|
| S1 `strings` / 字节码工具 | 0 命中（Cython 3.2 把 4758 个字符串常量 zlib 压缩进 `.rodata`） | 工具失效，但不是保密 |
| S2 静态解压字符串表 | 一次 `zlib.decompress` → 61/61 行 sid+salt+tag+ct | 编码 ≠ 加密 |
| S3 8 片段 | base-32 串 ×4 + LE64 立即数 ×4 + 派生公式 → 8/8，K_root 可构造 | 片段只是换编码的明文 |
| S4 Ghidra 字符串面板 | 1256 条 | 分钟级 |
| S5 反编译主逻辑 | 172KB 单体 init 超时 | 摩擦真实，但无必要 |
| S6 运行时 dump（A13） | 拦截 `sys.exit` + `import core`，模块命名空间 66 个名字直出片段/分段表/1645 明文串 → A11 链 rc=0 | 分钟级 |

### 15.1 本轮修复：加载器命名空间最小化

- 整个 loader 主体收进**单一随机名入口函数**：模块级只剩
  `def <entry>(): ...` / `<entry>()` / `del <entry>`；
- 8 片段、分段表、明文字符串表、资产映射、命名空间全部成为入口函数的
  **闭包局部变量**（`global` 改为 `nonlocal`，入口处先占位绑定）；
- 入口正常返回后删除函数名（`sys.exit` 被替换为返回 None 时即触发）；
- 兼容性：自校验 ph 行随缩进插入；native 的 Cython 闭包/nonlocal 编译通过。

实测：

- `so_recover.py`（A13）对 native 产物：`DUMP_FAIL frags=0 rows=None`，rc=1；
- `static_recover.py`（A11）对纯 Python 产物：`[-] 片段未求值`，rc=1
  （片段/分段表不再是模块级赋值）；
- `deobfuscate.py` 的 `^def` 正则只匹配列 0 的函数，入口函数体内的探针/
  自校验/dec 全部缩进，原脚本定位不到目标（未改脚本直接 rc≠0）；
- OBF-2k 回归：exec 产物的命名空间无函数、无 8 整数串、无分段表、无长字符串表。

### 15.2 必须如实说明的残余

1. **这只是成本抬升，不是密码学边界**：攻击者把 AST 求值改为递归遍历、
   把正则改为缩进感知重写，几十行即可适配；
2. **运行时内存不是保密边界**：`gc.get_objects()` / `函数.__closure__`
   仍能拿到活着的分段表与明文串（程序运行必须持有它们）；
3. **无许可证的 native 产物仍可静态恢复**：S2/S3 给出的片段与表足以
   构造 K_root（这正是许可证的意义——K' 还需要不在分发物中的机器指纹）；
4. 许可证产物在**签发机**上仍可被运行时 dump；离开签发机则 K' 不可复现，
   这是当前体系的最强边界。

### 15.3 分发建议（CLI 已提示）

| 目标 | 建议 |
|---|---|
| 离线/错机不可解（授权机仍可插桩） | `--native --license-file --license-pubkey --license-fp`；指纹不出分发物 |
| 仅提高批量复制成本 | `--native` 可用，但不要宣称加密；命令行会打印警告 |
| 纯 Python | 仅内部/低价值；A11 语言层边界不变 |

**结论**：v2.9 关掉了 A13 的"import 即 dump"路径，并顺带让未适配的 A11/
去保护化脚本失效；native 的真实定位仍是"提高一次性提取成本"，
密码学意义上的保密必须依赖外部密钥（许可证指纹/服务端）。

---

## 16. v3.0：R7 攻击面收口（0.14.0 / 混淆器 3.0.0）

第七轮（第六轮复测）确认：v2.9 的命名空间最小化被 A13b（hashlib 钩子 +
`gc.get_objects()`）、A11b（递归 AST 求值）、A12b（pad serial 解码 +
归一化覆盖率）逐项绕过。v3.0 做的是**把"可被脚本化提取的结构"改成
不透明材料**，并把运行时插桩的两条系统面关掉：

### 16.1 载荷材料不透明化

| 项 | v2.9 | v3.0 |
|---|---|---|
| 片段 | 8 个整数赋值/派生公式（含 `for t in (...)` 锚点） | 单个 64 字节 blob（base85 文本），运行端解出后按大端切分；派生公式只在生成端 |
| 分段表 | `{sid: (salt,tag,ct)}` 字典或行列表 | 单个二进制 blob（`[len][sid][len][salt][len][tag][len][ct]`），`dec` 按 sid 线性查找；无 dict/list 行结构 |
| 静态脚本 | `static_recover.py` 直接命中 | `[-] 未找到片段元组`；适配需要先找到/解析自定义 blob 格式 |
| 链上形态 | 单个长 base85/字面量 | blob 拆成随机命名小块，**赋值序打乱、拼接序保留**；native 解压 .rodata 后只能看到无序小块，还原拼接顺序需分析巨型 init。**Tier 1 的源码仍可读出 `''.join` 顺序**（F-19），所以这只是混淆，不是“不透明” |
| gc 扫描 | 直接拿到 61 行 rows | 只有 bytes（不被 gc 跟踪）；当前 A13b 的 rows 扫描失效 |

### 16.2 运行时反插桩 + 擦除

- **哈希直调 C 层**：密钥派生优先使用 `_hashlib.openssl_*`，Python 层对
  `hashlib.sha*` 的包装（A13b）拿不到任何输入；`blake2b` 因 `_hashlib`
  无对应项而从配方中移除。
- **类型完整性**：启动时校验 `sys.exit`、实际使用的三个哈希构造函数、
  `marshal.loads` 必须是 C 级 builtin；命中即 `n_bad`：
  - 不把真实片段交给任何哈希函数（kroot 用 64 字节零占位）；
  - `dec` 入口直接返回空，加载在主程序前即失败；
  - 许可证块整体跳过，不读取/哈希机器指纹（防止 fp 外泄）。
- **退出前擦除**：主程序返回后在 `finally` 中清空字符串表、分段表 blob、
  片段 blob、kroot、资产缓存与命名空间引用，再调用 `sys.exit`——A13b
  在 `sys.exit` 钩子里的 gc 扫描只能看到空状态。
- **入口删除**：模块级 `try: entry() finally: del entry`，即使
  `SystemExit`/异常提前展开，也不会留下可反查 `__code__.co_consts` 的入口。
- **trace/profile**：探针新增 `sys.getprofile()` 检查（原仅 gettrace/
  monitoring）。
- **注册守卫 + 事件方法类型守卫**：`_register` 保存绑定到真实角色的
  守卫（无参调度执行原 handler，带 Recorder/额外参数直接返回）；生成的
  事件方法开头有 `if type(self) is not <本类>: return None`，即使攻击者
  绕过注册表、直接 `cls.__dict__[method](Recorder())` 也不会产生任何
  getattr/setattr 记录。真实角色/克隆体都是本类实例，语义不变。
  这能挡住“Recorder 冒充 self”的路径，但**不能**挡住 F-18：攻击者用
  真实实例 + 类级 `__getattribute__/__setattr__` 钩子记录属性访问，
  不需要 trace/profile，守卫（`type(self)` 恒真）不会触发。客户端内
  无法区分“真实实例被观察”，因此**不把这层当保密边界**。

### 16.3 诱饵去结构化

- `_pad_expr` 不再按簇序号编码，改为逐函数独立随机运算链；A12b 的
  “位模式解出 serial / 最高 serial 是诱饵”失效。
- 诱饵函数（永不执行）追加 1~3 个随机死块/循环/推导突变；即使攻击者
  剥离 pad 做归一化，也不再与任何真簇构成克隆对（覆盖率判据失效）。

### 16.4 实测（攻击脚本原样）

| 攻击 | v2.9 | v3.0 |
|---|---|---|
| A13b（hashlib 钩子 + gc + sys.exit） | rc=0 全段成功 | **rc=1**：`EOFError`（dec 返回空），无 dump |
| A11b（递归 AST） | rc=0 全量 | **rc=1**：`未找到片段元组` |
| A12b（serial + 归一化） | 13/13 全中 | pad 无 serial、诱饵有独立突变；克隆对判据失效 |
| 纯 Python / native 运行 | rc=0 | rc=0（seed 1、Csq） |

### 16.5 仍然不承诺

- 适配后的静态脚本仍可解析 blob、递归求值并恢复载荷（纯 Python 无证
  不可避免）；F-19 实测 Tier 1 零执行恢复，`''.join` 拼接顺序可读；
- C 级 hook / 内存转储 / `gc`/闭包扫描仍能取得运行时明文；
- 授权机插桩仍可恢复产物并取得本机指纹；
- 语义级 SB3 重建仍可通过“真实实例 + 类级属性钩子”完成（F-18；
  注册守卫只防 Recorder，不是保密边界）。

### 16.6 v3.1（0.14.1 / 3.1.0）P0 收口

- **F-16（Critical）**：解密路径移除 `hmac.new` / `base64.b64decode` /
  `base64.b85decode` / `zlib`/`bz2`/`lzma`：
  - HMAC 改用 `_hashlib.hmac_new`（C 级）；
  - 编码只用 base64，解码走 `binascii.a2b_base64`（C 级）；
  - 载荷不再压缩（体积换掉可替换的解压原语）；
  - 启动校验 `_hashlib` 构造函数、`hmac_new`、`a2b_base64` 类型；
    命中即 `dec` 返回空。**不**检查 `sys.exit`/`marshal.loads`
    （宿主/测试会合法包装，F-20）；不提供环境变量旁路。
- **F-17（High）**：字符串表改为 Vault：UTF-8 字节 XOR 后存单一
  `bytes` blob，按索引现场解密；构造时覆盖传入列表，之后没有
  `tuple[str]`/`list[str]` 明文表。GC 不再能抓 1,128/1,140 条明文；
  但找到 Vault 后仍可逐个 `__getitem__`，这是残余。
- **F-20（Low）**：删除 `sys.exit`/`hashlib`/`marshal.loads` 的全局
  类型检查（避免 pytest/IPython/调试宿主误伤）；只检查实际解密原语
  （`_hashlib`/`hmac_new`/`a2b_base64`）；不提供环境变量旁路；失败
  仍是静默腐蚀（安全性选择，文档已注明）。
- **F-18/F-19**：不宣称已修复，按上述边界如实记录。

实测（v3.1 探针）：包装 `hmac.new` / `zlib.decompress` /
`base64.b64decode/b85decode` 后，产物运行期这些钩子**一次未被调用**
（`HOOKS []`）；GC 中 100+ 字符串容器均为 pygame 内部表，不含业务
标记（`TABLES_WITH_MARKER []`）。

### 16.7 v3.2（0.14.2 / 3.2.0）F-21/F-22 收口

- **F-22（Medium）启动明文窗口**：去掉 `n_L = []` + 逐条 `append(str)`。
  boot 把每个解密出的 UTF-8 **字节**直接加密写入 Vault（`add(raw)`），
  全程没有 `list[str]`；2 ms GC 轮询不再能抓到 1,147/1,140 条明文
  （OBF-2m 回归）。
- **F-17 外部取表**：Vault `__getitem__` 增加调用方 code object 白名单
  （`allow_tree` 在 stage1/簇 exec 前登记全部嵌套 code object）。
  外部线程/脚本拿到 Vault 后调用返回 `''`（实测 1260 次全部 `''`）。
  **native 不启用该守卫**（Cython 帧语义不同，且 C 层攻击本就绕过）；
  C 层 `PyObject_GetItem` 仍可能取到明文，这是客户端残余边界。
- **F-21（Medium）`marshal.loads` 截获串表**：字符串表改为自定义
  `[count][len][bytes]` 二进制格式，不再经过 marshal；包装
  `marshal.loads` 只能看到主载荷/簇 code object，不再看到
  `list[1140]` 串表密文。code object 仍经 marshal（P1 native codegen
  才能根治），文档不宣称已关闭。
- **fail-closed**：标签不符立即返回空（去掉压缩后，错误密钥可能
  marshal 出“可执行”垃圾并进入主循环/挂起；现在 boot 快速失败）。
- **F-18/F-19/C 层 hook**：仍未修复，按 §16.5 边界如实记录。

Tier 1+Tier 2 能给到的是“**未适配脚本失效 + 适配成本显著上升 + 离线/
错机门禁**”，不是“不可还原”。内容级保密仍需要外部密钥或服务端授权
（当前不做 Tier 3）。

---

## 17. v3.3：外部攻防评估修复（0.15.1 / 混淆器 3.3.0）

外部评估（2026-12，见评估报告的 D1–D11）确认：对“控制运行环境的攻击者”
无法在纯 Python 内根治。本轮按报告的可落地项逐条处理，并保留如实边界。

| 编号 | 处理 | 实现位置 |
|---|---|---|
| D1 审计钩子截获 `exec` | 入口注册 `sys.addaudithook` 守卫，运行期新增钩子即 Silent Corrupt；启动前已装钩子的场景仍不可检测 | `payload.py` 审计守卫段 |
| D2 自校验只绑定磁盘文件 | 新增**内存 code object 递归摘要**（`co_code`/名字表/参数计数），比对当前帧代码；仅在与构建解释器 patch 版本一致时校验，避免字节码差异误伤 | `payload.py` `_digest_code` + 加载器 |
| D3 防御与解密可分离 | 防御状态（`n_bad`/探针/版本/磁盘自校验/内存摘要）由 `_okv` 汇总后**参与根密钥最终化**：无许可证时 `K = H(kroot + _okv)`；有许可证时 `K' = H(H(kroot + _okv) + n_bind)`（与构建端同序）。删掉检查不再只是“少破坏一次”，而是直接得到错误密钥；只有标签/许可证过期等运行期失败仍走 `_cr`。纯 Python 仍可整体重实现，边界见 §16.5 | `payload.py` `defense_bind` + `_okv` |
| D4 native 仅编译 loader | stage1 + 簇里的真实 `main` 拼成单模块 `game.pyx`，与 loader 一起 Cython 编译（stage1 已含全部函数/类，簇是加密副本；诱饵簇不参与编译）。loader 导入 `game` 后注入 Vault/模块命名空间/`ASSETS_DIR`/`__name__` 并调用 `main`。分发物为 `core`+`game` 两个扩展，不再含 stage1/簇字节码；构建时间与体积显著上升 | `native.py` + `payload.py` native 分支 |
| D5 诱饵不可加载/不执行 | 为诱饵引用的顶层名补空类哑定义；启动后在守护线程里执行每个诱饵跳板（异常吞掉），两个筛选判据同时失效 | `ast_obf.py` + `payload.py` |
| D6 字符串库可整表枚举 | 字符串引用改为逐调用点 `(idx, token)`；密文密钥流种子为 `kroot+idx+token`，同一字符串在 N 个调用点产生 N 份独立密文。拿到表密文后无法用一条循环/一把密钥全量导出 | `ast_obf.py` + `payload.py` + Vault |
| D7 指纹单路可伪造 | 指纹改为**多路固定槽位**：机器 ID + 固定 MAC（忽略随机兜底）+ DMI `product_uuid` + 架构；签发端与运行端逐槽一致 | `license.py` + `payload.py` |
| D8 回拨时钟延长有效期 | 增加单调时间锚点（临时目录记录最大时间，回拨 > 1 天即腐蚀），作为提高成本手段 | `payload.py` 许可证段 |
| D9 擦除与游戏线程竞争 | `_dec` 遍历前取分段表**局部快照**（bytes 不可变），擦除不再导致 `IndexError` | `payload.py` `_dec` |
| D10 `sb3obf` 静默忽略参数 | 未知 `--xxx` 直接报错退出，并提示改用 `python -m obfuscator.cli` | `converter.py` |
| D11 无效转义告警 | 修正运行时模板中的 `"C:\Windows"` 为原始字符串 | `runtime_code/runtime_class.py` |

### 仍未关闭（如实记录）

- **启动前安装的审计钩子**（报告攻击 A）：CPython 不提供枚举接口，
  纯 Python 无法检测；只能靠 native/服务端边界。
- **内存代码摘要的覆盖范围**：只覆盖 `co_code`/名字表，不含常量值
  （期望摘要本身是常量，包含会自指）。改写常量仍需磁盘自校验兜底。
- **原生产物**：native 模式关闭磁盘自校验与内存摘要（`self_hash=False`），
  这两项只对纯 Python 产物生效；但 stage1/簇已编译进 `game` 扩展，
  字节码级反编译面随之消失。`game.pyx` 使用 `binding=True` 是因为运行时
  装饰器会给函数写 `__name__`/`scratch_meta` 属性，Cython 的
  `binding=False` 会把函数变成属性不可写的 builtin。
- **native 的字符串表注入窗口**：`game` 模块顶层常量会在 `import` 时
  立即求值字符串表，loader 只能先把 Vault 临时挂到 `builtins`，导入后
  立刻移入 `game.__dict__` 并删除 builtins 属性；该窗口内同进程代码
  可看到该随机名属性。
- **native 的 Vault 调用方白名单关闭**（`frame_check=False`）：Cython
  帧语义不同，且 C 层攻击本就绕过此守卫；native 下字符串表仍可经
  Python 对象反射/GC 枚举，保密依赖“每条调用点独立密钥”抬高成本。
- **D6 的残余**：调用点 `(idx, token)` 必须出现在 stage1/簇里，攻击者
  在解密后仍可拿到 Vault 的键映射并逐项调用（纯 Python 下受调用方
  code object 白名单限制，native 下无此限制）；D6 的目标是阻止
  “拿到表密文后一把密钥全量解密”，不是阻止进程内观察。
- **审计钩子的调用成本**：守卫会在每个审计事件（包含 Vault 每次
  `sys._getframe` 产生的 `sys._getframe` 事件）上被调用，因此事件名
  必须在钩子外预构造；否则热路径每次都要造字符串。测试若用后台线程
  高频 `gc.get_objects()` 轮询，则需注意 CPython 3.11 的已知竞争：
  `gc.get_objects()` 会给另一线程“由生成器构建中的 tuple”增加引用，
  使 `PyTuple_SetItem` 的 refcount 检查抛
  `SystemError(tupleobject.c)`——这与混淆器无关，测试探针应在启动
  轮询线程前预导入 pygame（首次导入 `pkg_resources/typing` 最容易
  触发）。

### 复核方式

```bash
cd src
python -m obfuscator ../example/scpy_demo.sb3 /tmp/demo_obf.py --seed 1
# 1) 正常可运行
python /tmp/demo_obf.py --headless --frames 10 --no-audio
# 2) 内存改写入口（保留原文件）-> integrity 失败
# 3) 运行期 sys.addaudithook(...) -> integrity 失败
```

对应回归测试：`tests/test_obfuscator.py` 中的
`test_memory_code_tamper_detected`、`test_audit_hook_guard`、
`test_decoy_clusters_loadable`、`test_sb3obf_rejects_unknown_flags`。


