# Vault 安全审计待修复项与实施计划

> 文档性质：两轮安全审计的整合整改清单（非审计报告本身）。
> 适用范围：本仓库 `vault/` 加密内核、`media_service.py` HTTP 层、`media_store.py` 数据库层、`archive.py` / `migrate.py` / `vault_migrate.py` / `thumbs.py` / `import_media.py` / `export_media.py` 等业务读写路径。
> 编号规则：`V-xx`，一旦分配不再变更，便于后续开发、测试、缺陷跟踪引用。

---

## 1. 文档背景与审计范围

### 1.1 背景

Vault 是本项目为媒体库提供的静态加密能力：密码经 Argon2id 派生 KEK，KEK 通过 AEAD 封装库级随机 VMK，再由 VMK 经 HKDF 派生 `WrapKey` / `HeaderKey` / `DbKey`，分别用于封装每对象随机 DEK、校验文件头、加密 B 库（`media.sqlite`，SQLCipher）。媒体文件采用 `PVLT-FILE-V1` 定长头 + 1 MiB 分块 XChaCha20-Poly1305-IETF 流式加密。

两轮审计的核心差异：

- **第一轮**聚焦"密码学内核是否正确、锁定语义是否成立、写入路径是否收口"，结论是：加密原语与文件格式没有问题，但**工程边界存在 fail-open 与明文副本残留**。
- **第二轮**复核后修正了两个第一轮结论（离线猜测可行性、锁定时单次泄漏上界），并新增了 11 项发现（N1–N11），主要集中在**鉴权顺序、口令策略、元数据旁路、迁移清理一致性**。

### 1.2 威胁模型（沿用，不在本轮变更）

| 在模型内 | 在模型外 |
|---|---|
| 设备丢失 | 已取得 root / 可控制运行进程内存的攻击者 |
| 磁盘被离线读取（挂载取证） | 能读进程内存的攻击者（含内存转储） |
| 未授权用户通过局域网访问服务 | 物理拆芯片级取证 |
| 备份/同步/恢复工具造成的明文扩散 | 供应链投毒 |

### 1.3 证据等级约定

本文所有问题标注证据等级，避免把推断说成事实：

- **【已确认】**：已通过代码路径逐行追踪确认，且触发条件可在当前代码下复现或必然成立。
- **【代码推断】**：调用链已确认，但触发依赖特定时序、环境或外部工具行为，未做实际构造。
- **【待验证】**：方案层面存在风险，但需要实际构建/实验确认（如 SQLCipher 连接行为、GPU 猜测速率）。

### 1.4 明确不在本文档范围内

- 不重新设计加密算法。
- 不把"Python 无法保证物理内存擦除""SSD 磨损均衡""系统快照"直接定为高危漏洞——这些统一收敛到第 11 章"能力边界"。
- 不新增没有代码依据的漏洞项。

---

## 2. 总体审计结论

### 2.1 密码学内核：合格

- 原语选择正确：Argon2id（3 轮 / 256 MiB）+ XChaCha20-Poly1305-IETF + HKDF-SHA256，无自造算法。
- 每条对象独立随机 DEK + 每次加密全新 `object_uuid` / `nonce_prefix`（`encrypted_io.encrypt_path`），块 AAD 绑定 `vault_uuid || object_uuid || version || chunk_index || plain_size || chunk_size`，**块级完整性与内容机密性成立**。
- 文件头有独立 `header_tag`（AEAD 空明文，AAD 覆盖 104B 字段区），字段篡改即失效。
- 迁移强制执行"加密后解密回读校验通过才删明文"（`migrate._migrate_group`）。
- Nonce 唯一性经复核**未发现复用**（见 V-24，结论为"无问题"，仅作记录）。

### 2.2 工程实现：不合格，存在可绕过加密边界的问题

三个层次的失败：

1. **访问控制层**：4 个 Vault POST 接口在鉴权之前被处理（V-02）。
2. **数据落地层**：迁移产生明文 B 库快照且网页路径永不清理（V-05）；账本包强制明文且落在豁免目录（V-07）。
3. **降级保护层**：`open_media` / `sha256_plain_file` 对非密文文件 fail-open（V-08）；`open_db` 按文件头嗅探，B 库可被替换为明文库后降级打开（V-06）。

### 2.3 三个必答问题（最终结论）

**Q1：不知道密码、仅能读磁盘，是否有现实可行的解密路径？**

需要拆成三个互不相同的结论：

- **密码学破解：不可行。** 无结构性弱点。
- **离线字典猜测：可行（第一轮结论需修正）。** `vault.header`（122 B）自带 `salt / ops / mem_mib / vault_uuid / nonce / wrapped_vmk`，是自足的验证 oracle，无需任何其他文件即可离线判断口令正确性。单次成本约 0.44 s（本机实测基准），瓶颈是内存带宽而非算力。详见 V-01。
- **明文副本泄漏：可行且不需要猜密码。** 见 V-05（`media.sqlite.bak`）、V-07（`ledger_*.zip`）以及设计内明文的 A 库 / `messages.jsonl` / `config.json`。

**Q2：Vault 锁定状态下是否存在绕过锁定读取非豁免明文的路径？**

- **HTTP 资源层：无。** `serve_file` / `serve_thumb` 首行即 `vault.require_unlocked(path)`，锁定返回 423，收口正确。
- **元数据层：有（V-09）。** `plain_size` / `plain_stat` 在锁定状态下直接 `open()` 读 PVLT 头，可枚举全部文件明文大小与 mtime。
- **加密层：有（V-08）。** `open_media` / `sha256_plain_file` 对非 PVLT 文件直接按明文返回，且不检查解锁状态。
- **浏览器层：有（V-12）。** 已发出的明文响应被 `public, max-age=3600` / `immutable` 缓存，锁定不会回收。

**Q3：当前版本是否适合存储敏感数据？**

- **当前（未修复）：不适合。** 默认的"网页端就地加密"路径必然留下明文 `media.sqlite.bak`；Vault 口令只校验长度 ≥ 8；4 个 Vault 接口免鉴权可被爆破与劫持。
- **修复 P0 与 P1 后：适合**"防设备丢失（需配合全盘加密）、防旁观、防离线取证"。
- **任何阶段都不适合**作为"防本地写权限者"或"防未加密整盘取证"的边界，见第 11 章。

---

## 3. 安全问题汇总表

| 编号 | 名称 | 等级 | 证据 | 主要位置 | 影响维度 |
|---|---|---|---|---|---|
| V-01 | Vault 口令无强度策略 + `vault.header` 构成离线猜测 oracle | P0 | 已确认 | `web/app-media.js:293`、`media_service.py:3688-3691`、`vault_migrate.py:81-83`、`vault/vaultstore.py:11-18,238-247` | 机密性 |
| V-02 | `/api/vault/*` 四个 POST 接口在鉴权之前处理 | P0 | 已确认 | `media_service.py:4214-4245` vs `:4247` | 机密性/完整性/可用性 |
| V-03 | 解锁接口无失败限速、无 KDF 并发控制 | P0 | 已确认 | `media_service.py:3473-3488`、`vault/vaultstore.py:230-253` | 可用性/机密性 |
| V-04 | 空账号 + 存在加密库时，"接口收权"会造成无法解锁 | P0 | 已确认 | `media_service.py:5588-5595,5618-5620`、`auth.py:79-81` | 可用性 |
| V-05 | `_convert_db` 明文 B 库快照；网页迁移不清理，与 CLI 不一致 | P0 | 已确认 | `vault/migrate.py:648-672`、`vault_migrate.py:136-159`、`media_service.py:3696-3726` | 机密性 |
| V-06 | B 库 `media.sqlite` 可被替换为明文 SQLite 并降级打开 | P0 | 已确认 | `vault/database.py:43-52`、`vault/runtime.py:330-350`、`media_store.py:1070-1102` | 机密性/完整性 |
| V-07 | `archives/` 豁免导致 `ledger_*.zip` 明文整库元数据长期驻留库内 | P1 | 已确认 | `archive.py:1074-1095,1105-1175`、`vault/vaultstore.py:58-60` | 机密性 |
| V-08 | `open_media` / `sha256_plain_file` 对非豁免明文 fail-open | P1 | 已确认 | `vault/runtime.py:385-401,404-417` | 机密性 |
| V-09 | `plain_size` / `plain_stat` 锁定状态下可读密文头元数据 | P1 | 已确认 | `vault/runtime.py:363-382` | 机密性（元数据） |
| V-10 | Argon2id 参数无上下限校验（双层均缺失） | P1 | 已确认 | `vault/vaultstore.py:211-228`、`vault/crypto.py:64-68` | 可用性 |
| V-11 | 回滚把 `.vault` 改名归档，明文快照与明文账本随之长期留存 | P1 | 已确认 | `vault/migrate.py:856-864` | 机密性 |
| V-12 | 加密资源使用 `public, max-age` / `immutable` 缓存 | P2 | 已确认 | `media_service.py:5071,5124-5125` | 机密性 |
| V-13 | 系统 `%TEMP%` 与缩略图 `.tmp` 的临时明文残留 | P2 | 代码推断 | `archive.py:311-321`、`archive.py:1129`、`thumbs.py:101-138`、`vault/runtime.py:469-476,591-600` | 机密性 |
| V-14 | 缺 `Origin`/`Referer` 校验、`Content-Type` 未校验、Cookie 无 `Secure` | P2 | 已确认 | `media_service.py:3778-3785,3835-3838` | 完整性 |
| V-15 | `EncryptedFileReader` 未校验 `ciphertext_size` 与实际文件长度 | P2 | 已确认 | `vault/encrypted_io.py:159-178`、`vault/format.py:70-77` | 完整性（检测能力） |
| V-16 | `iter_range(out_chunk=0)` 导致无限循环 | P2 | 已确认 | `vault/encrypted_io.py:193-207` | 可用性 |
| V-17 | `root_of` 的"明文"判定缓存无 TTL，跨进程加密后不失效 | P2 | 代码推断 | `vault/runtime.py:96-125,290-324` | 机密性 |
| V-18 | DEK / VMK / KEK / 派生密钥的"清零"只清副本 | P3 | 已确认 | `vault/vaultstore.py:87-99`、`vault/encrypted_io.py:295-301` | 机密性（有限） |
| V-19 | Reader 锁定竞态：单次调用仍可返回至多一个读取单元 | P3 | 已确认 | `vault/encrypted_io.py:209-236`、`media_service.py:5130-5153` | 机密性（有限） |
| V-20 | `connect_read` 无 `None` 保护；`open_a_db` 无文件角色校验 | P3 | 已确认 | `media_store.py:1116-1127,1036-1058` | 健壮性 |
| V-21 | 密文可整文件替换/回放到同 Vault 其他路径（AAD 不绑路径） | P3 | 已确认 | `vault/format.py:146-154`、`media_service.py:5079-5153` | 完整性 |
| V-22 | `migration.sqlite` 以明文记录全部 path/sha | P3 | 已确认 | `vault/migrate.py:369-382` | 机密性（元数据） |
| V-23 | `chunk_size` / `plain_size` 头字段上界过宽 | P3 | 已确认 | `vault/format.py:122-125` | 可用性 |
| V-24 | Nonce 唯一性复核（结论：无问题，仅记录） | — | 已确认 | `vault/crypto.py:75-81`、`vault/encrypted_io.py:66-71` | — |
| V-25 | 历史明文物理残留（旧数据块 / 快照 / 备份 / swap / pagefile / SSD） | 边界 | 已确认 | 系统层，非代码 | 机密性（不可由 Vault 保证） |
| V-26 | 缺空闲自动锁定：解锁后长期无操作仍保持解锁 | P2 | 设计项（无实现） | `media_service.py:3869,4190,3491`、`vault/runtime.py:215-228`、`web/app-media.js:65`、`client_app.py:27,198` | 机密性（暴露窗口） |
| V-27 | 缺修改密码（口令轮换）能力：换口令只能"回滚 + 重新加密" | P2 | 设计项（无实现） | `vault/vaultstore.py:167-261`、`media_service.py:3485-3500,4212-4274`、`vault_migrate.py:235-261`、`web/app-media.js:56-70`、`client/login.py:93-161` | 可用性/运维 |

**优先级分布**：P0 共 6 项（V-01～V-06），P1 共 5 项（V-07～V-11），P2 共 8 项（V-12～V-17、V-26、V-27），P3 共 7 项（V-18～V-23 及 V-25 的代码相关部分），另有 V-24 为"已核实无问题"记录项。

> V-26 不是现有代码的缺陷，而是**尚未实现的能力**：当前只有显式 `POST /api/vault/lock` 与登出/重启才会解锁态失效，解锁后无论多久不操作都会一直保持解锁。

> V-27 同样不是现有代码的缺陷，而是**尚未实现的能力**：全仓无 `rekey` / `change_password`，`vault.header` 创建后无法用新密码重新封装。另需注意：**加密库解锁（unlock）能力已实现**（内核 `VaultStore.unlock`、HTTP `/api/vault/unlock`、网页解锁框、客户端 `UnlockDialog`、CLI），V-02/V-03/V-04 是对解锁入口的鉴权/限速/启动门禁加固，不是"缺少解锁功能"。

---

## 4. P0 待修复问题

### V-01 Vault 口令无强度策略 + `vault.header` 构成离线猜测 oracle

**证据等级**：已确认

**涉及位置**

- `vault/vaultstore.py:11-18`（header 布局）、`:230-253`（`unlock`）
- `vault/crypto.py:24-26`（参数常量）、`:64-68`（`derive_kek`）
- `web/app-media.js:293`（前端只判 `p1.length < 8`）
- `media_service.py:3688-3691`（`start_seal_job` 只判 `len(password) < 8`）
- `vault_migrate.py:81-83`（CLI 只判 `len(pw) < 8`，注释明说"不设上限"）
- `auth.py:110-116`（`check_password_strength`，**仅登录口令使用，Vault 密码从不调用**）

**当前实现与问题**

`vault.header` 定长 122 B，结构为：

```
0   magic(8) = b"PVLTVA01"
8   version(2)
10  salt(16)
26  ops(4)
30  mem_mib(4)
34  vault_uuid(16)
50  wrapped_vmk(72) = nonce(24) + VMK 密文(32) + tag(16)
```

`unlock()` 的判定是纯确定性函数：`KEK = Argon2id(password, salt, ops, mem_mib)` → `aead_decrypt(KEK, wrapped_vmk, aad = HEADER_MAGIC || vault_uuid)`；解封成功即口令正确。

因此，**攻击者只需拿到 `vault.header` 一个文件**（122 B），即可离线对任意口令做无上限验证；不需要 `media/`、不需要 `media.sqlite`、不需要运行服务。

而 Vault 口令当前**没有任何强度约束**：`12345678` 可以通过网页向导、CLI 与 `start_seal_job` 三处校验。`auth.check_password_strength`（≥8 位且字符种类 ≥4）只服务于登录口令。

**成本量化（区分"密码学破解"与"离线口令猜测"）**

| 项 | 值 | 说明 |
|---|---|---|
| 单次 KDF 成本 | ≈0.44 s（3 轮 / 256 MiB，代码注释实测值） | 单人单核 ≈2.3 次/秒 |
| 16 核 CPU | ≈36 次/秒 | 实际受内存带宽限制（256 MiB/次，16 GB 机器最多 ~60 路并发） |
| 高端 GPU（24 GB 显存） | 乐观量级 10²–10³ 次/秒 | **待验证**：Argon2id 是内存硬函数，不会线性扩展到理论 FLOPs，需实测 |
| 8 位纯数字（1e8） | 小时～数天 | 现实威胁 |
| 8 位小写（2.1e11） | 数十年 | 边界 |
| ≥12 位随机 | 不可行 | 目标区间 |

需明确区分：**Argon2id 参数本身是合格的**（256 MiB 足以压制 GPU 的相对优势），问题在**口令策略把成本打穿**，以及 header 单文件即 oracle 的结构属性。

**安全影响**：机密性。若用户使用 8 位数字/短词口令，攻击者拿到磁盘即可在可接受时间内恢复 VMK，进而解密全库。

**修复建议**

1. Vault 口令统一走强度校验，**不要复用**登录口令那套 8 位阈值：
   ```python
   # vault/policy.py（新增）
   def check_vault_password(pw: str) -> str | None:
       if len(pw) < 12:
           return "保险箱密码至少 12 位"
       classes = sum(bool(re.search(p, pw)) for p in (r"[a-z]", r"[A-Z]", r"[0-9]", r"[^A-Za-z0-9]"))
       if classes < 3:
           return "保险箱密码需至少包含 3 类字符（小写/大写/数字/符号）"
       return None
   ```
   在 `start_seal_job`、`vault_migrate.cmd_run`、`vault.vaultstore.create` 三处调用（`create` 是最后一道防线，务必加）。
2. 前端 `app-media.js` 同步提示文案与前端校验（仅提示，**不作为唯一防线**）。
3. `vault.header` 增加 `kdf_profile` 提示字段（**不改现有 122 B 布局**，可通过 `version` 保留位或 `.vault/vault.state` 旁路记录），为未来把 `mem_mib` 提升到 1024 预留。
4. 可选加固（不阻断本次整改）：引入 keyfile，把"单文件 oracle"变成"header + keyfile 两件套"；keyfile 必须存放在库外（如 `%APPDATA%`）并单独备份。

**兼容性与回滚风险**

- 加严后**已有库不受影响**（口令只在 `create` 时校验，存量库不解锁校验强度）。
- 但"重置口令"能力当前**不存在**（全仓无 `rekey` / `change_password`，见 V-27），因此无法强制老用户升级口令。建议把"口令强度校验"同时作为 `seal_preflight` 的可见提示项（不阻断），并在文档中给出"重新加密 = rollback + 重新 seal"的操作路径；实现 V-27 后改为"用修改密码入口升级为强口令（无需重加密媒体）"。
- 前端文案变更属纯 UI，可独立回滚。

---

### V-02 `/api/vault/*` 四个 POST 接口在鉴权之前处理

**证据等级**：已确认

**涉及位置**

- `media_service.py:4190-4248`（`_handle_post`）
  - `/api/auth/login` `:4193`、`/api/auth/logout` `:4211`（**必须在 `_deny` 之前，正确**）
  - `/api/vault/unlock` `:4214`
  - `/api/vault/lock` `:4220`
  - `/api/vault/seal/start` `:4225`
  - `/api/vault/seal/cleanup-links` `:4236`
  - `_deny(path)` 调用点 `:4247`
- 对照：3 个 GET vault 接口（`status` / `seal/status` / `seal/preflight`）位于 `_deny` **之后**（`:4018-4027` 在 `:3874` 之后），**已受保护**。

**当前实现与问题**

`_handle_post` 用一串 `if path == ...` 顺序分发，四个 Vault 接口写在 `self._deny(path)`（`:4247`）之前，因此**完全不需要会话**即可调用。而 `main()` 在检测到加密库时会强制关闭免鉴权（`:5588-5595`），该保护对这四个接口**无效**。

三条独立后果：

1. **在线爆破**：`/api/vault/unlock` → `_vault_unlock`（`:3473-3488`）没有任何失败计数，而登录侧有 `MAX_FAILS=5` + 300 s 锁定（`auth.py:39-45,214-246`）。
2. **拒绝服务**：`/api/vault/lock` 可反复把合法用户踢下线；`ThreadingHTTPServer` 一请求一线程，配合 V-03 可打满内存。
3. **数据劫持**：`/api/vault/seal/start` → `start_seal_job`（`:3666-3726`）对一个**尚未加密**的库会执行 `store.create(pw)`（`:3700-3701`）并启动迁移。攻击者用自己的口令初始化 Vault，迁移完成后库归攻击者口令所有，原用户被锁在门外。

**安全影响**：机密性（爆破成功即全明文）、完整性（seal 用攻击者口令重锁）、可用性（反复 lock）。

**修复建议**

1. 把四个接口整体移到 `if self._deny(path): return` **之后**。最小改动方式：
   ```python
   def _handle_post(self):
       path = urllib.parse.urlparse(self.path).path
       # 仅登录/登出在鉴权之前
       if path == "/api/auth/login": ...
       if path == "/api/auth/logout": ...

       if self._deny(path):
           return

       # 以下全部需要有效会话
       if path == "/api/vault/unlock": ...
   ```
2. `/api/vault/seal/start` 增加服务端二次确认：要求 body 带 `confirm: "SEAL"`，防止误触与 CSRF。
3. `/api/vault/unlock` 加失败限速（见 V-03）。
4. 同步修改 `/api/auth/logout`：登出时对该用户会话涉及的库执行 `vault.lock_all()` 或至少记录建议操作（可选，见 V-19 讨论）。

**兼容性与回滚风险**

- 任何直接 `curl` 打这四个接口的外部脚本会从"可用"变为 401。仓库内 `web/app-media.js:56-101` 全部是同源 `fetch` 且带会话 Cookie，**不受影响**。
- `tests/e2e_*` 若存在免鉴权调用 vault 接口的用例，需要同步改为先登录。
- 该改动是纯路由顺序调整，回滚成本极低（把 4 个 `if` 挪回去即可），但**必须与 V-04 一起上线**，否则会造成 V-04 描述的锁死。

---

### V-03 解锁接口无失败限速、无 KDF 并发控制

**证据等级**：已确认

**涉及位置**

- `media_service.py:3473-3488`（`_vault_unlock`）
- `media_service.py:3816-3817`（`_client()`，限速所需来源标识已存在）
- `vault/vaultstore.py:230-253`（`unlock()` 直接调用 `derive_kek`）
- `vault/runtime.py:205-212`（`unlock()`）
- `media_service.py:5597`（`ThreadingHTTPServer`，一请求一线程）

**当前实现与问题**

`_vault_unlock` 只做三件事：校验密码非空 → `vault.unlock()` → 返回 401/400/200。**没有**：

1. 失败计数与锁定（对比 `auth.authenticate` 有 `MAX_FAILS=5` / `LOCK_SECONDS=300`，`auth.py:214-246`）；
2. KDF 并发上限：每次 `unlock` 直接跑 256 MiB Argon2id，20 路并发即瞬时约 5 GB 内存；
3. 跨库串行化：多库同时解锁时 KDF 并行执行，无全局约束。

配合 V-02（无需鉴权），这是"免凭据可触发的内存耗尽 + 无限爆破"组合。

**安全影响**：可用性（内存耗尽/CPU 长时间占用）、机密性（在线爆破）。注意：256 MiB × N 并发是**进程内可观测的实际占用**，不是理论风险。

**修复建议**

1. **失败限速**（放在 KDF 之前判断，避免被限速的请求还去抢锁）：
   ```python
   # media_service.py 或新模块 vault/vault_ratelimit.py
   _unlock_fails: dict[tuple[str, str], tuple[int, float]] = {}   # (client_ip, root_key) -> (count, last_ts)
   UNLOCK_MAX_FAILS = 5
   UNLOCK_LOCK_SECONDS = 300
   ```
   失败 5 次 → 返回 429 + `Retry-After`；成功即清零；与登录侧 `auth._fails` **分开计数**，互不影响。
2. **每库一把 KDF 锁 + 进程级信号量 1**：
   ```python
   # vault/runtime.py
   _kdf_locks: dict[str, threading.Lock] = {}
   _kdf_sem = threading.Semaphore(1)          # 同一时刻只允许一个 Argon2 在算
   def unlock(path, password, *, timeout=15.0):
       root = root_of(path)
       if root is None: raise VaultLocked(...)
       lock = _kdf_locks.setdefault(_key_of(root), threading.Lock())
       if not lock.acquire(timeout=timeout):
           raise VaultBusy("该库正在解锁，请稍后重试")
       try:
           if not _kdf_sem.acquire(timeout=timeout):
               raise VaultBusy("系统正在处理其他解锁请求")
           try:
               st = store(root); st.unlock(password); return st
           finally:
               _kdf_sem.release()
       finally:
           lock.release()
   ```
3. `_vault_unlock` 捕获 `VaultBusy` → 503，前端提示"请稍后重试"。
4. 与 V-10 合并：先校验 header 参数上下限，越界直接拒绝，**不进 KDF**。

**兼容性与回滚风险**

- 多库同时解锁会串行化，解锁变慢（单库单次 ≈0.44 s，可接受）。
- 超时返回 503 需要前端处理；当前 `app-media.js` 的 `unlockVault` 只判断 `!d.ok`，沿用即可。
- 限速是进程内计数，重启清零（与登录侧行为一致），不引入持久化状态，**回滚无风险**。

---

### V-04 空账号 + 存在加密库时，"接口收权"会造成无法解锁

**证据等级**：已确认（由 V-02 修复引入的新风险，必须在同一批处理）

**涉及位置**

- `media_service.py:5588-5595`（存在加密库 → 强制 `AUTH_DISABLED=False`）
- `media_service.py:5618-5620`（无账号时**仅打印警告**，服务照常启动）
- `auth.py:79-81`（`has_user()`）

**当前实现与问题**

当前四个 Vault 接口免鉴权，所以"没有登录账号"的用户仍能解锁库，服务可用。

一旦按 V-02 把接口收到 `_deny` 之后，组合变成：**存在加密库 → 强制要求登录 → `auth.json` 无账号 → 无法登录 → 无法解锁 → 库永久不可用**，只能停机跑 `media_service.py --set-user`。

这不是假设：`main()` 现在对"无账号"只打印 `! 尚未创建登录账号，任何人都无法进入网站`，然后继续启动。

**安全影响**：可用性。属于"修复安全问题反而制造事故"的典型，必须在 V-02 同批上线。

**修复建议**

在 `main()` 里把"警告"升级为"启动门禁"：

```python
vaulted_libs = [...]
if vaulted_libs and not auth_mod.has_user():
    raise SystemExit(
        "检测到加密媒体库，但尚未创建登录账号。\n"
        "请先执行：python media_service.py --set-user\n"
        "（否则无人能登录，也就无法解锁保险箱）")
```

同时：

1. 启动输出中把"库 N 为加密库 → 需登录后解锁"明确列出；
2. 提供一条免登录的离线救援路径并写入文档：`python vault_migrate.py verify <库根>`（走 CLI，不依赖 HTTP 登录）。

**兼容性与回滚风险**

- 首次部署流程变化：必须**先** `--set-user` 才能启动带加密库的服务。README 与启动提示需同步更新。
- 已有部署若恰好处于"加密库 + 无账号"状态，升级后**首次启动会被拒绝**，需要一次性人工介入。建议在升级说明中显式列出这条前置检查：
  ```powershell
  python media_service.py --list-users
  ```
- 回滚方式：恢复旧版本即可（该检查是纯启动期断言，无状态写入）。

---

### V-05 `_convert_db` 明文 B 库快照；网页迁移不清理，与 CLI 不一致

**证据等级**：已确认

**涉及位置**

- `vault/migrate.py:648-672`（快照创建）
  - `:649-650`：`self.backup_dir = .vault/migration/backup`，写入 `media.sqlite.bak`
  - `:652-660`：`plain = sqlite3.connect(db_path)` → `PRAGMA wal_checkpoint(TRUNCATE)` → `integrity_check` → `plain.backup(dst)`
  - `:665-672`：`base = sqlite3.connect(str(snapshot))` 读行数基准
- `vault/migrate.py:676-685`：**关键证据** —— `src = sc.connect(str(snapshot))` 且**没有 `PRAGMA key`**，即 SQLCipher 以明文直通模式打开了明文库
- `vault_migrate.py:136-159`（`_prune_migration_files`，**唯一**清理入口，且要求 `state == READY` 且无未提交组）
- `media_service.py:3696-3726`（`start_seal_job` 的 worker，**全程无 prune 调用**）
- `media_service.py:3713-3719`（只做 `forget_paths` + `finish`）

**当前实现与问题**

`_convert_db` 在转换前把整个明文 B 库备份到 `.vault/migration/backup/media.sqlite.bak`，该文件**普通 `sqlite3` 可直接打开**，内容包含 `files` 表的 `path / sha256 / size / mtime`、`caption`、标签、`msg_id`、转发来源等全部业务元数据。

清理逻辑**只存在于 CLI 的 `--prune`**，而网页端"就地加密"（`start_seal_job`）完成后**没有任何清理步骤**。也就是说：**默认的用户路径（网页加密）必然留下明文全库快照，且永久驻留。**

第二轮复核还发现一个可以"消灭快照"的关键证据：`:679` 用 `sc.connect(snapshot)` 读快照时**没有加 key**，说明 SQLCipher 连接可以直接读取明文 SQLite 库。这意味着快照不是必需的中间物——直接让 SQLCipher 连活的明文 B 库即可完成 `sqlcipher_export`。

**安全影响**：机密性（正中威胁模型：设备丢失/离线下即可读全量元数据，不需要口令）。附带完整性风险：`_restore_db` 优先使用该快照（`:876-879`），若被篡改可诱导回滚到攻击者指定的明文库。

**修复建议**

**第一步：消灭明文快照（推荐，从源头而不是事后删）**

把 `_convert_db` 改为直接对活库导出：

```python
# 0) 一致性前置（不再生成本地明文快照）
plain = sqlite3.connect(str(db_path))
plain.execute("PRAGMA wal_checkpoint(TRUNCATE)")
if plain.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
    raise MigrationError("B 库 integrity_check 失败，中止")
table_names = [r[0] for r in plain.execute("SELECT name FROM sqlite_master WHERE type='table'")]
row_counts = {t: plain.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in table_names}
plain.close()

# 2) SQLCipher 明文直通模式直接读活库 → export 到加密库
src = sc.connect(str(db_path))            # 与现有 :679 一致，不加 key
src.execute(f"ATTACH DATABASE '{enc_tmp.as_posix()}' AS enc KEY \"x'{key_hex}'\"")
src.execute("SELECT sqlcipher_export('enc')")
src.execute("DETACH DATABASE enc")
src.close()
```

前置条件：**迁移窗口内没有其他进程写 B 库**。网页路径已由 `mark_sealing(root)` 保证（`media_service.py:3698`，`open_b_db` 在 `:1077-1080` 拒绝）；CLI 路径要求停机（`vault_migrate.py:12` 已有约定）。

**第二步：若必须保留观察窗兜底快照，则改为加密快照**

新增 HKDF info 常量（**不改 `vault.header` 与 PVLT 格式**）：

```python
# vault/vaultstore.py
_INFO_DB_BACKUP = b"pvlt-db-backup-v1"
def db_backup_key_hex(self) -> str:
    return crypto.hkdf_sha256(self.keys.db_key, self.vault_uuid, _INFO_DB_BACKUP).hex()
```

写入 `media.sqlite.bak.enc`（SQLCipher 库），回滚时 `export_plain` 解出。

**第三步：网页端补齐与 CLI 一致的收尾**

在 `start_seal_job` 的 worker 尾部（`SEAL_JOB.finish()` 之前）加入：

```python
if store.state == STATE_READY:
    prune_migration_artifacts(store)   # 与 vault_migrate._prune_migration_files 抽成公共函数
```

把 `vault_migrate._prune_migration_files` 的实现抽到 `vault/migrate.py` 中，两边共用，避免再次漂移。

**第四步：给回滚加内容校验**

`_restore_db` 的 `export_plain` 分支当前只做 `integrity_check` + `SELECT COUNT(*)`（`:890-898`），建议在 `migration.sqlite.meta` 里记录 `db_plain_sha256`（按 `files` 表有序行计算），回滚时比对。

**兼容性与回滚风险**

- **消灭快照后，回滚依赖 `export_plain` 分支**：若密文 B 库损坏，将**没有明文兜底**。这是拿"可恢复性"换"机密性"的直接取舍，必须由产品明确决定：
  - 方案 A（推荐）：删除明文快照 + 保留加密快照 → 机密性与可恢复性兼得。
  - 方案 B：删除明文快照、不保留加密快照 → 机密性最好，但密文库损坏时只能依赖 `ledger_*.zip` 或 A 库重建。
- 旧库中**已存在**的 `media.sqlite.bak` 不会被自动转换。升级后需要一次性处理：
  ```powershell
  # 确认已是 READY 后
  python vault_migrate.py run <库根> --prune
  ```
  建议增加一个启动期检查：READY 库若发现 `backup/media.sqlite.bak`，记录告警（不自动删）。
- **SQLCipher 明文直通导出属【待验证】项**：现有代码 `:679` 只是"读取"，改为"读取并 export"需要在目标构建版本上实测（见第 10.3 节）。

---

### V-06 B 库 `media.sqlite` 可被替换为明文 SQLite 并降级打开

**证据等级**：已确认

**涉及位置**

- `vault/database.py:43-52`（`is_vault_db`：文件头 ≠ `SQLite format 3\0` 即视为加密；**空文件/不存在返回 False**）
- `vault/runtime.py:330-350`（`open_db`：`if not database.is_vault_db(db_path)` → `sqlite3.connect` 明文连接）
- `media_store.py:1070-1102`（`open_b_db`：`root_of(path)` 非空才走加密连接；否则明文连接 + `_upgrade_b_schema`）
- `media_store.py:1105-1113`（`_upgrade_b_schema` 会**建表**）

**当前实现与问题**

`open_b_db` 用 `vault_runtime.root_of(path) is not None` 判断是否加密库，这一步是对的；但 `open_db` 内部又用**文件头嗅探**决定是否加密连接。三种情况会导致静默降级：

1. `.vault` 存在，`media.sqlite` **被删除**；
2. `.vault` 存在，`media.sqlite` 是**空文件**（`is_vault_db` 返回 False）；
3. `.vault` 存在，`media.sqlite` 被**替换为普通 SQLite 文件**（还原/备份工具常见）。

此时 `open_db` 走明文 `sqlite3.connect`，随后 `_upgrade_b_schema` 会**在库内建出完整的明文 B 库**，服务继续以明文模式工作，之后新入库的 path / sha / caption / tags 全部明文落盘。

`_assert_library_ready`（`media_service.py:5479-5501`）只检查 `.vault/vault.state`（明文 JSON），**不覆盖"state 仍为 READY 但 B 库条目丢失/被替换"**。

**安全影响**：机密性（降级后新数据明文）、完整性（可注入伪造业务库）。触发条件是"还原/备份操作失误"或"有写权限者放置文件"，前者在真实运维中很常见。

**修复建议**

把判定依据从"文件头嗅探"改为"库根事实 + 角色白名单"：

1. `open_db` 不再自己嗅探，先判定库根：
   ```python
   def open_db(db_path, *, timeout=10, row_factory=True):
       require_not_sealing(db_path)
       root = root_of(db_path)
       if root is None:
           # 明文库：只有 A 库与库外路径允许
           return _plain_connect(db_path, timeout, row_factory)
       # 库根有 .vault ⇒ 必须是 SQLCipher
       name = Path(db_path).name.lower()
       if name == "index.sqlite":          # A 库：设计内明文，按文件名白名单
           return _plain_connect(db_path, timeout, row_factory)
       if not database.is_vault_db(db_path):
           raise VaultCorrupt(
               f"B 库缺失或已被替换为明文库：{db_path}\n"
               "拒绝降级打开。请从备份恢复，或运行 python db_check.py 排查。")
       st = store(root)
       if not st.unlocked:
           raise VaultLocked(f"保险箱未解锁: {root}")
       return database.connect(db_path, st.db_key_hex(), timeout=timeout, row_factory=row_factory)
   ```
2. `open_b_db`（`media_store.py:1091-1102`）的明文分支加同样的前置断言：`root_of(path) is None` 才允许；否则直接抛错，**不得进入 `_upgrade_b_schema`**。
3. 启动期门禁扩展：`.vault` 存在但 `media.sqlite` 不存在/非密文 → 拒绝启动并给出恢复指引（与 `_assert_library_ready` 并列）。

**兼容性与回滚风险**

- 老库若曾处于"`.vault` 存在但 `media.sqlite` 是空/丢失"的状态，升级后会从"静默可用"变为"拒绝启动"。需在运维手册写明恢复路径：`python vault_migrate.py rollback <库根>` 或 `--rebuild-from-package <zip>`。
- **A 库白名单必须按文件名而非文件头**，否则会误伤 `index.sqlite`（设计中保持明文）。这是最容易踩的兼容坑。
- 回滚：直接把判定改回嗅探即可恢复旧行为（但不建议）。

---

## 5. P1 待修复问题

### V-07 `archives/` 豁免导致 `ledger_*.zip` 明文整库元数据长期驻留库内

**证据等级**：已确认

**涉及位置**

- `archive.py:1074-1095`（`_ledger_plain_snapshot`：加密库走 `vault_db.export_plain(...)` 强制导出明文）
- `archive.py:1105-1175`（`export_ledger_backup`：把明文 B 库快照打进 `archives/ledger_<id>_<date>.zip`）
- `vault/vaultstore.py:58-60`（`EXEMPT_DIR_NAMES = {"archives", "restore", ".tmp", ".cache", "logs"}`）
- `vault/runtime.py:518-519`（`encrypt_if_vaulted` 对豁免路径直接 `return None`）

**当前实现与问题**

`export_ledger_backup` 的成员包含 `media.sqlite`（明文）、`index.sqlite`、`messages.jsonl`、`raw_messages.jsonl.gz`、`config.json`。落盘位置是 `library_root / "archives"`，而 `archives` 在豁免目录集合中，因此 `encrypt_if_vaulted` 永远不会处理这个 zip。

结果：**加密库内长期存在一个明文的、包含全量业务元数据的 zip**，普通解压即可读取，不需要任何 Vault 凭据。

代码注释（`archive.py:1117-1118`）承认"账本不含媒体内容，也不含明文密码"，但**没有意识到它落在库内且有加密库豁免**；设计文档承认 A 库与 `messages.jsonl` 明文，但**不包含"B 库明文快照驻留库内"**。这属于实现相对设计的越界。

**安全影响**：机密性（元数据与文案全泄漏）。

**修复建议**

1. **细化豁免白名单**：`archives/` 不再整体豁免，改为按文件名：
   ```python
   # vault/vaultstore.py
   EXEMPT_DIR_NAMES = frozenset({"restore", ".tmp", ".cache", "logs"})
   EXEMPT_SUFFIX_BY_DIR = {
       "archives": (".bz", ".bz.sha256", ".sha256"),   # 已由 bz 加密的归档包
   }
   ```
   `runtime.is_exempt()` 相应改为"目录 + 后缀"双重判定。
2. `ledger_*.zip` 产出后**立即加密**：不要写入 `archives/`，改为先写 `.tmp/`（豁免），再 `copy_file` 到目标路径（自动走 `encrypt_if_vaulted`）。
3. 或者更简单：把账本包**写到库外**（用户在 UI 指定目录），并在 README 与提示文案中明确"该包是明文，请自行加密后上传网盘"。

**兼容性与回滚风险**

- **这是本次整改中兼容风险最高的一项**：如果强制把 `ledger_*.zip` 加密，冷启动恢复路径（`rebuild_from_package`）必须能够解开 Vault 包，否则"纯明文恢复"这条最后兜底会断裂。
- 建议采用折中：**bz 归档包保持不加密**（它们本身已加密）；**账本包改为默认写到库外**，并在 UI 明确提示。这样既不改变恢复路径，也消除了库内明文。
- 若选择"账本包加密"，必须先实现"恢复时解 vault 包"并补 e2e，再切换。

---

### V-08 `open_media` / `sha256_plain_file` 对非豁免明文 fail-open

**证据等级**：已确认

**涉及位置**

- `vault/runtime.py:404-417`（`open_media`）—— `:413-414`：`if not looks_like_vault_file(path): return open(path, "rb")`
- `vault/runtime.py:385-401`（`sha256_plain_file`）—— `:389-394`：明文分支直接 `open()` + `hashlib`
- `vault/runtime.py:506-522`（`encrypt_if_vaulted`，写入侧收口，行为正确）

**当前实现与问题**

`open_media` 的判定顺序是：`require_not_sealing` → `store_for_path` → **"文件不是 PVLT → 直接按明文打开"** → 才检查 `st.unlocked`。也就是说，"是否加密格式"的判断**先于**"保险箱是否解锁"。

后果：Vault 内任何非 PVLT 文件（迁移异常残留 `*.plain.tmp`、外部工具拷入、备份还原的旧明文）都会**跳过解锁检查**被明文读出。`sha256_plain_file` 同理。

目前"锁定后无法通过 HTTP 读明文"实际上是被**调用方先开 B 库失败**间接兜住的（`open_b_db` 锁定即抛 `VaultLocked`），而不是加密层自身保证的。这不是可靠的安全边界。

**安全影响**：机密性（明文外泄）；同时使"Vault 已加密"这一状态无法自证。

**修复建议**

1. `open_media` 改为 fail-closed：
   ```python
   def open_media(path):
       require_not_sealing(path)
       st = store_for_path(path)
       if st is None:
           return open(path, "rb")           # 库外明文：允许
       if is_exempt(path):
           return open(path, "rb")           # 白名单工具目录：允许（见 V-07 细化）
       if not st.unlocked:
           raise VaultLocked(f"保险箱未解锁: {st.root}")
       if not looks_like_vault_file(path):
           raise VaultFormatError(
               f"加密库内发现非密文文件（拒绝明文降级读取）: {path}")
       return EncryptedFileReader(path, st)
   ```
   注意顺序：**先判解锁，再判格式**。
2. `sha256_plain_file` 明文分支同样加"库内非豁免即抛错"。
3. 新增巡检命令 `vault_migrate.py reseal <库根>`：扫描库内非豁免、非 PVLT 的文件 → `seal_inplace` / `seal_group`；把同一扫描接入 `db_check.py`（只报告，符合项目既有约定）。

**兼容性与回滚风险**

- 会**显式暴露历史遗留明文**（从"静默可读"变成"报错"）。上线前必须先跑 `reseal` 巡检，否则用户会看到大量 500/404。
- 建议 `open_media` 抛出的错误码与 `serve_file` 的捕获逻辑对齐：当前 `serve_file:5093-5096` 对 `Exception` 一律 404，需要改为"`VaultFormatError` → 500 + 明确错误码 + 前端提示运行 reseal"。
- 回滚：把判定顺序改回去即可，但会重新引入 fail-open。

---

### V-09 `plain_size` / `plain_stat` 锁定状态下可读密文头元数据

**证据等级**：已确认（第二轮新增，第一轮未发现）

**涉及位置**

- `vault/runtime.py:363-369`（`plain_size`）
  ```python
  st = store_for_path(path)
  if st is None or not looks_like_vault_file(path):
      return Path(path).stat().st_size
  with open(path, "rb") as fh:
      return unpack_header(fh.read(HEADER_LEN)).plain_size
  ```
- `vault/runtime.py:372-382`（`plain_stat`，相同模式）
- 对照：`sha256_plain_file:395-399` 有 `st.unlocked` 检查，`open_media:415-416` 也有——**只有这两个函数漏了**

**当前实现与问题**

`EncryptedFileReader` 需要解锁才能构造（它要 `store.keys` 做 `header_tag` 校验与 DEK 解封），但 `plain_size` / `plain_stat` 只用 `unpack_header()`（`format.py:109-134`，**不做任何认证**），因此**锁定状态下也能读出**每个文件声明的 `plain_size` 与 `chunk_size`。

这构成元数据旁路：攻击者在锁定状态下（或通过任何内部调用方）可枚举全库文件的明文大小、块尺寸；配合文件数量可推断媒体类型与规模。

**安全影响**：机密性（元数据级，非内容级）。

**修复建议**

```python
def plain_size(path) -> int:
    require_not_sealing(path)
    st = store_for_path(path)
    if st is None:
        return Path(path).stat().st_size
    if is_exempt(path):
        return Path(path).stat().st_size
    if not st.unlocked:
        raise VaultLocked(f"保险箱未解锁: {st.root}")
    if not looks_like_vault_file(path):
        raise VaultFormatError(f"加密库内非密文文件: {path}")
    with open(path, "rb") as fh:
        return unpack_header(fh.read(HEADER_LEN)).plain_size
```

`plain_stat` 同样处理。注意 `serve_file:5082-5086` 已经先调用 `require_unlocked`，因此 HTTP 路径不受影响；本次修复主要封堵内部调用方。

**兼容性与回滚风险**

- 某些内部路径（如列表页展示文件大小）在锁定状态下会改为抛 `VaultLocked`。需要确认这些调用点都在"已解锁"上下文中；若存在"列表页在锁定下需要显示大小"的 UI，应改为显示占位符而不是读取 header。
- 建议同时给 `unpack_header` 的调用方加一条注释："头字段未认证，不得用于任何安全判定"。

---

### V-10 Argon2id 参数无上下限校验

**证据等级**：已确认

**涉及位置**

- `vault/vaultstore.py:211-228`（`_read_header_file`：只校验 `ops > 0 and mem_mib > 0`）
- `vault/vaultstore.py:219-228`（`ops` / `mem_mib` 是 `uint32`，上限 4294967295）
- `vault/crypto.py:64-68`（`derive_kek` 直接透传给 `argon2id.kdf`）

**当前实现与问题**

`ops` 与 `mem_mib` 从 header 直接读出，只做了"大于 0"的校验。`mem_mib = 0xFFFFFFFF` 即请求 4 PiB 内存。

触发路径：`unlock()` → `_read_header_file()` → `derive_kek()` → `argon2id.kdf(opslimit=ops, memlimit=mem_mib * 1024 * 1024)`。

需要说明的是：**篡改 header 的 `ops`/`mem_mib` 会导致 `wrapped_vmk` 认证失败**（因为 KEK 变了），所以不能用来"越权解密"；但 **KDF 在认证之前先执行**，因此篡改 4 字节即可制造 OOM 或长时间 CPU 占用。该攻击需要写 `vault.header` 的权限（超出主威胁模型），因此不定为 P0。

但要注意：即使不改 header，**默认参数本身（3 轮 / 256 MiB）配合 V-03 的并发缺乏控制**也足以耗尽内存。

**安全影响**：可用性。

**修复建议**

两层校验，两层都要有：

```python
# vault/vaultstore.py
_KDF_OPS_MIN, _KDF_OPS_MAX = 1, 10
_KDF_MEM_MIN_MIB, _KDF_MEM_MAX_MIB = 8, 2048

# 第一层：_read_header_file
if not (_KDF_OPS_MIN <= ops <= _KDF_OPS_MAX):
    raise VaultCorrupt(f"ops 超出允许范围: {ops}")
if not (_KDF_MEM_MIN_MIB <= mem_mib <= _KDF_MEM_MAX_MIB):
    raise VaultCorrupt(f"mem_mib 超出允许范围: {mem_mib}")

# 第二层：crypto.derive_kek 入参断言（防御性，防止绕过 vaultstore 直接调用）
def derive_kek(password, salt, ops=ARGON2_OPS, mem_mib=ARGON2_MEM_MIB):
    if not (1 <= ops <= 10) or not (8 <= mem_mib <= 2048):
        raise ValueError(f"unsafe argon2 params: ops={ops} mem_mib={mem_mib}")
    ...
```

上线前先统计全库 header 参数分布，确认上限不会误伤：

```powershell
python -c "import glob,struct,p; [print(p, struct.unpack('>II', open(p,'rb').read()[26:34])) for p in glob.glob(r'H:\**\.vault\vault.header', recursive=True)]"
```

**兼容性与回滚风险**

- 若历史 header 使用了超出区间的参数会被拒开。预计全部为 3 / 256，风险极低；但要**先统计再定上限**。
- `create()` 的默认参数也应纳入同一区间断言，避免"新建即违规"。

---

### V-11 回滚把 `.vault` 改名归档，明文快照与明文账本随之长期留存

**证据等级**：已确认（第二轮新增）

**涉及位置**

- `vault/migrate.py:856-864`
  ```python
  if not keep_vault:
      archived = self.store.vault_dir.with_name(
          f"{self.store.vault_dir.name}.rolledback-{ts}")
      os.replace(self.store.vault_dir, archived)
  ```
- `vault/migrate.py:875-879`（`_restore_db` 优先用 `backup/media.sqlite.bak`）

**当前实现与问题**

回滚完成后，`.vault` 不是被删除而是**改名归档**到 `.vault.rolledback-<timestamp>`。这意味着 V-05 的明文 `media.sqlite.bak`、V-22 的明文 `migration.sqlite`（含全部 path/sha）、以及 `vault.header` 全部保留在新目录里。

讽刺之处在于：回滚了这个加密库，是为了"回到明文模式"，但归档目录里同时还留着一个**可能已被用户遗忘的明文全库快照**。用户以为"库已经不再加密了，所以都是明文"，而实际上多出一份历史副本。

**安全影响**：机密性（历史副本长期留存，且用户无感知）。

**修复建议**

1. 归档前剥离明文备份与明文账本：
   ```python
   def _archive_vault_dir(vault_dir: Path, keep_artifacts: bool = False) -> Path:
       archived = vault_dir.with_name(f"{vault_dir.name}.rolledback-{ts}")
       if not keep_artifacts:
           for rel in ("migration/backup", "migration/migration.sqlite"):
               p = vault_dir / rel
               if p.is_dir(): shutil.rmtree(p, ignore_errors=True)
               elif p.is_file(): p.unlink(missing_ok=True)
       os.replace(vault_dir, archived)
       return archived
   ```
2. 回滚完成时在 CLI 输出与前端提示中明确列出"已保留 / 已清理"的清单。
3. 若 V-05 采纳"加密快照"方案，则此处无需剥离，直接保留加密快照即可。

**兼容性与回滚风险**

- 剥离 `migration.sqlite` 后，该库**无法再次 rollback 或 verify**（账本没了）。如果用户可能在回滚后还想再迁一次，应保留 `--keep-vault` 语义并提示。
- 建议：默认剥离明文、保留加密产物；提供 `--keep-artifacts` 显式保留全部。

---

## 6. P2 待修复问题

### V-12 加密资源使用 `public, max-age` / `immutable` 缓存

**证据等级**：已确认

**涉及位置**

- `media_service.py:5071`：缩略图 `Cache-Control: public, max-age=31536000, immutable`
- `media_service.py:5124-5125`：媒体 `public, max-age=3600`（`.html/.css/.js` 为 `no-cache`）
- 对照：JSON API 已是 `no-store`（`:3764`）

**当前实现与问题**

加密库的媒体与缩略图响应带 `public` 与超长 `max-age`（缩略图一年且 `immutable`）。Vault 锁定只清服务端内存密钥，**不会通知浏览器失效**，因此：

用户在同一浏览器看过媒体 → 锁定 Vault → 直接刷新/回退仍能看到明文（缓存命中，不经过服务端）。

已确认仓库内**没有 Service Worker**（`web/` 下无 `serviceWorker` / `caches.` 匹配），也没有 `createObjectURL` 使用，所以风险面限于浏览器 HTTP 磁盘缓存与媒体解码缓冲。

**安全影响**：机密性（共享设备、临时离席、多人共用浏览器场景）。

**修复建议**

分场景处理，不要一刀切：

| 场景 | 处理 |
|---|---|
| 加密库媒体/缩略图 HTTP 响应 | `Cache-Control: private, no-store`（保留 `ETag` 便于条件请求复用） |
| 未加密库媒体 | 维持现状（`private, max-age=3600`），去掉 `public` |
| Blob URL | 当前未使用，**保持不用**；若将来引入，必须在 lock 回调里 `revokeObjectURL` |
| 前端内存（`<video>` / `<img>` 解码缓冲） | lock 成功后：`querySelectorAll('video,img')` → 清 `src` 并 `load()`；清空 `viewer.state`；`location.replace('/viewer.html?locked=1')` |
| bfcache（历史页面恢复） | 用 `location.replace` 打断，部分浏览器仍可能保留快照，**不做承诺** |

**必须写入文档的一句**：锁定 Vault 只保证服务端不再吐出明文，**无法回收浏览器已经落盘/驻留的内容**；敏感场景请使用无痕窗口或独立浏览器配置。

**兼容性与回滚风险**

- `no-store` 会让视频拖动进度条每次 Range 请求都重新走服务端解密（当前有 1 h 缓存），大码率视频 seek 体验下降。缓解：保留 `ETag` / `Last-Modified`，对"未变化"的 Range 返回 `304`。
- 纯响应头变更，回滚无风险。

---

### V-13 系统 `%TEMP%` 与缩略图 `.tmp` 的临时明文残留

**证据等级**：代码推断（路径已确认，异常退出后的残留未做实际构造）

**涉及位置**

- `archive.py:311-321`：`pack_archive` 用 `tempfile.TemporaryDirectory(prefix="tg_archive_")`（默认在系统 `%TEMP%`），把加密库成员**解密**到 `pack_root` 供 `bz.exe` 打包
- `archive.py:1129`：`_ledger_plain_snapshot` 的 `TemporaryDirectory(prefix="tg_ledger_")`
- `archive.py:337`：`tg_verify_`；`archive.py:830`：`tg_manifest_`
- `thumbs.py:101-138`：抽帧写 `dest.with_name(dest.name + ".tmp")`，正常路径 `os.replace` + `_seal_dest` 收口
- `vault/runtime.py:469-476`（`copy_file` 的 `*.plain.tmp`）、`:591-600`（`write_sealed` 的 `*.plain.tmp`）
- `vault/migrate.py:206-208`：preflight **只拦截 `*.pvlt.tmp`**，不拦 `*.plain.tmp` / `*.tmp`

**当前实现与问题**

`TemporaryDirectory` 在正常退出时删除，但**进程被强杀、断电、`bz.exe` 崩溃**时会留下明文媒体在 `%TEMP%/tg_archive_*`。同理，`thumbs.py` 的 `.tmp` 与 `runtime` 的 `.plain.tmp` 在异常路径下也会残留。

这些目录**不在库内**，因此 Vault 的 `preflight` 扫描与 `is_exempt` 判定都覆盖不到。

**安全影响**：机密性（明文媒体副本落在库外，且用户不会想到去清理系统临时目录）。

**修复建议**

1. `pack_archive` / `_ledger_plain_snapshot` 的临时目录改到库内 `.tmp/`（已在豁免白名单内）：
   ```python
   with tempfile.TemporaryDirectory(prefix="tg_archive_",
                                    dir=str(library_root / ".tmp")) as td:
   ```
2. 进程启动时清扫历史残留：
   ```python
   def sweep_temp_leftovers(library_root: Path) -> list[str]:
       removed = []
       for pat in ("tg_archive_*", "tg_ledger_*", "tg_verify_*", "tg_manifest_*"):
           for p in (library_root / ".tmp").glob(pat):
               shutil.rmtree(p, ignore_errors=True); removed.append(str(p))
       return removed
   ```
3. `migrate.preflight` 的拦截范围扩展为 `*.pvlt.tmp` / `*.plain.tmp` / `*.tmp`。
4. 新增 CLI `--wipe-temp`，供运维手动清理系统 `%TEMP%` 下的 `tg_*` 目录。

**兼容性与回滚风险**

- 把临时目录移入库内 `.tmp/` 后，需要确保 `.tmp` 所在卷与 `archives/` 同卷（否则 `shutil.move` 会退化为跨卷复制，性能下降）。
- `.tmp/` 已在 `EXEMPT_DIR_NAMES`，因此不会被误加密；但要确保 `preflight` 不把它算进"媒体总量"（当前 `os.walk(media_root)` 只看 `media/`，安全）。

---

### V-14 缺 `Origin`/`Referer` 校验、`Content-Type` 未校验、Cookie 无 `Secure`

**证据等级**：已确认

**涉及位置**

- `media_service.py:3778-3785`（`read_json`：不校验 `Content-Type`，`json.loads` 失败即返回 `{}`）
- `media_service.py:3835-3838`（会话 Cookie：`HttpOnly; SameSite=Strict`，**无 `Secure`**）
- 全仓无 `Origin` / `Referer` / `Sec-Fetch-*` 处理（grep 零命中）

**当前实现与问题**

- `SameSite=Strict` 已经挡住了绝大多数跨站 POST 携带 Cookie 的场景，**主风险已被覆盖**，因此本项为 P2 而非 P1。
- 缺口一：无 `Origin` 校验。若浏览器或中间层对 `SameSite` 处理不一致（旧浏览器、某些本地代理），仍有窗口。
- 缺口二：`read_json` 不校验 `Content-Type`。`text/plain` 的跨站 simple request 不触发 CORS 预检，若未来 `SameSite` 被放宽，这会成为攻击面。
- 缺口三：Cookie 无 `Secure`。当前部署是 HTTP（`:5608` 打印 `http://`），局域网可嗅探会话 Cookie。

**安全影响**：完整性（CSRF）。

**修复建议**

1. 状态变更接口（`/api/vault/*`、`/api/archive/*`、`/api/libraries/*` 的 POST/DELETE）统一校验：

   ```python
   def _check_origin(self) -> bool:
       origin = self.headers.get("Origin")
       if origin:
           host = self.headers.get("Host") or ""
           return urllib.parse.urlparse(origin).netloc == host
       referer = self.headers.get("Referer")   # 缺失 Origin 时退回 Referer
       if referer:
           host = self.headers.get("Host") or ""
           return urllib.parse.urlparse(referer).netloc == host
       return True      # 两者都缺：非浏览器客户端（curl / 脚本），放行
   ```

2. `read_json` 增加 `Content-Type` 校验：POST 请求必须为 `application/json`（含 `; charset=utf-8`），否则 415。

3. Cookie 增加 `Secure` 的条件化能力：新增启动参数 `--https`（或读配置），仅在启用时加 `Secure`；HTTP 部署下不强制，避免登录完全失效。

**兼容性与回滚风险**

- `Origin` 校验会拒绝"跨域部署"（例如前端放在另一个端口/域名）。当前架构是同源单服务，不受影响；若有反代改写 `Host`，需要显式配置允许列表。
- `Content-Type` 强校验会让现有不带该头的脚本请求失败（`web/app-media.js` 全部带了 `application/json`，不受影响）。
- 均为请求前置校验，回滚只需去掉校验函数调用。

---

### V-15 `EncryptedFileReader` 未校验 `ciphertext_size` 与实际文件长度

**证据等级**：已确认

**涉及位置**

- `vault/encrypted_io.py:159-178`（`__init__`：只读 120 B 头并校验 `header_tag`，**不比较文件总长**）
- `vault/format.py:70-77`（`ciphertext_size` 属性，已实现但**未被读取侧使用**）
- `vault/encrypted_io.py:220-225`（短读时抛 `VaultFormatError`）

**当前实现与问题**

头部声明的 `plain_size / chunk_size` 可推导出精确的期望文件长度，但 `__init__` 没有做这个比较。现有行为：

- **截断**：读取时 `len(ct) != cipher_len + 16` → 抛 `VaultFormatError("file truncated")`，**已被兜住**。
- **尾部追加多余字节**：`_read_slice` 只按 `chunk_cipher_offset` 定位读取，多余字节**被静默忽略**，不报错也不泄漏明文。

因此这不是"明文泄漏"问题，而是**完整性检测能力缺失**：文件被拼接/替换/部分覆盖时无法在打开阶段立刻发现。

**安全影响**：完整性（检测能力），间接影响可用性（问题延后暴露）。

**修复建议**

```python
def __init__(self, path, store):
    ...
    self._fh = open(self.path, "rb")
    try:
        raw = self._fh.read(HEADER_LEN)
        self.header = unpack_header(raw)
        st = os.fstat(self._fh.fileno())
        if st.st_size != self.header.ciphertext_size:
            raise VaultFormatError(
                f"ciphertext size mismatch: file={st.st_size} "
                f"expected={self.header.ciphertext_size}")
        ...
```

**兼容性与回滚风险**

- **无兼容风险**：现有文件长度恒等于该公式（`format.py:70-77` 与写入逻辑严格对应，单测 `tests/test_vault_crypto.py` 已覆盖）。
- 若存在历史版本产出的文件长度不符，会在升级后**立即暴露**——这正是期望行为，但发布前应对生产库做一次全量抽样打开验证。

---

### V-16 `iter_range(out_chunk=0)` 导致无限循环

**证据等级**：已确认

**涉及位置**

- `vault/encrypted_io.py:193-207`（`iter_range`）
  ```python
  while pos < end:
      take = min(out_chunk, end - pos)     # out_chunk=0 → take=0
      yield self._read_slice(pos, take)
      pos += take                          # pos 不变 → 死循环
  ```
- 对照：`length == 0` 已在 `:200` 短路返回；`start < 0` 已在 `:198-199` 抛错；`start >= size` 已返回空。

**当前实现与问题**

`out_chunk <= 0` 时 `take = 0`，`pos` 不前进，进入死循环并每轮 `yield b""` 或触发 `_read_slice` 的异常。负的 `out_chunk` 同理。

现有调用方（`serve_file` 用 256 KiB、`iter_plain` 用 1 MiB）都不会传 0，因此**当前不可触发**；但这是公开 API 的边界缺陷，一旦新增调用方传参不当就会挂死整个请求线程。

**安全影响**：可用性（潜在）。

**修复建议**

```python
def iter_range(self, start, length=None, out_chunk=256 * 1024):
    if out_chunk <= 0:
        raise ValueError(f"out_chunk must be positive, got {out_chunk}")
    ...

def _read_slice(self, start, length):
    if length <= 0:
        return b""
    ...
```

同时补齐 `length < 0` 的语义（建议按 `None` 处理，或直接抛错，二选一并在 docstring 写清）。

**兼容性与回滚风险**

- 无。现有调用方全部传正数；行为从"挂死"变"报错"属纯改善。

---

### V-17 `root_of` 的"明文"判定缓存无 TTL，跨进程加密后不失效

**证据等级**：代码推断（逻辑已确认，触发依赖运维在服务运行期用 CLI 加密）

**涉及位置**

- `vault/runtime.py:96-125`（`root_of`：按目录缓存 `None` / root，逐级回填）
- `vault/runtime.py:290-324`（`forget_paths` / `forget`，**只有进程内加密才会调用**）
- `media_service.py:3717`（`start_seal_job` 调用 `forget_paths`）

**当前实现与问题**

`root_of` 把"该目录不属于任何保险箱"这个结论缓存进 `_roots`，且没有过期机制。`forget_paths` 只在**进程内**加密时被调用（网页入口）。

如果运维在**服务未停**的情况下用 CLI（`vault_migrate.py run`）加密某库，服务进程的缓存仍为 `None`：

- `open_media` 走明文分支（叠加 V-08 的 fail-open，直接读明文）；
- `open_b_db` 走明文分支（叠加 V-06，明文打开 B 库）；
- 服务继续以明文模式服务该库，直到重启。

操作手册要求"CLI 迁移必须停机"（`vault_migrate.py:12`），但**代码没有强制**。

**安全影响**：机密性（锁定语义在该进程内失效）、可用性（可能读到半迁移状态而误判损坏）。

**修复建议**

1. `root_of` 的缓存加短 TTL（例如 5 s）或改用"`.vault/vault.header` 的 mtime + size"作为校验键。
2. 更稳的做法：`open_db` / `open_media` 在命中"缓存为 None"时，对**库根一级目录**再 stat 一次 `/.vault/vault.header`（成本 O(1)），存在则重新判定。
3. 兜底：`vault_migrate.py run` 写一个 `.vault/sealing.lock`，服务端定期检查（不推荐，增加复杂度）。

**兼容性与回滚风险**

- TTL 会带来额外的 stat 开销（每 5 s 一次/目录），可接受。
- 若采用"每次重新 stat"方案，热路径（每个媒体请求）多一次 `os.stat`，需基准测试确认无显著影响。

---

### V-26 缺空闲自动锁定：解锁后长期无操作仍保持解锁

**证据等级**：设计项（当前**无任何实现**，不是既有缺陷）

**现状**

- 解锁态只由三种事件结束：显式 `POST /api/vault/lock`（`media_service.py:4220-4224` → `_vault_lock:3491` → `vault/runtime.py:215`）、登出（未接 `lock_all`）、进程退出。
- 网页端轮询 `startPolling`（`web/app-media.js:546`，1.5 s）与客户端 `VAULT_POLL_MS = 5000`（`client_app.py:27`）都只**读** `/api/vault/status`，不会因为"已过多久"而锁定。
- 全仓库检索 `idle` / `auto_lock` / `last_activity` 无与保险箱相关的命中的实现。

**安全影响**：机密性（暴露窗口）。用户解锁后离开工位，任何拿到该浏览器/客户端/局域网入口的人都能直接读取明文媒体，直到有人手动锁定。这正好落在本文档威胁模型内（"设备丢失""未授权用户通过局域网访问服务"）。

**设计口径（已确认）**

1. **计时主体在服务端**，按库根独立计时，不依赖前端是否存活（关掉页面反而应该更快锁定）。
2. **默认 30 分钟**无操作即 `lock()`，可配置（建议 `auth.json` 或 `libraries.json` 顶层键 `vault_idle_seconds`，缺省 1800，`0` 表示关闭）。
3. **"操作"的定义**：任何访问该库受保护资源的请求（`/media/*`、`/thumb/*`、该库的 B 库查询/list/search/文件操作接口、以及 V-21 类下载）。
4. **明确排除在"操作"之外的请求**（否则永远锁不上）：
   - `/api/status`、`/api/vault/status`（前端轮询心跳，1.5 s / 5 s）；
   - 静态资源（`/app.css`、`/app-media.js`、`/viewer.js` 等）；
   - `/api/auth/session`。
5. **正在播放时不计空闲**：仅当存在"活跃播放"时暂停计时；播放结束后**从结束时刻重新开始计时**（不是从最后一次请求算）。
6. **在途传输不算空闲**：`serve_file` 正在向 socket 写数据时（对应 V-19 引入的 reader 注册表非空）不锁，写完后重新计时。

**关于"暂停"怎么算（明确结论）**

播放器暂停后不会再发请求，因此服务端无法区分"暂停"与"关了播放器"。口径定为：

| 状态 | 计时行为 |
|---|---|
| 正在播放（mpv 有 `time-pos` 前进 / `<video>` 有 `timeupdate`） | 播放端每 20–30 s 调一次 `POST /api/vault/keepalive`；服务端刷新 `last_play`，**暂停空闲计时** |
| 暂停 | 播放端**停止**发 keepalive → 从暂停时刻起按普通空闲计时（默认 30 分钟后锁定） |
| 播完 / 关闭播放器 | 同上，从该时刻起计时 |
| 用户暂停后仍在浏览/翻页 / 拖动进度 | 这些请求本身算"操作"，计时被刷新；拖动进度会重新触发 range 请求，也可视为恢复播放 |
| 暂停超过 `vault_pause_grace`（可选，默认与空闲时长相同，即 30 分钟） | 锁定。若运维希望"暂停就锁"或"暂停 10 分钟就锁"，只需把这个值调小，不必改代码 |

**明确不做的**：不把"暂停"当作活跃播放来延长会话（暂停时密钥仍驻留内存、明文仍可被局域网内他人拉取，正是最危险的静置状态）；也不做"暂停立即锁"，因为会打断正常的暂停思考/通话。

**实现建议**

| 模块 | 改动 |
|---|---|
| `vault/runtime.py` | 新增 `_last_activity: dict[str, float]`、`_playing: dict[str, int]`（计数）；`touch(root)`、`begin_play(root)` / `end_play(root)`、`lock_idle(now)`；新增后台清扫线程（`threading.Thread(daemon=True)`，每 15–30 s 一轮） |
| `vault/runtime.py::lock` | 与 V-19 的 `_state_lock` 共用；清扫线程调 `lock()` 不能在持有 `_guard` 时执行（先取列表再锁） |
| `media_service.py::_handle_get` / `_handle_post` | 鉴权通过后、路由分发前调用一次 `vault.touch(root)`（按 `_lib_root_or_active` 解析），排除第 4 条列出的路径 |
| `media_service.py::serve_file` | 流开始 `begin_play`、`finally` 中 `end_play`（覆盖"传输中不锁"） |
| `media_service.py`（新增接口） | `POST /api/vault/keepalive`：需登录；`{library_id}`；服务端 `touch` + 标记 `playing=True`（5 分钟无后续 keepalive 自动降级为未播放，避免播放器崩溃后永久免锁） |
| `media_service.py::_vault_brief` / `/api/vault/status` | 附带 `idle_seconds` / `idle_limit` / `will_lock_in`，供前端倒计时与提示 |
| `web/viewer.js` | `<video>` 的 `timeupdate`（节流到 25 s）与 `pause` / `ended` / `beforeunload` 事件，调用 keepalive / 停止；锁定前 60 s 显示"即将锁定"提示条，可点"延长"再调一次 keepalive |
| `client/mpvctl.py` + `client_app.py` | 复用已有 `time-pos` / `paused` / `end-file` 信号：播放中每 25 s keepalive，`paused=True` 或 `ended` 立即停；收到 423 走既有 `on_locked()` 断流 |
| `auth.py` / 配置读取 | 读取 `vault_idle_seconds` / `vault_pause_grace`（缺省 1800 / 1800） |

要点：

1. **清扫线程必须容忍锁定中的库**：已锁定的直接跳过，避免每轮重复 `_fire_lock` 触发后台任务停止回调。
2. **加密中的库跳过**（`runtime.sealing_roots()`）——迁移期间本来就有 `CancelToken` 兜底，自动锁定会把迁移打断。
3. **长任务豁免**：若该库有活跃 `CancelToken`（归档打包、补图、视觉扫描、缩略图体检），本轮顺延而不是直接锁；否则用户跑一个 40 分钟的补图会被自动锁掉，体验和一致性都受损。
4. **锁定即断流**：沿用 `_fire_lock` + `store.lock()`，`serve_file` 中途锁定只会断流，不会吐明文（与 V-19 一致）。
5. **不要用会话 TTL 冒充空闲锁定**：会话（`auth.SESSION_TTL = 12 h`）是"登录有效期"，与"解锁态"是两件事；空闲锁定只锁保险箱、不登出用户。

**兼容性与回滚风险**

- 纯新增状态，不涉及落盘格式与既有库可读性，回滚只需把 `vault_idle_seconds` 设为 `0`（并停用清扫线程）。
- 误锁风险集中在"长任务 + 播放"两类豁免是否写对；建议先以 `vault_idle_seconds=0` 上线，观察 1–2 天日志后再开。
- 前端轮询若被误计入活动，会导致永不锁定——这是本项**最容易写错的地方**，验收用例必须显式覆盖（T-46）。
- 关闭浏览器标签页不会立即锁定（服务端只能靠空闲计时），这是设计内行为；如需"关页面即锁"，属于另一项能力（`beforeunload` + `sendBeacon` 尽力而为），本文档不承诺。

---

### V-27 缺修改密码（口令轮换 / rekey）能力

**证据等级**：设计项（当前**无任何实现**，不是既有缺陷；属功能补齐）

**现状**

- 全仓无 `rekey` / `change_password` / `rotate` 实现；`vault.header` 创建后只在 `create()` 写一次（`vault/vaultstore.py:167-196`），之后无法用新口令重新封装。
- `vault.header`（122 B）只保存 `salt / ops / mem_mib / vault_uuid / wrapped_vmk`（`vault/vaultstore.py:11-18`）；口令正确性**唯一**通过 `wrapped_vmk` 的 AEAD 认证判断（`vault/vaultstore.py:230-253`）。
- 换口令当前只能"回滚（`vault_migrate.py rollback` 解密回明文）+ 重新 `run` 加密"——1.2 TB 级生产库代价与停机窗口都不可接受。
- 解锁（unlock）能力本身已具备：`VaultStore.unlock` / `/api/vault/unlock` / 网页解锁框 / 客户端 `UnlockDialog` / CLI `vault_migrate.py`，**本项不涉及新增解锁功能**；仅复用同一口令校验与强度策略。

**实现口径（已确认，两档方案，默认采用第一档）**

| 档位 | 做法 | 重加密范围 | 代价 | 适用 |
|---|---|---|---|---|
| **A（推荐，默认）** | 只重写 `vault.header`：用旧口令解出 VMK，换新 salt/nonce 重新封装**同一 VMK** | 无（媒体/缩略图/B 库都不动） | 仅一次 Argon2id（约 0.44 s）+ 原子替换 header | 常态修改密码、旧口令升级为强口令 |
| B（可选，成本高） | 轮换 VMK：重新生成 VMK，重写每个 PVLT 文件头的 `wrapped_dek` / `header_tag`，并对 B 库 `PRAGMA rekey` | 1.2 TB 媒体 + 全部缩略图 + B 库 | 与一次全量迁移同量级 | 旧口令/旧 `vault.header` 备份已泄漏、需要真正吊销旧密钥 |

A 档的关键前提：VMK 不变 ⇒ `WrapKey` / `HeaderKey` / `DbKey` 不变（`vault/vaultstore.py:263-270` 的 HKDF 只依赖 VMK 与 `vault_uuid`），因此**无需触碰任何密文**。但这也意味着：**若旧 `vault.header` 已异地备份，旧备份配旧口令仍能解出同一 VMK**；换密码后必须同步用新 header 替换所有异地备份，销毁旧 header 备份。若旧口令已泄漏且存在旧备份，A 档不足以吊销访问权，必须走 B 档。

**涉及位置**

- `vault/vaultstore.py:167-196`（`create`，新增 `change_password` 同文件）
- `vault/vaultstore.py:230-253`（`unlock`，复用口令验证与 `_derive_keys`）
- `vault/vaultstore.py:211-228`（header 读写/参数校验）
- `vault/runtime.py:205-212`（`unlock`，新增/复用 `change_password`）
- `media_service.py:3485-3500,4212-4274`（新增 `_vault_change_password` 与 `POST /api/vault/password`；位置须在 V-02 的 `_deny` 之后）
- `vault_migrate.py:31-43,235-261`（CLI 新增 `passwd` 子命令）
- `web/app-media.js:56-70,420-451`（侧边栏保险箱区增加"修改密码"入口与弹窗）
- `client/api.py:128-140` + `client/login.py:93-161` + `client_app.py`（客户端入口）
- `vault/policy.py`（V-01 新增的 `check_vault_password`，新密码强度复用）

**设计口径**

1. **接口语义（HTTP）**：`POST /api/vault/password`，需登录（放在 `_deny` 之后，与 V-02 一致）；body `{library_id, old_password, new_password}`；该库必须已解锁（未解锁返回 423，避免未解锁时改 header）；先校验旧口令（错误返回 401，并计入 V-03 的失败限速键 `(client_ip, root_key)`），再校验新口令强度（不满足返回 400），最后原子替换 header。
2. **CLI 语义**：`python vault_migrate.py passwd <库根>`，旧/新口令一律 `getpass` 或 `--password-stdin`，二次确认新口令；不依赖 HTTP 服务（服务停机时也可执行；运行中执行需重启/重新解锁该库）。
3. **`VaultStore.change_password(old, new)`**：完整验证旧口令 → `check_vault_password(new)` → 生成新 salt（16B）与新 nonce（24B）→ `derive_kek(new, salt, ops, mem_mib)` → 封装同一 VMK → 写 `vault.header.tmp` + `fsync` + `os.replace` → 用新口令自检一次（等价 `_verify_selftest`）→ 更新内存 `_header` / `_keys`，并 `self._epoch += 1`（让在飞 reader 下一块失效重开，避免新旧口令切换期间继续吐出用旧会话打开的流）。
4. **失败保持原状态**：任何一步失败（旧密码错误、新密码不达标、写盘失败）都不得改动现有 `vault.header`；旧 header 只在 `os.replace` 原子替换的一刻被替换，替换前不得先删/先截断。
5. **新密码强度**：复用 V-01 的 `check_vault_password`（≥12 位 + ≥3 类字符）；旧口令**不校验强度**（存量弱口令必须能迁移到新口令）。
6. **`vault_uuid` 保持不换**（A 档）：所有 PVLT 文件头与 B 库的 `vault_uuid` 绑定保持不变，否则全部密文失效。只有 B 档才轮换 VMK 且（可选）轮换 `vault_uuid`。
7. **备份提示**：成功后 UI/CLI 必须明确提示"请用新的 `vault.header` 替换之前异地备份的旧 header；旧 header 配旧密码仍可解开该库（A 档）"，并在文档里写明该边界。

**兼容性与回滚风险**

- A 档不改 PVLT 格式与 B 库格式，无数据兼容问题；回滚代码版本后旧 `vault.header` 布局不变（仍 122 B），原本的 `unlock` 照常工作（只是口令已是新口令）。
- **运维风险**：用户改完密码忘记新密码 = 库永久不可读（与现有"密码无法找回"一致），必须二次确认 + 强口令提示。
- **备份残留风险**：旧 header 的异地备份若未替换，A 档下仍可被旧口令解开；需在验收与文档里显式约束。
- B 档涉及全量密文重写与 B 库 `rekey`，必须走"演练 → 抽样校验 → 切换"流程，且需停服务/隔离写入，不在本轮默认范围。

**验收标准**

- 旧口令 `old`、新口令 `new`（满足强度）执行 A 档后：`unlock(old)` 失败（401/WrongPassword），`unlock(new)` 成功；期间媒体与缩略图文件字节**零变化**（抽样 sha/大小前后一致），B 库可正常打开。
- 旧口令错误时返回 401 且 `vault.header` 字节不变；新口令不满足强度返回 400 且 header 不变。
- 该库锁定状态下调用 `/api/vault/password` 返回 423（不泄露 header/不产生副作用）。
- 未登录调用 `/api/vault/password` 返回 401（与 T-01 同口径）。
- 修改密码后，旧 `epoch` 的在飞 `EncryptedFileReader` 下一块抛 `VaultLocked`（与 V-19 一致），不再继续吐明文。
- CLI `passwd` 用 `--password-stdin` 可完成修改；密码不出现在命令行参数/日志。
- 旧 `vault.header` 备份存在时，新 header 未替换备份的场景在文档与提示中明确标注（属已知边界，不算测试失败项）。

---

## 7. P3 待修复问题

### V-18 DEK / VMK / KEK / 派生密钥的"清零"只清副本

**证据等级**：已确认（**按威胁模型不计为漏洞**，仅作改进项）

**涉及位置**

- `vault/vaultstore.py:87-99`（`VaultKeys._zero`）
  ```python
  def _zero(self) -> None:
      for name in ("wrap_key", "header_key", "db_key"):
          b = bytearray(getattr(self, name))   # 新建副本
          for i in range(len(b)): b[i] = 0     # 只清副本
  ```
- `vault/encrypted_io.py:295-301`（`close`：`b = bytearray(self._dek)` 同样是副本）
- `vault/vaultstore.py:230-253`（`unlock` 中的 `vmk` / `kek` 为局部 `bytes`，函数返回后仅靠 GC）

**当前实现与问题**

`bytearray(bytes_obj)` 创建**新对象**再置零，原 `bytes` 对象内容不变，只是引用被丢弃、等待 GC。因此"锁定即清零"是**语义上的弃用**，不是内存层面的擦除。

**这一项必须明确表述**：Python 无法保证物理内存被彻底擦除（`bytes` 不可变、GC 可搬迁对象、解释器可能保留副本）。且威胁模型已排除"可读进程内存的攻击者"。**因此这不是漏洞，而是"注释与实现不符"的误导 + 可改进项。**

**安全影响**：在威胁模型内**无实际影响**；仅在"进程内存转储"这类模型外场景有意义。

**修复建议**

1. 修正注释：把"清零"改为"丢弃引用（best-effort，Python 不保证擦除）"，避免运维误判。
2. 可改进（让 effort 有意义的部分）：
   - `VaultKeys` 字段改存 `bytearray`，`_zero` 即可**原地**清零；
   - `EncryptedFileReader` 持有 `bytearray(self._dek)`，`close` 原地清零；
   - `derived key` 传入后立即在调用方清零局部变量。
3. **不要**宣称"锁定后内存无密钥残留"；正确表述是"锁定后不再有可达引用，残余内容由运行时与 OS 决定"。

**兼容性与回滚风险**

- 改字段类型为 `bytearray` 会影响所有读取 `.hex()` / 传参的位置（`db_key_hex` 等），需要 `bytes(self.db_key)` 转换。改动面中等，建议单独一批提交。
- 无数据兼容风险（不涉及落盘格式）。

---

### V-19 Reader 锁定竞态：单次调用仍可返回至多一个读取单元

**证据等级**：已确认（第二轮把上界从"1 MiB"修正为"256 KiB"）

**涉及位置**

- `vault/encrypted_io.py:209-236`（`_read_slice`：`:219` 每块解密前 `assert_epoch`，**检查与返回之间无第二次检查**）
- `vault/vaultstore.py:255-261`（`lock`：`_epoch += 1`）
- `media_service.py:5130-5153`（`serve_file` 流式循环：`fh.read(min(256 * 1024, remaining))`）

**当前实现与问题**

时序：`assert_epoch` 通过 → `lock()` 发生 → 本块 AEAD 解密返回 → 本块明文被返回给调用方 → 下一块检查失败抛 `VaultLocked`。

**精确上界（本轮修正）**：

| 路径 | `out_chunk` | 单次调用最大追加泄漏 |
|---|---|---|
| HTTP `serve_file` | 256 KiB（`media_service.py:5140`） | **≤ 256 KiB** |
| `iter_plain` / `decrypt_path` | 1 MiB（`encrypted_io.py:26`） | ≤ 1 MiB |
| 理论极限 | `chunk_size`（header 声明，可至 64 MiB） | 取决于调用方传参 |

**不能把内部缓冲区大小直接当作 HTTP 实际输出上界**：HTTP 路径的实际追加量是 `min(out_chunk, remaining)`，即 256 KiB。此外，锁定前已经 `wfile.write()` 出去的内容不可撤回（内核 socket 发送缓冲 + TCP 在途），这是无法回收的部分。

**安全影响**：机密性（最多 256 KiB 的边界泄漏，需精确竞态）。

**修复建议**

采用"状态锁只保护 epoch 与 reader 注册表，**不覆盖解密 I/O**"的方案（避免持锁阻塞在慢盘上）：

```python
# VaultStore
def __init__(self, root):
    ...
    self._readers = set()
    self._state_lock = threading.RLock()

def lock(self):
    with self._state_lock:
        if self._keys is not None:
            self._keys._zero()
        self._keys = None
        self._header = None
        self._epoch += 1
        readers = list(self._readers)
    for r in readers:        # 锁外执行：只置标志 + 关句柄，不 join
        r._abort()
```

```python
# EncryptedFileReader
def _abort(self):
    self._aborted = True
    try: self._fh.close()
    except Exception: pass

def _read_slice(self, start, length):
    if self._aborted:
        raise VaultLocked("vault locked (reader aborted)")
    self.store.assert_epoch(self._epoch)
    ...
```

要点：

1. `__init__` 注册、`close()` 注销，均走 `_state_lock`，保证 `lock()` 能枚举到；
2. `_abort()` 只置标志 + `close()`，**不等待线程**；
3. `iter_range` 在 `yield` 前再查一次 `_aborted`，把窗口压缩到"当前 `_read_slice` 内已解出的 piece"；
4. `serve_file` 的 `except` 需补捕获因 `_fh` 关闭导致的 `ValueError`（否则 500）；
5. 迁移/回滚的长任务不要用 `_abort` 硬切，走现有 `CancelToken` graceful 停止。

**兼容性与回滚风险**

- `_fh.close()` 后再 `read` 抛 `ValueError`，与 `VaultLocked` 语义不同。建议**先查标志再读**，避免依赖异常类型；同时 `serve_file` 补捕获。
- 注册表持有 reader 引用会增加锁定后的对象存活时间（直到 reader `close`）。需在 `close` 里确保注销，否则可能造成引用泄漏（用 `weakref.WeakSet` 更稳妥）。
- 该改动**不能把泄漏降到 0**，只能在牺牲并发的前提下接近 0。若必须归零，需要在 `wfile.write` 之前再查一次状态，且接受"已写出字节不可撤回"的事实。

---

### V-20 `connect_read` 无 `None` 保护；`open_a_db` 无文件角色校验

**证据等级**：已确认

**涉及位置**

- `media_store.py:1116-1127`（`connect_read`）
  ```python
  if vault_runtime.is_sealing(db_path):          # 有 is not None 保护
      ...
  if vault_runtime.is_vault_db(db_path):         # 没有 None 保护 → AttributeError
      return vault_runtime.open_db(db_path, timeout=5)
  ```
- `media_store.py:1036-1058`（`open_a_db`：直接 `sqlite3.connect(path)`，不校验 `path.name`）

**当前实现与问题**

- `connect_read` 在 `vault_runtime is None`（未安装 vault 依赖）时，`is_sealing` 那行有保护、`is_vault_db` 那行没有 → `AttributeError` 而非友好错误。属健壮性缺陷。
- `open_a_db` 只按"传进来的路径"打开，不校验它是否真的是 A 库（`index.sqlite`）。若某调用方误传 `media.sqlite`（尤其被改名/替换后），会以明文方式打开加密库路径并可能触发建表。

**安全影响**：健壮性 / 可用性（V-20 前半）；A 库角色误判（后半，与 V-06 同源）。

**修复建议**

```python
def connect_read(db_path):
    if vault_runtime is not None:
        if vault_runtime.is_sealing(db_path):
            raise VaultBusy(...)
        if vault_runtime.is_vault_db(db_path):
            return vault_runtime.open_db(db_path, timeout=5)
    return connect_db(db_path)

def open_a_db(path):
    path = Path(path)
    if path.name.lower() != "index.sqlite":
        raise ValueError(f"open_a_db 只接受 index.sqlite，收到: {path.name}")
    conn = sqlite3.connect(path, timeout=10)
    ...
```

**兼容性与回滚风险**

- `open_a_db` 的角色断言可能触发现有单测（用临时文件名）失败，需要先把测试夹具改成 `index.sqlite` 命名。
- 无落盘格式影响。

---

### V-21 密文可整文件替换/回放到同 Vault 其他路径（AAD 不绑路径）

**证据等级**：已确认（**设计限制**，触发需本地写权限，超出威胁模型）

**涉及位置**

- `vault/format.py:146-154`（块 AAD：`vault_uuid || object_uuid || version || chunk_index || plain_size || chunk_size`，**不含路径**）
- `media_service.py:5079-5153`（`serve_file`：只按路径读文件，不比对 B 库记录的 `sha256`）

**当前实现与问题**

AAD 绑定的是"对象身份 + 版本 + 块位置 + 长度"，**没有绑定业务路径**。因此：

- 把同 Vault 内 A 文件的完整 PVLT 复制成 B 文件名，`serve_file` 会正常解密并作为 B 提供；
- 旧版本密文回放无法在文件层发现；
- B 库的 `sha256` 列**不参与**服务端校验。

需要区分三层：

| 属性 | 是否成立 |
|---|---|
| 内容机密性 | 成立 |
| 内容完整性（单文件内） | 成立（块 AAD + header_tag） |
| 路径/业务身份绑定 | **不成立** |

**安全影响**：完整性（可被本地写权限者替换/回放）。**超出威胁模型**，故为 P3。

**修复建议**

1. 低成本：`serve_file` 时用 B 库该 path 的 `sha256` 与 `EncryptedFileReader.sha256_plain()` 做**抽样比对**（例如首块 + 总长度），或缓存 `(path, mtime, size)` → sha 校验结果。
2. 中成本：引入由 `HeaderKey` 保护的库级 manifest（`object_uuid → path, sha, size, version_counter`），用于路径绑定与回放检测。
3. 高成本：PVLT 格式 v2 在 AAD 中增加"业务身份"字段（需进行全库重写，不建议短期实施）。

**兼容性与回滚风险**

- 方案 1 不涉及格式，但每次请求全量 sha 计算代价高（大视频不可接受），必须做"抽样/缓存"。
- 方案 2 需要新增 manifest 文件与维护逻辑，涉及迁移。
- 方案 3 需要格式版本升级与全量重加密，**不适合近期**。

---

### V-22 `migration.sqlite` 以明文记录全部 path/sha

**证据等级**：已确认

**涉及位置**

- `vault/migrate.py:369-382`（`_open_mig_db`：`sqlite3.connect(self.mig_db)`，明文库）
- 表结构记录 `groups.repr_path`、`paths.path`、`thumbs.path`、`verified_sha`

**当前实现与问题**

`.vault/migration/migration.sqlite` 是**普通 SQLite**，记录所有文件的相对路径与 sha256。属元数据泄漏，与 V-07 / V-05 同类，但严重度较低（无 caption / tags / 业务语义）。

**安全影响**：机密性（元数据：文件名与去重指纹）。

**修复建议**

- 方案 A：READY 后随 V-05 的清理一并删除（当前 CLI `--prune` 保留账本，`vault_migrate.py:158-159` 明确说"保留"）。
- 方案 B：用 `DbKey` 或独立的 `HKDF(VMK, "pvlt-mig-v1")` 加密该库（SQLCipher）。

**兼容性与回滚风险**

- 删除账本 = **丧失 rollback / verify 能力**。必须与 V-05 的方案选择联动：若保留加密快照用于回滚，则可删账本；否则保留账本但加密。

---

### V-23 `chunk_size` / `plain_size` 头字段上界过宽

**证据等级**：已确认

**涉及位置**

- `vault/format.py:122-125`
  ```python
  if chunk_size <= 0 or chunk_size > 64 * 1024 * 1024: raise VaultFormatError(...)
  if plain_size > (1 << 50): raise VaultFormatError(...)
  ```

**当前实现与问题**

`chunk_size` 允许到 64 MiB、`plain_size` 允许到 1 TiB。由于 `header_tag` 保护这些字段，**伪造会导致认证失败，不能越权读取**；但可以在认证前诱导 `_read_slice` 反复尝试解密到"文件被截断"，或让 `serve_file` 先发一个巨大的 `Content-Length` 再断流。需写权限才能改 header → 可用性影响有限。

**安全影响**：可用性（低）。

**修复建议**

- `chunk_size` 固定白名单（如必须等于 `1 MiB`，与写入侧一致）；
- `plain_size` 收紧到业务上限（如 64 GiB）；
- `serve_file` 发头之前用 `os.fstat().st_size` 与 `header.ciphertext_size` 交叉校验（与 V-15 同一处实现）。

**兼容性与回滚风险**

- 固定 `chunk_size` 会让任何"历史非 1 MiB 分块"的文件失效。发布前需扫描生产库 header 的 `chunk_size` 分布确认。

---

### V-24 Nonce 唯一性复核（结论：无问题，仅记录）

**证据等级**：已确认

**涉及位置**

- `vault/crypto.py:75-81`（`derive_nonce`：`HKDF(key, salt=object_uuid, info=purpose)`）
- `vault/encrypted_io.py:66-71`（`encrypt_path`：每次生成全新 `object_uuid` / `nonce_prefix` / `dek`）

**复核结论**

- 每次 `encrypt_path` 生成全新 16 B `object_uuid` + 全新 `nonce_prefix` + 全新随机 DEK；
- DEK 封装 nonce 由 `(wrap_key, object_uuid, purpose)` 派生，不同 Vault（不同 `wrap_key`）不撞；
- 失败重试重写整个头（新 uuid），文件覆盖（`replace_with_retry`）沿用已生成的新 uuid；
- 迁移恢复若已是密文则复用旧密文（不重新加密，也就不产生新 nonce）；
- 块 nonce = `nonce_prefix || index`，prefix 随机 16 B；
- `seal_group` 的"同一 inode 多 path"是设计内的同内容复用，不是 nonce 复用。

**唯一残留前提**：`object_uuid` 不重复，由 128 bit 随机保证（生日界约 2^64 文件）。

**建议**：无需修复；仅在 `derive_nonce` 的 docstring 里保留"同一 (key, purpose, object_uuid) 只加密一次"的不变量说明（已有）。

---

### V-25 历史明文物理残留（边界项，非代码缺陷）

**证据等级**：已确认（属系统层事实，非 Vault 可解）

| 来源 | 是否存在 | Vault 能否处理 |
|---|---|---|
| 迁移前旧数据块（`os.replace` 换 inode 后的旧块） | 是 | **不能**，只能保证"不产生新明文" |
| 文件系统快照 / VSS / Btrfs / ZFS snapshot | 取决于系统 | **不能** |
| 备份软件（抓取迁移窗口的中间态） | 取决于用户环境 | **不能** |
| 系统临时目录 | 是（见 V-13） | **部分能**（改为库内 `.tmp/` + 启动清扫） |
| 交换分区 / pagefile / hiberfil | 系统级 | **不能**（进程内存中的明文块可能被换出） |
| SSD 磨损均衡 / FTL 未擦除块 | 硬件级 | **不能**（即使 TRIM 也可能残留备用区） |

**必须写入部署文档的结论**：Vault 能保证的是**"活跃文件系统的当前状态不含明文"**；不能保证"磁盘历史上从未出现过明文"。后者**必须依赖全盘加密**（BitLocker / VeraCrypt / LUKS）。

---

## 8. 分阶段整改实施计划

### 8.1 阶段划分与顺序说明

用户建议的顺序为：① 口令/鉴权/限速 → ② 迁移快照治理 → ③ B 库强制与全路径 fail-closed → ④ 白名单/临时文件/归档目录 → ⑤ 并发/清零/参数校验。

**该顺序基本合理，本文采纳，仅做两处调整**：

1. **把"空账号启动门禁（V-04）"并入阶段 1**——它不是独立问题，而是 V-02 的**上线前置条件**，分开做会导致服务不可用窗口。
2. **把 V-10（Argon2 参数校验）提前到阶段 1**——它与 V-03 的 KDF 并发控制改的是同一段 `unlock` 路径，分开改会二次返工。

调整后阶段划分：

| 阶段 | 主题 | 问题编号 |
|---|---|---|
| 阶段 1 | 口令强度、接口鉴权、解锁限速、KDF 并发、参数校验 | V-01、V-02、V-03、V-04、V-10 |
| 阶段 2 | 迁移明文快照治理 + 网页/CLI 清理一致 + 回滚归档 | V-05、V-11、V-22 |
| 阶段 3 | B 库 SQLCipher 强制 + 全路径 fail-closed | V-06、V-08、V-09、V-17 |
| 阶段 4 | 明文白名单、临时文件、归档目录、缓存头 | V-07、V-12、V-13 |
| 阶段 5 | Reader 并发安全、密钥清零、参数与边界校验、健壮性 | V-14、V-15、V-16、V-18、V-19、V-20、V-21、V-23 |
| 阶段 6 | 空闲自动锁定（新增能力，非缺陷修复） | V-26 |
| 阶段 7 | 修改密码（口令轮换，新增能力，非缺陷修复） | V-27 |

> 阶段 6 与阶段 1–5 无依赖关系，可以在任一阶段之后独立排期；但它依赖阶段 5 的 reader 注册表（判断"是否在传输中"）与 `lock()` 的 `_state_lock`，因此建议放在阶段 5 之后实现。

> 阶段 7（V-27）依赖阶段 1 的 `check_vault_password`、V-02 的接口收权顺序与 V-03 的失败限速键；与阶段 6 无相互依赖，可并行或单独排期。默认只做 A 档（只换口令、不重加密媒体），B 档（轮换 VMK）作为旧密钥已泄漏时的可选升级路径，不在本轮范围。

### 8.2 阶段 1：访问控制与密钥派生防护

**修复目标**：消除"免凭据即可爆破/劫持/DoS"的组合，并把 Vault 口令提升到与其离线 oracle 属性相匹配的强度。

**涉及问题**：V-01、V-02、V-03、V-04、V-10

**修改模块**

| 模块 | 改动 |
|---|---|
| `media_service.py::_handle_post` | 四个 vault 接口移到 `_deny` 之后 |
| `media_service.py::main` | 空账号 + 加密库 → `SystemExit` |
| `media_service.py::_vault_unlock` | 接入失败限速 + `VaultBusy` → 503 |
| `media_service.py::start_seal_job` | 口令强度校验 + `confirm` 字段 |
| `vault/runtime.py::unlock` | 每库 KDF 锁 + 进程级信号量 |
| `vault/vaultstore.py::_read_header_file` | Argon2 参数上下限 |
| `vault/vaultstore.py::create` | 口令强度 + 参数区间断言 |
| `vault/crypto.py::derive_kek` | 入参断言（第二层） |
| `vault/policy.py`（新增） | `check_vault_password` |
| `vault_migrate.py::cmd_run` | 口令强度校验 |
| `web/app-media.js` | 口令提示文案、`confirm` 字段 |

**实施步骤**

1. 新增 `vault/policy.py` 与 `check_vault_password`（≥12 位 + ≥3 类字符），在 `vaultstore.create` 内调用作为最后防线。
2. `vaultstore._read_header_file` 加参数区间校验；`crypto.derive_kek` 加入参断言；先跑全库 header 参数统计确认不误伤。
3. `runtime.unlock` 加 `_kdf_locks` + `_kdf_sem`（超时抛 `VaultBusy`）。
4. `_vault_unlock` 加失败计数（键为 `(client_ip, root_key)`，5 次 / 300 s），失败返回 429；捕获 `VaultBusy` → 503。
5. 把四个 vault 接口从 `_handle_post` 前半段移到 `_deny` 之后；`seal/start` 要求 `confirm == "SEAL"`。
6. `main()` 加"加密库 + 无账号 → SystemExit"门禁，并在启动输出里列出需登录解锁的库。
7. 前端同步：口令提示、`confirm` 字段、503 的提示文案。

**可能影响**

- 外部裸调 vault 接口的脚本失效（仓库内无此类脚本）。
- 多库并发解锁串行化，解锁变慢。
- 首次部署顺序变化：必须先 `--set-user`。
- 历史库若 header 参数越界将被拒开（预期不存在）。

**验收标准**

- 无 Cookie 调四个接口全部 401。
- 错误口令连续 5 次后返回 429，且 `Retry-After` 存在。
- 并发 10 路 unlock 时，同一时刻进入 `derive_kek` 的线程数 ≤1。
- `ops=0xFFFFFFFF` / `mem_mib=0xFFFFFFFF` 的 header 在 100 ms 内被拒（不进 KDF）。
- 存在加密库且 `auth.json` 为空时，`main()` 以非 0 退出并打印 `--set-user` 指引。
- 口令 `12345678` 在三个入口（网页、`start_seal_job`、CLI）全部被拒。

**回滚注意事项**

- 阶段 1 全部为"服务端行为 + 请求前置校验"，无落盘格式变更，**可整批回滚**。
- 但 **V-02 与 V-04 必须同进同退**：只回滚 V-04 会留下锁死风险，只回滚 V-02 会恢复免鉴权爆破面。
- 口令强度校验**只作用于新建/重新加密**，不会锁住已有库；回滚后已有库仍可用旧弱口令解锁。

---

### 8.3 阶段 2：迁移明文治理

**修复目标**：让"网页加密"与"CLI 加密"产生完全一致的落盘结果，且默认路径不留下明文全库快照。

**涉及问题**：V-05、V-11、V-22

**修改模块**

| 模块 | 改动 |
|---|---|
| `vault/migrate.py::_convert_db` | 去掉明文快照，改为 SQLCipher 明文直通读活库 + `sqlcipher_export` |
| `vault/migrate.py`（新增） | `prune_migration_artifacts(store)` 公共函数 |
| `vault/migrate.py::Rollback.run` | 归档前剥离明文备份/账本（或改保留加密快照） |
| `media_service.py::start_seal_job` | worker 尾部调用 `prune_migration_artifacts` |
| `vault_migrate.py::_prune_migration_files` | 改为调用公共函数 |
| `vault/vaultstore.py`（可选） | 新增 `_INFO_DB_BACKUP` + `db_backup_key_hex()` |

**实施步骤**

1. **先验证**（见 10.3 节）：在目标 SQLCipher 构建版本上验证"明文直通连接 → `ATTACH ... KEY` → `sqlcipher_export`"可行。
2. 改造 `_convert_db`：删除 `plain.backup(snapshot)` 与 `base = sqlite3.connect(snapshot)` 两段，改为在**同一明文连接**上完成 checkpoint / integrity / 行数基准，再用 `sc.connect(db_path)`（不加 key）直接 export。
3. 决定快照策略（二选一，需产品确认）：
   - **A（推荐）**：不落明文快照，保留**加密快照** `media.sqlite.bak.enc`（用 `db_backup_key_hex`），`_restore_db` 优先用加密快照。
   - **B**：不保留任何快照，回滚完全走 `export_plain`；需在文档中声明"密文 B 库损坏则依赖 `ledger_*.zip` / A 库重建"。
4. 抽出 `prune_migration_artifacts(store)`：READY 且无未提交组 → 删明文遗留（或保留加密快照）→ 记录日志。
5. `start_seal_job` 的 worker 在 `SEAL_JOB.finish()` 前调用该函数（失败只记日志，不影响迁移结果）。
6. `Rollback.run` 归档前按 V-11 剥离明文产物，并输出"已清理/已保留"清单。
7. `migration.sqlite` 按 V-22 处理（删除或加密）。

**可能影响**

- **可恢复性下降**（若采纳方案 B）：密文 B 库损坏时无明文兜底。
- 迁移过程不再有"明文快照"作为一致性读取源，**强依赖"迁移窗口内无人写 B 库"**。网页路径已由 `mark_sealing` 保证，CLI 路径依赖停机约定。
- 旧库中已有的 `media.sqlite.bak` 不会自动处理，需要一次性 `--prune` 或新增的升级检查。

**验收标准**

- 网页端加密一个测试库 → 完成后 `.vault/migration/backup/` 下**不存在** `media.sqlite.bak`（或仅存在 `.bak.enc`）。
- CLI `run` 与网页 `seal/start` 产生的最终目录结构**完全一致**（可用目录 diff 验证）。
- 删除快照后，`rollback` 仍能成功把库还原为明文（走 `export_plain` 或加密快照）。
- `rollback` 完成后 `.vault.rolledback-*` 内不含明文 `media.sqlite.bak`。
- READY 库启动时若发现遗留明文快照，输出告警（不自动删）。

**回滚注意事项**

- 阶段 2 改的是**迁移过程**，不影响已 READY 库的读取路径，回滚代码即可。
- 但**已删除的明文快照不可恢复**：若上线后发现回滚失败率上升，需要重新运行 `vault_migrate.py run` 生成快照（这需要重新走一遍迁移）。
- 建议灰度：先在测试库上跑完整"加密 → 回滚 → 再加密"三轮，再上生产。

---

### 8.4 阶段 3：B 库强制与全路径 fail-closed

**修复目标**：任何"库根有 `.vault`"的场景下，媒体与 B 库都必须以密文形态存在；发现非密文即拒绝服务，绝不降级。

**涉及问题**：V-06、V-08、V-09、V-17

**修改模块**

| 模块 | 改动 |
|---|---|
| `vault/runtime.py::open_db` | 先判 `root_of`，库根有 `.vault` 就必须 SQLCipher；A 库按文件名放行 |
| `vault/runtime.py::open_media` | 先判解锁，再判格式；非密文 → `VaultFormatError` |
| `vault/runtime.py::sha256_plain_file` | 明文分支加"库内非豁免即抛错" |
| `vault/runtime.py::plain_size` / `plain_stat` | 加 `require_not_sealing` + `require_unlocked` |
| `vault/runtime.py::root_of` | 缓存加 TTL 或命中时复核 `.vault/vault.header` |
| `media_store.py::open_b_db` | 明文分支加"root 必须为 None"断言 |
| `media_store.py::open_db` | 同上 |
| `media_service.py::_assert_library_ready` | 扩展为"`.vault` 存在 ⇒ B 库必须为 SQLCipher" |
| `media_service.py::serve_file` | `VaultFormatError` → 500 + 明确错误码 |
| `vault_migrate.py`（新增子命令） | `reseal <库根>`：扫描非豁免非 PVLT 文件并就地加密 |
| `db_check.py` | 增加"READY 库存在明文残留"检查项（只报告） |

**实施步骤**

1. **先写巡检**：`vault_migrate.py reseal --dry-run` + `db_check.py` 检查项，先摸清生产库是否存在明文残留（决定灰度策略）。
2. 改 `open_db`：以 `root_of()` 为唯一判据，A 库按文件名放行。
3. 改 `open_b_db` / `media_store.open_db`：明文分支断言 `root_of(path) is None`。
4. 改 `open_media` / `sha256_plain_file` / `plain_size` / `plain_stat`：统一"先解锁、后格式"的顺序。
5. `_assert_library_ready` 扩展：`.vault` 存在 + `media.sqlite` 不存在/非 SQLCipher → 拒绝启动。
6. `root_of` 缓存加 TTL（5 s）或"库根一级复核"。
7. `serve_file` 补 `VaultFormatError` 分支（500 + 前端提示运行 reseal）。

**可能影响**

- **最大兼容风险点**：历史遗留明文会让库进入"拒绝服务"状态，必须先跑巡检与 `reseal`。
- 老库若处于"`.vault` 存在但 B 库丢失"状态，升级后**拒绝启动**（此前是静默新建明文库）。
- `plain_size` / `plain_stat` 在锁定状态下抛错，可能影响"锁定态列表页显示文件大小"的 UI。

**验收标准**

- `.vault` 存在 + `media.sqlite` 被替换为明文 SQLite → `open_b_db` 抛 `VaultCorrupt`，且**不产生**任何明文库文件。
- `.vault` 存在 + `media.sqlite` 被删除 → 启动被拒绝，错误信息含恢复指引。
- `index.sqlite` 在加密库内仍可明文打开（A 库白名单生效）。
- 锁定状态下 `open_media` 读库内明文文件 → 抛 `VaultLocked`；解锁后读库内明文 → 抛 `VaultFormatError`。
- 锁定状态下 `plain_size` → 抛 `VaultLocked`。
- `reseal --dry-run` 能列出全部残留明文；`reseal` 执行后扫描结果为空。

**回滚注意事项**

- 阶段 3 的改动会**首次暴露历史明文**，用户会看到报错而非静默可用。必须提供 `reseal` 与清晰的错误提示，否则回滚压力很大。
- 回滚代码路径简单（把判定改回嗅探），但**不建议**：回滚即恢复降级面。
- 与阶段 4 的 V-07（白名单细化）有交叉：`is_exempt` 的语义变更需要两边一致，建议同一批或紧邻上线。

---

### 8.5 阶段 4：白名单、临时文件、归档目录、缓存头

**修复目标**：把"哪些路径允许明文"从隐含约定变成显式白名单，消除库内与库外的明文副本。

**涉及问题**：V-07、V-12、V-13

**修改模块**

| 模块 | 改动 |
|---|---|
| `vault/vaultstore.py` | `EXEMPT_DIR_NAMES` 去掉 `archives`，新增 `EXEMPT_SUFFIX_BY_DIR` |
| `vault/runtime.py::is_exempt` | 目录 + 后缀双重判定 |
| `archive.py::export_ledger_backup` | 账本包写到库外，或写入后强制加密 |
| `archive.py::pack_archive` / `_ledger_plain_snapshot` | 临时目录改到库内 `.tmp/` |
| `media_service.py`（新增） | `sweep_temp_leftovers()` 启动清扫 |
| `media_service.py::serve_thumb` / `serve_file` | 加密库资源改 `private, no-store`；非加密库去掉 `public` |
| `web/app-media.js` | lock 成功后清理媒体元素与状态 |
| `vault/migrate.py::preflight` | 拦截 `*.pvlt.tmp` / `*.plain.tmp` / `*.tmp` |

**实施步骤**

1. `EXEMPT_DIR_NAMES` 调整为 `{"restore", ".tmp", ".cache", "logs"}`；新增 `EXEMPT_SUFFIX_BY_DIR = {"archives": (".bz", ".bz.sha256", ".sha256")}`。
2. `is_exempt` 改为：第一层目录名命中 `EXEMPT_DIR_NAMES` → True；命中 `archives` → 检查后缀白名单。
3. 账本导出改造（二选一，需产品确认）：
   - **推荐**：`export_ledger_backup` 的目标目录改为用户指定（库外），UI 明确提示"明文包，请自行加密"。
   - 备选：写入 `.tmp/` 后 `copy_file` 到 `archives/`（自动走 `encrypt_if_vaulted`），但需先实现"恢复时解 vault 包"。
4. `pack_archive` / `_ledger_plain_snapshot` 的 `TemporaryDirectory` 加 `dir=str(library_root / ".tmp")`。
5. `main()` 启动时调用 `sweep_temp_leftovers`，并在日志中列出清理项。
6. 缓存头分库类型：加密库 `private, no-store`（保留 `ETag`）；非加密库 `private, max-age=3600`。
7. 前端 lock 回调：清 `video/img` 的 `src`、清 `viewer.state`、`location.replace('/viewer.html?locked=1')`。
8. `preflight` 拦截范围扩展。

**可能影响**

- 账本导出位置/格式变化，**影响冷启动恢复流程**，必须在 UI 与文档同步说明。
- `no-store` 会降低视频 seek 体验（每次 Range 重新解密）。
- 临时目录移入库内要求 `.tmp` 与 `archives/` 同卷。

**验收标准**

- 加密库导出账本后，`archives/` 下**不存在**明文的 `ledger_*.zip`（要么不存在、要么是 PVLT）。
- `archives/` 下的 `*.bz` 仍保持不加密（工具链可读）。
- 加密库资源的响应头含 `private, no-store`；非加密库不含 `public`。
- lock 成功后，页面上的 `video/img` 的 `src` 被清空，URL 跳到 `?locked=1`。
- 进程被强杀后重启，库内 `.tmp/` 的历史 `tg_*` 目录被清扫。

**回滚注意事项**

- V-07 的"账本包强制加密"是**兼容风险最高**的改动：若恢复侧不能解 vault 包，会切断"最后兜底恢复路径"。建议先做"写到库外"方案（零兼容风险），把"强制加密"作为后续独立项。
- 缓存头与前端清理可独立回滚（纯响应头/前端）。
- `EXEMPT_DIR_NAMES` 变更会影响 `encrypt_if_vaulted` 的行为：若 `archives/` 里的旧 `ledger_*.zip` 仍然存在，改为非豁免后**下次写入不会自动加密**（`encrypt_if_vaulted` 只处理"写入时"），需要 `reseal` 补一次。

---

### 8.6 阶段 5：并发安全、清零、边界校验

**修复目标**：把"可改进项"与"健壮性缺陷"一次性收口，降低边界泄漏窗口与误用成本。

**涉及问题**：V-14、V-15、V-16、V-18、V-19、V-20、V-21、V-23

**修改模块**

| 模块 | 改动 |
|---|---|
| `vault/encrypted_io.py::EncryptedFileReader.__init__` | 加 `os.fstat` 长度校验 |
| `vault/encrypted_io.py::iter_range` / `_read_slice` | `out_chunk <= 0` 抛错；`length <= 0` 返回空 |
| `vault/encrypted_io.py::close` | `_dek` 存 `bytearray`，原地清零 |
| `vault/vaultstore.py::VaultKeys` | 字段改 `bytearray`，`_zero` 原地清零 |
| `vault/vaultstore.py::lock` | reader 注册表 + `_abort()` |
| `vault/encrypted_io.py::EncryptedFileReader` | 注册/注销 + `_aborted` 标志 |
| `media_store.py::connect_read` / `open_a_db` | `None` 保护 + 文件名断言 |
| `media_service.py::read_json` / Cookie / Origin | 见 V-14 |
| `vault/format.py::unpack_header` | 收紧 `chunk_size` / `plain_size` 上界 |
| `media_service.py::serve_file` | 抽样 sha 比对（V-21 方案 1，可选） |

**实施步骤**

1. `EncryptedFileReader.__init__` 加 `st_size != header.ciphertext_size` 校验。
2. `iter_range` / `_read_slice` 参数边界。
3. 密钥类型改 `bytearray`（`VaultKeys`、reader 的 `_dek`），统一转换点。
4. 引入 reader 注册表 + `_abort`，`serve_file` 补捕获 `ValueError`。
5. `connect_read` / `open_a_db` 健壮性修复。
6. `Origin` + `Content-Type` 校验；Cookie 条件化 `Secure`。
7. `format.py` 上界收紧（先统计生产库分布）。
8. （可选）`serve_file` 抽样 sha 比对。

**可能影响**

- `bytearray` 化会影响所有读取 `.hex()` / 传参处，需全面回归。
- reader 注册表若用强引用，可能延长对象存活；建议 `weakref.WeakSet`。
- 头字段上界收紧可能拒绝历史非标准文件。
- `Origin` 校验影响跨域部署（当前无）。

**验收标准**

- 尾部追加 1 字节 / 截断 1 字节的密文，`EncryptedFileReader` 均抛 `VaultFormatError`。
- `iter_range(0, 100, out_chunk=0)` 抛 `ValueError`，不挂死。
- 未安装 vault 依赖时 `connect_read` 不抛 `AttributeError`。
- 跨站 `Origin` 的 POST 被拒；`Content-Type: text/plain` 的 POST 返回 415。
- 锁定发生时，在途 `serve_file` 最多再输出 256 KiB 且随后断流。
- `vault_runtime` 为 `None` 时 `open_a_db` 传错文件名抛 `ValueError`。

**回滚注意事项**

- 本阶段改动较分散，建议**按子项拆成独立提交**，便于单独回滚。
- 头字段上界收紧（V-23）与长度校验（V-15）是"可能拒绝历史文件"的两项，必须先在测试环境用生产副本验证。
- 密钥类型改造（V-18）风险最低（纯内存语义），但涉及面最广，建议最后做。

---

### 8.7 阶段 6：空闲自动锁定（V-26）

**修复目标**：把"解锁后永久解锁"收敛为"无操作 N 分钟自动上锁"，默认 30 分钟，可配置为 `0` 关闭。这是**新增能力**，不是修补既有缺陷。

**涉及问题**：V-26

**修改模块**

| 模块 | 改动 |
|---|---|
| `vault/runtime.py` | `_last_activity` / `_playing` 状态、`touch` / `begin_play` / `end_play`、`lock_idle`、后台清扫线程 |
| `vault/runtime.py::lock` | 与 V-19 的 `_state_lock` 共用，清扫时先取快照再锁 |
| `media_service.py::_handle_get` / `_handle_post` | 鉴权通过后按库根 `vault.touch(root)`，排除轮询与静态资源 |
| `media_service.py::serve_file` | `begin_play` / `finally: end_play`（传输中不计空闲） |
| `media_service.py`（新增） | `POST /api/vault/keepalive`（播放心跳，需登录） |
| `media_service.py::_vault_brief` / `_vault_status` | 返回 `idle_limit` / `will_lock_in` |
| `auth.py` 或配置读取 | `vault_idle_seconds`（默认 1800）、`vault_pause_grace`（默认同值） |
| `web/viewer.js` | `timeupdate` 节流 keepalive；`pause` / `ended` / `beforeunload` 停止；锁定前 60 s 提示条 |
| `client/mpvctl.py` / `client_app.py` | 复用 `time-pos` / `paused` / `end-file` 信号驱动 keepalive |

**实施步骤**

1. `runtime` 增加状态与 `touch()`；`lock_idle(now)` 遍历已解锁且非加密中的库，超过阈值调 `lock()`。
2. 启动一个 daemon 清扫线程（15–30 s 一轮），异常不外抛；`lock_idle` 跳过 `sealing_roots()`。
3. 在 `_handle_get` / `_handle_post` 中做"活动记账"，白名单排除 `/api/status`、`/api/vault/status`、`/api/auth/session`、静态资源（否则 1.5 s 轮询会让计时永不推进）。
4. `serve_file` 进出 `begin_play` / `end_play`；新增 `/api/vault/keepalive`，并对 keepalive 做"5 分钟未续则视为未播放"的降级，避免播放器崩溃后永久免锁。
5. 前端与客户端接入 keepalive（播放中 25 s 一次；暂停/播完立刻停），并在 `will_lock_in <= 60` 时给提示与"延长"按钮。
6. 锁定前若该库有活跃 `CancelToken`（归档 / 补图 / 视觉 / 缩略图体检），本轮顺延，不打断长任务。
7. 灰度：先以 `vault_idle_seconds=0` 上线（逻辑生效但不锁定），观察日志中"本应锁定"的记录 1–2 天，再打开默认 1800。

**可能影响**

- 长任务（补图、归档打包）若豁免写错会被中断；必须验证 `CancelToken` 判定。
- 前端若误把轮询计入活动，会导致永不锁定（安全上等同没做）。
- 播放暂停即停 keepalive，暂停超过空闲时长会被锁定；如不接受，调大 `vault_pause_grace`。

**验收标准**

- 解锁后不发任何业务请求，仅保持 `/api/status` 轮询：达到 `vault_idle_seconds` 后库被锁定（证明轮询不计活动）。
- 播放中（持续 keepalive）超过 `vault_idle_seconds` 不锁定；暂停后从暂停时刻起计时，满阈值锁定。
- 播放传输过程中调用 `lock_idle` 不锁定该库；传输结束后重新计时。
- 正在加密迁移的库不被自动锁定。
- 有活跃 `CancelToken` 的库在长任务期间不被自动锁定。
- `vault_idle_seconds=0` 时完全不锁定。
- 锁定后网页下一次 `/api/status` 反映 `locked: true`，媒体请求 423，客户端走 `on_locked()`。

**回滚注意事项**

- 把 `vault_idle_seconds` 设为 `0` 即可完全停用（清扫线程空转或直接不启动），无数据兼容问题。
- keepalive 接口可保留（无副作用），前端提示条可独立回滚。

---

### 8.8 阶段 7：修改密码（V-27）

**修复目标**：让用户在不重加密媒体的前提下安全更换保险箱密码（A 档）；旧密码/旧 header 备份已泄漏时保留 B 档（轮换 VMK）作为可选升级路径。这是**新增能力**，不是修补既有缺陷。

**涉及问题**：V-27

**修改模块**

| 模块 | 改动 |
|---|---|
| `vault/vaultstore.py` | 新增 `change_password(old, new)`：旧口令完整验证 → 新口令强度 → 新 salt/nonce 重新封装同一 VMK → 临时文件 + fsync + `os.replace` → 自检 → 更新内存密钥与 `_epoch` |
| `vault/runtime.py` | 新增 `change_password(path, old, new)`（复用 `store(root)`，可选接入每库 KDF 锁） |
| `media_service.py` | 新增 `_vault_change_password()` 与 `POST /api/vault/password`（须在 `_deny` 之后）；校验已解锁（423）、失败计入 V-03 限速 |
| `vault_migrate.py` | 新增 `passwd` 子命令（`getpass` / `--password-stdin`，二次确认新口令） |
| `web/app-media.js` | 侧边栏保险箱区增加"修改密码"入口与弹窗（旧密码 + 新密码 + 确认；成功后提示替换旧 header 备份） |
| `client/api.py` / `client/login.py` / `client_app.py` | 客户端"修改保险箱密码"对话框与 API 方法 |
| `vault/policy.py`（V-01 新增） | 新密码复用 `check_vault_password`；旧密码不校验强度 |
| 文档（`README.md` / 操作手册） | 写明 A 档不重加密媒体、旧 header 备份必须同步替换、B 档适用场景 |

**实施步骤**

1. 在 `vaultstore` 实现 `change_password(old, new)`（A 档），保证失败原状态不变（校验先于替换，`vault.header.tmp` + `fsync` + `os.replace`），替换后自检一次新口令可解封并更新 `_epoch`。
2. 在 `runtime` 增加 `change_password` 入口；复用 V-03 的 KDF 并发控制，避免改密码时并发 KDF 打满内存。
3. HTTP 层新增 `POST /api/vault/password`：放在 `_deny` 之后；校验该库已解锁（否则 423）；旧密码错误返回 401 并计入失败限速；新密码不满足强度返回 400；成功后返回 `{"ok": true}` 与"记得替换旧 header 备份"提示。
4. CLI 新增 `passwd` 子命令：旧/新口令走 `getpass` 或 `--password-stdin`（不进命令行参数/日志），新口令二次确认。
5. 网页与客户端增加入口与弹窗，成功后给出"请替换异地备份的旧 header"提示；客户端修改后若 `_epoch` 失效，按既有 423 / `on_locked()` 路径处理。
6. （可选，B 档）另立任务：轮换 VMK + 重写各 PVLT 文件头 + B 库 `PRAGMA rekey`，走停机/隔离与全量校验流程；本轮只设计不默认实施。

**可能影响**

- A 档无媒体/B 库格式变化；但改密码会递增该库 `_epoch`，在飞 reader 会中止（用户正在播放时需重新请求，与锁定/解锁一致）。
- 用户忘记新密码 = 库永久不可读；必须强口令提示 + 二次确认。
- 旧 `vault.header` 备份未替换时，旧口令 + 旧备份仍可解开该库（A 档边界），需在 UI/CLI/文档明确提示。
- 多端同时改密码时后写者生效；建议成功响应里带提示，并依赖现有 `/api/vault/status` 轮询同步锁定状态。

**验收标准**

- 满足 T-53 ～ T-58（见第 9 章）。
- 旧口令 `unlock` 失败（401）、新口令 `unlock` 成功；前后抽样媒体/缩略图字节不变；B 库可正常打开。
- 失败路径（旧密码错、新密码弱、未登录、未解锁、写盘失败）均不改动现有 `vault.header`。
- 修改后旧 `epoch` 的在飞 reader 下一块抛 `VaultLocked`。
- CLI 与 HTTP 两条入口均不把密码写入命令行参数/日志。

**回滚注意事项**

- 代码回滚简单（纯新增接口与命令，无格式变化）；但**已修改的密码不会回退**，回滚版本后仍需用新密码解锁。
- 若需"回到旧密码"，只能用当前密码再次执行修改密码。
- B 档若实施，需单独立项与回滚演练（全量密文重写不可轻率回滚）。

---

## 9. 验收测试清单

以下用例可直接映射为 `tests/` 下的单测或 e2e。命名约定：`test_vault_sec_<编号>_<场景>`。

**实现与运行状态**：T-01～T-58 全部已实现并纳入发版前清单（`tests/test_vault_sec.py` 单元/集成层 + `tests/test_vault_sec_e2e.py` HTTP/进程层；T-32 为前端静态断言）。运行：

```powershell
python -m unittest tests.test_vault_sec tests.test_vault_sec_e2e -v
python -m unittest discover -s tests -p "test_*.py"
python tests/e2e_vault_service.py
python tools/vault_header_stats.py <根目录> --json   # T-44 发布前统计
```

| 用例 ID | 对应问题 | 测试场景 | 断言要点 | 实现位置 |
|---|---|---|---|---|
| T-01 | V-02 | 未登录访问 `/api/vault/unlock`、`lock`、`seal/start`、`seal/cleanup-links` | 全部返回 401，且**不产生**任何副作用（不创建 `.vault`、不锁定） | `tests/test_vault_sec_e2e.py::VaultAuthE2E` |
| T-02 | V-02 | 未登录 `POST /api/vault/seal/start` 指向未加密库 | 401；库目录下无 `.vault` 生成 | 同上 |
| T-03 | V-04 | 存在 `.vault` 且 `auth.json` 无账号 | `main()` 抛出 `SystemExit`，退出码非 0，含 `--set-user` 提示 | `tests/test_vault_sec_e2e.py::NoAccountGateE2E` |
| T-04 | V-01 | `12345678` / `abcdefgh` / `Password1` 在三个入口创建 Vault | 全部被拒，提示"至少 12 位 / 3 类字符" | `tests/test_vault_sec.py::PasswordPolicySec` |
| T-05 | V-01 | 存量库用旧弱口令 `unlock` | **必须成功**（强度只约束新建） | 同上 |
| T-06 | V-03 | 连续 5 次错误口令 `unlock` | 第 6 次返回 429 + `Retry-After`；换 IP 不受影响 | `tests/test_vault_sec_e2e.py::UnlockThrottleE2E` |
| T-07 | V-03 | 并发 10 路 `unlock`（mock `derive_kek` 计数） | 同时进入 KDF 的线程数 ≤1；其余要么排队要么 503 | `tests/test_vault_sec.py::KdfConcurrencySec` |
| T-08 | V-10 | `ops=0xFFFFFFFF` 的 header | `unlock` 在 100 ms 内抛 `VaultCorrupt`，不分配大内存 | `tests/test_vault_sec.py::Argon2HeaderSec` |
| T-09 | V-10 | `mem_mib=0xFFFFFFFF` 的 header | 同上 | 同上 |
| T-10 | V-10 | `ops=0` / `mem_mib=0` | 抛 `VaultCorrupt` | 同上 |
| T-11 | V-06 | `.vault` 存在，`media.sqlite` 替换为明文 SQLite | `open_b_db` 抛 `VaultCorrupt`；目录下**不新增**任何 sqlite 文件 | `tests/test_vault_sec.py::BDbMandatoryCipherSec` |
| T-12 | V-06 | `.vault` 存在，`media.sqlite` 被删除 | 启动被拒绝；`open_b_db` 抛错 | 同上 |
| T-13 | V-06 | `.vault` 存在，`media.sqlite` 为空文件 | 抛错，不建明文库 | 同上 |
| T-14 | V-06 | 加密库内 `index.sqlite` 明文打开 | 成功（A 库白名单） | 同上 |
| T-15 | V-08 | 锁定状态下 `open_media` 读库内明文文件 | 抛 `VaultLocked` | `tests/test_vault_sec.py::OpenMediaOrderSec` |
| T-16 | V-08 | 解锁后 `open_media` 读库内明文文件 | 抛 `VaultFormatError` | 同上 |
| T-17 | V-08 | 锁定/解锁状态下 `open_media` 读豁免目录文件 | 均成功（白名单） | 同上 |
| T-18 | V-09 | 锁定状态下 `plain_size` / `plain_stat` | 抛 `VaultLocked` | `tests/test_vault_sec.py::PlainStatSec` |
| T-19 | V-09 | 锁定状态下 `GET /media/...`、`GET /thumb/...` | 423；`GET /api/status` 正常但**不泄漏**文件大小 | `tests/test_vault_sec_e2e.py::LockedHttpE2E` |
| T-20 | V-05 | 网页端加密一个测试库至 READY | `.vault/migration/backup/` 下无 `media.sqlite.bak`（或仅 `.bak.enc`） | `tests/test_vault_sec_e2e.py::WebSealE2E` |
| T-21 | V-05 | CLI `run` 与网页 `seal/start` 产出的目录结构 | 目录 diff 为空 | `tests/test_vault_sec.py::MigrationSec` |
| T-22 | V-05 | 迁移中途强杀进程（模拟 `os._exit`）后重启 | `state=FAILED` 或 `MIGRATING`，服务拒绝启动；续跑可完成 | `tests/test_vault_sec_e2e.py::WebSealE2E` |
| T-23 | V-05 | 迁移完成后执行 `rollback` | 成功还原为明文；不依赖明文快照 | `tests/test_vault_sec.py::MigrationSec` |
| T-24 | V-11 | `rollback` 完成后检查 `.vault.rolledback-*` | 内不含明文 `media.sqlite.bak` 与明文 `migration.sqlite` | 同上 |
| T-25 | V-22 | READY 库检查 `migration.sqlite` | 不存在，或为 SQLCipher 库 | 同上 |
| T-26 | V-13 | 打包时 `os._exit` 强杀，重启后检查 | 库内 `.tmp/` 的历史 `tg_*` 被清扫；系统 `%TEMP%` 下无新增 | `tests/test_vault_sec_e2e.py::TempSweepE2E` |
| T-27 | V-13 | `preflight` 遇 `*.plain.tmp` | 报告为问题并拒绝迁移 | `tests/test_vault_sec.py::PreflightTmpSec` |
| T-28 | V-07 | 加密库执行 `--export-ledger` | `archives/` 下无明文 `ledger_*.zip` | `tests/test_vault_sec_e2e.py::WebSealE2E` |
| T-29 | V-07 | `archives/` 下的 `*.bz` | 仍不加密（`looks_like_vault_file` 为假，且工具链可读） | `tests/test_vault_sec.py::ArchiveWhitelistSec` |
| T-30 | V-12 | 加密库 `GET /media/...` 响应头 | 含 `private, no-store`；不含 `public` / `immutable` | `tests/test_vault_sec_e2e.py::CacheHeaderE2E` |
| T-31 | V-12 | 非加密库 `GET /media/...` 响应头 | 不含 `public` | 同上 |
| T-32 | V-12 | lock 后前端检查（浏览器） | `video/img` 的 `src` 被清；URL 含 `locked=1` | `tests/test_vault_sec_e2e.py::CacheHeaderE2E.test_t32`（静态断言） |
| T-33 | V-15 | 密文尾部追加 1 字节 / 截断 1 字节 | 均抛 `VaultFormatError` | `tests/test_vault_sec.py::CryptoIoBoundsSec` |
| T-34 | V-16 | `iter_range(0, 100, out_chunk=0)` | 抛 `ValueError`，10 s 内返回 | 同上 |
| T-35 | V-16 | `iter_range(0, 100, out_chunk=-1)` / `length=-1` | 抛错或按文档语义处理，不挂死 | 同上 |
| T-36 | V-19 | 读取过程中调用 `lock()`（多线程 + 事件同步） | 最多再返回 ≤256 KiB（HTTP 路径）；随后抛 `VaultLocked`；无 500 | `tests/test_vault_sec.py::ReaderAbortSec` |
| T-37 | V-19 | `lock()` 时 `serve_file` 已阻塞在慢 I/O | `lock()` 在 100 ms 内返回（不被 I/O 阻塞） | 同上 |
| T-38 | V-20 | 未安装 vault 依赖时 `connect_read` | 不抛 `AttributeError` | `tests/test_vault_sec.py::MediaStoreGuardsSec` |
| T-39 | V-20 | `open_a_db` 传 `media.sqlite` | 抛 `ValueError` | 同上 |
| T-40 | V-14 | `POST /api/vault/unlock` 带跨站 `Origin` | 403 | `tests/test_vault_sec_e2e.py::OriginContentTypeE2E` |
| T-41 | V-14 | `POST` 带 `Content-Type: text/plain` | 415 | 同上 |
| T-42 | V-17 | 进程内先缓存"明文"，再用 CLI 创建 `.vault` | 下一次 `root_of` 识别为加密库（TTL 内或复核生效） | `tests/test_vault_sec.py::RootCacheTtlSec` |
| T-43 | V-23 | `chunk_size=64 MiB` 的 header | 按新白名单被拒（或按新上限处理） | `tests/test_vault_sec.py::ChunkSizeSec` |
| T-44 | V-01 | 全库 header 参数统计脚本 | 输出分布，确认全部在允许区间内 | `tools/vault_header_stats.py` + `tests/test_vault_sec_e2e.py::HeaderParamStatsE2E` |
| T-45 | V-26 | 解锁后只轮询 `/api/status`（1.5 s / 5 s），不发业务请求 | 计时正常推进，到阈值锁定（轮询不计活动） | `tests/test_vault_sec_e2e.py::IdleHttpE2E` |
| T-46 | V-26 | 播放中持续 keepalive 超过 2× 空闲阈值 | 不锁定；`/api/vault/status` 的 `will_lock_in` 持续为满 | 同上 |
| T-47 | V-26 | 播放中暂停，之后不再发请求 | 从暂停时刻起计时，满阈值锁定；媒体请求转 423 | 同上 |
| T-48 | V-26 | `serve_file` 正在传输时触发 `lock_idle` | 本轮跳过该库；传输 `end_play` 后重新计时 | `tests/test_vault_sec.py::IdleLockUnitSec` |
| T-49 | V-26 | 该库处于 `mark_sealing` 状态 | `lock_idle` 跳过，不打断迁移 | 同上 |
| T-50 | V-26 | 该库有活跃 `CancelToken`（补图/归档） | 本轮顺延，任务结束后才可能锁定 | 同上 |
| T-51 | V-26 | `vault_idle_seconds=0` | 不做任何自动锁定 | 同上 |
| T-52 | V-26 | keepalive 停止 5 分钟后再次到达空闲阈值 | 视为"未播放"，正常锁定（不因历史 keepalive 永久豁免） | 同上 |
| T-53 | V-27 | A 档修改密码：旧 `unlock(old)` / 新 `unlock(new)` | 旧口令失败（WrongPassword/401），新口令成功；媒体与缩略图抽样字节不变，B 库可正常打开 | `tests/test_vault_sec.py::ChangePasswordSec` |
| T-54 | V-27 | 旧口令错误时改密码 | 返回 401，`vault.header` 字节不变（先校验后替换） | 同上 |
| T-55 | V-27 | 新口令不满足强度（如 `12345678`） | 返回 400，`vault.header` 字节不变 | 同上 |
| T-56 | V-27 | 锁定状态调用 `POST /api/vault/password` / 未登录调用 | 分别返回 423 / 401，且不产生任何副作用 | `tests/test_vault_sec_e2e.py::ChangePasswordHttpE2E` |
| T-57 | V-27 | 改密码后旧 `epoch` 的在飞 `EncryptedFileReader` | 下一块抛 `VaultLocked`，不再吐明文 | `tests/test_vault_sec.py::ChangePasswordSec` |
| T-58 | V-27 | CLI `passwd --password-stdin` 完成修改 | 成功；密码不出现在命令行参数/日志 | 同上 |

**回滚演练（§10.4）**：已实现为 `tests/test_vault_sec.py::MigrationSec.test_rollback_drill_full_loop`，覆盖"加密 → 校验 → 回滚 → 校验明文 → 再加密 → 再回滚"完整闭环：每轮 sha256 与 B 库记录一致、`.vault.rolledback-*` 无明文遗留、无 `.plain.tmp`/`.pvlt.tmp` 残留。详见 §10.4 完成记录。

---

## 10. 数据迁移、回滚与兼容性注意事项

### 10.1 升级前必做的一次性检查

```powershell
# 1) 是否存在加密库、是否已建账号（阶段 1 门禁的前置）
python media_service.py --list-users

# 2) 全库 header 的 Argon2 参数分布（阶段 1 上限设定的依据）
python -c "import glob,struct; [print(p, struct.unpack('>II', open(p,'rb').read()[26:34])) for p in glob.glob(r'H:\**\.vault\vault.header', recursive=True)]"

# 3) 全库 header 的 chunk_size 分布（阶段 5 上界收紧的依据）
python -c "import glob,struct; [print(p, struct.unpack('>I', open(p,'rb').read()[12:16])[0]) for p in glob.glob(r'H:\**\media\**\*', recursive=True) if open(p,'rb').read(8)==b'PVLTF001']"

# 4) 明文残留巡检（阶段 3 灰度依据；需先实现 reseal --dry-run）
python vault_migrate.py reseal H:\lib --dry-run

# 5) 库结构巡检（既有能力）
python db_check.py --a
```

### 10.2 各项改动的兼容性矩阵

| 改动 | 影响既有文件格式 | 影响既有库可读性 | 需要一次性迁移 | 回滚难度 |
|---|---|---|---|---|
| V-01 口令强度 | 否 | 否（只约束新建） | 否 | 低 |
| V-02 接口收权 | 否 | 否 | 否 | 低（但须与 V-04 同步） |
| V-03 限速/KDF 锁 | 否 | 否 | 否 | 低 |
| V-04 启动门禁 | 否 | 是（首次启动可能被拒） | 是（需先 `--set-user`） | 低 |
| V-05 去明文快照 | 否 | 否 | 是（旧库需 `--prune`） | 中（影响回滚路径） |
| V-06 B 库强制密文 | 否 | **是**（残缺库拒绝启动） | 是（需恢复或回滚） | 中 |
| V-07 归档白名单 | 否 | 否 | 是（旧 ledger zip 需处理） | **高**（影响恢复路径） |
| V-08/V-09 fail-closed | 否 | **是**（历史明文报错） | 是（需 `reseal`） | 中 |
| V-10 参数上下限 | 否 | 是（越界 header 拒开） | 否（预期无越界） | 低 |
| V-11 回滚归档剥离 | 否 | 否 | 否 | 低 |
| V-12 缓存头 | 否 | 否 | 否 | 低 |
| V-13 临时目录迁移 | 否 | 否 | 否 | 低 |
| V-14 CSRF 增强 | 否 | 否 | 否 | 低 |
| V-15 长度校验 | 否 | 是（长度不符即拒） | 否（现有文件应全部符合） | 低 |
| V-16/V-23 参数边界 | 否 | 是（非标准文件拒开） | 否（需先统计） | 低 |
| V-17 缓存 TTL | 否 | 否 | 否 | 低 |
| V-18 密钥类型 | 否 | 否 | 否 | 低（但涉及面广） |
| V-19 reader 注册表 | 否 | 否 | 否 | 低 |
| V-20 健壮性 | 否 | 否 | 否 | 低 |
| V-26 空闲自动锁定 | 否 | 否 | 否 | 低（`vault_idle_seconds=0` 即停用） |
| V-27 修改密码（A 档） | 否（`vault.header` 布局不变） | 否（仅换口令） | 否 | 低（纯新增接口/命令；但密码改动本身不回退） |
| V-27 修改密码（B 档，可选） | 否（重写文件头 `wrapped_dek` / `header_tag`） | 否（全量重写需校验） | 是（等同一次全量迁移） | 高 |

### 10.3 SQLCipher 迁移方案的验证要求（重要）

V-05 的"消灭明文快照"依赖一个**尚未在本仓库实际验证**的前提：**SQLCipher 连接可以以"明文直通模式"打开一个未加密的 SQLite 库，并对其执行 `sqlcipher_export`**。

现有代码只证明了"能读"（`vault/migrate.py:679` 的 `sc.connect(snapshot)` 不带 key，然后 `sqlite_master` / `COUNT(*)` 查询正常），**没有证明"能 export"**。

上线前必须在目标构建版本上验证：

```powershell
# 记录实际构建版本
python -c "from sqlcipher3 import dbapi2; c=dbapi2.connect(':memory:'); print(c.execute('PRAGMA cipher_version').fetchone()[0]); c.close()"

# 构造最小验证：明文库 → 直通连接 → export 到加密库 → 校验
python - <<'PY'
import sqlite3, os
from sqlcipher3 import dbapi2 as sc

plain = "t_plain.sqlite"; enc = "t_enc.sqlite"
for p in (plain, enc):
    if os.path.exists(p): os.remove(p)
c = sqlite3.connect(plain); c.execute("CREATE TABLE t(a)"); c.execute("INSERT INTO t VALUES(1)"); c.commit(); c.close()

src = sc.connect(plain)                      # 不加 key，明文直通
src.execute(f"ATTACH DATABASE '{enc}' AS e KEY \"x'{'00'*32}'\"")
src.execute("SELECT sqlcipher_export('e')")
src.execute("DETACH DATABASE e")
src.close()

chk = sc.connect(enc); chk.execute(f"PRAGMA key = \"x'{'00'*32}'\"")
print("rows:", chk.execute("SELECT COUNT(*) FROM t").fetchone()[0]); chk.close()
try:
    bad = sqlite3.connect(enc); bad.execute("SELECT COUNT(*) FROM t"); print("FAIL: 明文可读")
except sqlite3.DatabaseError:
    print("OK: 明文不可读")
PY
```

**若验证失败**：V-05 回退到"保留快照但改为加密"方案——即仍用 `plain.backup(snapshot)`，但 `snapshot` 用新派生的 `db_backup_key_hex` 加密，`_restore_db` 侧改为"解密快照再替换"。

### 10.4 回滚演练要求

每个阶段上线前，必须在测试库完成完整闭环：

```
加密 → 校验 → 回滚 → 校验明文 → 再加密 → 再回滚
```

验收点：

- 每一轮的 `sha256` 与 B 库记录完全一致；
- `.vault.rolledback-*` 目录内容符合 V-11 的清理约定；
- 迁移中断（强杀）后续跑能完成，且不产生重复组；
- 无任何 `.plain.tmp` / `.pvlt.tmp` / `tg_*` 残留。

**演练完成记录（2026-12-30，自动化用例）**：`tests/test_vault_sec.py::MigrationSec.test_rollback_drill_full_loop` 已覆盖完整闭环并录得通过：

1. 加密：`Migration.run` → `READY`，媒体为 PVLT 密文、B 库记录 sha256 仍为原明文 sha，无 `.plain.tmp`/`.pvlt.tmp` 残留；
2. 校验：迁移器内部逐组解密回读 + 账本 `migration.sqlite` 非明文 SQLite；
3. 回滚 #1：`Rollback.run` → 媒体还原为明文、sha256 与原数据一致、生成 `.vault.rolledback-*` 且归档内无明文 `media.sqlite.bak`；
4. 再加密：重建 `.vault` 后再次 `Migration.run` → `READY`，B 库 sha 一致；
5. 再回滚 #2：再次还原明文、sha 一致、两轮归档均存在。

迁移中断续跑由 `tests/test_vault_sec_e2e.py::WebSealE2E.test_t22_*` 覆盖（强杀 → 服务拒绝启动 → 续跑至 `READY`）。

---

## 11. Vault 安全能力边界及全盘加密建议

### 11.1 Vault 能保证什么

| 能力 | 状态 |
|---|---|
| 媒体内容静态加密（XChaCha20-Poly1305，每对象独立 DEK） | ✅ 保证 |
| 文件块级完整性与防篡改（AAD 绑定对象/版本/块号/长度） | ✅ 保证 |
| 文件头字段完整性（独立 `header_tag`） | ✅ 保证 |
| B 库静态加密（SQLCipher，密钥由 VMK 派生） | ✅ 保证（修复 V-06 后） |
| 锁定后 HTTP 资源不可读（423） | ✅ 保证 |
| 锁定后不再有可达的密钥引用 | ✅ 保证（但非物理擦除，见 11.2） |
| 空闲自动锁定（默认 30 分钟无操作） | ❌ 当前版本不提供（V-26）；实现后为 ⚠️ 尽力而为（服务端计时，无法感知"关页面"与"暂停"的语义差异） |
| 修改保险箱密码（口令轮换，不重加密媒体） | ❌ 当前版本不提供（V-27）；实现后为 ✅ 保证（A 档）；旧 header 备份泄漏场景需 B 档 |
| 迁移过程"解密回读校验通过才删明文" | ✅ 保证 |
| nonce 不复用 | ✅ 保证（V-24） |

### 11.2 Vault 不能保证什么

| 不能保证 | 原因 | 应对 |
|---|---|---|
| 进程内存中的密钥被物理擦除 | Python `bytes` 不可变、GC 可搬迁对象、解释器可保留副本 | 威胁模型已排除；如需更强保证，需 native 实现 + `mlock` |
| 磁盘历史上从未出现过明文 | `os.replace` 后旧 inode 数据仍在；SSD FTL 未擦除；TRIM 不及时 | **全盘加密** |
| 文件系统快照 / VSS / 备份不含明文 | Vault 无感知 | 部署前关闭或加密快照；**全盘加密** |
| swap / pagefile / hiberfil 不含明文 | 进程内存可能被换出 | 禁用休眠、加密 pagefile（Windows 需 BitLocker） |
| 浏览器缓存被清除 | 已发出的响应由 UA 管理 | `no-store` + 前端清理（尽力而为）+ 无痕窗口 |
| 抵御已取得 root / 可读进程内存的攻击者 | 明确在威胁模型外 | 无 |
| 抵御本地写权限者可替换密文 | AAD 不绑路径（V-21） | manifest（长期项） |

### 11.3 全盘加密是部署前提

**必须写入部署文档的声明**：

> Vault 提供的是**应用层静态加密**。它保证"活跃文件系统的当前状态不含明文"，但**无法保证磁盘历史上从未出现明文**（SSD 磨损均衡、文件系统日志、卷影副本、系统临时目录、交换分区等均超出 Vault 控制范围）。
>
> 因此，**全盘加密是 Vault 的使用前提，而不是可选项**：
>
> - Windows：BitLocker（含 pagefile 加密、关闭休眠或加密 hiberfil）
> - Linux：LUKS（配合 swap 加密）
> - 跨平台：VeraCrypt 容器
>
> 若未启用全盘加密，则"设备丢失"这一最现实的威胁**无法被 Vault 单独覆盖**：攻击者可绕过 Vault，直接从残留块、快照、pagefile 中恢复明文。

### 11.4 分场景安全结论

| 使用场景 | 当前版本 | 修复 P0+P1 后 | 说明 |
|---|---|---|---|
| 单机、单人、设备随身 | ⚠️ 不建议 | ✅ 适合 | 必须启用全盘加密 |
| 家庭共享电脑 | ❌ 不适合 | ⚠️ 有条件适合 | 依赖浏览器缓存治理（V-12）与账号隔离 |
| 局域网多人访问 | ❌ 不适合 | ⚠️ 有条件适合 | 需 HTTPS 反代 + V-14 + V-02 |
| 应对"磁盘被离线取证" | ❌ 不适合 | ✅ 适合（配合全盘加密） | 修复 A-2/A-3 类明文副本后成立 |
| 应对"本地恶意软件/有写权限者" | ❌ 不适合 | ❌ 不适合 | 超出威胁模型（V-21 设计限制） |
| 高价值长期归档 | ❌ 不适合 | ⚠️ 有条件适合 | 需 V-21 manifest + 离线介质多重备份 |

---

## 12. 最终整改完成标准

### 12.1 代码层完成标准

以下全部满足才算"整改完成"：

- [x] **V-01**：`vaultstore.create` / `start_seal_job` / `vault_migrate.cmd_run` 三处都调用 `check_vault_password`；存量库解锁不受影响。
- [x] **V-02**：四个 vault POST 接口全部位于 `_deny` 之后；`tests/test_vault_sec_e2e.py` 的 T-01/T-02 通过。
- [x] **V-03**：`_vault_unlock` 有失败限速（5/300s）与 `VaultBusy` → 503；`runtime.unlock` 有每库锁 + 进程信号量。
- [x] **V-04**：`main()` 对"加密库 + 无账号"抛 `SystemExit`。
- [x] **V-05**：`_convert_db` 不落明文快照（或只落加密快照）；`start_seal_job` 与 `vault_migrate` 共用 `prune_migration_artifacts`。
- [x] **V-06**：`open_db` / `open_b_db` 以"库根有 `.vault` ⇒ 必须 SQLCipher"判定；A 库按文件名放行。
- [x] **V-07**：`EXEMPT_DIR_NAMES` 不含 `archives`；`archives/` 按后缀白名单放行。
- [x] **V-08**：`open_media` / `sha256_plain_file` 先判解锁、再判格式；库内非豁免明文抛 `VaultFormatError`。
- [x] **V-09**：`plain_size` / `plain_stat` 有 `require_not_sealing` + `require_unlocked`。
- [x] **V-10**：`_read_header_file` 与 `derive_kek` 双层参数校验。
- [x] **V-11**：回滚归档前剥离明文备份与明文账本（或保留加密版本）。
- [x] **V-12**：加密库资源 `private, no-store`；非加密库去掉 `public`；前端 lock 清理。
- [x] **V-13**：临时目录移入库内 `.tmp/`；启动清扫；`preflight` 拦截 `*.plain.tmp`。
- [x] **V-14**：状态变更接口校验 `Origin` + `Content-Type`。
- [x] **V-15**：`EncryptedFileReader.__init__` 校验 `ciphertext_size == st_size`。
- [x] **V-16**：`iter_range` 对 `out_chunk <= 0` 抛 `ValueError`。
- [x] **V-17**：`root_of` 缓存有 TTL 或库根复核。
- [x] **V-18**：`VaultKeys` / reader `_dek` 改 `bytearray` 原地清零；注释更正。
- [x] **V-19**：reader 注册表 + `_abort()`；`serve_file` 补捕获；T-36/T-37 通过（`tests/test_vault_sec.py::ReaderAbortSec`）。
- [x] **V-20**：`connect_read` 有 `None` 保护；`open_a_db` 有文件名断言。
- [x] **V-22**：`migration.sqlite` 删除或加密。
- [x] **V-23**：`chunk_size` / `plain_size` 上界收紧（先统计生产库）。
- [x] **V-26**：空闲自动锁定生效，默认 30 分钟；轮询/静态资源不计活动；播放中及传输中不锁；暂停后从暂停时刻计时；`vault_idle_seconds=0` 可完全停用；T-45～T-52 通过（`tests/test_vault_sec_e2e.py::IdleHttpE2E` + `tests/test_vault_sec.py::IdleLockUnitSec`）。
- [x] **V-27**：`vaultstore/runtime` 提供 `change_password`（A 档，只重写 `vault.header`，VMK 与 `vault_uuid` 不变）；HTTP `POST /api/vault/password`（`_deny` 之后，需解锁，失败计入 V-03 限速）与 CLI `passwd` 可用；网页与客户端有入口；新口令复用 `check_vault_password`、旧口令不校验强度；成功后提示替换旧 header 备份；T-53～T-58 通过（`tests/test_vault_sec.py::ChangePasswordSec` + `tests/test_vault_sec_e2e.py::ChangePasswordHttpE2E`）。

### 12.2 测试层完成标准

- [x] 第 9 章 T-01 ～ T-58 全部实现并通过（`tests/test_vault_sec.py` 40 条 + `tests/test_vault_sec_e2e.py` 19 条，全绿）。
- [x] 新增用例纳入 CI（或至少纳入发版前手工清单）。发版前执行：`python -m unittest tests.test_vault_sec tests.test_vault_sec_e2e`、`python -m unittest discover -s tests -p "test_*.py"`、`python tests/e2e_vault_service.py`、`python tools/vault_header_stats.py <根目录>`。
- [x] 每个阶段的"回滚演练"（10.4）至少完成一轮（`tests/test_vault_sec.py::MigrationSec.test_rollback_drill_full_loop`）。

### 12.3 文档层完成标准

- [x] README / 部署文档写明：**全盘加密是使用前提**。
- [x] 启动输出列出"需登录解锁的库"与"未建账号"提示。
- [x] UI 明确提示"账本包为明文，请自行加密后上传"（或改为库外导出）。
- [x] 写明"锁定不回收浏览器缓存"。
- [x] 写明"Vault 不保证历史明文物理擦除"。

### 12.4 发布门禁

在以下条件全部满足前**不得对外宣称"Vault 可用于敏感数据"**：

1. P0 全部完成（V-01 ～ V-06）；
2. P1 全部完成（V-07 ～ V-11）；
3. V-05 的 SQLCipher 直通导出方案在目标构建上验证通过（10.3），否则采用加密快照回退方案；
4. 至少完成一次完整的"加密 → 回滚 → 再加密"闭环演练；
5. 全盘加密已写入部署前提。

### 12.5 遗留风险声明（整改后仍然存在，需用户知情）

| 遗留项 | 等级 | 说明 |
|---|---|---|
| 口令弱则离线可猜 | 用户责任 | Argon2 参数合格，但口令强度最终由用户决定；无 keyfile 时 header 即 oracle |
| 浏览器缓存残留 | 低 | `no-store` 大幅缓解，但已落盘内容无法回收 |
| 本地写权限者可替换密文 | 低（模型外） | AAD 不绑路径（V-21）；需 manifest 才能闭环 |
| 进程内存可被读取 | 低（模型外） | Python 无法物理擦除 |
| 历史明文物理残留 | 中 | 必须依赖全盘加密 |
| 无口令轮换能力（未实现 V-27 时） | 中 | 当前无 `rekey`；换口令需"回滚 + 重新加密"；实现 V-27 A 档后改为"只重写 header、不重加密媒体" |
| 修改密码后旧 `vault.header` 备份仍可用旧口令解开（V-27 A 档边界） | 中 | A 档 VMK 不变，旧 header 备份配旧密码仍可解开；换密码后须同步替换全部异地备份；旧口令已泄漏且存在旧备份时需 B 档（轮换 VMK） |
| 备份介质若为明文 | 用户责任 | `ledger_*.zip` / 旧 `.bak` 若被复制到外部明文位置 |
| 无空闲自动锁定（未实现 V-26 时） | 中 | 解锁后离开工位，明文可被任何能访问该浏览器/客户端/局域网入口的人读取，直到手动锁定 |
| 自动锁定无法感知"关闭页面" | 低 | 服务端只能靠空闲计时；关标签页后到阈值前仍为解锁态 |

---

## 附录 A：问题编号与两轮审计来源对照

| 编号 | 第一轮名称 | 第二轮变化 |
|---|---|---|
| V-01 | —（仅提及"参数合格"） | **新增并升级为 P0**：header 即离线 oracle + 口令无强度策略（N1/N2） |
| V-02 | A-1 | 结论维持；新增"修复会引入 V-04 锁死"的依赖分析 |
| V-03 | A-1 的子项 | 独立成项（P0），补 KDF 并发控制设计 |
| V-04 | — | **新增**（修 V-02 引入的前置条件） |
| V-05 | A-2 | 维持；新增"SQLCipher 明文直通可消灭快照"的证据与【待验证】标注 |
| V-06 | B-2 | 从 P1 升为 **P0**（降级路径可被还原/备份意外触发） |
| V-07 | A-3（原 P1） | 维持 P1；补充"恢复路径断裂"的兼容风险 |
| V-08 | B-1 | 维持 P1；补充"先解锁后格式"的修复顺序 |
| V-09 | — | **新增**（N4）：`plain_size` / `plain_stat` 元数据旁路 |
| V-10 | B-3 | 维持 P1 |
| V-11 | — | **新增**（N5）：回滚归档保留明文产物 |
| V-12 | B-5 | 维持 P2；补全分场景方案 |
| V-13 | D-4 | 升为 P2 并补充 `%TEMP%` 证据（N9） |
| V-14 | — | **新增**（N10） |
| V-15 | D-2 | 升为 P2 |
| V-16 | D-3 | 升为 P2（挂死可用性） |
| V-17 | B-4 | 维持 P2 |
| V-18 | C-1 | 维持 P3，明确"非漏洞、可改进" |
| V-19 | C-2 | 维持 P3；**上界从 1 MiB 修正为 256 KiB** |
| V-20 | — | **新增**（N7/N8） |
| V-21 | C-3 | 维持 P3（设计限制） |
| V-22 | D-5 | 维持 P3 |
| V-23 | B-6 | 维持 P3 |
| V-24 | C-4 | 记录项（无问题） |
| V-25 | — | **新增**：系统层历史残留边界 |
| V-26 | — | **新增**（非审计发现）：空闲自动锁定能力缺失，属功能补齐 |
| V-27 | — | **新增**（非审计发现）：修改密码 / 口令轮换能力缺失，属功能补齐；解锁能力已存在，见第 3 章说明 |

## 附录 B：证据等级分布

| 等级 | 编号 |
|---|---|
| 已确认 | V-01、V-02、V-03、V-04、V-05、V-06、V-07、V-08、V-09、V-10、V-11、V-12、V-14、V-15、V-16、V-18、V-19、V-20、V-21、V-22、V-23、V-24、V-25 |
| 代码推断 | V-13（异常退出残留未实际构造）、V-17（依赖运维在服务运行期用 CLI 加密） |
| 待验证 | V-05 的 SQLCipher 明文直通导出（10.3）；V-01 的 GPU 猜测速率 |
| 设计项 | V-26（能力缺失，非既有缺陷）、V-27（修改密码能力缺失，非既有缺陷） |

## 附录 C：常用排查命令

```powershell
# 库结构巡检（既有）
python db_check.py --a
python db_check.py --b --fix

# 迁移状态
python vault_migrate.py status H:\lib

# 校验已加密库的完整性
python vault_migrate.py verify H:\lib

# 回滚（还原为明文）
python vault_migrate.py rollback H:\lib

# 清理迁移遗留（既有，仅 CLI）
python vault_migrate.py run H:\lib --prune

# 明文残留巡检（阶段 3 新增）
python vault_migrate.py reseal H:\lib --dry-run

# 就地加密残留明文（阶段 3 新增）
python vault_migrate.py reseal H:\lib

# 登录账号管理
python media_service.py --set-user
python media_service.py --list-users

# 修改保险箱密码（阶段 7 新增；A 档只重写 vault.header，不重加密媒体）
python vault_migrate.py passwd H:\lib
```