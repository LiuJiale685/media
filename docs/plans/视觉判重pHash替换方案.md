# 视觉判重 pHash 替换方案（dHash → pHash）

> 范围：媒体端「视觉判重」的指纹算法，**仅替换指纹与重新标定阈值**。
> 无 schema 变更：`visual_sigs.sha256` 仍是主键，`sig` 仍是 8 字节 BLOB，`algo` 仍是文本列，`SCHEMA_VERSION` 不动。
> 不改下载端判重，不改「隐藏 / 清理」语义、不改一键处理语义。

## 1. 背景

「疑似重复（已处置）」页面出现了一类反直觉现象：**两张缩略图肉眼看完全一致，
置信度却只有 19% / 41%**。排查后确认不是展示问题，也不是置信度公式写错，
而是底层指纹算法选型不适合「同一内容的不同转码 / 压缩版本」这一主场景。

## 2. 根因与实测

### 2.1 现场样本（取自带库 `H:\ll\media.sqlite` 最新扫描）

| 组 | 成员 | kind | dHash 距离（现状） | pHash 距离（实测） | 原置信度 |
| - | - | - | - | - | - |
| group 1556 | `23558356992.jpg` / `17578328064.jpg` | photo | 6 / 64（顶格） | **0 / 63** | 19% |
| group 871 | `8377.mp4` / `55881.mp4` | video | 5 / 64 | **2 / 63** | 41% |

- JPG 组：字节数 97792 vs 101780、尺寸比 0.96；MP4 组：时长 192s vs 193s、同一分辨率 640×1136、
  字节数 26963390 vs 26968017。两组都是**同一内容的不同转码/压缩版本**，肉眼一致。
- dHash 原理是把图缩成 9×8 灰度、逐行比较**相邻像素谁更亮**。转码/压缩微调了局部像素亮度，
  相邻明暗关系翻转，bit 就变——所以肉眼一致但距离顶格。
- 置信度公式 `s_hash = 1 − dmax / VISUAL_HAMMING_MAX` 把**判重阈值**当作归一化分母：
  `dmax = 6` 时 `s_hash = 0`，占 80%/65% 权重的哈希分直接归零，只剩尺寸/时长撑分 → 19% / 41%。

**结论**：问题在 dHash 对转码敏感 + 阈值顶格归零，换 pHash 可从根上把距离压回 0–2。

### 2.2 pHash 全库抽样分布（用于标定阈值）

在最新一次扫描的 1815 个组 / 3959 个成员中，随机取 150 对组内成员、
149 对不同组的成员，重算 pHash（63 bit）：

- 组内对（dHash 判同组）：`{0: 94, 2: 38, 4: 9, 6: 4, 8: 3, 12: 1, 14: 1}` → 149/150 ≤ 12
- 跨组对（dHash 判不同）：**最小 20**，集中在 26–34（20:1, 24:3, 26:18, 28:22, 30:19, 32:31, ...）
- 两组之间有明显空隙：**组内最大 14，跨组最小 20**。

## 3. 算法设计（pHash · DCT）

### 3.1 指纹计算（`visual_dedup.compute_phash`）

1. `ffmpeg` 把缩略图 `<库>/.thumbs/<sha>.thumb` 缩成 **32×32 灰度裸字节**：
   `-vf scale=32:32:flags=area,format=gray -frames:v 1 -f rawvideo -`
2. 对 32×32 做 2D DCT-II，只取左上 **8×8 低频**（结构信息，抗压缩/缩放/亮度）。
3. 去掉 DC 分量 `(0,0)`（只反映整体亮度），剩 **63 个系数**。
4. 取 63 个系数的**中位数**作阈值，逐系大于中位数记 1、否则记 0 → **63 bit**。
5. 写入 8 字节（最高位补 0），与现有 `hamming(a, b)` 完全兼容，长度不变。
6. 纯 Python 用**可分离 DCT**（先按行取 8 个频点，再按列取 8 个频点），不引入 numpy/Pillow。

实现要点（纯 Python，实测 0.8ms/张）：
- `N = 32`、`LOW = 8`，预计算 `cos[(2x+1)·u·π/(2N)]` 表（u=0..7, x=0..31）。
- 对整张 32×32 逐行做 1D 变换得到 32×8，再逐列对 8 个频点做 1D → 8×8 系数。
- 阈值化按固定顺序遍历 (v 外层 u 内层，跳过 (0,0))，保证同一图稳定产出同一指纹。

`ffmpeg` 解码是该步骤唯一重开销（实测约 97ms/张，与现有 dHash 完全相同）；
pHash 本身计算只 0.8ms，对全库重扫耗时**无实质影响**。

### 3.2 常量（`media_store.py`）

| 常量 | 原值 | 新值 | 说明 |
| - | - | - | - |
| `DHASH_ALGO` | `"dhash64-v1"` | 改名 `PHASH_ALGO = "phash64-v1"` | 换算法名 = 旧指纹自动失效 |
| `DHASH_W, DHASH_H` | `9, 8` | 改名 `PHASH_N = 32`、`PHASH_LOW = 8` | 采样边长 / 低频边长 |
| `VISUAL_HAMMING_MAX` | `6` | **`12`** | 判重阈值，依据 §2.2 抽样：覆盖 149/150 组内对，与跨组最小 20 留 8 bit 余量 |
| `VISUAL_HASH_CONF_SCALE` | — | 新增 **`24`** | 置信度哈希分归一化尺度（见 §3.4） |
| `VISUAL_MIN_THUMB_EDGE` | `32` | `32` 不变 | 注释由「dHash 退化」改为「pHash 退化」 |
| `VISUAL_SIZE_RATIO_MIN/MAX` | `0.3 / 3.0` | 不变 | 候选粗筛基础 |
| `VISUAL_DURATION_TOL` | `0.02` | 不变 | 视频双闸 |

> 阈值 12 的依据：dHash 阈值 6/64 ≈ 9.4%；pHash 12/63 ≈ 19% 看似更松，但 pHash 距离分布
> 高度聚集（组内 0–4、跨组 20+），实际可分的空隙更大（组内最大 14 vs 跨组最小 20）。
> 12 是保守初值；全库重扫后按实际分布再校准（见 §5.3）。

### 3.3 判重入口（`visual_dedup.py`）

- `compute_dhash` 替换为 `compute_phash`（保留 `_run_process` 注入，便于单测 mock）。
- `_RAW_BYTES = ml.PHASH_N * ml.PHASH_N`（1024 字节，校验解码长度）。
- `compare()` 逻辑不变（仍比 `hamming > hm` 与双闸）；`hamming()` 不用改（仍对 8 字节做异或计数）。
- 缓存复用条件 `raw["algo"] == ml.DHASH_ALGO` 改为 `== ml.PHASH_ALGO`（`scan_library`）。
- `_sig_row` 的 `algo` 写 `ml.PHASH_ALGO`。

### 3.4 置信度归一化（配套，与阈值解耦）

现状 `_visual_confidence` 的 `s_hash = 1 − dmax / VISUAL_HAMMING_MAX` 把**判重阈值**当分母，
阈值边缘（刚好进组）天然 0 分。替换后建议解耦：

```python
s_hash = max(0.0, 1.0 - dmax / ml.VISUAL_HASH_CONF_SCALE)   # 24，不再是 VISUAL_HAMMING_MAX
```

- 分子仍是组内两两最大 pHash 距离 `dmax`。
- 分母用独立的 `VISUAL_HASH_CONF_SCALE = 24`（= 2×阈值）：`dmax=0→1.0`、`6→0.75`、`12→0.5`。
- `strict`（高置信）条件保持 `dmax == 0`、尺寸比 ≥ 0.95（视频另加分辨率一致、时长差 ≤1%），
  即高置信仍要求指纹逐 bit 一致，纯色/渐变等盲区不会被误判为高置信。

**预期效果**（用 §2.1 两个样本代入）：

| 组 | 新 dmax | 新 s_hash | 新置信度 | 原置信度 |
| - | - | - | - | - |
| JPG（photo） | 0 | 1.00 | **99%**（high） | 19%（low） |
| MP4（video） | 2 | 0.917 | **89%**（mid） | 41%（low） |

MP4 组仍差 1 秒时长（`s_dur≈0.74`），所以落在 mid 而非 high，符合「有轻微时长差异」的事实。

## 4. 改动清单

| 文件 | 位置 | 改动 |
| - | - | - |
| `media_store.py` | L76–78 | 常量改名 / 新增 `PHASH_ALGO`、`PHASH_N`、`PHASH_LOW`、`VISUAL_HASH_CONF_SCALE`；`VISUAL_HAMMING_MAX` 6→12 |
| `visual_dedup.py` | L27 | `_RAW_BYTES` 改用 `PHASH_N²` |
| `visual_dedup.py` | L41–63 | 新增 `compute_phash`（可分离 DCT）；保留 `compute_dhash` 可删，建议删以减代码面 |
| `visual_dedup.py` | L276、L303、L369 | 缓存判断 / 调用 / 写 algo 全部切到 `PHASH_*` |
| `media_service.py` | L1997 | `s_hash` 分母改 `ml.VISUAL_HASH_CONF_SCALE` |
| `tests/test_media_core.py` | L517/520/622/1791 | `mlib.DHASH_ALGO` → `mlib.PHASH_ALGO`；新增 §6 用例 |

没有 schema 变更，`contract_golden.json`、`SCHEMA_VERSION` 均不动。

## 5. 迁移与重扫

### 5.1 指纹自动失效

`scan_library` 只复用 `status='ok'` 且 `algo` 等于当前算法名的缓存行。
算法名从 `dhash64-v1` 换成 `phash64-v1` 后，旧指纹**不会被复用**，下一次扫描逐 sha 重算并
`INSERT OR REPLACE`（`visual_sigs.sha256` 是主键），无需单独迁移脚本。

### 5.2 分组与已处置

- `dup_groups` 每次重扫整体 `DELETE` 重建，分组自动刷新。
- `dup_decisions`（人工作出的隐藏/清理决定）不动，已处置态保留。

### 5.3 全库重扫与阈值校准

1. 改完常量后，走现有视觉扫描入口做一次全量重扫（耗时与旧版同量级，主开销是 ffmpeg 解码）。
2. 统计新 `dup_groups` 的 `hamming` 分布 + 随机跨组对分布，确认「组内上沿 / 跨组下沿」空隙；
   若组内出现明显长尾或跨组出现 ≤12 的对，调整 `VISUAL_HAMMING_MAX`（以及配套的 `VISUAL_HASH_CONF_SCALE`）。
3. 校准脚本（一次性，不落仓）：
   - 组内：最新 `scan_id` 的组内两两 pHash 距离；
   - 跨组：不同组随机对距离，取最小若干。
4. 建议先在小日期范围试跑，确认分布无异常再全量。

## 6. 测试（`tests/test_media_core.py`）

1. `compute_phash`：mock `_run_process` 返回 32×32 灰度裸字节，验证输出 8 字节、非空；
   两张相同输入 → `hamming == 0`；两张差异输入 → `hamming > 0`。
2. 阈值：构造 `hamming = 12` 的一对（photo）→ `compare()` 为真；`hamming = 13` → 为假。
3. 缓存：`visual_sigs` 中 `algo='dhash64-v1'` 的行不被复用（会重算）；`algo='phash64-v1'` 被复用。
4. 置信度：`dmax=2` 的 photo 组 → `conf_level` 不再是 low；`dmax=12` → 仍按中/低分档；
   视频组 `dmax=2` + 同分辨率 + 时长差 0.5% → 分数明显高于 41%。
5. 高置信护栏：`dmax > 0` 的组不得判为 high；`strict` 仍要求 `dmax == 0`。
6. `scan_library` 端到端：mock `_run_process` 产出指定灰度数据，验证重扫后旧 `algo` 行被覆盖、
   新旧分组按 pHash 结果生成。
7. 跑全量 `python -m unittest discover -s tests -q`，确认零回归。

## 7. 风险与回滚

| 风险 | 应对 |
| - | - |
| 阈值 12 在更大样本上有长尾 | 全库重扫后按 §5.3 重新校准；先小范围试跑 |
| 纯色 / 渐变 / 大字截图的盲区仍在 | pHash 与 dHash 同理，本次不解决；高置信仍要求 `dmax==0` 不会误升，后续由方案 C（颜色直方图 / 二次确认）兜底 |
| 全量重扫耗时 | 瓶颈仍是 ffmpeg 解码，与原算法同量级；可分批、中断续跑 |
| 回滚 | 改回 `DHASH_ALGO` 与相关常量、还原 `compute_dhash` 即可；`git revert` 后重扫一次即回旧分组（旧 dHash 指纹会因 algo 名不同自动重算） |

## 8. 明确不做

- 不引入 numpy / Pillow（纯 Python + 现有 ffmpeg）。
- 不改 schema（`visual_sigs` 表结构与列长度均不变）。
- 不改「隐藏 / 清理 / 一键处理」的任何语义。
- 不改候选粗筛（仍按 kind + size 比区间）。
- 不自动启用方案 C（双哈希 + 颜色直方图），留作后续盲区兜底。
- 不为阈值校准加永久脚本：一次性统计，结论写回本文档/常量注释。

## 9. 执行顺序

1. `media_store.py`：常量改名 + 新增 `PHASH_*`、`VISUAL_HASH_CONF_SCALE`，`VISUAL_HAMMING_MAX` 改 12。
2. `visual_dedup.py`：`compute_phash`、`_RAW_BYTES`、缓存判断、`_sig_row`。
3. `media_service.py`：`_visual_confidence` 的 `s_hash` 分母切到 `VISUAL_HASH_CONF_SCALE`。
4. `tests/test_media_core.py`：常量引用更新 + 第 6 节用例；跑全量测试。
5. 全库重扫 + 阈值分布校准（§5.3）；确认两个现场样本置信度抬到 99% / 89%。
