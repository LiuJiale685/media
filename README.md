# 收藏媒体库（媒体端）

Telegram 收藏媒体的**浏览 / 标签 / 冷归档 / 去重**服务。与下载器（`../downloader`）是两个
独立进程、独立仓库，只通过磁盘上的两份 SQLite 契约库协作，不共享代码、不互相 import。

- 来源：由 `telegram_download` 仓拆分而来（阶段 1，源 commit `a9cb906`）
- 设计文档：[媒体库剥离方案](../telegram_download/docs/plans/媒体库剥离方案.md)（完整方案、契约与验收标准都归档在旧仓 `docs/plans/`）

## 职责边界

媒体端独占 B 业务库（`media.sqlite`）与共享媒体目录：

- 浏览/筛选/搜索、相册分组、按内容 sha256 合并、统计
- 标签体系（层级、别名、版本回滚、批量打标）
- 收藏夹、视觉判重（隐藏/分组/清理）、媒体导入与目录打标
- 冷归档 / 还原（打包上传、缩略图门禁、抽帧 L2）
- 缩略图兜底（L2 本地抽帧、`thumb_state` 记账）
- 按标签树导出（复制/移动）与删除（回收站/永久），一切以内容 sha256 为单位

**不负责**：Telegram 登录、下载、判重、限流、撤回捕获——全部在下载端。

## 启动

```bat
python media_service.py --set-user     :: 首次使用：创建登录账号（设置密码 + 绑定 TOTP）
start_media.bat                        :: 默认 0.0.0.0:8766，免鉴权
start_media.bat 127.0.0.1 8766 --auth  :: 第 3 个参数透传给服务，这里启用登录
```

- 浏览页：<http://127.0.0.1:8766/viewer.html>（当前默认免鉴权，直接进）
- 登录页：<http://127.0.0.1:8766/login.html>（启用 `--auth` 后未登录会跳到这里）
- 归档页：<http://127.0.0.1:8766/archive.html>
- 交互式设置归档密码：`python media_service.py --set-archive-password`
- 可用环境变量 `TG_PYTHON` 指定解释器。

## 用户系统（密码 + TOTP 双因素）

> **当前状态：默认免鉴权。** 为方便本机/内网调试，服务默认不校验登录，
> 不带参数启动即可直接访问。需要登录时用 `--auth` 启动，或按下方
> 「如何恢复登录门禁」永久改回。

启用后效果：**没有登录会话就进不去任何页面，也调不通任何 `/api/*`、`/thumb/*`、`/media/*`**。

- 账号数据存在 `auth.json`（口令只存 PBKDF2-SHA256 派生值，TOTP 密钥 base32 明文存盘，
  会话签名密钥同文件）；该文件已在 `.gitignore` 中排除，**切勿提交**。
- 登录 = 用户名 + 密码 + 手机验证器 6 位动态码（RFC 6238 TOTP，30 秒一步，
  容忍前后各 30 秒，同一步长只可用一次以防重放）。
- 会话为 HMAC 签名的 HttpOnly Cookie（默认 12 小时），服务重启不失效；
  右下角侧栏显示当前账号，可点「修改密码」「退出登录」。
- 修改登录密码：网页侧边栏当前账号旁「修改密码」/ 客户端顶栏「改登录密码」/
  `POST /api/auth/password`（需登录；旧密码校验 + 新密码 ≥8 位且 ≥4 种字符，
  新密码不能与旧密码相同）。改密**不换 TOTP 密钥**，但会递增该账号的会话版本，
  其它端旧 Cookie 立即失效（当前端自动换发新 Cookie，保持登录）。
- 同一来源连续失败 5 次锁定 5 分钟。

账号维护命令：

```bat
python media_service.py --set-user bob      :: 新建/重置账号，终端打印 TOTP 密钥与 otpauth URI
python media_service.py --list-users        :: 列出账号与最近登录时间
python media_service.py --show-totp bob     :: 重新显示 TOTP 密钥与当前动态码（换手机时用）
python media_service.py --del-user bob      :: 删除账号
```

把打印出的密钥粘进 Google Authenticator / 1Password / Aegis 等验证器即可；
绑定时可先用 `--show-totp` 显示的当前动态码验证是否同步。

### 登录门禁

```bat
python media_service.py                  :: 默认：需要登录（密码 + TOTP）
python media_service.py --no-auth        :: 临时关闭登录门禁（本次启动有效）
```

免鉴权时所有页面、`/api/*`、`/thumb/*`、`/media/*` 无需会话即可访问，等于把媒体库对
监听范围内的任何人完全公开（默认监听 `0.0.0.0`，同网段设备都能直连）。

**特别注意**：库里一旦存在加密保险箱（`.vault/`），`--no-auth` 会被强制忽略并在启动
日志里提示 —— 否则「保险箱锁定」形同虚设。开关定义在 [media_service.py](media_service.py)
的 `AUTH_DISABLED_BY_DEFAULT`（当前 `False`），全仓搜索 `AUTH_DISABLED` 与 `no_auth`
即可找全所有引用点。

## 目录

| 路径                                                                                | 说明                                                    |
| --------------------------------------------------------------------------------- | ----------------------------------------------------- |
| `media_service.py`                                                                | HTTP 服务与全部 B 侧业务入口（含登录门禁）                             |
| `auth.py`                                                                         | 用户系统：PBKDF2 口令、TOTP 双因素、签名会话 Cookie、失败限速              |
| `media_store.py`                                                                  | B 业务库读写（索引、标签、集合、统计）                                  |
| `contracts_media.py`                                                              | 拆仓冻结规则（与下载端 `contracts_dl.py` 逐字一致）                   |
| `archive.py`                                                                      | 冷归档/还原（打包、上传、缩略图门禁）                                   |
| `thumbs.py`                                                                       | 缩略图兜底：L2 抽帧、记账、`ensure_thumbs` 门禁                     |
| `import_media.py` / `sync_to_media.py` / `visual_dedup.py` / `migrate_library.py` | 导入文件夹、下载目录增量回灌（导入下载：仅处理下载目录现存文件）、视觉判重、旧库迁移 |
| `export_media.py`                                                                 | 导出/删除内核：标签树映射、导出计划与执行、删除计划（只依赖 `media_store`）         |
| `db_check.py`                                                                     | 库结构检查 / 修复的固定入口（生产排障用，一次性的库排查代码统一写这里）              |
| `vault/`                                                                          | 加密保险箱内核：文件格式、XChaCha20-Poly1305、SQLCipher 连接、迁移器、服务集成层 |
| `vault_migrate.py`                                                                | 保险箱迁移 CLI：`preflight` / `run` / `verify` / `status` / `rollback-report` / `reseal` / `passwd` |
| `web/`                                                                            | 浏览/归档/登录前端（`app.css`、`app-common.js` 为共用资产，**以本仓为准**） |
| `tests/`                                                                          | 单测、契约黄金样本、冷归档端到端脚本                                    |

## 加密保险箱

方案与实测结论见 [docs/plans/媒体库加密保险箱方案.md](docs/plans/媒体库加密保险箱方案.md)。
媒体文件以 PVLT-FILE-V1 逐块加密，B 库（`media.sqlite`）转 SQLCipher，A 库保持明文。

```bat
pip install -r requirements-vault.txt        :: PyNaCl / cryptography / sqlcipher3 / av

python vault_migrate.py preflight "H:\Sky Mirror\test"   :: 只体检，不改数据
python vault_migrate.py run "H:\Sky Mirror\test"         :: 建保险箱并迁移（可断点续跑）
python vault_migrate.py verify "H:\Sky Mirror\test"      :: 全量解密校验
python vault_migrate.py reseal "H:\Sky Mirror\test"      :: 巡检非豁免明文残留并就地补加密（先加 --dry-run）
python vault_migrate.py passwd "H:\Sky Mirror\test"      :: 修改保险箱密码（A 档，不重加密媒体）
```

迁移前必须先停媒体服务与下载端 ingest。迁移完成后：

- 服务启动即 **LOCKED**，页面会弹出解锁框；`/api/vault/unlock|lock` 是唯一入口，
  密码只走 POST body，不落命令行、不落日志、不落 `libraries.json`。
- **口令策略**：保险箱口令至少 12 位且含 3 类字符（小写/大写/数字/符号）；只作用于
  新建、重新加密与改密码，已有旧口令仍可解锁。
- 锁定期间 `/media/*`、`/thumb/*`、`/api/*` 一律 423，**绝不回落明文**。
- **全路径 fail-closed**：库根存在 `.vault/` 时，B 库必须是 SQLCipher、`media/` 下非豁免文件
  必须是 PVLT；发现明文一律拒绝（服务端 500 提示执行 `reseal`，`db_check.py` 巡检报告，
  不自动降级）。启动前必须已创建登录账号（`--set-user`），否则拒绝启动。
- **空闲自动锁定**：默认 30 分钟无业务操作自动上锁；轮询/静态资源不计活动，播放中与长任务
  期间不锁；`vault_idle_seconds`（及 `vault_pause_grace`）在库配置里可调，`0` 关闭。
- **修改密码（V-27 A 档）**：网页侧边栏 / 客户端「修改密码」/ `vault_migrate.py passwd`。
  只重写 `.vault/vault.header`（新 salt/nonce 重新封装同一 VMK），**不重加密媒体与 B 库**，
  修改后可立即解锁；但旧 `vault.header` 备份配旧口令仍能解开该库，因此修改后必须用新 header
  替换所有异地备份。若旧口令已泄漏且存在旧 header 备份，A 档不足以吊销访问权，需走 B 档
  （轮换 VMK + 重写全部密文；本轮只设计未实现）。
- **临时文件**：归档/账本临时快照落库内 `.tmp/`（豁免加密），启动自动清扫历史 `tg_*` 残留，
  亦可用 `python media_service.py --wipe-temp` 手动清理系统 `%TEMP%`。
- **使用前提是整盘加密**：Vault 只加密库内文件（PVLT 密文 + SQLCipher B 库）。操作系统页面文件、
  休眠文件、缩略图缓存（Windows）、文件系统元数据与备份快照都可能保留明文副本，因此
  **请对存放媒体库的磁盘启用全盘加密（BitLocker / LUKS / FileVault），并关闭系统缩略图缓存**。
  仅靠 Vault 不能保证设备丢失时的全盘数据安全。
- **锁定不解锁浏览器缓存**：锁定只让服务端拒绝再吐数据，浏览器已缓存的图片/视频、预览与内存副本
  不会自动清除；在共享设备上请用**无痕窗口**或看完即清缓存/退出浏览器。锁定后如需彻底清理，
  请关闭浏览器并清理其缓存文件。
- **不保证历史明文物理擦除**：迁移前明文媒体曾经落在磁盘上，Vault 迁移（原地加密 + 原子替换）
  不会擦除磁盘块、备份快照或日志里的旧明文；对高敏感数据请迁移后再对全盘做一次安全擦除/重写，
  或从零创建加密库而非就地迁移。
- 加密库里的 `size` / `mtime` 两列仍是**明文语义**，`sha256` 永远是明文 sha。
- 导出、转移、归档出库一律解密为明文；入库（导入 / 回灌 / 还原）一律落密文。
- 归档目录 `archives/` 仅豁免归档包（`.bz` / `.bz.sha256` / `.sha256`）；加密库导出账本
  备份改写到库外 `<库名>-ledger-export/`，不再在库内留下明文 `ledger_*.zip`。
  账本包（`ledger_*.zip`）**本身是明文 SQLite 快照**，仅供参考/离线排障，请自行加密后再上传或
  异地保存，并在用完后及时删除。

## 数据契约（与下载端共享）

- **A 库** `library/index.sqlite`：下载流水，仅身份/元数据列，由下载端写入；媒体端只读。
- **B 库** `library/media.sqlite`：业务全量（tags/state/archive\_id/thumb\_state…），媒体端独占写入。
- 共享媒体目录与 `.thumbs/`：两端都读写；缩略图文件名规则由契约统一。
- `contracts_media.py` 必须与 `../downloader/contracts_dl.py` **逐字一致**；规则漂移由
  `tests/fixtures/contract_golden.json` 黄金样本兜底，改动需双端同步。

## 导出与删除

浏览页工具栏「导出 / 转移到库 / 删除」**严格按批量选择勾中的内容**执行，标签面板每个标签下的
「导出此标签 / 转移到库 / 删除此标签内容」则按标签（含该标签的全部子标签）执行。
方案见 [导出与删除方案](docs/plans/导出与删除方案.md)。

- **全选**：批量选择模式下点「全选」，选中当前筛选范围（库 / 标签含子标签 / 搜索 / 时间 / 收藏夹）
  内的全部内容，跨分页生效，便于整批导出或删除。
- **以内容 `sha256` 为单位**：同一份内容在库内可能对应多条 path（磁盘上是硬链接），
  删除时整组一起处理，不会留下孤立路径。
- **导出**：按标签的**完整子树**建目录——选 `测试` 时，`测试/` 与 `测试/壁纸/锁屏/` 各按最深标签
  分层落盘，而不是平铺到一个 `测试/` 目录；同内容跨分支命中多个标签时归入最深的一个，
  同深度按字典序取首个，明细在预览里可展开（祖先命中不算冲突）。按选中内容导出时目录由
  内容自身的标签决定，无标签内容归入 `未分类/`。`复制` 不动库内文件；
  `移动` 复制 → 逐条大小 + sha256 校验 → 只删校验通过的内容（移入回收站）。
  目标目录必须在库外，库根 / `media/` / `.thumbs/` 及其子目录一律拒绝。
- **删除**：默认移入回收站（依赖 `pip install Send2Trash`，缺依赖直接报错，绝不静默永久删除）；
  永久删除需输入 `DELETE` 二次确认。冷归档内容默认跳过，需显式勾选才清除账本行。
- **删除后不会自动重下**：A 库（`index.sqlite`）记录仍在，下载端会视为已归档。
  找回只能回 Telegram 手动重新收藏，或从归档包还原。
- 删除不触碰标签体系：不写 `tag_versions`、不改/删 `tag_aliases`、不删标签层级节点。
- 聚合视图（库 = 全部）下导出/删除按钮禁用，需先切到单个库。

## 库检查与修复

生产库排障统一用 `db_check.py`（一次性的库检查 / 修补代码都写进这个文件，不再散落临时脚本）：

```bat
python db_check.py                       :: 检查 libraries.json 登记的全部库（B 库）
python db_check.py H:\ll                 :: 指定库目录
python db_check.py H:\ll\media.sqlite --fix   :: 检查并做安全修复
python db_check.py --a                   :: 同时检查 A 库 index.sqlite
```

- 结构检查以 `open_b_db` / `open_a_db` 生成的规范库为基准，列出缺表、缺列、列名不符、缺索引，
  并跑 `PRAGMA quick_check`；数据类问题（悬空 sha 引用等）只报告，不自动改。
- `--fix` 只做安全结构变更：重命名历史列名（如 `dup_tag_merges.keep_sha256 → keep_sha`、
  `hide_sha256 → from_sha`）、补建缺失表 / 列 / 索引，不动任何业务数据。执行前先停掉媒体服务。

## 测试

```bat
python -m unittest discover -s tests -q
python tests\e2e_cold_archive.py     :: 冷归档/还原端到端演练（自带临时库）
python tests\e2e_vault_service.py    :: 加密库 HTTP 全链路（423/Range/缩略图/重新锁定）
```

缩略图与视觉判重的视频解码首选 **PyAV**（`av`，进程内解码、可直接读加密流），
装了 `pip install -r requirements-thumbs.txt` 后不再需要 ffmpeg；
`av` 缺失时回落 `imageio-ffmpeg` 子进程，但那条路径只支持明文源（密文视频无缩略图）。
`ThumbFallbackTest` 里两个「无解码后端」用例会 patch 掉 `pyav_available`，与本机安装情况无关。

保险箱相关用例（`tests/test_vault_crypto.py`、`tests/test_vault_runtime.py`）需要
`pip install -r requirements-vault.txt`；缺 `sqlcipher3-wheels` 时会 skip 加密库连接用例，
缺 PyAV/Pillow 时缩略图链路用例会 skip 或退化为 `no_pyav` / `no_pillow`。
