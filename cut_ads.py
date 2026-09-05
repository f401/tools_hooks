#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cut_ads.py —— HLS(m3u8) 广告分片剔除工具
==========================================

功能:
  1. 显式剔除:  按分段序号 / 文件名区间剔除, 如 --cut 75-83
  2. 自动检测:  无需人工指定, 用多种信号自动找出"静态图片类"广告块:
       a) 固定时长连续片段 —— 广告分片常为固定 3.0s (正片时长不规则);
       b) EXT-X-DISCONTINUITY 包围 —— 广告块前后通常有断点标记;
       c) 内容指纹 —— md5 重复(同一支广告在片内重复投放)、首个 I 帧哈希、
          NAL 结构特征(静态画面: 3s 内仅 1 个 IDR/SPS/PPS, 帧率 25fps);
       d) 感知哈希 —— 若系统装有 ffmpeg, 提取首帧做 average-hash,
          可跨码率/编码匹配"相似图片"广告 (处理其他 m3u8 时复用签名库)。
  3. 签名学习:  --learn 把已知广告分片写入 ads_signatures.json,
                之后处理其他 m3u8 时自动加载并匹配, 识别相同广告。
  4. 批量处理:  传入"番剧名称/集数"根目录, 递归处理每个集数下的
                playlist.m3u8; 配合 --inplace 可直接覆盖原播放列表(自动备份)。

用法:
  python3 cut_ads.py <playlist.m3u8>                       # 自动检测并剔除
  python3 cut_ads.py <playlist.m3u8> --cut 75-83           # 显式剔除序号区间
  python3 cut_ads.py <playlist.m3u8> --cut seg_00075.ts-seg_00083.ts
  python3 cut_ads.py <playlist.m3u8> --cut 75-83,609-617   # 多个区间
  python3 cut_ads.py <playlist.m3u8> --learn seg_00075.ts seg_00076.ts ...
  python3 cut_ads.py <playlist.m3u8> --check-files --dry-run --verbose

  # 批量: 处理 番剧名称/集数/playlist.m3u8 结构下的所有集
  python3 cut_ads.py 番剧根目录 --inplace                 # 覆盖原文件(带备份)
  python3 cut_ads.py 番剧根目录 --dry-run                 # 先预览全部
  python3 cut_ads.py 番剧根目录 --pattern '*.m3u8'        # 自定义匹配文件名

常用选项:
  --out FILE           输出播放列表 (默认 <输入名>_clean.m3u8, 仅单文件模式)
  --inplace            直接覆盖原播放列表(自动生成 .bak.<时间戳> 备份)
  --pattern GLOB       批量模式下匹配的文件名(默认 playlist.m3u8)
  --ad-duration SEC    广告分片基准时长 (默认 3.0)
  --tolerance SEC      时长容差 (默认 0.005)
  --min-run N          最少连续广告分片数 (默认 3)
  --no-require-bracket 不要求 DISCONTINUITY 包围也可剔除(仅靠时长/内容证据)
  --check-files        检查本地 TS 内容指纹(md5/IDR 哈希/NAL 结构/重复投放)
  --signatures FILE    签名库文件 (默认 ads_signatures.json)
  --dry-run            只报告不写文件
  --verbose            详细输出
"""

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time

# ---------------------------------------------------------------------------
# m3u8 解析
# ---------------------------------------------------------------------------

# 播放列表级标签(应放在文件头部, 不属于任何分片)
HEADER_TAGS = (
    '#EXTM3U', '#EXT-X-VERSION', '#EXT-X-TARGETDURATION', '#EXT-X-MEDIA-SEQUENCE',
    '#EXT-X-PLAYLIST-TYPE', '#EXT-X-I-FRAMES-ONLY', '#EXT-X-INDEPENDENT-SEGMENTS',
    '#EXT-X-START', '#EXT-X-SESSION', '#EXT-X-CONTENT-STEERING', '#EXT-X-DEFINE',
    '#EXT-X-SERVER-CONTROL', '#EXT-X-SKIP', '#EXT-X-PRELOAD-HINT', '#EXT-X-PART-INF',
    '#EXT-X-RENDITION-REPORT',
)


def parse_playlist(text):
    """把播放列表解析成 (header, entries, trailing)。

    entries: [{'uri':str, 'dur':float|None, 'tags':[原始行...], 'line':int}]
    tags 采用 HLS "next applies" 语义: 分段前面的所有 # 行都属于该分段
    (EXTINF / EXT-X-DISCONTINUITY / EXT-X-KEY / EXT-X-MAP 等)。
    trailing: 最后一个分片之后的悬挂标签(如 #EXT-X-ENDLIST), 输出时放文件末尾。
    """
    header = []
    entries = []
    pending = []
    in_preamble = True
    for lineno, raw in enumerate(text.splitlines()):
        line = raw.strip()
        if not line:
            continue
        if line.startswith('#'):
            if in_preamble:
                if line.startswith(HEADER_TAGS):
                    header.append(raw)
                    continue
                in_preamble = False  # 分片级标签, 归属下一个分片
            pending.append(raw)
            continue
        # 分段 URI
        in_preamble = False
        dur = None
        for t in reversed(pending):
            ts = t.strip()
            if ts.startswith('#EXTINF'):
                m = re.match(r'#EXTINF:\s*([\d.]+)', ts)
                if m:
                    dur = float(m.group(1))
                break
        entries.append({'uri': line, 'dur': dur, 'tags': pending[:], 'line': lineno})
        pending = []
    return header, entries, pending  # 剩余 pending 即文件末尾标签(如 ENDLIST)


def resolve_local(playlist_path, uri):
    """把本地相对 URI 解析为文件路径; URL 或不存在返回 None。"""
    if re.match(r'^https?://', uri, re.I):
        return None
    base = os.path.dirname(os.path.abspath(playlist_path)) if playlist_path else '.'
    p = uri if os.path.isabs(uri) else os.path.join(base, uri)
    return p if os.path.isfile(p) else None


# ---------------------------------------------------------------------------
# 内容指纹 (仅用标准库; 可选 ffmpeg 做首帧感知哈希)
# ---------------------------------------------------------------------------

def file_md5(path):
    h = hashlib.md5()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def nal_counts(path):
    """扫描 H.264 NAL 头, 统计 IDR(5)/SPS(7)/PPS(8)/AUD(9) 数量。"""
    with open(path, 'rb') as f:
        data = f.read()
    n = len(data)
    idr = sps = pps = aud = 0
    pos = 0
    SC4, SC3 = b'\x00\x00\x00\x01', b'\x00\x00\x01'
    while pos < n - 4:
        i4 = data.find(SC4, pos, n - 3)
        i3 = data.find(SC3, pos, n - 2)
        if i4 < 0 and i3 < 0:
            break
        if i4 >= 0 and (i3 < 0 or i4 <= i3):
            t = data[i4 + 4] & 0x1f
            pos = i4 + 4
        else:
            t = data[i3 + 3] & 0x1f
            pos = i3 + 3
        if t == 5:
            idr += 1
        elif t == 7:
            sps += 1
        elif t == 8:
            pps += 1
        elif t == 9:
            aud += 1
    return {'idr': idr, 'sps': sps, 'pps': pps, 'aud': aud}


def first_idr_sha1(path):
    """取第一个 IDR(关键帧) NAL 载荷的 sha1, 作为画面内容指纹。"""
    with open(path, 'rb') as f:
        data = f.read()
    n = len(data)
    pos = 0
    SC4, SC3 = b'\x00\x00\x00\x01', b'\x00\x00\x01'
    while pos < n - 4:
        i4 = data.find(SC4, pos, n - 3)
        i3 = data.find(SC3, pos, n - 2)
        if i4 < 0 and i3 < 0:
            return None
        if i4 >= 0 and (i3 < 0 or i4 <= i3):
            t = data[i4 + 4] & 0x1f
            start = i4 + 4
        else:
            t = data[i3 + 3] & 0x1f
            start = i3 + 3
        if t == 5:
            end = data.find(SC3, start)
            if end < 0:
                end = n
            return hashlib.sha1(data[start:end]).hexdigest()
        pos = start
    return None


def ffmpeg_frame_hash(path, size=16):
    """若系统装有 ffmpeg: 提取首帧缩到 size×size 灰度, 返回 average-hash。
    用于跨编码/码率匹配"相似图片"广告。无 ffmpeg 时返回 None。"""
    try:
        p = subprocess.run(
            ['ffmpeg', '-v', 'error', '-i', path, '-frames:v', '1',
             '-vf', 'scale=%d:%d' % (size, size),
             '-f', 'rawvideo', '-pix_fmt', 'gray', '-'],
            capture_output=True, timeout=60)
        if p.returncode == 0 and len(p.stdout) == size * size:
            buf = p.stdout
            mean = sum(buf) / len(buf)
            bits = [1 if b > mean else 0 for b in buf]
            return ''.join(str(b) for b in bits)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def hamming(a, b):
    if not a or not b or len(a) != len(b):
        return 1 << 30
    return sum(x != y for x, y in zip(a, b))


def static_image_score(nal, dur):
    """静态画面(图片广告)结构分数: 帧率≈25fps 且 3s 内仅 1 个 IDR/SPS/PPS。
    返回 0~1。此信号单独使用有误报, 需与固定时长/包围等信号联合使用。"""
    if not dur or dur <= 0 or not nal or not nal.get('aud'):
        return 0.0
    fr = nal['aud'] / dur
    if 20 <= fr <= 27 and 1 <= nal['idr'] <= 2 and nal['sps'] <= 2 and nal['pps'] <= 2:
        return 1.0
    return 0.0


# ---------------------------------------------------------------------------
# 广告块检测
# ---------------------------------------------------------------------------

def find_duration_runs(entries, ad_dur, tol, min_run):
    """找出时长≈ad_dur 且长度≥min_run 的连续片段区间 [start, end](含)。"""
    runs = []
    n = len(entries)
    i = 0
    while i < n:
        if entries[i]['dur'] is not None and abs(entries[i]['dur'] - ad_dur) <= tol:
            j = i
            while j < n and entries[j]['dur'] is not None and abs(entries[j]['dur'] - ad_dur) <= tol:
                j += 1
            if j - i >= min_run:
                runs.append([i, j - 1])
            i = j
        else:
            i += 1
    return runs


def expand_tail(entries, end, ad_dur):
    """把短尾巴(如 2.04s 的收尾分片)并入广告块末尾。
    规则: 紧跟其后、无 DISCONTINUITY 开头、且时长 ≤ ad_dur*0.9 的片段。"""
    e = end
    while e + 1 < len(entries):
        nx = entries[e + 1]
        if any('DISCONTINUITY' in t for t in nx['tags']):
            break
        if nx['dur'] is not None and nx['dur'] <= ad_dur * 0.9:
            e += 1
        else:
            break
    return e


def is_bracketed(entries, s, e):
    """广告块是否被 EXT-X-DISCONTINUITY 包围。"""
    opener = any('DISCONTINUITY' in t for t in entries[s]['tags'])
    closer = False
    if e + 1 < len(entries):
        closer = any('DISCONTINUITY' in t for t in entries[e + 1]['tags'])
    return opener and closer


def gather_content_evidence(entries, playlist_path, indices, sig_db, verbose=False):
    """为给定片段集合计算内容证据, 返回 {idx: [证据...]}。"""
    ev = {}
    md5_map = {}
    all_files = {}
    for i, ent in enumerate(entries):
        p = resolve_local(playlist_path, ent['uri'])
        all_files[i] = p

    cand = [i for i in indices if all_files.get(i)]
    if not cand:
        return ev
    # 1) md5 全表(找重复投放的广告)
    md5_of = {}
    for i, p in all_files.items():
        if p:
            try:
                h = file_md5(p)
                md5_of[i] = h
                md5_map.setdefault(h, []).append(i)
            except OSError:
                pass
    # 2) 候选段的 IDR 哈希 / NAL 结构 / 帧哈希
    for i in cand:
        p = all_files[i]
        try:
            sha = first_idr_sha1(p)
            nal = nal_counts(p)
            dur = entries[i]['dur']
        except OSError:
            continue
        marks = []
        md5h = md5_of.get(i)
        # 重复投放: 同一 md5 出现在 ≥2 个不同位置
        if len(md5_map.get(md5h, [])) >= 2:
            marks.append('重复内容(同广告多次投放)')
        # IDR 哈希命中签名库
        if sha and sig_db and any(s.get('idr_sha1') == sha for s in sig_db):
            marks.append('IDR帧哈希命中广告签名库')
        # md5 命中签名库
        if sig_db and any(s.get('md5') == md5h for s in sig_db):
            marks.append('md5命中广告签名库')
        # 静态画面结构
        if static_image_score(nal, dur) >= 1.0:
            marks.append('静态画面结构(1个IDR/SPS/PPS, ~25fps)')
        # ffmpeg 帧哈希: 与签名库比较汉明距离
        if sig_db and any(s.get('frame_hash') for s in sig_db):
            fh = ffmpeg_frame_hash(p)
            if fh:
                for s in sig_db:
                    if s.get('frame_hash') and hamming(fh, s['frame_hash']) <= 0.05 * len(fh):
                        marks.append('首帧感知哈希相似(跨编码匹配)')
                        break
        if marks:
            ev[i] = marks
            if verbose:
                print('    [content] %-18s %s' % (entries[i]['uri'], '; '.join(marks)))
    return ev


def detect_ad_blocks(entries, args, sig_db):
    """自动检测广告块, 返回 [(start, end, reason)]。"""
    runs = find_duration_runs(entries, args.ad_duration, args.tolerance, args.min_run)
    if not runs:
        return []
    cand_idx = set()
    for s, e in runs:
        e2 = expand_tail(entries, e, args.ad_duration)
        for k in range(s, e2 + 1):
            cand_idx.add(k)

    evidence = {}
    if args.check_files:
        evidence = gather_content_evidence(entries, args.playlist, cand_idx, sig_db,
                                           verbose=args.verbose)

    blocks = []
    for s, e in runs:
        e2 = expand_tail(entries, e, args.ad_duration)
        bracketed = is_bracketed(entries, s, e2)
        has_ev = any(k in evidence for k in range(s, e2 + 1))
        if bracketed:
            reason = 'DISCONTINUITY包围' + (' + 内容证据' if has_ev else '')
        elif has_ev:
            reason = '内容证据(无DIS包围)'
        elif args.no_require_bracket:
            reason = '固定时长连续片段(无DIS、无内容证据, 低置信)'
        else:
            if args.verbose:
                print('  [skip] 区间 %d-%d 未被DIS包围且无内容证据, 跳过' % (s, e2))
            continue
        blocks.append((s, e2, reason))
    return blocks


# ---------------------------------------------------------------------------
# 签名学习
# ---------------------------------------------------------------------------

def learn_signatures(files, ad_duration, sig_path):
    samples = []
    for f in files:
        if not os.path.isfile(f):
            print('  [warn] 文件不存在, 跳过: %s' % f)
            continue
        try:
            nal = nal_counts(f)
            sha = first_idr_sha1(f)
            fh = ffmpeg_frame_hash(f)
        except OSError as exc:
            print('  [warn] 读取失败 %s: %s' % (f, exc))
            continue
        samples.append({
            'file': os.path.basename(f),
            'size': os.path.getsize(f),
            'md5': file_md5(f),
            'idr_sha1': sha,
            'frame_hash': fh,
            'nal': nal,
            'dur': ad_duration,
        })
    if not samples:
        print('没有学到任何广告签名。')
        return
    db = {'format': 1, 'ad_duration': ad_duration,
          'learned_at': __import__('time').strftime('%Y-%m-%d %H:%M:%S'),
          'samples': samples}
    with open(sig_path, 'w', encoding='utf-8') as f:
        json.dump(db, f, ensure_ascii=False, indent=2)
    print('已将 %d 个广告分片签名写入 %s' % (len(samples), sig_path))
    if samples and samples[0].get('frame_hash'):
        print('(已启用 ffmpeg 首帧感知哈希, 可跨编码匹配相似图片广告)')
    elif samples and samples[0].get('frame_hash') is None:
        print('(未检测到 ffmpeg, 跳过首帧感知哈希; 仅保留 md5/IDR 哈希精确匹配)')


def load_signatures(sig_path):
    try:
        with open(sig_path, encoding='utf-8') as f:
            db = json.load(f)
        return db.get('samples', [])
    except (OSError, ValueError):
        return []


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------

def render_clean_playlist(header, entries, removed, trailing):
    removed = set(removed)
    out = list(header)
    for i, ent in enumerate(entries):
        if i in removed:
            continue
        out.extend(ent['tags'])
        out.append(ent['uri'])
    out.extend(trailing)
    return '\n'.join(out) + '\n'


def resolve_cut_ranges(cut_specs, entries):
    """把 --cut 参数解析成片段下标集合。
    支持: "75-83" "seg_00075.ts-seg_00083.ts" "75,609-617"。"""
    idx = set()
    for spec in cut_specs:
        for part in spec.split(','):
            part = part.strip()
            if not part:
                continue
            m = re.match(r'^(?:seg_)?(\d+)(?:\.ts)?-(?:seg_)?(\d+)(?:\.ts)?$', part)
            if m:
                a, b = int(m.group(1)), int(m.group(2))
                lo, hi = min(a, b), max(a, b)
                # 优先按文件名数字后缀匹配
                names = {ent['uri']: i for i, ent in enumerate(entries)}
                got = [i for uri, i in names.items()
                       if re.match(r'^seg_%05d\.ts$' % lo, uri) or
                       re.match(r'^seg_%05d\.ts$' % hi, uri)]
                if len(got) == 2:
                    for k in range(lo, hi + 1):
                        for i, ent in enumerate(entries):
                            if re.match(r'^seg_%05d\.ts$' % k, ent['uri']):
                                idx.add(i)
                else:
                    idx.update(range(lo, hi + 1))
            else:
                # 单个数
                m2 = re.match(r'^(?:seg_)?(\d+)(?:\.ts)?$', part)
                if m2:
                    k = int(m2.group(1))
                    hit = [i for i, ent in enumerate(entries)
                           if re.match(r'^seg_%05d\.ts$' % k, ent['uri'])]
                    idx.add(hit[0] if hit else k)
                else:
                    raise SystemExit('无法解析 --cut 区间: %s' % part)
    return sorted(idx)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def collect_playlists(root, pattern):
    """递归收集根目录下匹配 pattern 的播放列表文件(按路径排序)。"""
    files = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in fnmatch.filter(filenames, pattern):
            files.append(os.path.join(dirpath, fn))
    return sorted(files)


def backup_file(path):
    """生成带时间戳的备份: <文件>.bak.<时间戳> (同秒冲突自动加序号)。"""
    ts = time.strftime('%Y%m%d-%H%M%S')
    bak = '%s.bak.%s' % (path, ts)
    n = 1
    while os.path.exists(bak):
        bak = '%s.bak.%s.%d' % (path, ts, n)
        n += 1
    shutil.copy2(path, bak)
    return bak


def process_one(playlist, args, sig_db, quiet=False):
    """处理单个播放列表。返回 (剔除分片数, 输出路径或None, 剔除秒数)。"""
    try:
        with open(playlist, encoding='utf-8', errors='replace') as f:
            text = f.read()
    except OSError as exc:
        print('  [error] 读取失败: %s' % exc)
        return 0, None, 0.0
    header, entries, trailing = parse_playlist(text)
    if not quiet:
        print('解析 %s: %d 个分片, 总时长约 %.1f 分钟' %
              (playlist, len(entries), sum(e['dur'] or 0 for e in entries) / 60))

    # ---- 确定要剔除的分片 ---------------------------------------------
    removed = []
    reasons = {}
    if args.cut:
        removed = resolve_cut_ranges(args.cut, entries)
        reasons = {i: '显式指定 --cut' for i in removed}
    else:
        blocks = detect_ad_blocks(entries, args, sig_db)
        for s, e, reason in blocks:
            removed.extend(range(s, e + 1))
            for k in range(s, e + 1):
                reasons[k] = reason

    removed = sorted(set(removed))
    if not removed:
        if not quiet:
            print('未检测到广告块。')
        return 0, None, 0.0

    # ---- 报告 ---------------------------------------------------------
    cut_sec = sum(entries[i]['dur'] or 0 for i in removed)
    if not quiet:
        print('剔除 %d 个分片(%.1f 秒 / %.2f 分钟):' % (len(removed), cut_sec, cut_sec / 60))
        blocks_report = []
        cur = [removed[0], removed[0]]
        for i in removed[1:]:
            if i == cur[1] + 1:
                cur[1] = i
            else:
                blocks_report.append(cur)
                cur = [i, i]
        blocks_report.append(cur)
        for s, e in blocks_report:
            if s == e:
                rng = '%d (%s)' % (s, entries[s]['uri'])
            else:
                rng = '%d-%d (%s .. %s)' % (s, e, entries[s]['uri'], entries[e]['uri'])
            print('  [%s] %s  <- %s' % ('已剔除' if not args.dry_run else '将剔除', rng, reasons[s]))

    if args.dry_run:
        return len(removed), None, cut_sec

    # ---- 写出 ---------------------------------------------------------
    if args.inplace:
        bak = backup_file(playlist)
        out_path = playlist
    else:
        bak = None
        out_path = args.out or re.sub(r'\.m3u8$', '', playlist) + '_clean.m3u8'
    new_text = render_clean_playlist(header, entries, removed, trailing)
    with open(out_path, 'w', encoding='utf-8') as f:
        f.write(new_text)
    n_remain = len(entries) - len(removed)
    remain_sec = sum(e['dur'] or 0 for i, e in enumerate(entries) if i not in removed)
    if not quiet:
        if bak:
            print('已写入 %s (备份: %s, %d 个分片, 剔除后 %.1f 分钟)' %
                  (out_path, bak, n_remain, remain_sec / 60))
        else:
            print('已写入 %s (%d 个分片, 剔除后 %.1f 分钟)' %
                  (out_path, n_remain, remain_sec / 60))
    return len(removed), out_path, cut_sec


def main(argv=None):
    ap = argparse.ArgumentParser(
        description='HLS(m3u8) 广告分片剔除工具(可自动识别静态图片类广告)',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__)
    ap.add_argument('target',
                    help='m3u8 文件路径, 或番剧根目录(批量递归处理各集 playlist.m3u8)')
    ap.add_argument('--out', help='输出文件(默认 <输入名>_clean.m3u8, 仅单文件模式)')
    ap.add_argument('--inplace', action='store_true',
                    help='直接覆盖原播放列表(自动生成 .bak.<时间戳> 备份)')
    ap.add_argument('--pattern', default='playlist.m3u8',
                    help='批量模式匹配的文件名(默认 playlist.m3u8, 如 --pattern \'*.m3u8\')')
    ap.add_argument('--cut', action='append', default=[],
                    help='显式剔除区间, 如 75-83 或 seg_00075.ts-seg_00083.ts(可多次)')
    ap.add_argument('--learn', nargs='+', default=[], metavar='TS',
                    help='学习已知广告分片签名(可接多个文件/通配符展开)')
    ap.add_argument('--signatures', default='ads_signatures.json',
                    help='广告签名库文件(默认 ads_signatures.json)')
    ap.add_argument('--ad-duration', type=float, default=3.0,
                    help='广告分片基准时长秒(默认 3.0)')
    ap.add_argument('--tolerance', type=float, default=0.005,
                    help='时长容差秒(默认 0.005)')
    ap.add_argument('--min-run', type=int, default=3,
                    help='最少连续广告分片数(默认 3)')
    ap.add_argument('--no-require-bracket', action='store_true',
                    help='不要求 DISCONTINUITY 包围也剔除(仅靠时长/内容证据)')
    ap.add_argument('--check-files', action='store_true',
                    help='检查本地 TS 内容指纹(md5/IDR哈希/NAL结构/重复投放)')
    ap.add_argument('--dry-run', action='store_true', help='只报告不写文件')
    ap.add_argument('--verbose', action='store_true', help='详细输出')
    args = ap.parse_args(argv)

    if not os.path.exists(args.target):
        raise SystemExit('路径不存在: %s' % args.target)
    if args.out and os.path.isdir(args.target):
        raise SystemExit('--out 仅用于单文件模式; 批量模式请用 --inplace 或默认 *_clean.m3u8')

    # ---- 学习模式 -----------------------------------------------------
    if args.learn:
        print('学习广告签名...')
        learn_signatures(args.learn, args.ad_duration, args.signatures)
        return 0

    sig_db = load_signatures(args.signatures) if os.path.isfile(args.signatures) else []
    if sig_db:
        print('已加载广告签名库: %s (%d 个样本)' % (args.signatures, len(sig_db)))

    # ---- 单文件模式 ---------------------------------------------------
    if os.path.isfile(args.target):
        process_one(args.target, args, sig_db)
        return 0

    # ---- 批量模式: 番剧名称/集数/playlist.m3u8 ------------------------
    playlists = collect_playlists(args.target, args.pattern)
    if not playlists:
        print('目录 %s 下未找到匹配 %s 的播放列表。' % (args.target, args.pattern))
        return 1
    print('批量处理 %s: 找到 %d 个播放列表' % (args.target, len(playlists)))
    total_removed = total_sec = 0
    ok = fail = 0
    for i, pl in enumerate(playlists, 1):
        rel = os.path.relpath(pl, args.target)
        print('\n[%d/%d] %s' % (i, len(playlists), rel))
        try:
            n, _out, cut_sec = process_one(pl, args, sig_db, quiet=True)
        except Exception as exc:  # 单集失败不影响后续
            print('  [error] %s' % exc)
            fail += 1
            continue
        if n:
            ok += 1
            total_removed += n
            total_sec += cut_sec
            if args.dry_run:
                print('  将剔除 %d 个分片(%.1f 秒)' % (n, cut_sec))
            else:
                print('  剔除 %d 个分片(%.1f 秒) -> %s' % (n, cut_sec, _out or '(未写出)'))
        else:
            print('  未检测到广告块')
    print('\n完成: 共 %d 个播放列表, 剔除广告 %d 个, 未发现 %d 个, 失败 %d 个; 共剔除 %d 个分片(%.1f 秒)' %
          (len(playlists), ok, len(playlists) - ok - fail, fail, total_removed, total_sec))
    return 0 if fail == 0 else 2


if __name__ == '__main__':
    sys.exit(main())
