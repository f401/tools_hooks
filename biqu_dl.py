#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
通用小说站下载器（curl 高速引擎，适配 biqusa / 爱曲小说 系同模板站点）

用法:
    python3 biqu_dl.py <目录页URL> [选项]

选项:
    -o, --out DIR      输出目录（也可用环境变量 NOVEL_OUT；不指定则自动挑可写目录）
    -w, --workers N    并发连接数（默认 8）
    --merge            额外生成全书合并 txt
    --start/--end N    只下第 N~M 章
    --min-size N       正文最小字节，低于视为失败（默认 150）
    --ua STRING        自定义 User-Agent
    --chapter-name FMT 章节文件名模板（默认 {i:04d}_{title}.txt）

示例（URL 换成你要下的书）:
    python3 biqu_dl.py "<书本目录页URL>" -w 12 --merge
    NOVEL_OUT=/某个可写目录 python3 biqu_dl.py "<书本目录页URL>"

特性:
  * curl 多路复用并发（python 自带 TLS 指纹会被「安全验证」WAF 拦）
  * 自动跟随目录分页、单章内部分页（xxx_2.html / xxx_3.html）
  * 每章一个 txt：NNNN_章名.txt，断点续传，失败写 _failed.json
  * 正文清洗 + 断句拼接（站点把一句话拆成多个 <p> 的情况）
  * 不硬编码本地路径：输出目录来自 -o / NOVEL_OUT / 运行时探测
  * 站点解析规则集中在源码顶部 CFG 常量里，换站直接改那一处
  * 抓取失败/正文被截断会按「第 N 章 章名 —— 原因」提示，并自动重试
"""
import subprocess, tempfile, shutil, random, re, os, sys, json, html, time, argparse, glob
import urllib.parse

UA = os.environ.get("NOVEL_UA") or (
    "Mozilla/5.0 (Linux; Android 12; Pixel 6) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36")

# 站点解析规则：默认值适配 biqusa 系模板，可用 -c config.json 覆盖任意一项
CFG = {
    "toc_block_re": r'<div class="recommend">(.*?)(?=<div class="recommend">|</body>)',
    "toc_h2_re": r"<h2>(.*?)</h2>",
    "toc_chapter_re": r'<a[^>]+href="([^"]+\.(?:html?|shtml))"[^>]*>(.*?)</a>',
    "title_ok_re": (r"^(第\s*[0-9一二三四五六七八九十百千零〇两]{1,8}\s*[章节回卷篇]|番外|序[章言]|序$|"
                    r"引子|楔子|尾声|终章|后记|前言|Chapter)"),
    "toc_skip_re": (r"(阅读记录|加入书架|我的书架|首页|电脑版|网站地图|上一页|下一页|"
                    r"限时|半价|活动~|新书发布|实体消息|实体书|开售|晚7点|剧本杀|"
                    r"求月票|推荐票|加群|QQ群|公告)"),
    "content_res": [r'<div[^>]+id="chaptercontent"', r'<div[^>]+id="content"',
                    r'<div[^>]+class="[^"]*Readarea'],
    "next_re": r'<a[^>]+id="pt_next"[^>]*href="([^"]+)"',
    "title_re": r'<h1[^>]*class="[^"]*title[^"]*"[^>]*>(.*?)</h1>',
    "page_query_re": r"(_\d+)?\.html?$",
    "junk_re": (r"(温馨提示|请勿开启浏览器阅读模式|请勿依赖搜索访问|本章未完|点击下一页继续阅读|"
                r"手机版阅读网址|记住本站|加入书签|投推荐票|求月票|百度搜索|一秒记住|"
                r"最新网址|备用网址|app下载|请收藏本站|内容加载失败|章节错误|安全验证)"),
}


JUNK = re.compile(CFG["junk_re"])


AD_RE = re.compile(r"无弹窗|更新快|最快更新|必应|首发网址|全网最|本站网站|请记住本站|"
                   r"请记住本书|首发域名|笔趣阁|爱曲|手机版阅读|新域名|一秒记住")
SENT_END = "。！？…”』」）)"


def strip_ads(text):
    """清掉站点插进正文的广告句（含插字变体 更`新快无-弹*\窗）"""
    if not text:
        return text
    k = text.find("<!-up")
    if k >= 0:
        text = text[:k]
    m = AD_RE.search(text)
    if not m:                                  # 去噪后再找一次
        chars, idx = [], []
        for i, ch in enumerate(text):
            if re.match(r"[\u4e00-\u9fffA-Za-z0-9]", ch):
                chars.append(ch)
                idx.append(i)
        m2 = AD_RE.search("".join(chars))
        if m2:
            pos = idx[m2.start()]
            cut = max((text.rfind(p, 0, pos) for p in SENT_END), default=-1)
            return text[:cut + 1].strip() if cut >= 0 else ""
    else:
        cut = max((text.rfind(p, 0, m.start()) for p in SENT_END), default=-1)
        return text[:cut + 1].strip() if cut >= 0 else ""
    if not re.search(r"[\u4e00-\u9fffA-Za-z]", text):
        return ""                            # 纯数字/符号水印，如 39314564.
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    junk = len(re.findall(r"[|*`\\^~<>=/]", text))
    if not cjk and junk:
        return ""
    if junk >= 2 and cjk < 6:
        return ""
    return text


MARK_RE = re.compile(r"<!-\s*up\s*\d*\s*-?>?|<!\s*-{1,2}\s*[a-z]*\s*\d*\s*-?>")


PAGEINFO_RE = re.compile(r"[（(]\s*\d+\s*/\s*\d+\s*[）)]\s*[,，]?\s*点击下一页继续阅读。?")
PAGEINFO_TAIL = re.compile(r"[（(]\s*\d+\s*/\s*\d+\s*[）)]\s*$")


def clean(s):
    s = MARK_RE.sub("", s)
    s = PAGEINFO_RE.sub("", s)
    s = PAGEINFO_TAIL.sub("", s.rstrip()).rstrip()
    s = re.sub(r"<script.*?</script>", "", s, flags=re.S | re.I)
    s = re.sub(r"<!--.*?-->", "", s, flags=re.S)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    # 先解实体（站点会把标签二次转义成 &lt;/span&gt;），再清标签
    s = html.unescape(html.unescape(s))
    s = s.replace("&nbsp;", " ")
    s = re.sub(r"<[^>]+>", "", s)
    # 残缺标签：<br<、</span>、<p 等（缺右尖括号或被插入随机字的）
    s = re.sub(r"<\s*/?\s*(?:br|p|div|span|font|a|img|script|strong|em|u|i|b|hr|li|ul|"
               r"table|td|tr|center)\b[^<>\n\u4e00-\u9fff]{0,20}>?", "", s, flags=re.I)
    # 与中文/日文假名相邻的孤立尖括号
    s = re.sub(r"[<>](?=[^\x00-\x7f])|(?<=[^\x00-\x7f])[<>]", "", s)
    s = s.replace("\u200b", "").replace("\ufeff", "").replace("\xa0", " ")
    return s.strip()


BAD = r'[\\/:*?"<>|\r\n\t]'


def safe(name, maxlen=50):
    n = re.sub(BAD, " ", name)
    n = re.sub(r"\s+", " ", n).strip().strip(".")
    return (n[:maxlen].strip() or "untitled")


def meta(page, prop):
    pats = [r'<meta[^>]+(?:property|name)="%s"[^>]+content="([^"]*)"',
            r'<meta[^>]+content="([^"]*)"[^>]+(?:property|name)="%s"']
    for p in pats:
        m = re.search(p % re.escape(prop), page)
        if m:
            return clean(m.group(1))
    return ""


CONT_RE = re.compile(r"^\d+_\d+\.s?html?$")


def is_cont(url):
    return bool(CONT_RE.match(url.rstrip("/").split("/")[-1].split("?")[0]))


def base_of(url):
    """去掉分页后缀与扩展名：.../2267299.html 与 .../2267299_2.html -> .../2267299"""
    return re.sub(CFG["page_query_re"], "", url)


def div_block(page, marker_re):
    a = re.search(marker_re, page)
    if not a:
        return ""
    start = a.start()
    depth = 0
    for mm in re.finditer(r"<(/?)div\b", page[start:]):
        depth += -1 if mm.group(1) else 1
        if depth == 0:
            return page[start:start + mm.end()]
    return page[start:]


NAME = {"chapter": "{i:04d}_{title}.txt",
        "toc": "目录.md",
        "merge": "{book}_全文合并.txt",
        "failed": "_failed.json"}


def fname(kind, **kw):
    return NAME[kind].format(**kw)


def ensure_dir(path):
    """建目录并验证可写，失败返回 False"""
    try:
        os.makedirs(path, exist_ok=True)
        t = os.path.join(path, ".wtest")
        with open(t, "w") as f:
            f.write("1")
        os.remove(t)
        return True
    except OSError:
        return False


def pick_out_dir(want, book):
    """可写目录优先级：-o 参数 -> NOVEL_OUT 环境变量 -> 当前目录 -> 家目录 -> 系统临时目录"""
    cands = []
    for w in (want, os.environ.get("NOVEL_OUT")):
        if w:
            cands.append(os.path.abspath(os.path.expanduser(w)))
    cands += [os.path.join(os.getcwd(), safe(book, 40)),
              os.path.join(os.path.expanduser("~"), safe(book, 40)),
              os.path.join(tempfile.gettempdir(), safe(book, 40))]
    for c in cands:
        if ensure_dir(c):
            if want and os.path.abspath(want) != c:
                print("[提示] %s 不可写，自动改到 %s" % (want, c), file=sys.stderr)
            return c
    raise SystemExit("没有可写的输出目录，请用 -o 指定一个可写路径")


class Curl:
    """curl 批量下载：一次调用多个 URL，连接复用 + 并行"""
    def __init__(self, referer="", parallel=8, timeout=25, batch=40):
        self.reasons = {}          # url -> 被丢弃的原因
        self.referer = referer
        self.parallel = parallel
        self.batch = batch          # 单次 curl 调用最多带多少个 URL
        self.timeout = timeout

    def fetch(self, urls, tmpdir=None):
        """返回 {url: html}；失败/验证页不含在内。按 batch 切片，避免一次性请求过多被限速"""
        urls = list(dict.fromkeys(urls))
        if not urls:
            return {}
        out = {}
        for i in range(0, len(urls), self.batch):
            out.update(self._fetch_one(urls[i:i + self.batch], tmpdir))
            if i + self.batch < len(urls):
                time.sleep(0.15)
        return out

    def _fetch_one(self, urls, tmpdir=None):
        own = tmpdir is None
        tmpdir = tmpdir or tempfile.mkdtemp(prefix="dl_")
        conf = os.path.join(tmpdir, "_curl.conf")
        mapping = {}
        with open(conf, "w", encoding="utf-8") as f:
            for i, u in enumerate(urls):
                out = os.path.join(tmpdir, "%05d.html" % i)
                mapping[u] = out
                f.write('url = "%s"\noutput = "%s"\n' % (u.replace('"', "%22"), out))
        cmd = ["curl", "-sS", "-K", conf, "-Z", "--parallel-max", str(self.parallel),
               "-m", str(self.timeout), "-A", UA, "--compressed"]
        if self.referer:
            cmd += ["-e", self.referer]
        try:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=max(180, int(self.timeout * 2 + len(urls) * 2.0)))
        except Exception:
            pass
        got = {}
        for u, p in mapping.items():
            if os.path.exists(p) and os.path.getsize(p) > 400:
                with open(p, encoding="utf-8", errors="replace") as f:
                    t = f.read()
                if "安全验证" in t:
                    self.reasons[u] = "站点返回安全验证页"
                elif "</html>" not in t:
                    self.reasons[u] = "响应不完整（缺少 </html>）"
                elif "<title>" not in t:
                    self.reasons[u] = "响应异常（无 <title>）"
                else:
                    got[u] = t
                    self.reasons.pop(u, None)
                os.remove(p)
            elif os.path.exists(p):
                self.reasons[u] = "响应过短/空响应（疑似限速）"
                os.remove(p)
        if own:
            shutil.rmtree(tmpdir, ignore_errors=True)
        return got

    def fetch_retry(self, urls, rounds=4, progress=""):
        """带「安全验证」重试的批量抓取"""
        todo, out = list(dict.fromkeys(urls)), {}
        for r in range(rounds):
            if not todo:
                break
            if r:
                time.sleep(0.8 + 0.4 * r)
            out.update(self.fetch(todo))
            todo = [u for u in todo if u not in out]
            if todo and progress:
                print("  %s 重试第%d轮，剩余 %d" % (progress, r + 1, len(todo)), flush=True)
        return out


# ---------------------------------------------------------------- 目录
def parse_toc(cl, book_url):
    """抓目录：按站点下拉框标注的“a - b章”校验每页条数，缺条就重抓"""
    got = cl.fetch_retry([book_url], rounds=3, progress="目录")
    if book_url not in got:
        raise RuntimeError("目录页抓取失败（连续被拦截/限流）")
    first = got[book_url]

    pages = [(book_url, 0)]
    for v, a_, b_ in re.findall(
            r'<option[^>]+value="([^"]*xs/[^"]+)"[^>]*>\s*(\d+)\s*-\s*(\d+)', first):
        pages.append((urllib.parse.urljoin(book_url, v), int(b_) - int(a_) + 1))
    if len(pages) > 1:
        pages[0] = (book_url, int(re.search(r'>\s*(\d+)\s*-\s*\d+',
                                            first).group(1)) - 1)

    skip = re.compile(CFG["toc_skip_re"])
    okname = re.compile(CFG["title_ok_re"], re.I)

    def extract(page, path):
        out, seen = [], set()
        for blk in re.findall(CFG["toc_block_re"], page, re.S):
            h2 = re.search(CFG["toc_h2_re"], blk, re.S)
            title = clean(h2.group(1)) if h2 else ""
            if "最新章节" in title:
                continue
            if not title and len(pages) == 1:
                pass
            for u, t in re.findall(CFG["toc_chapter_re"], blk, re.S):
                name = clean(t)
                if not name or skip.search(name):
                    continue
                full = urllib.parse.urljoin(path, u)
                if not re.search(r"/\d+\.s?html?$", full.split("?")[0]):
                    continue
                if full in seen:
                    continue
                seen.add(full)
                out.append((full, name))
        return out

    # 一次性并发抓所有目录分页
    paths = [p for p, _ in pages]
    got.update(cl.fetch_retry([p for p in paths if p not in got], rounds=2, progress="目录"))
    parse_pages = {p: extract(got.get(p, ""), p) for p in paths}

    for rnd in range(3):                     # 只补抓条数不够的分页
        short = [(p, e) for p, e in pages if e and len(parse_pages.get(p, [])) < e]
        if not short:
            break
        more = cl.fetch_retry([p for p, _ in short], progress="目录补抓%d" % (rnd + 1))
        for p, e in short:
            if p in more:
                cur = extract(more[p], p)
                if len(cur) > len(parse_pages.get(p, [])):
                    parse_pages[p] = cur

    items, seen = [], set()
    for path, expect in pages:
        best = parse_pages.get(path, [])
        if expect and len(best) < expect:
            print("目录页 %s 只拿到 %d/%d 条（站点本身缺项）" % (path, len(best), expect),
                  flush=True)
        for full, name in best:
            if full in seen:
                continue
            seen.add(full)
            items.append((full, name))

    if items:
        ratio = sum(1 for _, n in items if okname.search(n)) / len(items)
        if ratio >= 0.9:
            kept = [(u, n) for u, n in items if okname.search(n)]
            if len(kept) != len(items):
                print("目录过滤：丢弃 %d 条非章节条目" % (len(items) - len(kept)), flush=True)
            items = kept
    return items, first


def _paras(seg):
    """提取段落 -> [(文本, 是否独立成段)]"""
    seg = re.sub(r"<!--.*?-->", "", seg, flags=re.S)
    out = []
    for para in re.findall(r"<p[^>]*>(.*?)</p>", seg, re.S):
        raw = re.sub(r"<script.*?</script>", "", para, flags=re.S | re.I)
        raw = re.sub(r"<!--.*?-->", "", raw, flags=re.S)
        txt = strip_ads(clean(raw))
        if not txt:
            continue
        indent = raw[:1] in ("\u3000", " ", "\xa0") or raw.startswith("&nbsp;")
        out.append((txt, indent))
    return out


WORD = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")
END_PUNCT = re.compile(r"[。！？…”’\"」』：:）)\-—\.!?~～]$")


def _merge(items):
    """站点会把句子切碎成多个 <p>：没有缩进且上一段未以标点结尾则拼回"""
    res = []
    for txt, ind in items:
        if not WORD.search(txt) and len(txt) <= 6:      # 纯符号碎片，丢弃
            continue
        if res and not END_PUNCT.search(res[-1]):
            res[-1] += txt
        else:
            res.append(txt)
    return res


def parse_chapter(page, name=""):
    """从单个 HTML 解析 (标题, 段落列表, 下一页链接)"""
    m = re.search(CFG["title_re"], page, re.S)
    title = clean(m.group(1)) if m else ""
    title = re.split(r"&nbsp;|　\s*|_|\s{2,}", title)[0].strip()
    if not title:
        mt = re.search(r"<title>(.*?)</title>", page, re.S)
        title = clean(mt.group(1)).split("_")[0].strip() if mt else name

    seg = ""
    for mr in CFG["content_res"]:
        seg = div_block(page, mr)
        if seg:
            break
    has_box = bool(seg)
    if not has_box:
        return title, [], "", False
    paras = [(t, i) for t, i in _paras(seg) if not JUNK.search(t)]
    nx = re.search(CFG["next_re"], page)
    pi = None
    ci = re.search(r"chapter-page-info[^>]*>(.*?)</p>", page, re.S)
    if ci:
        pi = re.search(r"[（(]\s*(\d+)\s*/\s*(\d+)\s*[）)]", ci.group(1))
    page_info = (int(pi.group(1)), int(pi.group(2))) if pi else None
    return title, paras, (nx.group(1) if nx else ""), has_box, page_info


MARK = re.compile(r"<!\s*-|--\s*>|<\s*/?\s*(p|div|span|script|br)\b")


def cjk(s):
    return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", s or "")


def title_ok(want, got):
    """站点偶尔返回书籍页/空页：用章节名兜底校验"""
    a, b = cjk(want), cjk(got)
    if not b:
        return False
    return a == b or a in b or b in a or (len(a) > 3 and a[:4] == b[:4])


def validate_body(body, min_size):
    """返回空字符串=正常，否则返回失败原因"""
    if not body.strip():
        return "空正文"
    if "安全验证" in body:
        return "命中安全验证页"
    if MARK.search(body):
        return "正文残留标记，疑似被截断"
    n = len(body.encode("utf-8"))
    if n < min_size:
        return "正文过短(%d 字节)" % n
    return ""


def download(cl, jobs, out, min_size=150, tag=""):
    """批量下载 jobs=[(序号, url, 章名)]（序号可以是不连续的）
    返回 (rows{序号: (name,path)}, fails[{idx,name,url,reason}])"""
    os.makedirs(out, exist_ok=True)
    rows, todo = {}, []
    for idx, u, name in jobs:
        fp = os.path.join(out, fname("chapter", i=idx, title=safe(name)))
        if not (os.path.exists(fp) and os.path.getsize(fp) > 300):
            hit = glob.glob(os.path.join(out, "*" + glob.escape(safe(name)) + ".txt"))
            if hit and os.path.getsize(hit[0]) > 300:
                fp = hit[0]                    # 同章名已存在（序号变了），直接复用
        if os.path.exists(fp) and os.path.getsize(fp) > 300:
            rows[idx] = (name, fp)
        else:
            todo.append((idx, u, name, fp))
    if not todo:
        return rows, []

    page1 = cl.fetch_retry([j[1] for j in todo], rounds=3, progress="正文" + tag)
    sub, fails = {}, []
    for i, u, name, fp in todo:          # i 为真实章序号
        p = page1.get(u)
        if not p:
            fails.append({"idx": i, "name": name, "url": u,
                          "reason": cl.reasons.get(u, "章节页抓取失败")})
            continue
        t, paras, nx, ok, pi = parse_chapter(p, name)
        if ok:
            sub[i] = [t or name, paras, nx, u, name, [(pi, len("".join(x[0] for x in paras)))]]
        if not ok:
            fails.append({"idx": i, "name": name, "url": u,
                          "reason": "未取到正文容器（站点返回了非章节页）"})
            continue
    page1 = None

    for rnd in range(20):                      # 章内分页
        need = {}
        for i, v in sub.items():
            nx = v[2]
            if not nx or nx.startswith("javascript"):
                continue
            full = urllib.parse.urljoin(v[3], nx)
            if is_cont(full):
                need.setdefault(full, []).append(i)
        if not need:
            break
        got = cl.fetch_retry(list(need), rounds=2, progress="补页%d" % (rnd + 1))
        for u, ids in need.items():
            page = got.get(u)
            for i in ids:
                if page:
                    t, paras, nx, ok, pi = parse_chapter(page)
                    sub[i][1].extend(paras)
                    sub[i][2] = nx
                    sub[i][5].append((pi, len("".join(x[0] for x in paras))))
                # 抓不到就保留 next，下一轮继续补（不打断链路）
        for i in sub:
            if sub[i][2]:
                full = urllib.parse.urljoin(sub[i][3], sub[i][2])
                if not is_cont(full):
                    sub[i][2] = ""

    for i, u, name, fp in todo:
        v = sub.get(i)
        if not v:
            fails.append({"idx": i, "name": name, "url": u,
                          "reason": "解析失败（未取到正文数据）"})
            print("[失败] 第 %d 章 %s —— 解析失败（未取到正文数据）" % (i, name), flush=True)
            continue
        body = re.sub(r"\n{3,}", "\n\n", "\n".join(_merge(v[1])))
        reason = ""
        warn = []
        pages = v[5]
        total = (pages[0][0][1] if pages and pages[0][0] else 1)
        if len(pages) < total:
            reason = "正文不完整：站点只返回 %d/%d 页" % (len(pages), total)
        elif body and not re.search(r"[。！？…”’\"』」）》】）\)\]\}>\-—\.!?~～]$", body.strip()):
            warn.append("末句无标点（站点原文如此）")
        if not reason and not title_ok(v[4], v[0]):
            reason = "标题不匹配（期望「%s」，取到「%s」）" % (v[4], v[0])
        if not reason:
            reason = validate_body(body, min_size)
        if reason:
            final = bool(re.search(r"标题不匹配|未取到正文容器", reason))
            fails.append({"idx": i, "name": name, "url": u, "reason": reason,
                          "final": final})
            print("[失败] 第 %d 章 %s —— %s%s"
                  % (i, name, reason, "" if final else "（稍后重试）"), flush=True)
            continue
        if warn:
            print("[注意] 第 %d 章 %s —— %s" % (i, name, "、".join(warn)), flush=True)
        with open(fp + ".part", "w", encoding="utf-8") as f:
            f.write((v[0] or name) + "\n\n" + body + "\n")
        os.replace(fp + ".part", fp)
        rows[i] = (name, fp)
    return rows, fails


def clean_existing(out):
    """不重新下载，只对已存 txt 做广告清理 + 断句合并"""
    files = sorted(glob.glob(os.path.join(out, "*.txt")))
    fixed = 0
    for fp in files:
        try:
            txt = open(fp, encoding="utf-8").read()
        except OSError:
            continue
        if "\n\n" not in txt:
            continue
        title, body = txt.split("\n\n", 1)
        lines = [l.strip() for l in body.split("\n") if l.strip()]
        new = [strip_ads(l) for l in lines]
        new = [l for l in new if l.strip()]
        new = _merge([(l, False) for l in new])
        nb = "\n".join(new)
        if nb.strip() != body.strip():
            with open(fp, "w", encoding="utf-8") as f:
                f.write(title.strip() + "\n\n" + nb + "\n")
            fixed += 1
    print("已清理 %d / %d 章（广告残留 + 断句合并）" % (fixed, len(files)), flush=True)
    return fixed


def write_index(out, book, author, category, status, upd, book_url, items, rows):
    toc = ["# %s\n\n- 作者：%s\n- 类别：%s\n- 状态：%s\n- 更新：%s\n- 来源：%s\n\n## 目录\n\n"
           % (book, author, category, status, upd, book_url)]
    for idx, (u, name) in enumerate(items, 1):
        r = rows.get(idx)
        toc.append("- [%s](%s)\n" % (name, urllib.parse.quote(os.path.basename(r[1])))
                   if r else "- %s（未下载）\n" % name)
    with open(os.path.join(out, fname("toc")), "w", encoding="utf-8") as f:
        f.write("".join(toc))


def main():
    ap = argparse.ArgumentParser(description="通用小说站高速下载器（curl 引擎）")
    ap.add_argument("url", help="书本目录页 URL（站点/书号自定）")
    ap.add_argument("-o", "--out", default="", help="输出目录（默认 ./书名）")
    ap.add_argument("-w", "--workers", type=int, default=8,
                    help="并发连接数，默认 8；超过 12 容易触发站点限速")
    ap.add_argument("--merge", action="store_true", help="额外生成全书合并 txt")
    ap.add_argument("--clean-only", action="store_true",
                    help="不下载，只清理输出目录里已下载 txt 的广告残留")
    ap.add_argument("--start", type=int, default=1)
    ap.add_argument("--end", type=int, default=0)
    ap.add_argument("--min-size", type=int, default=150)
    ap.add_argument("--pause", type=int, default=60,
                    help="被限速时的暂停秒数（默认 60）")
    ap.add_argument("--ua", default="", help="自定义 User-Agent")
    ap.add_argument("--chapter-name", default=NAME["chapter"],
                    help='章节文件名模板，可用 {i} {title}，默认 "%s"' % NAME["chapter"])
    ap.add_argument("--toc-name", default=NAME["toc"], help="目录文件名")
    ap.add_argument("--merge-name", default=NAME["merge"], help="合并文件名模板，可用 {book}")
    args = ap.parse_args()

    if args.ua:
        globals()["UA"] = args.ua
    NAME["chapter"], NAME["toc"], NAME["merge"] = (args.chapter_name, args.toc_name,
                                                   args.merge_name)
    if args.clean_only:
        out = args.out or os.environ.get("NOVEL_OUT") or os.getcwd()
        clean_existing(out)
        return 0

    book_url = args.url if args.url.endswith("/") else args.url + "/"
    cl = Curl(referer=book_url, parallel=args.workers)
    items, first = parse_toc(cl, book_url)
    if not items:
        print("目录为空，检查 URL 或站点结构", file=sys.stderr)
        return 2
    book = meta(first, "og:novel:book_name") or meta(first, "og:title") or "novel"
    author = meta(first, "og:novel:author") or "未知"
    category = meta(first, "og:novel:category") or ""
    status = meta(first, "og:novel:status") or ""
    upd = meta(first, "og:novel:update_time") or ""

    out = pick_out_dir(args.out, book)
    print("书名: %s | 作者: %s | %s | %s | 更新: %s" % (book, author, category, status, upd), flush=True)

    if args.clean_only:
        clean_existing(out)
        if args.merge:
            pass
        return 0

    lo = max(1, args.start)
    hi = args.end if args.end else len(items)
    total = min(hi, len(items)) - lo + 1
    rows, fails = {}, []
    pending = list(range(lo, min(hi, len(items)) + 1))
    CH = 100
    for attempt in range(2):
        if not pending:
            break
        if attempt:
            wait = 1 + attempt
            print("\n== 第 %d 轮重试：%d 章（等待 %d 秒）==" % (attempt, len(pending), wait), flush=True)
            time.sleep(wait)
        fails = []
        for s0 in range(0, len(pending), CH):
            grp = pending[s0:s0 + CH]
            r, f = download(cl, [(i, items[i - 1][0], items[i - 1][1]) for i in grp],
                            out, args.min_size, tag="" if not attempt else "-R%d" % attempt)
            rows.update(r)
            fails += f
            done_n = len(rows)
            rate = len(f) / max(1, len(r) + len(f))
            print("进度 %d/%d（本次成功 %d，本次失败 %d）"
                  % (done_n, total, len(r), len(f)), flush=True)
            if rate > 0.3:
                print("  失败率 %.0f%%，疑似被限速，暂停 %d 秒"
                      % (rate * 100, args.pause), flush=True)
                time.sleep(args.pause)
            else:
                time.sleep(0.2)
        pending = [x["idx"] for x in fails if not x.get("final")]

    missing = [i for i in range(lo, min(hi, len(items)) + 1) if i not in rows]
    reason_of = {x["idx"]: x for x in fails}
    if missing:
        print("\n失败章节 %d 章（已重试 2 轮）：" % len(missing), flush=True)
        for i in missing:
            x = reason_of.get(i) or {"name": items[i - 1][1], "url": items[i - 1][0],
                                     "reason": "未知原因（文件缺失）"}
            print("  第 %d 章  %s  —— %s" % (i, x["name"], x["reason"]), flush=True)
            print("      %s" % x["url"], flush=True)

    write_index(out, book, author, category, status, upd, book_url, items, rows)
    if args.merge:
        parts = []
        for idx in sorted(rows):
            with open(rows[idx][1], encoding="utf-8") as f:
                parts.append(f.read().rstrip() + "\n")
        with open(os.path.join(out, fname("merge", book=safe(book, 40))), "w",
                  encoding="utf-8") as f:
            f.write("\n\n".join(parts))
    if fails:
        with open(os.path.join(out, fname("failed")), "w", encoding="utf-8") as f:
            json.dump(fails, f, ensure_ascii=False, indent=1)
    print("DONE 成功 %d / 共 %d 章，失败 %d -> %s"
          % (len(rows), total, len(missing), out), flush=True)
    if missing:
        print("失败清单：" + "、".join("第%d章" % i for i in missing))
    return 0


if __name__ == "__main__":
    sys.exit(main())
