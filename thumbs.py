"""缩略图兜底：本地抽帧（L2）+ 归档前门禁（方案见 docs/plans/缩略图兜底方案.md）。

分工：
  - L1 Telegram 原生缩略图 —— 由下载端负责（异步、需要引擎），本模块不碰；
  - L2 本地抽帧 —— 本模块，静态图片用 Pillow、视频/动图用 ffmpeg，从还在本地的原文件里取一帧；
  - 门禁 ensure_thumbs —— 归档/还原前调用：先试 L1（由调用方注入回调），再试 L2，
    仍失败则按策略处理（默认 warn：照常归档，只记账）；
  - 全库补图 repair_missing_thumbs —— 归档页手动触发，把磁盘上缺图的图片/视频重抽一遍。

为什么抽帧必须赶在归档前：冷归档会删掉本地原文件，删掉之后再想要图就只能从网盘
下回整个加密包。归档前是最后一次廉价机会（每个视频 < 1 秒）。

本模块只依赖 contracts_media（命名）与标准库，避免循环导入。
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import time
from pathlib import Path

from contracts_media import THUMBS_DIR_NAME, THUMB_SUFFIX, thumb_file

try:  # 保险箱（方案 §5.3）：加密库的源文件必须先解密成内存流再解码
    from vault import runtime as vault_runtime
except Exception:  # pragma: no cover - 缺依赖时纯明文库照常工作
    vault_runtime = None


# --------------------------------------------------------------------------- #
# 源文件读取：加密库 → 内存/解密流（不落明文盘）
# --------------------------------------------------------------------------- #
def _is_sealed(src: Path) -> bool:
    return vault_runtime is not None and vault_runtime.is_vault_file(src)


def _read_source_bytes(src: Path) -> bytes | None:
    """整块读取源内容：加密文件解密到内存，明文文件直接读。失败返回 None。"""
    if not _is_sealed(src):
        try:
            return Path(src).read_bytes()
        except OSError:
            return None
    try:
        return vault_runtime.read_bytes(src)
    except Exception:
        return None


def _open_source_stream(src: Path):
    """可 seek 的读取流（PyAV 用）；加密文件返回解密流，明文文件返回文件对象。"""
    if not _is_sealed(src):
        return open(src, "rb")
    return vault_runtime.open_media(src)


def _seal_dest(dest: Path) -> None:
    """缩略图落盘收口：dest 在加密库内则加密（方案 §5.3，不留明文 tmp）。"""
    if vault_runtime is None:
        return
    vault_runtime.encrypt_if_vaulted(dest)


def _av_open(src: Path):
    """PyAV 打开（加密源走解密流）。av 缺失返回 (None, None)。

    打开失败时立刻关掉刚建的文件流，避免 verify/批量抽帧时叠句柄。
    """
    try:
        import av
    except Exception:
        return None, None
    stream = None
    try:
        stream = _open_source_stream(src)
        return av.open(stream, mode="r"), stream
    except Exception:
        _close_quietly(stream)
        return None, None


def _close_quietly(obj) -> None:
    try:
        obj.close()
    except Exception:
        pass


def sweep_thumb_tmp(thumb_dir: Path) -> list[str]:
    """V-13：清扫缩略图目录里异常退出遗留的 *.tmp（抽帧被强杀、断电后的明文半成品）。"""
    removed: list[str] = []
    d = Path(thumb_dir)
    if not d.is_dir():
        return removed
    for p in d.glob("*.tmp"):
        try:
            if p.is_file():
                p.unlink(missing_ok=True)
                removed.append(str(p))
        except OSError:
            pass
    return removed


def _av_extract(src: Path, dest: Path, seek: float,
                seal: bool = True) -> tuple[bool, str]:
    """PyAV 抽帧 → JPEG（方案 §2.1：让 ffmpeg 子进程彻底退场）。

    seal=False 用于候选取帧点写到临时文件（还没决定要不要落盘）。
    """
    container, stream = _av_open(src)
    if container is None:
        return False, "no_pyav"
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        try:
            from PIL import Image
        except Exception:
            return False, "no_pillow"
        vstream = container.streams.video[0]
        if seek > 0:
            try:
                container.seek(int(seek / (vstream.time_base or 1)), stream=vstream)
            except Exception:
                pass  # 不支持 seek 就取首帧
        frame = next(container.decode(vstream), None)
        if frame is None:
            return False, "decode_failed"
        im = frame.to_image()
        im.thumbnail((THUMB_MAX_EDGE, THUMB_MAX_EDGE))
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        im.save(tmp, "JPEG", quality=THUMB_JPEG_QUALITY)
    except Exception:
        _unlink_quietly(tmp)
        return False, "decode_failed"
    finally:
        try:
            container.close()
        except Exception:
            pass
        try:
            stream.close()
        except Exception:
            pass
    if not _looks_like_image(tmp):
        _unlink_quietly(tmp)
        return False, "decode_failed"
    os.replace(tmp, dest)
    if seal:
        _seal_dest(dest)
    return True, ""


def _av_probe(src: Path) -> tuple[float | None, int | None, int | None]:
    """PyAV 探测时长/宽高（替代 ffmpeg -i 解析 stderr）。"""
    container, stream = _av_open(src)
    if container is None:
        return None, None, None
    try:
        v = container.streams.video[0]
        duration = None
        try:
            if v.duration is not None and v.time_base is not None:
                duration = float(v.duration * v.time_base)
        except Exception:
            duration = None
        if duration is None:
            try:
                duration = float(container.duration / 1_000_000)
            except Exception:
                duration = None
        return duration, v.codec_context.width, v.codec_context.height
    except Exception:
        return None, None, None
    finally:
        try:
            container.close()
        except Exception:
            pass
        try:
            stream.close()
        except Exception:
            pass


def _av_luma(src: Path) -> tuple[float, float] | None:
    """PyAV 取 32×32 灰度 → (mean, std)，替代 ffmpeg rawvideo 管道。"""
    container, stream = _av_open(src)
    if container is None:
        return None
    try:
        vstream = container.streams.video[0]
        frame = next(container.decode(vstream), None)
        if frame is None:
            return None
        small = frame.reformat(width=LUMA_EDGE, height=LUMA_EDGE, format="gray")
        pixels = bytes(small.planes[0])
        n = LUMA_EDGE * LUMA_EDGE
        if len(pixels) < n:
            return None
        pixels = pixels[:n]
        mean = sum(pixels) / n
        var = sum((p - mean) ** 2 for p in pixels) / n
        return mean, var ** 0.5
    except Exception:
        return None
    finally:
        try:
            container.close()
        except Exception:
            pass
        try:
            stream.close()
        except Exception:
            pass

# files.thumb_state
THUMB_OK = "ok"            # 有图（磁盘上确实有文件）
THUMB_MISSING = "missing"  # 还没试过补/上次没补上，值得再试
THUMB_FAILED = "failed"    # 确认补不上（消息已删 / 无法解码 / 无 ffmpeg）

# files.thumb_source
SRC_TELEGRAM = "telegram"
SRC_LOCAL = "local"

# archive_no_thumb_policy
POLICY_WARN = "warn"    # 默认：照常归档，账本记账 + 摘要提示（用户确认接受无图）
POLICY_BLOCK = "block"  # 严格：无图条目剔除出本次归档，留在本地下次再试

CONFIG_FFMPEG_KEY = "ffmpeg_path"
ENV_FFMPEG_KEY = "FFMPEG_EXE"
THUMB_MAX_EDGE = 320          # 与 L1 的 320 目标一致
EXTRACT_TIMEOUT = 60.0        # 单个视频抽帧上限；损坏文件不能卡住归档
# 可以从原文件抽帧的类型；audio/voice/text 本就不是"看"的内容。
# document 只有 PDF 能出图（见 can_extract），其余文档仍按不可抽帧处理。
EXTRACT_KINDS = ("photo", "video", "animation", "sticker")
# 补缺失缩略图（repair_missing_thumbs）覆盖图片、视频与 PDF 文档
REPAIR_KINDS = ("photo", "video", "document")

# 静态图片后缀：这些一律走 Pillow（进程内解码，比起 ffmpeg 快一个量级，
# 且 draft() 能吃掉超过 ffmpeg MJPEG 尺寸上限的超大 JPEG）。
# GIF/WebP 可能是动图（Pillow 只拿到首帧，常是占位帧），HEIC/AVIF 需要额外插件，
# 三者都留在 ffmpeg 分支。
STATIC_IMAGE_SUFFIXES = frozenset({
    ".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".bmp", ".tif", ".tiff",
})
# PDF 走"首页渲染"而不是 ffmpeg：ffmpeg 解不了 PDF，靠 pypdfium2 / PyMuPDF（可选依赖）。
PDF_SUFFIXES = frozenset({".pdf"})
THUMB_JPEG_QUALITY = 80
# Pillow 默认把超过 ~1.79 亿像素的图当成解压炸弹直接报错，而相册里 2.7 亿像素
# 的扫描件/全景照是真实存在的（DSCF-094.jpg 就是）。库内文件是本地可信来源，
# 放宽到 5 亿；draft() 会先降采样再解码，内存不会真的按全尺寸分配。
PILLOW_MAX_PIXELS = 500_000_000

# 纯色缩略图体检（方案 docs/plans/缩略图体检方案.md §2）：阈值写死，不进 config。
# 判据只看 32x32 灰度的标准差：低于 SOLID_STD_MAX 即视为「趋近纯色」（黑/白/单色/灰屏/绿幕），
# mean 只做「暗系 / 亮系」分类标签，不参与判定。
SOLID_STD_MAX = 8                               # 灰度标准差上限：低于此值视为趋近纯色
SOLID_CLASSIFY_MEAN = 128                       # mean 低于此值归「暗系」，否则「亮系」（仅标签）
DARK_MEAN_MAX = 12                              # 保留常量：仅供旧调用与文案，不参与判定
DARK_STD_MAX = 4                                # 保留常量：旧口径，已不参与判定
DARK_CHECK_KINDS = ("video", "animation")       # 只修视频类
DARK_SEEK_FRACTIONS = (0.10, 0.25, 0.50)        # 依次尝试的取帧点（按时长比例）
LUMA_EDGE = 32                                  # 亮度判定用的缩略尺寸
_LUMA_BYTES = LUMA_EDGE * LUMA_EDGE

# 冗余缩略图（孤儿）保护窗口：最近 10 分钟内写入的 .thumb 一律不算孤儿，
# 避让「导入中 thumb 已落盘、B 行尚未提交」的窗口期（导入不走 _job_busy）。
ORPHAN_MIN_AGE_SECONDS = 600

# 进程调用入口（单独一层，便于测试替换）。故意不直接用 subprocess.run：
# 归档测试会 mock subprocess.run 来伪造 bz.exe，那样会连带把抽帧也一起假掉。
_run_process = subprocess.run


# --------------------------------------------------------------------------- #
# ffmpeg 定位：config > 环境变量 > imageio-ffmpeg（可选依赖，wheel 自带 exe）
# --------------------------------------------------------------------------- #
def find_ffmpeg(cfg: dict | None = None) -> Path | None:
    """返回可用的 ffmpeg 路径；找不到返回 None（调用方据此降级，不报错）。"""
    candidates: list[str] = []
    if cfg:
        p = (cfg.get(CONFIG_FFMPEG_KEY) or "").strip()
        if p:
            candidates.append(os.path.expandvars(os.path.expanduser(p)))
    env = (os.environ.get(ENV_FFMPEG_KEY) or "").strip()
    if env:
        candidates.append(os.path.expandvars(os.path.expanduser(env)))
    for c in candidates:
        path = Path(c)
        if path.is_file():
            return path
    try:  # 可选依赖：装了就用，没装不影响其它功能
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None
    return Path(exe) if exe and Path(exe).is_file() else None


def ffmpeg_available(cfg: dict | None = None) -> bool:
    return find_ffmpeg(cfg) is not None


def pyav_available() -> bool:
    """PyAV 是否可用。方案 §2.1：抽帧/探测/亮度的首选后端，可直接吃解密流。"""
    try:
        import av  # noqa: F401
        return True
    except Exception:
        return False


def video_backend(cfg: dict | None = None) -> str | None:
    """视频解码后端：'av' > 'ffmpeg' > None。调用方据此决定能否抽帧/判重。"""
    if pyav_available():
        return "av"
    return "ffmpeg" if find_ffmpeg(cfg) is not None else None


def decoder_available(cfg: dict | None = None) -> bool:
    """是否有任何可用的视频解码后盾（av 或 ffmpeg）。

    方案 §M4：判重/补图的能力判定不能再绑死 ffmpeg —— 装了 PyAV 就完全不需要它。
    """
    return video_backend(cfg) is not None


def pillow_available() -> bool:
    """静态图片走 Pillow；没装只是回落到 ffmpeg，不影响启动。"""
    try:
        import PIL  # noqa: F401
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# 抽帧（L2）
# --------------------------------------------------------------------------- #
def thumb_time_seconds(duration: float | None) -> float:
    """取帧时间点：min(1s, 10% 时长)。

    首帧常是黑屏/过渡帧，往里面挪一点出图更有代表性；但长视频不能往后挪太多
    （片头之后可能才出现画面）。时长未知时按 1 秒盲取。
    """
    try:
        d = float(duration or 0)
    except (TypeError, ValueError):
        d = 0.0
    if d <= 0:
        return 1.0
    return max(0.0, min(1.0, d * 0.1))


def _ffmpeg_cmd(exe: Path, src: Path, out: Path, seek: float) -> list[str]:
    cmd = [str(exe), "-v", "error", "-nostdin"]
    if seek > 0:
        # -ss 仅用于视频取帧；seek=0 时对静态图片会让 ffmpeg 9 取不到帧（rc=0 但无输出）
        cmd += ["-ss", f"{seek:.3f}"]
    cmd += ["-i", str(src),
            "-frames:v", "1",
            "-vf", f"scale='min({THUMB_MAX_EDGE},iw)':-2",
            "-q:v", "5", "-f", "image2", "-c:v", "mjpeg", "-y", str(out)]
    return cmd


# --------------------------------------------------------------------------- #
# 亮度判定（黑图体检）：ffmpeg 缩 32x32 灰度取裸像素，不引入 Pillow
# --------------------------------------------------------------------------- #
def _luma_cmd(exe: Path, src: Path) -> list[str]:
    return [str(exe), "-v", "error", "-nostdin", "-i", str(src),
            "-frames:v", "1",
            "-vf", f"scale={LUMA_EDGE}:{LUMA_EDGE}:flags=area,format=gray",
            "-f", "rawvideo", "-"]


def luma_stats(path: Path, *, ffmpeg: Path | None = None) -> tuple[float, float] | None:
    """32×32 灰度 → (mean, std)。优先 PyAV（能读加密源），缺 av 时回落 ffmpeg。"""
    av_stats = _av_luma(Path(path))
    if av_stats is not None:
        return av_stats
    if ffmpeg is None:
        return None
    try:
        proc = _run_process(_luma_cmd(Path(ffmpeg), Path(path)),
                            capture_output=True, timeout=EXTRACT_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    data = proc.stdout or b""
    if len(data) < _LUMA_BYTES:
        return None
    pixels = data[:_LUMA_BYTES]
    n = len(pixels)
    mean = sum(pixels) / n
    var = sum((p - mean) ** 2 for p in pixels) / n
    return mean, var ** 0.5


def judge_thumb(path: Path, *, ffmpeg: Path | None = None) -> tuple[str, float | None, str]:
    """判缩略图是否趋近纯色 → (state, mean, diag)。state ∈ {"solid","ok","na"}。

    只按标准差判：32x32 灰度没有起伏（std < SOLID_STD_MAX）即纯色，mean 任意值都算，
    覆盖黑场、白闪、纯色封面、灰屏、绿幕等整类坏图。mean 返回给调用方做「暗系/亮系」标签。
    na = 读数失败（解码失败/无 ffmpeg 输出），绝不误判为纯色。
    """
    stats = luma_stats(path, ffmpeg=ffmpeg)
    if stats is None:
        return "na", None, "luma_na"
    mean, std = stats
    diag = f"mean={mean:.1f};std={std:.1f}"
    return ("solid" if std < SOLID_STD_MAX else "ok"), mean, diag


def thumb_check_cached(conn, sha: str, thumb_mtime: float,
                       thumb_size: int) -> tuple | None:
    """查判色缓存：mtime 与 size 全等才返回 (state, mean, diag)，否则 None。

    缓存是纯加速层：表缺失/读失败一律返回 None，静默退回「重新判色」。
    """
    try:
        row = conn.execute(
            "SELECT state, mean, diag FROM thumb_checks "
            "WHERE sha256=? AND thumb_mtime=? AND thumb_size=?",
            (sha, float(thumb_mtime), int(thumb_size))).fetchone()
    except Exception:
        return None
    return (row[0], row[1], row[2]) if row else None


def record_thumb_check(conn, sha: str, thumb_mtime: float, thumb_size: int,
                       state: str, mean: float | None, diag: str) -> None:
    """写判色缓存（UPSERT）。失败吞掉——记账失败不阻断主流程。"""
    try:
        conn.execute(
            "INSERT INTO thumb_checks "
            "(sha256, thumb_mtime, thumb_size, state, mean, diag, checked_at) "
            "VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(sha256) DO UPDATE SET thumb_mtime=excluded.thumb_mtime, "
            "thumb_size=excluded.thumb_size, state=excluded.state, "
            "mean=excluded.mean, diag=excluded.diag, checked_at=excluded.checked_at",
            (sha, float(thumb_mtime), int(thumb_size), state, mean, diag,
             time.strftime("%Y-%m-%dT%H:%M:%S")))
    except Exception:
        pass


def _dark_seeks(duration: float | None) -> list[float]:
    """黑图体检的候选取帧点：按时长比例依次尝试，短时长自然退化为更少候选点。"""
    try:
        d = float(duration or 0)
    except (TypeError, ValueError):
        d = 0.0
    seeks: list[float] = []
    if d > 0:
        for frac in DARK_SEEK_FRACTIONS:
            seeks.append(round(d * frac, 3))
    seeks.append(0.0)
    return [s for s in dict.fromkeys(seeks)]


def is_static_image(src: Path) -> bool:
    return Path(src).suffix.lower() in STATIC_IMAGE_SUFFIXES


def is_pdf(src: Path) -> bool:
    return Path(src).suffix.lower() in PDF_SUFFIXES


def can_extract(kind: str | None, src: Path | str | None) -> bool:
    """该条目是否还能从本地原文件出图：图片/视频/动图/贴纸，以及 PDF 文档。"""
    if kind in EXTRACT_KINDS:
        return True
    return kind == "document" and bool(src) and is_pdf(Path(src))


def pdf_backend() -> str | None:
    """PDF 渲染后端：pypdfium2 优先（wheel 自带二进制、体积小），其次 PyMuPDF。

    都相当于「没装也能跑」的可选依赖，找不到返回 None，调用方按 failed 记账。
    """
    try:
        import pypdfium2  # noqa: F401
        return "pypdfium2"
    except Exception:
        pass
    try:
        import fitz  # noqa: F401  PyMuPDF
        return "pymupdf"
    except Exception:
        return None


def _pdf_extract(src: Path, dest: Path) -> tuple[bool, str]:
    """PDF 首页渲染成 JPEG 缩略图，返回 (成功, 失败原因)。

    只取第一页：相册里的 PDF 多是扫描件/单据，首页足够辨识；渲染整本既慢又无意义。
    后端可选 pypdfium2 / PyMuPDF，都缺则返回 no_pdf_backend（不阻塞导入）。
    加密库的 PDF 先整块解密到内存再喂后端（方案 §5.3，不落明文）。
    """
    backend = pdf_backend()
    if backend is None:
        return False, "no_pdf_backend"
    try:
        from PIL import Image  # 渲染出来的位图统一用 Pillow 缩放与编码
    except Exception:
        return False, "no_pillow"
    sealed = _is_sealed(src)
    raw = _read_source_bytes(src) if sealed else None
    if sealed and raw is None:
        return False, "decode_failed"
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        if backend == "pypdfium2":
            import pypdfium2 as pdfium
            doc = pdfium.PdfDocument(raw) if sealed else pdfium.PdfDocument(str(src))
            try:
                if len(doc) < 1:
                    return False, "empty_pdf"
                page = doc[0]
                try:
                    # scale 让短边不小于缩略图目标；留 2 倍冗余再缩，边缘更干净
                    width, height = page.get_size()
                    scale = max(1.0, (THUMB_MAX_EDGE * 2) / max(1.0, min(width, height)))
                    bitmap = page.render(scale=scale)
                    im = bitmap.to_pil()
                finally:
                    try:
                        page.close()
                    except Exception:
                        pass
            finally:
                doc.close()
        else:
            import fitz
            with fitz.open(str(src)) as doc:
                if doc.page_count < 1:
                    return False, "empty_pdf"
                page = doc.load_page(0)
                rect = page.rect
                scale = max(1.0, (THUMB_MAX_EDGE * 2) / max(1.0, min(rect.width, rect.height)))
                pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale))
                im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                im.load()
        im.thumbnail((THUMB_MAX_EDGE, THUMB_MAX_EDGE))
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        im.save(tmp, "JPEG", quality=THUMB_JPEG_QUALITY)
    except Exception:
        _unlink_quietly(tmp)
        return False, "decode_failed"
    if not _looks_like_image(tmp):
        _unlink_quietly(tmp)
        return False, "decode_failed"
    os.replace(tmp, dest)
    _seal_dest(dest)
    return True, ""


def _pillow_extract(src: Path, dest: Path) -> tuple[bool, str]:
    """Pillow 读静态图片 → JPEG，返回 (成功, 失败原因)。

    draft() 让 JPEG 在解码阶段就按比例降采样：超过 ffmpeg MJPEG 尺寸上限的大图
    （如 13913×19575）也能出图，且比全尺寸解码快得多。
    方向统一用 exif_transpose 校正，避免同一张图两种缩略图朝向。
    加密库的图片先解密到内存再解码（Image.open 接受类文件对象）。
    """
    try:
        from PIL import Image, ImageOps  # 可选依赖：没装就交回 ffmpeg
    except Exception:
        return False, "no_pillow"
    tmp = dest.with_name(dest.name + ".tmp")
    if Image.MAX_IMAGE_PIXELS is None or Image.MAX_IMAGE_PIXELS < PILLOW_MAX_PIXELS:
        Image.MAX_IMAGE_PIXELS = PILLOW_MAX_PIXELS  # 进程级设置，见常量注释
    sealed = _is_sealed(src)
    source = _read_source_bytes(src) if sealed else src
    if sealed and source is None:
        return False, "decode_failed"
    try:
        with Image.open(io.BytesIO(source) if sealed else source) as im:
            try:
                im.draft("RGB", (THUMB_MAX_EDGE, THUMB_MAX_EDGE))
            except Exception:
                pass  # 非 JPEG 不支持 draft，按原尺寸走 thumbnail
            im = ImageOps.exif_transpose(im)
            im.thumbnail((THUMB_MAX_EDGE, THUMB_MAX_EDGE))
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            im.save(tmp, "JPEG", quality=THUMB_JPEG_QUALITY)
    except Exception:
        _unlink_quietly(tmp)
        return False, "decode_failed"
    if not _looks_like_image(tmp):
        _unlink_quietly(tmp)
        return False, "decode_failed"
    os.replace(tmp, dest)
    _seal_dest(dest)
    return True, ""


def extract_frame(src: Path, dest: Path, *, duration: float | None = None,
                  cfg: dict | None = None, ffmpeg: Path | None = None,
                  timeout: float = EXTRACT_TIMEOUT,
                  reject_solid: bool = False) -> tuple[bool, str]:
    """从 src 抽一帧存成 dest（JPEG）。返回 (成功, 失败原因)。

    失败原因取值：no_pyav / no_ffmpeg / no_pillow / no_pdf_backend / file_missing /
    decode_failed / timeout / solid。先写 .tmp 再原子替换，避免留下半张图。

    分流：静态图片（STATIC_IMAGE_SUFFIXES）走 Pillow，PDF 走首页渲染（pypdfium2/PyMuPDF），
    视频/动图优先 PyAV（方案 §2.1：直接吃解密流，加密库也能抽帧），
    av 缺失时回落 ffmpeg 子进程（仅明文源可用）。

    dest 落在加密库时最终文件以密文落盘（方案 §5.3）。
    """
    src = Path(src)
    dest = Path(dest)
    if not src.is_file():
        return False, "file_missing"
    exe = ffmpeg or find_ffmpeg(cfg)
    dest.parent.mkdir(parents=True, exist_ok=True)

    if is_pdf(src):
        # ffmpeg 解不了 PDF，直接走首页渲染；后端缺失就记 failed，不落到 ffmpeg 分支
        return _pdf_extract(src, dest)

    if is_static_image(src):
        ok, reason = _pillow_extract(src, dest)
        if ok or reason != "no_pillow":
            return ok, reason
        # 没装 Pillow：继续往下用 PyAV / ffmpeg 兜底

    tmp = dest.with_name(dest.name + ".tmp")
    if reject_solid:
        seeks = _dark_seeks(duration)
    else:
        seeks = [thumb_time_seconds(duration)]
        if seeks[0] > 0:
            seeks.append(0.0)  # 指定时间点取不到（短视频/关键帧问题）就退回首帧
    last = "decode_failed"
    sealed = _is_sealed(src)
    for seek in seeks:
        # 1) PyAV：加密源也能直读（解密流）；明文源同样走它，省掉子进程
        ok, reason = _av_extract(src, tmp, seek, seal=False)
        if ok:
            if reject_solid:
                state, _mean, diag = judge_thumb(tmp)
                if state == "solid":
                    last = f"solid:{diag}"
                    continue
            os.replace(tmp, dest)
            _seal_dest(dest)
            return True, ""
        last = reason if reason != "no_pyav" else last
        # 2) ffmpeg 兜底：只对明文源可用（ffmpeg 不认识密文）
        if exe is None or sealed:
            continue
        try:
            proc = _run_process(_ffmpeg_cmd(exe, src, tmp, seek),
                                capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            last = "timeout"
            _unlink_quietly(tmp)
            continue
        except OSError:
            last = "no_ffmpeg"
            _unlink_quietly(tmp)
            break
        if proc.returncode == 0 and _looks_like_image(tmp):
            if reject_solid:
                state, _mean, diag = judge_thumb(tmp, ffmpeg=exe)
                if state == "solid":
                    # 保留诊断串，供体检/门禁记 solid:mean=…;std=…
                    last = f"solid:{diag}"
                    continue  # 同一个 tmp 文件，下一个候选点直接覆盖
            os.replace(tmp, dest)
            _seal_dest(dest)
            return True, ""
        last = "decode_failed"
    _unlink_quietly(tmp)
    if last == "decode_failed" and exe is None:
        try:
            import av  # noqa: F401
        except Exception:
            return False, "no_pyav"
        if sealed:
            return False, "decode_failed"
        return False, "no_ffmpeg"
    return False, last


def _looks_like_image(path: Path) -> bool:
    try:
        head = path.read_bytes()[:12]
    except OSError:
        return False
    return (head.startswith(b"\xff\xd8\xff")            # JPEG
            or head.startswith(b"\x89PNG\r\n\x1a\n")    # PNG
            or head[:4] == b"RIFF" and head[8:12] == b"WEBP")


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# 账本记账（files 表三列，按 sha256 写：同内容的所有路径同值）
# --------------------------------------------------------------------------- #
def record_thumb(conn, shas, state: str, source: str | None = None,
                 error: str | None = None) -> None:
    """把缩略图状态写到 files 表（按 sha256 批量）。

    磁盘上的文件始终是事实来源；这三列只解释"有没有 / 从哪来 / 为什么没有"，
    所以写失败也不该影响主流程。source/error 传 None 表示"不覆盖已有值"
    （例如只确认有图、但不知道来源时）。
    """
    shas = [s for s in dict.fromkeys(shas or []) if s]
    if not shas:
        return
    sets = ["thumb_state=?"]
    values: list = [state]
    if source is not None:
        sets.append("thumb_source=?")
        values.append(source)
    if error is not None:
        sets.append("thumb_error=?")
        values.append(error[:200] or None)
    try:
        marks = ",".join("?" * len(shas))
        conn.execute(f"UPDATE files SET {', '.join(sets)} WHERE sha256 IN ({marks})",
                     [*values, *shas])
    except Exception:
        pass


def thumb_states(conn, shas) -> dict[str, tuple[str | None, str | None]]:
    """批量读缩略图状态 → {sha: (thumb_state, thumb_source)}。老库缺列时返回空。"""
    shas = [s for s in dict.fromkeys(shas or []) if s]
    if not shas:
        return {}
    out: dict[str, tuple[str | None, str | None]] = {}
    try:
        for start in range(0, len(shas), 500):
            chunk = shas[start:start + 500]
            marks = ",".join("?" * len(chunk))
            for sha, state, source in conn.execute(
                    f"SELECT sha256, thumb_state, thumb_source FROM files "
                    f"WHERE sha256 IN ({marks})", chunk):
                out[sha] = (state, source)
    except Exception:
        return {}
    return out


def missing_shas(conn, *, limit: int | None = None,
                 kinds: tuple[str, ...] = ("photo", "video")) -> list[dict]:
    """列出"还该补图"的内容：磁盘上没图，且账本不是 failed。

    返回 [{sha256, msg_id, kind, path, duration}]，按 sha 去重（同内容只补一次）。
    """
    kinds = tuple(kinds or ())
    if not kinds:
        return []
    try:
        marks = ",".join("?" * len(kinds))
        rows = conn.execute(
            "SELECT sha256, msg_id, kind, path, duration FROM files "
            f"WHERE kind IN ({marks}) "
            "AND (thumb_state IS NULL OR thumb_state != 'failed') "
            "ORDER BY msg_id", kinds).fetchall()
    except Exception:
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for sha, msg_id, kind, path, duration in rows:
        if not sha or sha in seen:
            continue
        seen.add(sha)
        out.append({"sha256": sha, "msg_id": msg_id, "kind": kind,
                    "path": path, "duration": duration})
        if limit and len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------- #
# 全库补图（Web 接口 / CLI 共用）
# --------------------------------------------------------------------------- #
def repair_missing_thumbs(library_root, conn, cfg: dict | None = None, *,
                          limit: int | None = None,
                          kinds: tuple[str, ...] = REPAIR_KINDS,
                          emit=None, cancel=None) -> dict:
    """把磁盘上缺缩略图的内容按类型重抽一遍，返回统计。

    抽帧分流完全复用 extract_frame：图片走 Pillow、PDF 走首页渲染、视频走 PyAV。
    只处理 kinds（默认图片 + 视频 + PDF 文档）；thumb_state='failed' 的历史记录由
    missing_shas 排除，避免每次都对确认补不上的文件白跑。

    cancel：vault.runtime.CancelToken。保险箱锁定时置位，逐条检查后立即停下
    （方案 §5.6：锁定不只拒绝新请求，还要终止在飞的长任务）。
    """
    emit = emit or (lambda name, payload: None)
    root = Path(library_root)
    ffmpeg = find_ffmpeg(cfg)
    summary = {"checked": 0, "ok": 0, "failed": 0, "file_missing": 0,
               "by_kind": {}, "samples": [], "ffmpeg": decoder_available(cfg),
               "decoder": video_backend(cfg),
               "pillow": pillow_available(), "pdf": pdf_backend() is not None,
               "cancelled": False}

    todo = missing_shas(conn, limit=limit, kinds=kinds)
    total = len(todo)
    emit("progress", {"done": 0, "total": total, "ok": 0, "failed": 0})
    if not total:
        emit("done", summary)
        return summary

    for done, row in enumerate(todo, 1):
        if cancel is not None and cancel.should_stop():
            summary["cancelled"] = True
            emit("cancelled", {"done": done - 1, "total": total})
            break
        sha, kind = row["sha256"], row["kind"] or ""
        dest = thumb_file(root / THUMBS_DIR_NAME, sha)
        if dest.is_file():  # 排队期间已被别处补齐（导入/归档门禁）
            continue
        rel = row["path"]
        src = (root / rel) if rel else None
        if not can_extract(kind, src):  # document 里的非 PDF（docx/zip 等）不出图
            continue
        summary["checked"] += 1
        if src is None or not src.is_file():
            summary["file_missing"] += 1
            record_thumb(conn, [sha], THUMB_MISSING, None, "l2=file_missing")
        else:
            ok, reason = extract_frame(src, dest, duration=row["duration"],
                                       cfg=cfg, ffmpeg=ffmpeg)
            if ok:
                record_thumb(conn, [sha], THUMB_OK, SRC_LOCAL, None)
                invalidate_visual_sig(conn, [sha])  # 换过图，旧指纹作废
                summary["ok"] += 1
                summary["by_kind"][kind] = summary["by_kind"].get(kind, 0) + 1
            else:
                record_thumb(conn, [sha], THUMB_MISSING, None, f"l2={reason}")
                summary["failed"] += 1
                if len(summary["samples"]) < 20:
                    summary["samples"].append({"sha256": sha, "kind": kind,
                                               "path": rel, "reason": reason})
        if done % 20 == 0 or done == total:
            try:
                conn.commit()
            except Exception:
                pass
            emit("progress", {"done": done, "total": total,
                              "ok": summary["ok"], "failed": summary["failed"]})

    try:
        conn.commit()
    except Exception:
        pass
    emit("done", json.loads(json.dumps(summary, default=str)))
    return summary


# --------------------------------------------------------------------------- #
# 归档门禁
# --------------------------------------------------------------------------- #
def _entry_kind_map(conn, shas) -> dict[str, tuple[str | None, object, str | None]]:
    """sha → (kind, duration, head 相对路径)，供抽帧用（entries 里没带 kind）。"""
    out: dict[str, tuple[str | None, object, str | None]] = {}
    shas = [s for s in dict.fromkeys(shas or []) if s]
    for start in range(0, len(shas), 500):
        chunk = shas[start:start + 500]
        marks = ",".join("?" * len(chunk))
        for sha, kind, duration, path in conn.execute(
                f"SELECT sha256, kind, duration, path FROM files "
                f"WHERE sha256 IN ({marks})", chunk):
            if sha not in out:  # 同内容多路径：第一条（任意）就够抽帧
                out[sha] = (kind, duration, path)
    return out


def ensure_thumbs(library_root: Path, conn, entries: list[dict], *,
                  l1=None, policy: str = POLICY_WARN, cfg: dict | None = None,
                  emit=None, ffmpeg: Path | None = None) -> tuple[list[dict], dict]:
    """归档/还原前的缩略图门禁：有图放过，没图先补，补不上按策略处理。

    entries 用 archive.select_archive_candidates() 的形状（sha256 / member_path /
    msg_ids / restore_paths）。l1 是可选的回调 (sha, msg_ids) -> (ok, reason)，
    由调用方注入（引擎在异步侧，本模块保持同步、不依赖 TDLib）。

    返回 (保留下来的 entries, report)。policy=block 时把仍无图的条目剔出 entries。
    """
    emit = emit or (lambda name, payload: None)
    entries = list(entries or [])
    shas = [e["sha256"] for e in entries if e.get("sha256")]
    report = {"checked": len(shas), "already": 0, "telegram": 0, "local": 0,
              "failed": 0, "blocked": [], "warned": 0, "policy": policy,
              "ffmpeg": bool(ffmpeg or find_ffmpeg(cfg))}
    if not shas:
        return entries, report

    root = Path(library_root)
    kinds = _entry_kind_map(conn, shas)
    states = thumb_states(conn, shas)
    todo = [s for s in dict.fromkeys(shas) if not thumb_file(root / THUMBS_DIR_NAME, s).is_file()]
    report["already"] = report["checked"] - len(todo)
    emit("thumbs_start", {"total": report["checked"], "missing": len(todo)})
    if not todo:
        return entries, report

    fixed: dict[str, str] = {}     # sha -> source
    errors: dict[str, list[str]] = {}
    by_sha = {e["sha256"]: e for e in entries if e.get("sha256")}

    for idx, sha in enumerate(todo, 1):
        errs: list[str] = []
        entry = by_sha.get(sha) or {}
        # L1：Telegram 原生缩略图（消息还在收藏里才补得到）
        if l1 is not None:
            try:
                ok, reason = l1(sha, entry.get("msg_ids") or [])
            except Exception as exc:  # 单条失败不影响整批
                ok, reason = False, f"l1_error:{exc.__class__.__name__}"
            if ok:
                fixed[sha] = SRC_TELEGRAM
            else:
                errs.append(f"l1={reason or 'unknown'}")
        elif states.get(sha, (None, None))[1] == SRC_LOCAL:
            errs.append("l1=skipped")
        else:
            errs.append("l1=engine_unavailable")

        # L2：本地抽帧（此刻原文件还在本地，是最后一次机会）
        solid_reason = None
        if sha not in fixed:
            kind, duration, rel = kinds.get(sha, (None, None, None))
            src_path = (root / rel) if rel else None
            if not can_extract(kind, src_path):
                errs.append("l2=not_visual")
            elif src_path is None or not src_path.is_file():
                errs.append("l2=file_missing")
            else:
                ok, reason = extract_frame(src_path,
                                            thumb_file(root / THUMBS_DIR_NAME, sha),
                                            duration=duration, cfg=cfg, ffmpeg=ffmpeg,
                                            reject_solid=kind in DARK_CHECK_KINDS)
                if ok:
                    fixed[sha] = SRC_LOCAL
                else:
                    errs.append(f"l2={reason}")
                    if reason.startswith("solid"):
                        solid_reason = reason

        if sha in fixed:
            record_thumb(conn, [sha], THUMB_OK, fixed[sha], None)
            if fixed[sha] == SRC_LOCAL:
                invalidate_visual_sig(conn, [sha])  # 换过图，旧指纹作废
            report[fixed[sha]] += 1
        else:
            # 纯色记 missing：原文件还在本地，下次归档/还原继续尝试重抽。
            if solid_reason is not None:
                record_thumb(conn, [sha], THUMB_MISSING, None, solid_reason)
            else:
                record_thumb(conn, [sha], THUMB_FAILED, None, ";".join(errs))
            errors[sha] = errs
            report["failed"] += 1

        if idx % 20 == 0 or idx == len(todo):
            emit("thumbs_progress", {"done": len(fixed), "failed": report["failed"],
                                     "total": len(todo),
                                     "remaining": len(todo) - idx})

    # 策略：block 把仍无图的条目留在本地；warn 照常归档但记账
    kept = entries
    if policy == POLICY_BLOCK and errors:
        kept = [e for e in entries if e.get("sha256") not in errors]
        report["blocked"] = [
            {"sha256": sha, "name": Path((by_sha.get(sha) or {}).get("member_path")
                                         or sha).name,
             "reason": ";".join(errs)}
            for sha, errs in errors.items()]
    else:
        report["warned"] = len(errors)
        report["blocked"] = [
            {"sha256": sha,
             "name": Path((by_sha.get(sha) or {}).get("member_path") or sha).name,
             "reason": ";".join(errs)}
            for sha, errs in errors.items()]

    try:
        conn.commit()  # 记账立即落盘：归档中途失败也不会丢"哪些没图"
    except Exception:
        pass
    emit("thumbs_done", json.loads(json.dumps(report, default=str)))
    return kept, report


def summarize(report: dict) -> str:
    """一句话摘要，给 CLI/归档页用。"""
    parts = [f"检查 {report['checked']} 个内容",
             f"已有 {report['already']}"]
    if report["telegram"]:
        parts.append(f"Telegram 补回 {report['telegram']}")
    if report["local"]:
        parts.append(f"本地抽帧 {report['local']}")
    if report["failed"]:
        if report["policy"] == POLICY_BLOCK:
            parts.append(f"仍无图 {report['failed']} 个已跳过归档")
        else:
            parts.append(f"仍无图 {report['failed']} 个（已记账，照常归档）")
    return "；".join(parts) + "。"


def elapsed(start: float) -> float:
    return round(time.monotonic() - start, 1)


# --------------------------------------------------------------------------- #
# 黑图体检（方案 docs/plans/黑图缩略图修复方案.md §3.6）
# --------------------------------------------------------------------------- #
def invalidate_visual_sig(conn, shas) -> int:
    """让这些 sha 的视觉指纹失效（下次扫描重算）。返回删除行数。

    延迟导入 visual_dedup：它反过来 import thumbs，顶层导入会成环。
    """
    shas = [s for s in dict.fromkeys(shas or []) if s]
    if not shas:
        return 0
    try:
        import visual_dedup
        return visual_dedup.invalidate_sig(conn, shas)
    except Exception:
        return 0


def _dark_candidate_rows(conn, since: str | None, until: str | None) -> list[dict]:
    """按日期范围取视频类内容（按 sha 去重，同内容多路径只查一次）。"""
    where = ["kind IN ('video','animation')", "sha256 IS NOT NULL"]
    params: list = []
    if since:
        where.append("date >= ?")
        params.append(since)
    if until:
        where.append("date < ?")
        params.append(until)
    try:
        rows = conn.execute(
            f"SELECT sha256, kind, duration, path FROM files WHERE {' AND '.join(where)} "
            f"ORDER BY date, msg_id", params).fetchall()
    except Exception:
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for r in rows:
        sha = r[0]
        if not sha or sha in seen:
            continue
        seen.add(sha)
        out.append({"sha256": sha, "kind": r[1], "duration": r[2], "path": r[3]})
    return out


# --------------------------------------------------------------------------- #
# 纯色缩略图体检（方案 docs/plans/缩略图体检方案.md）
# --------------------------------------------------------------------------- #
def _solid_bucket(mean: float) -> str:
    """按 mean 分桶（每 10 一档），仅用于前端展示纯色图的亮度分布。"""
    bucket = int(mean // 10 * 10)
    return f"{bucket}-{bucket + 10}"


def find_solid_thumbs(library_root, conn, cfg: dict | None = None, *, since=None,
                      until=None, emit=None) -> dict:
    """只读判定：扫视频类缩略图 → 判纯色 → 分桶/样本，不抽帧、不记账、不删指纹。

    判色经 §3.0 缓存：`mtime+size` 与上次一致直接复用结论，跳过 ffmpeg。
    items 为全量纯色条目，供 repair_solid_thumbs 一次流程内直接复用（不重复判色）。
    """
    emit = emit or (lambda name, payload: None)
    root = Path(library_root)
    ffmpeg = find_ffmpeg(cfg)      # 仅在 av 缺失时作为判色兜底
    has_decoder = decoder_available(cfg)
    summary = {"ffmpeg": has_decoder, "decoder": video_backend(cfg),
               "candidates": 0, "checked": 0, "solid": 0,
               "dark": 0, "bright": 0, "skipped_cached": 0, "judged": 0,
               "buckets": {}, "samples": [], "items": []}
    if not has_decoder:
        return summary

    rows = _dark_candidate_rows(conn, since, until)
    total = len(rows)
    emit("progress", {"done": 0, "total": total, "fixed": 0, "failed": 0})

    for done, row in enumerate(rows, 1):
        sha = row["sha256"]
        thumb = thumb_file(root / THUMBS_DIR_NAME, sha)
        if thumb.is_file():
            summary["candidates"] += 1
            try:
                st = thumb.stat()
                mtime, size = st.st_mtime, st.st_size
            except OSError:
                mtime, size = None, None
            cached = (thumb_check_cached(conn, sha, mtime, size)
                      if mtime is not None else None)
            if cached is not None:
                state, mean, diag = cached
                summary["skipped_cached"] += 1
            else:
                state, mean, diag = judge_thumb(thumb, ffmpeg=ffmpeg)
                summary["judged"] += 1
                if mtime is not None:
                    record_thumb_check(conn, sha, mtime, size, state, mean, diag)
            if state == "na":
                continue
            summary["checked"] += 1
            if state != "solid":
                continue
            summary["solid"] += 1
            if mean is not None and mean < SOLID_CLASSIFY_MEAN:
                summary["dark"] += 1
            else:
                summary["bright"] += 1
            if mean is not None:
                key = _solid_bucket(mean)
                summary["buckets"][key] = summary["buckets"].get(key, 0) + 1
            if len(summary["samples"]) < 20:
                summary["samples"].append({"sha256": sha, "kind": row["kind"],
                                           "diag": diag, "mean": mean})
            summary["items"].append({"sha256": sha, "kind": row["kind"], "mean": mean,
                                     "diag": diag, "duration": row["duration"],
                                     "path": row["path"], "thumb_mtime": mtime})
        if done % 20 == 0 or done == total:
            try:
                conn.commit()   # 判色缓存及时落盘，中断也不白判
            except Exception:
                pass
            emit("progress", {"done": done, "total": total, "fixed": 0, "failed": 0})

    try:
        conn.commit()
    except Exception:
        pass
    return summary


def _known_solid_failed(conn, shas) -> set[str]:
    """已有 `thumb_state='failed' AND thumb_error LIKE 'solid:%'` 的 sha（缩略图未变则跳过）。"""
    shas = [s for s in dict.fromkeys(shas or []) if s]
    out: set[str] = set()
    try:
        for start in range(0, len(shas), 500):
            chunk = shas[start:start + 500]
            marks = ",".join("?" * len(chunk))
            for sha, in conn.execute(
                    f"SELECT sha256 FROM files WHERE sha256 IN ({marks}) "
                    "AND thumb_state='failed' AND thumb_error LIKE 'solid:%'", chunk):
                out.add(sha)
    except Exception:
        return out
    return out


def repair_solid_thumbs(library_root, conn, cfg: dict | None = None, *, since=None,
                        until=None, emit=None) -> dict:
    """扫 + 修：一次判色（复用 find_solid_thumbs 的 items）→ 当场重抽坏的 → 记账。

    已知结论为「全候选点纯色」且缩略图未变的条目直接跳过（不再白抽），
    避免纯色视频每轮都重判又重抽。
    """
    emit = emit or (lambda name, payload: None)
    root = Path(library_root)
    ffmpeg = find_ffmpeg(cfg)      # 仅在 av 缺失时作为抽帧兜底
    has_decoder = decoder_available(cfg)
    summary = {"checked": 0, "solid": 0, "dark": 0, "bright": 0, "fixed": 0,
               "failed": 0, "no_source": 0, "skipped_cached": 0, "judged": 0,
               "skipped_known": 0, "by_kind": {}, "buckets": {}, "samples": [],
               "ffmpeg": has_decoder, "decoder": video_backend(cfg)}
    if not has_decoder:
        emit("done", summary)
        return summary

    found = find_solid_thumbs(root, conn, cfg, since=since, until=until, emit=emit)
    for key in ("checked", "solid", "dark", "bright", "skipped_cached", "judged",
                "buckets", "samples"):
        summary[key] = found[key]

    items = found["items"]
    known = _known_solid_failed(conn, [it["sha256"] for it in items])
    total = len(items)
    emit("progress", {"done": 0, "total": total, "fixed": 0, "failed": 0})

    for done, item in enumerate(items, 1):
        sha, kind = item["sha256"], item["kind"] or "video"
        summary["by_kind"][kind] = summary["by_kind"].get(kind, 0) + 1
        thumb = thumb_file(root / THUMBS_DIR_NAME, sha)
        # 已确认「全候选点纯色」且图上没变 → 跳过，不再发起抽帧
        if sha in known:
            try:
                if thumb.stat().st_mtime == item["thumb_mtime"]:
                    summary["skipped_known"] += 1
                    continue
            except OSError:
                pass
        rel = item["path"]
        src = (root / rel) if rel else None
        if src is None or not src.is_file():
            record_thumb(conn, [sha], THUMB_FAILED, None, "solid:no_source")
            summary["no_source"] += 1
        else:
            ok, reason = extract_frame(src, thumb, duration=item["duration"], cfg=cfg,
                                       ffmpeg=ffmpeg, reject_solid=True)
            if ok:
                record_thumb(conn, [sha], THUMB_OK, SRC_LOCAL, None)
                invalidate_visual_sig(conn, [sha])
                summary["fixed"] += 1
            elif reason.startswith("solid"):
                # 记 failed 是有意的：配合上面的跳过规则，下一轮不再为它抽帧
                record_thumb(conn, [sha], THUMB_FAILED, None, "solid:all_candidates")
                summary["failed"] += 1
            else:
                record_thumb(conn, [sha], THUMB_MISSING, None, reason or "decode_failed")
                summary["failed"] += 1
        if done % 20 == 0 or done == total:
            try:
                conn.commit()
            except Exception:
                pass
            emit("progress", {"done": done, "total": total,
                              "fixed": summary["fixed"], "failed": summary["failed"]})

    try:
        conn.commit()
    except Exception:
        pass
    emit("done", json.loads(json.dumps(summary, default=str)))
    return summary


def scan_dark_thumbs(library_root, conn, cfg: dict | None = None, *, since=None,
                     until=None, emit=None) -> dict:
    """旧名保留为别名：判据已从「纯黑」放宽到「趋近纯色」，返回字段是 repair 的超集。"""
    return repair_solid_thumbs(library_root, conn, cfg, since=since, until=until,
                               emit=emit)


# --------------------------------------------------------------------------- #
# 冗余缩略图（孤儿）：B 库没有该 sha 的 .thumb
# --------------------------------------------------------------------------- #
def orphan_thumbs(library_root, conn, *, min_age: float = ORPHAN_MIN_AGE_SECONDS) -> dict:
    """列出 .thumbs 下不被 B 库任何内容引用的缩略图（只读，不动文件）。

    白名单取 `SELECT DISTINCT sha256 FROM files`，**不按 state 过滤**：
    冷归档（cold）与视觉判重隐藏/trashed 的缩略图都保留，只有真正无引用的才算孤儿。
    min_age 内的新文件记入 skipped_recent，避让导入进行中的写入窗口。
    """
    root = Path(library_root)
    thumbs_dir = root / THUMBS_DIR_NAME
    out = {"count": 0, "bytes": 0, "skipped_recent": 0, "items": []}
    if not thumbs_dir.is_dir():
        return out
    try:
        known = {r[0] for r in conn.execute("SELECT DISTINCT sha256 FROM files")
                 if r[0]}
    except Exception:
        return out

    now = time.time()
    for fp in thumbs_dir.glob(f"*{THUMB_SUFFIX}"):
        if not fp.is_file():
            continue
        sha = fp.name[:-len(THUMB_SUFFIX)]
        if sha in known:
            continue
        try:
            st = fp.stat()
        except OSError:
            continue
        if now - st.st_mtime < min_age:
            out["skipped_recent"] += 1
            continue
        out["count"] += 1
        out["bytes"] += st.st_size
        out["items"].append({"sha256": sha, "path": str(fp),
                             "size": st.st_size, "mtime": st.st_mtime})
    return out


def purge_orphan_thumbs(library_root, conn, *, dry_run: bool = False,
                        min_age: float = ORPHAN_MIN_AGE_SECONDS,
                        emit=None) -> dict:
    """清理冗余缩略图：内部重算孤儿（很便宜），dry_run 只出统计，否则移入回收站。"""
    emit = emit or (lambda name, payload: None)
    found = orphan_thumbs(library_root, conn, min_age=min_age)
    summary = {"dry_run": bool(dry_run), "count": found["count"], "moved": 0,
               "failed": [], "bytes": found["bytes"],
               "skipped_recent": found["skipped_recent"]}
    if dry_run or not found["items"]:
        emit("done", json.loads(json.dumps(summary, default=str)))
        return summary

    import media_store as mlib
    paths = [it["path"] for it in found["items"]]
    emit("progress", {"done": 0, "total": len(paths)})
    moved, failed = mlib.send_to_trash(paths)
    summary["moved"] = len(moved)
    summary["failed"] = failed
    emit("progress", {"done": len(paths), "total": len(paths)})
    emit("done", json.loads(json.dumps(summary, default=str)))
    return summary
