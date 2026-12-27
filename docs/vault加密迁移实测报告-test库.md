# PrivateVault 加密迁移实测报告（test 库，2026-12-27）

> 对象：`H:\Sky Mirror\test`（10 文件 / 17.7 MB / 10 缩略图 / B 库 282 KB）。
> 依据：[媒体库加密保险箱方案](plans/媒体库加密保险箱方案.md)。**实测结论：方案全链路可行，test 库已按计划加密，不回退。**

## 1. 实施范围（本次落地的代码）

| 模块 | 内容 | 对应方案 |
| --- | --- | --- |
| `vault/crypto.py` | XChaCha20-Poly1305-IETF / Argon2id(256MiB,3轮) / HKDF-SHA256 | §1.1–1.2 |
| `vault/format.py` | PVLT-FILE-V1 格式（**头定为 120B**：104B 字段区 + 16B header_tag） | §3.1 |
| `vault/vaultstore.py` | `.vault/vault.header`（122B）+ 密钥层次 KEK→VMK→Wrap/Header/DbKey + lock/unlock | §0 冻结项 |
| `vault/encrypted_io.py` | 流式加密（stat 预定 plain_size）、随机读解密、read/seek/tell 文件对象接口 | §5.1 |
| `vault/migrate.py` | 硬链接整组事务 + 断点恢复 + 库外链接检测 + 空间门禁 + SQLCipher B 库转换 + 全量校验 | §4.3 / §2.2 / §2.3 |
| `vault_migrate.py` | CLI：preflight / run / verify / status / rollback-report（密码仅 getpass/stdin） | §6 Runbook |
| ~~`vault_serve.py`~~ | 127.0.0.1 试用服务（M3-lite）——**已删除**：正式服务 `media_service` 已完整覆盖 §5.6 接口面 | §5.6 |
| `tests/test_vault_crypto.py` | 11 个用例：篡改/截断/换块/改头/错密码/跨库 + 迁移/恢复/库外链接中止 | §7 |

## 2. 验收结果（对照方案 §7）

| 验收项 | 目标 | 实测 |
| --- | --- | --- |
| 篡改任一分块/换块/改头/截断 | 认证失败，不返回部分数据 | ✅ 单测覆盖全部通过 |
| 错密码 / 跨库密钥 | 解锁失败 | ✅ WrongPassword / CryptoFailure |
| 迁移后 files 10 行全量解密比对 sha256 | 全通过 | ✅ run 内置 + 独立 verify 二次通过 |
| 硬链接组（nlink=1 单例组×10） | st_ino 一致 | ✅（多路径组在单测验证：nlink=3 保持） |
| Range 请求 | 206 + 正确 Content-Range | ✅ `bytes 1000-2000/16402119` |
| 完整下载解密 | sha 与迁移前明文一致 | ✅ 16,402,119 B 一致 |
| 锁定后媒体/缩略图 | 423 | ✅ |
| B 库 SQLCipher | 普通 sqlite3 打不开 | ✅ `file is not a database` |
| 磁盘密文抽查 | 全部 PVLTF001 | ✅ 20/20 |
| 密文膨胀 | ~0.008% | ✅ 17,725,550 → 17,727,150 B（+0.009%） |
| 迁移耗时 | — | ✅ 1.8 s（含 Argon2 0.26 s） |

## 3. 实测中发现并修复的实现缺陷（评审之外的增量发现）

1. **头字段必须绑进 header_tag 的 AAD**：初版 tag 只绑 vault_uuid，改 plain_size 不会被头校验发现（块 AAD 兜底仍会拦，但违背「改头即失败」验收项）。已修复：104B 字段区全量进 AAD。
2. **AAD 绑 plain_size 的流式加密矛盾**：分块 AAD 含 plain_size，必须在加密前定死（stat 预取 + 读完校验一致性），不能边写边累计。
3. **SQLCipher 对明文库不能先 PRAGMA key**：会直接 `file is not a database`。正确顺序：明文库无 key 直连 → ATTACH 加密新库带 KEY → `sqlcipher_export`。
4. **resume 时 preflight 会产生幽灵组**（半完成事务使组内路径分裂成两个 inode）：以 migration.sqlite 已记录 paths 为准过滤新组。
5. **ThreadingHTTPServer + SQLCipher 线程亲和**：连接须 `check_same_thread=False` + 查询持锁串行。
6. **已解锁状态下错密码短路通过**：重解锁前必须先锁定再验证。

## 4. 遗留与注意事项

- **旧 media_service（8766）不识别加密库**：test 库（active_library）在旧服务中浏览会报数据库错误——预期内，属 M3 集成范围；其余 6 库不受影响（已确认 viewer.html 200）。
- 缩略图抽帧链路（PyAV）未实施——本次迁移不需要（缩略图已存在，只做加密搬移）。
- `messages.jsonl`（导入元数据，5 KB）在方案范围外，未加密。
- 观察期后可人工删除 `H:\Sky Mirror\test\.vault\migration\`（含 B 库明文备份）；在此之前**备份是明文的**，注意物理访问控制。
- 解锁密码由用户持有（随机生成、已当面交付，不落盘不进 git）。密码丢失 = 库内数据不可恢复。
- 工作区残留 `.tmp-drill/`（沙盘演练副本，54 个文件，删除需用户在会话中确认）。

## 5. 复现命令

```bat
python vault_migrate.py preflight "H:\Sky Mirror\test"
python vault_migrate.py run "H:\Sky Mirror\test"          :: 密码终端无回显输入
python vault_migrate.py verify "H:\Sky Mirror\test"
python media_service.py --library "H:\Sky Mirror\test"    :: 正式服务（解锁走网页）
```
