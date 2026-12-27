#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MP4 时间戳索引批量修复工具

针对的症状：拖动进度条到后半部分卡死，但顺序播放能播完。
根因：视频轨 stts（DTS 帧间隔）被异常压扁（如 3003 帧 delta=1），
      ctts（合成偏移）被放大约 125 秒来补偿，使 PTS 仍正确，
      但 DTS 总长远小于容器时长，导致按 DTS 定位的 seek 找不到包。

修复方式：以原 PTS（DTS + ctts）为准，按 PTS 排序重建 DTS，再重算
          stts / ctts，使 DTS/PTS 都覆盖完整时长且保留原始显示时间轴。
          仅重写 moov 内的两张表，mdat 媒体数据零改动、无重编码。

全程只解析 MP4 容器索引，不解码、不截取、不查看任何视频画面。

用法示例：
  python mp4_ts_fix.py a.mp4 b.mp4                 # 修复指定文件，输出 *_fixed.mp4
  python mp4_ts_fix.py --dir H:/tmp/videos -r      # 批量遍历目录（含子目录）
  python mp4_ts_fix.py --dir D:/videos --check     # 只体检，不写文件
  python mp4_ts_fix.py --dir D:/videos --inplace   # 原地修复（先写临时文件再替换）
  python mp4_ts_fix.py --dir D:/videos -o D:/out   # 输出到指定目录
"""

import argparse
import hashlib
import os
import struct
import sys
import tempfile
from pathlib import Path

try:  # 加密保险箱：本工具只处理明文 MP4，加密库里的文件必须显式拒绝
    from vault import runtime as vault_runtime
except Exception:  # pragma: no cover - 未装 vault 依赖时按纯明文库处理
    vault_runtime = None

CONTAINERS = frozenset({
    'moov', 'trak', 'mdia', 'minf', 'stbl', 'edts',
    'mvex', 'moof', 'traf', 'mfra', 'sinf', 'schi',
})
CHUNK = 1 << 20
VIDEO_EXTS = frozenset({'.mp4', '.m4v', '.vid'})


# ----------------------------- MP4 box 解析 -----------------------------

def read_boxes(f, start, end):
    """顺序读取 [start, end) 内的 box，返回 (type, offset, size, header_size)。"""
    f.seek(start)
    cur = start
    while cur + 8 <= end:
        f.seek(cur)
        hdr = f.read(8)
        if len(hdr) < 8:
            break
        size, typ = struct.unpack('>I4s', hdr)
        typ = typ.decode('latin1')
        hs = 8
        if size == 1:
            ext = f.read(8)
            if len(ext) < 8:
                break
            size = struct.unpack('>Q', ext)[0]
            hs = 16
        elif size == 0:
            size = end - cur
        if size < hs or cur + size > end:
            break
        yield typ, cur, size, hs
        cur += size


def parse_tree(f, start, end, containers=CONTAINERS):
    nodes = []
    for typ, off, size, hs in read_boxes(f, start, end):
        node = {'typ': typ, 'off': off, 'size': size, 'hs': hs, 'children': None}
        if typ in containers:
            node['children'] = parse_tree(f, off + hs, off + size, containers)
        nodes.append(node)
    return nodes


def flatten(nodes):
    for n in nodes:
        yield n
        if n['children']:
            yield from flatten(n['children'])


def box_header(typ, payload_size):
    """生成 box 头；超过 32 位时用 64 位扩展头。"""
    if payload_size + 8 <= 0xFFFFFFFF:
        return struct.pack('>I4s', payload_size + 8, typ.encode('latin1'))
    return struct.pack('>I4sQ', 1, typ.encode('latin1'), payload_size + 16)


def payload_of(f, off, hs, size):
    f.seek(off + hs)
    return f.read(size - hs)


def parse_stts(data):
    cnt = struct.unpack('>I', data[4:8])[0]
    return [struct.unpack('>II', data[8 + 8*i:16 + 8*i]) for i in range(cnt)]


def parse_ctts(data, version):
    cnt = struct.unpack('>I', data[4:8])[0]
    fmt = '>Ii' if version == 1 else '>II'
    return [struct.unpack(fmt, data[8 + 8*i:16 + 8*i]) for i in range(cnt)]


def parse_stco(data, is_64):
    cnt = struct.unpack('>I', data[4:8])[0]
    fmt = '>Q' if is_64 else '>I'
    return list(struct.unpack(f'>{cnt}{fmt[1:]}', data[8:8 + cnt * (8 if is_64 else 4)]))


def rle(values):
    out = []
    for v in values:
        if out and out[-1][1] == v:
            out[-1][0] += 1
        else:
            out.append([1, v])
    return out


def pack_stts(entries):
    body = struct.pack('>II', 0, len(entries))
    for c, d in entries:
        body += struct.pack('>II', c, d)
    return box_header('stts', len(body)) + body


def pack_ctts(entries, signed):
    body = struct.pack('>II', 1 if signed else 0, len(entries))
    fmt = '>Ii' if signed else '>II'
    for c, v in entries:
        body += struct.pack(fmt, c, v)
    return box_header('ctts', len(body)) + body


def median(vals):
    s = sorted(vals)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


# ----------------------------- 诊断与修复计算 -----------------------------

def analyze_video_track(f, tbl, timescale, mdhd_duration):
    """检查一条视频轨是否需要修复，返回 (需要修复?, 报告字典, 新表字节)。"""
    stts_box = tbl['stts']
    stts_data = payload_of(f, stts_box['off'], stts_box['hs'], stts_box['size'])
    stts = parse_stts(stts_data)
    dts = []
    t = 0
    for c, d in stts:
        for _ in range(c):
            dts.append(t)
            t += d
    dts_total = t
    n_samples = len(dts)

    ctts_offsets = [0] * n_samples
    ctts_version = 0
    if 'ctts' in tbl:
        cb = tbl['ctts']
        cdata = payload_of(f, cb['off'], cb['hs'], cb['size'])
        ctts_version = cdata[0]
        ctts = parse_ctts(cdata, ctts_version)
        expanded = []
        for c, v in ctts:
            expanded.extend([v] * c)
        if len(expanded) != n_samples:
            return False, {'reason': 'ctts 样本数与 stts 不一致，跳过'}, None
        ctts_offsets = expanded

    pts = [d + o for d, o in zip(dts, ctts_offsets)]
    dts_span = dts_total / timescale
    pts_span = (max(pts) - min(pts)) / timescale if pts else 0
    declared = mdhd_duration / timescale
    max_ctts = max((abs(o) for o in ctts_offsets), default=0)

    info = {
        'samples': n_samples,
        'declared_s': declared,
        'dts_s': dts_span,
        'pts_s': pts_span,
        'max_ctts_s': max_ctts / timescale,
        'tiny_delta_runs': sum(1 for _, d in stts if 0 < d < 100),
    }

    if n_samples == 0 or declared <= 0:
        return False, {**info, 'reason': '无样本或时长为 0（分片/空 MP4），跳过'}, None

    # 健康判定：DTS 覆盖完整时长，且 ctts 处于正常重排范围
    if dts_span >= 0.9 * declared and max_ctts <= max(2.0 * timescale, 100 * median([d for _, d in stts if d > 0] or [1001])):
        return False, info, None

    # 损坏判定：DTS 明显不足而 PTS 覆盖完整时长（PTS 完好，可重建）
    if not (dts_span < 0.9 * declared and pts_span >= 0.9 * declared):
        return False, {**info, 'reason': 'DTS 与 PTS 均异常，无法按本规则自动修复'}, None

    sorted_pts = sorted(pts)
    deltas = [sorted_pts[i + 1] - sorted_pts[i] for i in range(len(sorted_pts) - 1)]
    pos_deltas = [d for d in deltas if d > 0]
    if not pos_deltas:
        return False, {**info, 'reason': 'PTS 排序异常，跳过'}, None
    nominal = int(round(median(pos_deltas)))
    if nominal <= 0:
        return False, {**info, 'reason': '无法确定标称帧间隔，跳过'}, None
    sane = sum(1 for d in pos_deltas if 0.5 * nominal <= d <= 1.5 * nominal)
    if sane < 0.9 * len(deltas):
        return False, {**info, 'reason': 'PTS 间隔不规则，可能不是同类损坏，跳过'}, None

    # 重建 DTS：new_dts = sorted(PTS) - shift，shift 取最小非负偏移使 ctts 尽量非负
    min_diff = min(p - s for p, s in zip(pts, sorted_pts))
    shift = max(0, -min_diff)
    new_dts = [s - shift for s in sorted_pts]
    if new_dts[0] < 0:
        shift = sorted_pts[0]
        new_dts = [s - shift for s in sorted_pts]
    new_ctts = [p - d for p, d in zip(pts, new_dts)]
    signed = min(new_ctts) < 0
    if signed and max_ctts > 10 * nominal:
        return False, {**info, 'reason': '仍需超大负偏移，跳过'}, None

    # 最后一帧时长取标称帧间隔
    last_delta = nominal
    new_stts = rle([new_dts[i + 1] - new_dts[i] for i in range(len(new_dts) - 1)] + [last_delta])
    new_ctts_rle = rle(new_ctts)

    stts_cap = (stts_box['size'] - stts_box['hs'] - 8) // 8
    ctts_cap = ((tbl['ctts']['size'] - tbl['ctts']['hs'] - 8) // 8) if 'ctts' in tbl else 0
    if len(new_stts) > stts_cap or len(new_ctts_rle) > ctts_cap:
        return False, {**info, 'reason': f'新表条目超出原盒容量 (stts {len(new_stts)}/{stts_cap}, ctts {len(new_ctts_rle)}/{ctts_cap})'}, None

    new_stts_bytes = pack_stts(new_stts)
    new_ctts_bytes = pack_ctts(new_ctts_rle, signed)
    # 保持盒子大小不变，便于就地替换且不影响任何绝对偏移
    new_stts_bytes = struct.pack('>I', stts_box['size']) + new_stts_bytes[4:]
    new_stts_bytes = new_stts_bytes.ljust(stts_box['size'], b'\x00')
    new_ctts_bytes = struct.pack('>I', tbl['ctts']['size']) + new_ctts_bytes[4:]
    new_ctts_bytes = new_ctts_bytes.ljust(tbl['ctts']['size'], b'\x00')

    info.update({
        'new_dts_s': (new_dts[-1] + last_delta) / timescale,
        'new_max_ctts_s': max(abs(v) for v in new_ctts) / timescale,
        'nominal_delta': nominal,
    })
    return True, info, {stts_box['off']: new_stts_bytes, tbl['ctts']['off']: new_ctts_bytes}


def _sealed_reason(src) -> str | None:
    """加密库里的文件返回拒绝理由；可处理时返回 None。

    本工具直接读写 MP4 容器字节（解析 moov、重写 stts/ctts、os.replace 原地覆盖），
    整条链路都假设明文。对密文操作只会得到「未找到 moov」，而一旦真的处理成功，
    修好的明文会被 os.replace 写回加密库 —— 静默把内容变成明文。
    因此这里显式拒绝，而不是让它在密文上猜。
    """
    if vault_runtime is None:
        return None
    try:
        if vault_runtime.is_vault_file(src):
            return "该文件在加密保险箱内，本工具只支持明文 MP4（请先导出为明文再修复）"
    except Exception:
        return None
    return None


def inspect_file(path):
    """解析文件，返回 (moov 节点, 顶层节点列表, 诊断结果列表, 替换表)。"""
    size = os.path.getsize(path)
    with open(path, 'rb') as f:
        top = parse_tree(f, 0, size, ('moov', 'trak', 'mdia', 'minf', 'stbl', 'edts'))
        moov = next((n for n in top if n['typ'] == 'moov'), None)
        if moov is None:
            return None, top, [], {}
        all_nodes = flatten(top)
        replacements = {}
        results = []
        for trak in (n for n in all_nodes if n['typ'] == 'trak'):
            nodes = list(flatten([trak])) if trak['children'] else []
            hdlr = next((n for n in nodes if n['typ'] == 'hdlr'), None)
            if hdlr is None:
                continue
            hdata = payload_of(f, hdlr['off'], hdlr['hs'], hdlr['size'])
            handler = hdata[8:12].decode('latin1')
            if handler != 'vide':
                continue
            mdhd = next((n for n in nodes if n['typ'] == 'mdhd'), None)
            stbl = next((n for n in nodes if n['typ'] == 'stbl'), None)
            if mdhd is None or stbl is None:
                continue
            mdata = payload_of(f, mdhd['off'], mdhd['hs'], mdhd['size'])
            if mdata[0] == 0:
                timescale, duration = struct.unpack('>II', mdata[12:20])
            else:
                timescale, duration = struct.unpack('>IQ', mdata[20:32])
            tbl = {c['typ']: c for c in stbl['children']}
            if 'stts' not in tbl:
                results.append({'reason': '缺少 stts（可能是分片 MP4），跳过'})
                continue
            need, info, repl = analyze_video_track(f, tbl, timescale, duration)
            results.append(info)
            if need:
                replacements.update(repl)
        return moov, top, results, replacements


# ----------------------------- 写回与校验 -----------------------------

def rebuild_tree(f, node, replacements, offset_shift=0):
    if node['children'] is not None:
        body = b''.join(rebuild_tree(f, c, replacements, offset_shift) for c in node['children'])
        return box_header(node['typ'], len(body)) + body
    if node['off'] in replacements:
        return replacements[node['off']]
    raw = payload_of(f, node['off'], node['hs'], node['size'])
    if offset_shift and node['typ'] in ('stco', 'co64'):
        is_64 = node['typ'] == 'co64'
        offs = parse_stco(raw, is_64)
        fmt = '>Q' if is_64 else '>I'
        body = raw[:8] + b''.join(struct.pack(fmt, o + offset_shift) for o in offs)
        return box_header(node['typ'], len(body)) + body
    f.seek(node['off'])
    return f.read(node['size'])


def mdat_digest(path):
    """计算所有 mdat 盒子内容的哈希（用于确认媒体数据零改动）。"""
    size = os.path.getsize(path)
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for typ, off, bsize, hs in read_boxes(f, 0, size):
            if typ == 'mdat':
                f.seek(off + hs)
                rem = bsize - hs
                while rem > 0:
                    d = f.read(min(CHUNK, rem))
                    if not d:
                        break
                    h.update(d)
                    rem -= len(d)
    return h.hexdigest()


def write_repaired(src, dst, moov, replacements):
    src_size = os.path.getsize(src)
    with open(src, 'rb') as f:
        new_moov = rebuild_tree(f, moov, replacements)
        shift = len(new_moov) - moov['size']
        moov_at_end = (moov['off'] + moov['size'] >= src_size)
        if shift and not moov_at_end:
            new_moov = rebuild_tree(f, moov, replacements, offset_shift=shift)
        with open(dst, 'wb') as g:
            copy_range(f, g, 0, moov['off'])
            g.write(new_moov)
            copy_range(f, g, moov['off'] + moov['size'], src_size)
    return shift


def copy_range(f, g, start, end):
    f.seek(start)
    rem = end - start
    while rem > 0:
        d = f.read(min(CHUNK, rem))
        if not d:
            break
        g.write(d)
        rem -= len(d)


# ----------------------------- 批量入口 -----------------------------

def process_one(src, args):
    src = Path(src)
    sealed = _sealed_reason(src)
    if sealed:
        return 'SKIP', str(src), sealed, None
    try:
        moov, top, results, replacements = inspect_file(str(src))
    except Exception as e:
        return 'ERROR', str(src), f'解析失败: {e}', None
    if moov is None:
        return 'SKIP', str(src), '未找到 moov（非标准 MP4）', None
    if not replacements:
        skipped = [r.get('reason') for r in results if r.get('reason')]
        if skipped:
            return 'SKIP', str(src), '; '.join(skipped), None
        reasons = '; '.join(f"DTS {r.get('dts_s',0):.1f}s / PTS {r.get('pts_s',0):.1f}s / 时长 {r.get('declared_s',0):.1f}s（正常）" for r in results)
        return 'OK', str(src), reasons, None
    if args.check:
        r = results[0]
        return 'CORRUPT', str(src), f"需修复: DTS {r['dts_s']:.1f}s vs 时长 {r['declared_s']:.1f}s, 最大 ctts {r['max_ctts_s']:.1f}s", None

    if args.inplace:
        fd, tmp = tempfile.mkstemp(prefix='.mp4tsfix_', suffix='.mp4', dir=str(src.parent))
        os.close(fd)
        dst = tmp
    else:
        out_dir = Path(args.output_dir) if args.output_dir else src.parent
        out_dir.mkdir(parents=True, exist_ok=True)
        dst = str(out_dir / f'{src.stem}{args.suffix}.mp4')

    try:
        before_hash = mdat_digest(str(src))
        shift = write_repaired(str(src), dst, moov, replacements)
        after_hash = mdat_digest(dst)
        if before_hash != after_hash:
            raise RuntimeError('mdat 校验不一致，已中止')
        _, _, check_results, check_repl = inspect_file(dst)
        if check_repl:
            raise RuntimeError('修复后仍检测到异常时间戳')
        r = results[0]
        msg = (f"已修复: DTS {r['dts_s']:.1f}s -> {r['new_dts_s']:.1f}s, "
               f"最大 ctts {r['max_ctts_s']:.1f}s -> {r['new_max_ctts_s']:.3f}s")
        if shift:
            msg += f', moov 变化 {shift:+d} 字节'
        if args.inplace:
            if vault_runtime is not None and vault_runtime.root_of(src) is not None:
                raise RuntimeError('加密库内不支持原地修复（会把明文写回加密目录）')
            os.replace(dst, str(src))
            dst = str(src)
            msg += '（原地替换）'
        else:
            msg += f' -> {dst}'
        return 'FIXED', str(src), msg, dst
    except Exception as e:
        if args.inplace and os.path.exists(dst):
            os.remove(dst)
        return 'ERROR', str(src), f'写入失败: {e}', None


def collect_files(args):
    files = []
    for p in args.files:
        p = Path(p)
        if p.is_dir():
            files.extend(p.rglob('*') if args.recursive else p.glob('*'))
        elif p.exists():
            files.append(p)
        else:
            print(f'[WARN] 路径不存在: {p}', file=sys.stderr)
    if args.dir:
        d = Path(args.dir)
        if d.is_dir():
            files.extend(d.rglob('*') if args.recursive else d.glob('*'))
        else:
            print(f'[WARN] 目录不存在: {d}', file=sys.stderr)
    seen = set()
    out = []
    for p in files:
        if p.is_file() and p.suffix.lower() in VIDEO_EXTS and not p.name.startswith('.mp4tsfix_'):
            rp = p.resolve()
            if rp not in seen:
                seen.add(rp)
                out.append(p)
    return out


def main():
    ap = argparse.ArgumentParser(description='批量修复 MP4 中 DTS 被压扁 / ctts 异常放大的时间戳索引')
    ap.add_argument('files', nargs='*', help='MP4 文件或目录')
    ap.add_argument('--dir', '-d', help='要扫描的目录')
    ap.add_argument('-r', '--recursive', action='store_true', help='递归子目录')
    ap.add_argument('-o', '--output-dir', help='修复文件输出目录（默认同目录）')
    ap.add_argument('--suffix', default='_fixed', help='输出文件名后缀（默认 _fixed）')
    ap.add_argument('--inplace', action='store_true', help='原地修复（覆盖原文件，谨慎使用）')
    ap.add_argument('--check', action='store_true', help='仅检测，不修复')
    args = ap.parse_args()

    files = collect_files(args)
    if not files:
        ap.print_help()
        return 1
    counts = {}
    print(f'共扫描 {len(files)} 个 MP4 文件\n')
    for p in files:
        status, src, msg, _ = process_one(p, args)
        counts[status] = counts.get(status, 0) + 1
        print(f'[{status:7s}] {src}\n          {msg}')
    print('\n汇总: ' + ', '.join(f'{k}={v}' for k, v in counts.items()))
    return 1 if counts.get('ERROR') else 0


if __name__ == '__main__':
    sys.exit(main())
