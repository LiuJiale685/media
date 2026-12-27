# 数据库连接点归属基线（M0）

由 `python tools/audit_db_connection.py` 现场生成，不要手改。
里程碑 M0 的出口判据是「每一处连接都标注归属库」，
本表即该判据的落地物：`sqlite3.connect` 只允许出现在 B 库链路，
其余一律经 `media_store.open_b_db` 或 `vault.runtime.open_db`。

## 统计

- `sqlite3.connect`：18 处
- `_connect(`：13 处
- `connect_db(`：2 处
- `open_b_db(`：3 处
- `runtime.open_db(`：2 处
- `row_factory`：13 处

## 归属概览

- A 库 / 迁移状态库（CLI 查询，明文）：2 处
- A 库（只读，明文）：1 处
- A/B 库（排障）：2 处
- B 库：11 处
- B 库 / 会话：14 处
- B 库（SQLCipher 工厂）：3 处
- B 库（只读）：1 处
- B 库（按文件头分流：明文走 sqlite3）：4 处
- B 库（源+目标）：1 处
- B 库（迁移器）：8 处
- 契约（冻结，不改）：4 处

## 明细

| 文件 | 行 | 类型 | 归属 | 代码 |
| --- | --- | --- | --- | --- |
| `archive.py` | 1093 | `sqlite3.connect` | B 库 | `src = sqlite3.connect(str(a_path))` |
| `contracts_media.py` | 127 | `connect_db(` | 契约（冻结，不改） | `def connect_db(db_path: Path) -> sqlite3.Connection:` |
| `contracts_media.py` | 128 | `row_factory` | 契约（冻结，不改） | `"""只读/通用连接（row_factory=Row，5 秒忙等）。两端浏览查询统一走这里。"""` |
| `contracts_media.py` | 129 | `sqlite3.connect` | 契约（冻结，不改） | `conn = sqlite3.connect(db_path, timeout=5)` |
| `contracts_media.py` | 130 | `row_factory` | 契约（冻结，不改） | `conn.row_factory = sqlite3.Row` |
| `db_check.py` | 89 | `sqlite3.connect` | A/B 库（排障） | `conn = sqlite3.connect(db_path)` |
| `db_check.py` | 160 | `sqlite3.connect` | A/B 库（排障） | `conn = sqlite3.connect(db_path)` |
| `export_media.py` | 49 | `row_factory` | B 库（只读） | `conn.row_factory = sqlite3.Row` |
| `media_service.py` | 85 | `row_factory` | B 库 / 会话 | `conn.row_factory = sqlite3.Row` |
| `media_service.py` | 269 | `_connect(` | B 库 / 会话 | `conn = _connect(db_path)` |
| `media_service.py` | 384 | `_connect(` | B 库 / 会话 | `conn = _connect(db_path)` |
| `media_service.py` | 473 | `_connect(` | B 库 / 会话 | `conn = _connect(db_path)` |
| `media_service.py` | 500 | `_connect(` | B 库 / 会话 | `conn = _connect(db_path)` |
| `media_service.py` | 539 | `_connect(` | B 库 / 会话 | `conn = _connect(db_path)` |
| `media_service.py` | 599 | `_connect(` | B 库 / 会话 | `conn = _connect(db_path)` |
| `media_service.py` | 980 | `_connect(` | B 库 / 会话 | `conn = _connect(db_path)` |
| `media_service.py` | 1052 | `_connect(` | B 库 / 会话 | `conn = _connect(db_path)` |
| `media_service.py` | 1188 | `_connect(` | B 库 / 会话 | `conn = _connect(db_path)` |
| `media_service.py` | 1213 | `_connect(` | B 库 / 会话 | `conn = _connect(db_path)` |
| `media_service.py` | 2573 | `_connect(` | B 库 / 会话 | `conn = _connect(db_path)` |
| `media_service.py` | 2921 | `_connect(` | B 库 / 会话 | `conn = _connect(db_path)` |
| `media_service.py` | 3080 | `_connect(` | B 库 / 会话 | `conn = _connect(db_path)` |
| `media_store.py` | 1029 | `sqlite3.connect` | B 库 | `conn = sqlite3.connect(path, timeout=10)` |
| `media_store.py` | 1054 | `open_b_db(` | B 库 | `return open_b_db(path)` |
| `media_store.py` | 1057 | `open_b_db(` | B 库 | `def open_b_db(path: Path) -> sqlite3.Connection:` |
| `media_store.py` | 1067 | `runtime.open_db(` | B 库 | `conn = vault_runtime.open_db(path, timeout=10)` |
| `media_store.py` | 1074 | `sqlite3.connect` | B 库 | `conn = sqlite3.connect(path, timeout=10)` |
| `media_store.py` | 1105 | `runtime.open_db(` | B 库 | `return vault_runtime.open_db(db_path, timeout=5)` |
| `media_store.py` | 1106 | `connect_db(` | B 库 | `return connect_db(db_path)` |
| `migrate_library.py` | 389 | `sqlite3.connect` | B 库 | `sconn = sqlite3.connect(f"file:{src / 'index.sqlite'}?mode=ro", uri=True)` |
| `migrate_library.py` | 392 | `open_b_db(` | B 库 | `b_conn = open_b_db(dst / "media.sqlite")  # 不存在则按 B schema 创建` |
| `sync_to_media.py` | 374 | `sqlite3.connect` | A 库（只读，明文） | `a_conn = sqlite3.connect(f"file:{a_path.as_posix()}?mode=ro", uri=True, timeout=10)` |
| `transfer_media.py` | 48 | `row_factory` | B 库（源+目标） | `conn.row_factory = sqlite3.Row` |
| `vault/database.py` | 80 | `row_factory` | B 库（SQLCipher 工厂） | `conn.row_factory = _sc.Row` |
| `vault/database.py` | 90 | `row_factory` | B 库（SQLCipher 工厂） | `conn.row_factory = _sc.Row` |
| `vault/database.py` | 93 | `row_factory` | B 库（SQLCipher 工厂） | `conn.row_factory = sqlite3.Row` |
| `vault/migrate.py` | 74 | `sqlite3.connect` | B 库（迁移器） | `conn = sqlite3.connect(str(db_path))` |
| `vault/migrate.py` | 186 | `sqlite3.connect` | B 库（迁移器） | `conn = sqlite3.connect(str(self.mig_db))` |
| `vault/migrate.py` | 438 | `sqlite3.connect` | B 库（迁移器） | `plain = sqlite3.connect(str(db_path))` |
| `vault/migrate.py` | 443 | `sqlite3.connect` | B 库（迁移器） | `dst = sqlite3.connect(str(snapshot))` |
| `vault/migrate.py` | 451 | `sqlite3.connect` | B 库（迁移器） | `base = sqlite3.connect(str(snapshot))` |
| `vault/migrate.py` | 496 | `sqlite3.connect` | B 库（迁移器） | `bad = sqlite3.connect(str(enc_tmp))` |
| `vault/migrate.py` | 523 | `row_factory` | B 库（迁移器） | `c.row_factory = sc.Row` |
| `vault/migrate.py` | 564 | `sqlite3.connect` | B 库（迁移器） | `conn = sqlite3.connect(str(mig))` |
| `vault/runtime.py` | 260 | `sqlite3.connect` | B 库（按文件头分流：明文走 sqlite3） | `conn = sqlite3.connect(str(db_path), timeout=timeout)` |
| `vault/runtime.py` | 262 | `row_factory` | B 库（按文件头分流：明文走 sqlite3） | `conn.row_factory = sqlite3.Row` |
| `vault/runtime.py` | 271 | `row_factory` | B 库（按文件头分流：明文走 sqlite3） | `row_factory=row_factory)` |
| `vault/runtime.py` | 274 | `row_factory` | B 库（按文件头分流：明文走 sqlite3） | `ensure_row_factory = database.ensure_row_factory` |
| `vault_migrate.py` | 123 | `sqlite3.connect` | A 库 / 迁移状态库（CLI 查询，明文） | `conn = sqlite3.connect(str(mig.mig_db))` |
| `vault_migrate.py` | 144 | `sqlite3.connect` | A 库 / 迁移状态库（CLI 查询，明文） | `conn = sqlite3.connect(str(mig))` |
| `visual_dedup.py` | 45 | `row_factory` | B 库 | `conn.row_factory = sqlite3.Row` |
