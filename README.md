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

**不负责**：Telegram 登录、下载、判重、限流、撤回捕获——全部在下载端。

## 启动

```bat
start_media.bat            :: 默认 0.0.0.0:8766
start_media.bat 127.0.0.1 8766
```

- 浏览页：<http://127.0.0.1:8766/viewer.html>
- 归档页：<http://127.0.0.1:8766/archive.html>
- 交互式设置归档密码：`python media_service.py --set-archive-password`
- 可用环境变量 `TG_PYTHON` 指定解释器。

## 目录

| 路径 | 说明 |
| --- | --- |
| `media_service.py` | HTTP 服务与全部 B 侧业务入口 |
| `media_store.py` | B 业务库读写（索引、标签、集合、统计） |
| `contracts_media.py` | 拆仓冻结规则（与下载端 `contracts_dl.py` 逐字一致） |
| `archive.py` | 冷归档/还原（打包、上传、缩略图门禁） |
| `thumbs.py` | 缩略图兜底：L2 抽帧、记账、`ensure_thumbs` 门禁 |
| `import_media.py` / `sync_to_media.py` / `visual_dedup.py` / `migrate_library.py` | 导入、外部同步、视觉判重、旧库迁移 |
| `web/` | 浏览/归档前端（`app.css`、`app-common.js` 为两端共用资产，**以本仓为准**） |
| `tests/` | 单测、契约黄金样本、冷归档端到端脚本 |

## 数据契约（与下载端共享）

- **A 库** `library/index.sqlite`：下载流水，仅身份/元数据列，由下载端写入；媒体端只读。
- **B 库** `library/media.sqlite`：业务全量（tags/state/archive_id/thumb_state…），媒体端独占写入。
- 共享媒体目录与 `.thumbs/`：两端都读写；缩略图文件名规则由契约统一。
- `contracts_media.py` 必须与 `../downloader/contracts_dl.py` **逐字一致**；规则漂移由
  `tests/fixtures/contract_golden.json` 黄金样本兜底，改动需双端同步。

## 测试

```bat
python -m unittest discover -s tests -q
python tests\e2e_cold_archive.py     :: 冷归档/还原端到端演练（自带临时库）
```

本机没有 ffmpeg 时，`ThumbFallbackTest` 中 2~3 个抽帧用例会以 `no_ffmpeg` 失败；装了
`pip install -r requirements-thumbs.txt`（自带 ffmpeg）后全绿。
