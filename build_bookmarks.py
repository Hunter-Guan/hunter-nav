#!/usr/bin/env python3
"""
build_bookmarks.py
将 Chrome / Edge / Firefox / RunningCheese 导出的 Netscape 书签 HTML
一键清洗、统一命名标准并切分为「方案 A · 纯静态 JSON 分片导航站」所需的数据文件：
  - categories.json        （一级大类与二级 Tab 目录树 + 清洗统计）
  - data/<cat_id>.json     （按一级大类拆分的独立分片，按需懒加载）
  - search-index.json      （极简全局检索索引，供前端加权实时搜索）

可选导出：
  - --export-html <path>    导出清洗并统一命名后的标准 Netscape 书签 HTML
  - --audit-report <path>   导出删改与待复核明细 Markdown 报告（全超链接）
  - --naming-report <path>  导出命名规范化与截断残句核对明细 Markdown 报告（全超链接）
  - --check-dead            使用标准库多线程并发检测死链（仅需本机联网，零第三方依赖）
"""

import argparse
import concurrent.futures
import datetime
import gzip
import html
import ipaddress
import json
import os
import re
import ssl
import urllib.error
import urllib.request
from collections import Counter, OrderedDict
from urllib.parse import parse_qs, unquote, urlparse

CATEGORY_META = {
    "产品运营": ("operations", "trending-up"),
    "新闻资讯": ("news", "newspaper"),
    "资源搜索": ("search", "search"),
    "在线工具": ("tools", "wrench"),
    "在线办公": ("office", "briefcase"),
    "哲学心理": ("philosophy", "brain"),
    "社会科学": ("social", "globe"),
    "英语学习": ("english", "languages"),
    "自然科学": ("science", "atom"),
    "科技数码": ("tech", "cpu"),
    "软件开发": ("dev", "code-2"),
    "平面设计": ("design", "palette"),
    "电影艺术": ("film", "clapperboard"),
    "音乐视频": ("music", "music"),
    "娱乐休闲": ("entertainment", "gamepad-2"),
    "文学知识": ("literature", "book-open"),
    "生活频道": ("life", "coffee"),
}

ROOT_WRAPPER_NAMES = {
    "书签栏",
    "收藏夹栏",
    "书签菜单",
    "其他书签",
    "Bookmarks",
    "Bookmarks Bar",
    "Bookmarks bar",
    "Bookmarks Menu",
    "Other Bookmarks",
    "Favorites",
    "Favorites Bar",
}

MEANINGLESS_TITLES = {"备", "备用", "无标题", "新建标签页", "untitled", "new tab", "-"}

RE_H3 = re.compile(r"<H3\b[^>]*>(.*?)</H3>", re.IGNORECASE)
RE_A = re.compile(r'<A\b[^>]*HREF="([^"]*)"[^>]*>(.*?)</A>', re.IGNORECASE)
RE_DL_OPEN = re.compile(r"<DL\b", re.IGNORECASE)
RE_DL_CLOSE = re.compile(r"</DL>", re.IGNORECASE)
RE_SEP_TRIM = re.compile(r"^[\s─━\-—=_·•★☆|]+|[\s─━\-—=_·•★☆|]+$")

# 损坏的伪装 HTTP 小书签特征
RE_BROKEN_JS_URL = re.compile(
    r"(void\(0\)|document\.body\.appendChild|escape\(location\.|marqueeColor=prompt|(\+new(%20|\s)+Date|d\.getElementsByTagName)|b\.location,'StumbleUpOn)",
    re.IGNORECASE,
)

# 真正含个人隐私 / 私有 UUID / 公司内部门户
RE_PRIVATE_URL = re.compile(
    r"(;stok=|outlook\.office365\.com/mail/inbox/id/|mystudy01-dzp\.pages\.dev/|"
    r"a-upup\.vanke\.com|m\.vanke\.com|r\.vanke\.com|vred\.vanke\.com|hub\.jgdt\.com|"
    r"hadsky\.com/index\.php\?c=app&a=vh&s=my)",
    re.IGNORECASE,
)

# 免费代理/科学上网节点订阅站（默认保留，可通过 --drop-proxy 剔除）
RE_PROXY_NODE_URL = re.compile(
    r"(v2rayclash\.org|stashnode\.org|clashfreenode\.com|ssrsub\.github\.io|"
    r"hiddifynextnode\.github\.io|v2rayios\.github\.io)",
    re.IGNORECASE,
)

# 明确的灰产/成人 NSFW 站点
RE_NSFW_OR_ABUSE_URL = re.compile(
    r"(duanxinhongzhaji|pornstarbyface\.com|xslist\.org|sleazyfork\.org|xn--tfr402b76og9d\.com)",
    re.IGNORECASE,
)

RE_BINARY_EXT = re.compile(r"\.(exe|msi|apk|dmg|pkg|img|iso|deb|rpm)$", re.IGNORECASE)

RE_REVIEW_ERROR_TITLE = re.compile(
    r"^(很抱歉.*无法访问|IIS\s*10\.0|Request Rejected|域名暂时停止使用|安全验证|正在确认你是不是机器人|"
    r"人机验证|请稍候|审核中|加载中|提示信息|服务已停止|无法显示此网页|403 Forbidden|502 Bad Gateway|"
    r"Just a moment|Attention Required|Access Denied)",
    re.IGNORECASE,
)

# 确认的错配/脱敏/乱码/验证页/存活页可读标题修正
EXACT_TITLE_FIXES = {
    ("qiye.aliyun.com", "/alimail"): "阿里企业邮箱",
    ("hub.docker.com", ""): "Docker Hub",
    ("hexo.io", "/zh-cn"): "Hexo 博客框架",
    ("cn.bing.com", "/images"): "必应图片",
    ("bing.com", "/visualsearch"): "必应视觉搜索",
    ("7-zip.org", ""): "7-Zip 压缩软件",
    ("openlibrary.org", ""): "Open Library 开放图书馆",
    ("dblp.uni-trier.de", ""): "DBLP 计算机科学文献库",
    ("kns.cnki.net", "/kns/brief/result.aspx"): "中国知网硕博论文库 (CNKI)",
    ("epub.cnki.net", "/KNS/brief/result.aspx"): "中国知网期刊库 (CNKI)",
    ("us.webtoons.com", "/zh-hant"): "WEBTOON 条漫平台",
    ("kanji.zinbun.kyoto-u.ac.jp", ""): "京都大学汉字数据库",
    ("dygang.cc", ""): "电影港 (dygang.cc)",
    ("10000toptv.com", ""): "10000toptv 直播",
    ("libvio.me", ""): "LIBVIO 影视",
    ("china-designer.com", "/index.htm"): "中国建筑与室内设计师网",
    ("data.jrc.ec.europa.eu", ""): "欧盟 JRC 开放科学数据目录",
    ("tecplot.com", ""): "Tecplot 科学数据可视化",
    ("bbs.chinaffmpeg.com", ""): "ChinaFFmpeg 音视频论坛",
    ("uxmovement.com", ""): "UX Movement 交互设计专栏",
    ("buildshruggie.com", ""): "Build Shruggie 颜文字生成器",
    ("nlc.cn", "/pcab"): "国家古籍保护中心（古籍普查）",
    # 34 条截断残句精确品牌名修复
    ("socialbeta.com", ""): "SocialBeta 品牌营销",
    ("answers.com", ""): "Answers 问答",
    ("stocksnap.io", ""): "StockSnap 免费图库",
    ("runningcheese.com", "/bookmarklets"): "奶酪小书签合集",
    ("pasteme.cn", ""): "PasteMe 文本分享",
    ("rainyscope.com", ""): "RainyScope 听雨白噪音",
    ("avepdf.com", "/zh"): "AvePDF 在线 PDF 工具",
    ("videotoprompt.org", "/zh"): "VideoToPrompt 视频提示词",
    ("postimages.org", ""): "Postimages 免费图床",
    ("runningcheese.com", "/file-sharing"): "奶酪文件分享合集",
    ("send.firefox.com", ""): "Firefox Send 临时网盘",
    ("tools.textin.com", "/table"): "TextIn 表格识别 OCR",
    ("docsmall.com", ""): "docsmall 在线图片/PDF 压缩",
    ("cn.ambafrance.org", "/accueil.html"): "法国驻华使馆",
    ("teachingenglish.org.uk", ""): "British Council 英语教学",
    ("ourglocal.com", ""): "OurGlocal 学术会议",
    ("routinehub.co", ""): "RoutineHub 快捷指令库",
    ("f-droid.org", ""): "F-Droid 开源安卓应用商店",
    ("claude-cage.com", ""): "Claude Cage",
    ("423down.com", ""): "423Down 软件分享",
    ("th-sjy.com", ""): "TH_SJY 软件汉化",
    ("next.itellyou.cn", ""): "NEXT, ITELLYOU 原版系统",
    ("github.com", "/topics"): "GitHub Topics",
    ("github.com", "/explore"): "GitHub Explore",
    ("github.com", "/trending"): "GitHub Trending",
    ("moetu.org", ""): "Moetu 全球 CDN 图床",
    ("api.bugpk.com", ""): "BugPK 公益 API 接口",
    ("webstack.hclonely.com", ""): "WebStack 导航模板",
    ("stickpng.com", ""): "StickPNG 免抠图库",
    ("rocumentaries.com", ""): "Rocumentaries 纪录片",
    ("documentarystorm.com", ""): "DocumentaryStorm 纪录片",
    ("4kvideodownloader.com", ""): "4K Video Downloader",
    ("arealme.com", "/cn"): "Arealme 趣味心理测试",
    ("free-ebooks.net", ""): "Free-eBooks 免费电子书",
}

# 联网核查确认失效的 8 条异常页 + 2 条失效/校内纯 IP
RE_CONFIRMED_DEAD_URL = re.compile(
    r"(^https?://(www\.)?(mrhua\.net|gitnavi\.com|pan\.arley\.cn|softhead-citavi\.com|"
    r"eslbuzz\.com|5ibc\.net|aibooks\.cc|txtpad\.cn)(/|$)|"
    r"^http://202\.38\.93\.29/|^http://202\.106\.125\.14:8882/)",
    re.IGNORECASE,
)

RECLASSIFY_RULES = {
    ("code.visualstudio.com", "在线办公", "电子邮箱"): ("软件开发", "编程开发"),
    ("atom.io", "在线办公", "电子邮箱"): ("软件开发", "编程开发"),
    ("calibre-ebook.com", "在线办公", "电子邮箱"): ("文学知识", "阅读工具"),
    ("7-zip.org", "产品运营", "运营资讯"): ("软件开发", "Win 软件¹"),
    ("rarbg.to", "在线办公", "电子邮箱"): ("资源搜索", "磁力搜索"),
    ("btbtt14.com", "在线办公", "电子邮箱"): ("资源搜索", "磁力搜索"),
    ("bt.btdad.live", "在线办公", "电子邮箱"): ("资源搜索", "磁力搜索"),
    ("qur.bthaha.buzz", "在线办公", "电子邮箱"): ("资源搜索", "磁力搜索"),
    ("btsous.org", "在线办公", "电子邮箱"): ("资源搜索", "磁力搜索"),
    ("gemini.google.com", "科技数码", "硬件数码 · 博主"): ("科技数码", "互联网"),
    ("coze.cn", "科技数码", "硬件数码 · 博主"): ("科技数码", "互联网"),
    ("coze.com", "科技数码", "硬件数码 · 博主"): ("科技数码", "互联网"),
    ("chatgpt.com", "科技数码", "硬件数码 · 博主"): ("科技数码", "互联网"),
    ("chat.openai.com", "科技数码", "硬件数码 · 博主"): ("科技数码", "互联网"),
    ("chat.deepseek.com", "科技数码", "硬件数码 · 博主"): ("科技数码", "互联网"),
    ("deepseek.com", "科技数码", "硬件数码 · 博主"): ("科技数码", "互联网"),
    ("china-designer.com", "在线工具", "在线设计"): ("平面设计", "资讯灵感"),
    ("data.jrc.ec.europa.eu", "社会科学", "投资理财"): ("新闻资讯", "大数据"),
    ("tecplot.com", "英语学习", "英语语法"): ("自然科学", "物理学"),
    ("bbs.chinaffmpeg.com", "软件开发", "前端工具"): ("音乐视频", "视频制作¹"),
    ("uxmovement.com", "平面设计", "国外素材"): ("平面设计", "交互设计"),
    ("buildshruggie.com", "平面设计", "ICON 素材"): ("娱乐休闲", "幽默有趣"),
    ("nlc.cn", "新闻资讯", "信息查询"): ("文学知识", "在线阅读"),
    ("202.106.125.35", "新闻资讯", "大数据"): ("文学知识", "古诗词"),
}

# 中国大陆明确需科学上网访问的常见域名库（根域名或特定子域匹配）
PROXY_REQUIRED_DOMAINS = {
    # Google 生态（不含 google.cn）
    "google.com", "youtube.com", "youtu.be", "gmail.com", "blogger.com", "blogspot.com",
    "googlesource.com", "ai.google.dev", "withgoogle.com", "gstatic.com", "googlevideo.com",
    # 海外 AI 平台
    "openai.com", "chatgpt.com", "claude.ai", "anthropic.com", "perplexity.ai", "poe.com",
    "huggingface.co", "midjourney.com", "civitai.com", "grok.com", "x.ai", "suno.com",
    "suno.ai", "runwayml.com", "pika.art", "character.ai", "ideogram.ai", "elevenlabs.io",
    "coze.com", "replicate.com",
    # 社媒 / 社区 / 视频 / 音频
    "twitter.com", "x.com", "t.co", "facebook.com", "fb.com", "instagram.com", "threads.net",
    "whatsapp.com", "telegram.org", "t.me", "discord.com", "discord.gg", "reddit.com", "redd.it",
    "pinterest.com", "tumblr.com", "quora.com", "medium.com", "substack.com", "twitch.tv",
    "vimeo.com", "dailymotion.com", "soundcloud.com", "spotify.com", "netflix.com", "tiktok.com",
    "mastodon.social", "bsky.app", "line.me", "pixiv.net", "nicovideo.jp", "deviantart.com",
    "v2ex.com", "nodeseek.com", "hostloc.com", "flickr.com", "imgur.com", "giphy.com",
    # 百科 / 新闻 / 出版
    "wikipedia.org", "wikimedia.org", "wiktionary.org", "wikiquote.org", "wikisource.org",
    "bbc.com", "bbc.co.uk", "nytimes.com", "wsj.com", "reuters.com", "bloomberg.com",
    "economist.com", "theguardian.com", "washingtonpost.com", "ft.com", "dw.com",
    "voanews.com", "rfi.fr", "zaobao.com", "cnn.com", "apnews.com", "time.com",
    # 网盘 / 归档 / 电子书 / 下载 / 扩展
    "dropbox.com", "mega.nz", "archive.org", "z-lib.org", "z-library.sk", "singlelogin.re",
    "annas-archive.org", "libgen.is", "libgen.rs", "libgen.li", "thepiratebay.org",
    "1337x.to", "nyaa.si", "rarbg.to", "yts.mx", "fitgirl-repacks.site", "kikass.to",
    "rutracker.org", "duckduckgo.com", "startpage.com", "yahoo.com", "apkmirror.com",
    "apkpure.com", "f-droid.org", "greasyfork.org", "hub.docker.com", "scribd.com",
    "slideshare.net", "issuu.com", "goodreads.com", "patreon.com", "gumroad.com",
    "wordpress.com", "vercel.app", "pages.dev", "workers.dev",
    # 代理节点站
    "v2rayclash.org", "stashnode.org", "clashfreenode.com", "ssrsub.github.io",
    "hiddifynextnode.github.io", "v2rayios.github.io", "v2rayse.com", "clashgithub.com",
}

# 杂乱装饰 Emoji（保留 ▲ 和 👍）
RE_DECOR_EMOJI = re.compile(r"[🌐📦🤖📸🔥⭐★☆💡🚀⚡🎯📌✅❌🎵🎬📚💻🔧📱🆓🔴🟢🟡🔵👑💎🎉🍿]+")
RE_BRACKET_DOMAIN = re.compile(r"\s*[（(][a-z0-9][a-z0-9.-]*\.[a-z]{2,}[)）]\s*$", re.IGNORECASE)
RE_KX_TEXT = re.compile(r"([（(【\[]?\s*(?:国外站点[，,]?\s*)?(?:需科学\.?上网|需科学|需翻墙)\s*[)）】\]]?)")
RE_PREFIX_DASH = re.compile(r"^(付费|限免|正版|免费|开源)\s*-\s*(.+)$")
RE_PANGU_1 = re.compile(r"([\u4e00-\u9fff])([A-Za-z0-9])")
RE_PANGU_2 = re.compile(r"([A-Za-z0-9])([\u4e00-\u9fff])")
RE_TRUNC_FRAGMENT = re.compile(
    r"^(而是|它和|把\s|了海量|一个|提供|收录|专注|打造|各种|这里|点击|免费|在线.*的$)|[，、,的与和在为使研直]$"
)


def extract_domain(url: str) -> str:
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or parsed.netloc or "").lower()
        if host.startswith("www."):
            host = host[4:]
        return host or url
    except Exception:
        return url


def needs_proxy_by_domain(url: str) -> bool:
    """检查 URL 是否属于明确需科学上网访问的境外域名。"""
    try:
        host = (urlparse(url).hostname or "").lower().strip()
        if not host:
            return False
        if host.endswith(".google.cn") or host == "google.cn":
            return False
        if host in PROXY_REQUIRED_DOMAINS:
            return True
        parts = host.split(".")
        for i in range(1, len(parts) - 1):
            suffix = ".".join(parts[i:])
            if suffix in PROXY_REQUIRED_DOMAINS:
                return True
        return False
    except Exception:
        return False


def is_private_or_lan_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().strip()
        if not host:
            return True
        if host in {"localhost", "local"} or host.endswith((".local", ".lan", ".internal", ".home.arpa")):
            return True
        try:
            ip = ipaddress.ip_address(host)
            return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
        except ValueError:
            return False
    except Exception:
        return False


def is_public_raw_ip(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").strip()
        ip = ipaddress.ip_address(host)
        return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved)
    except Exception:
        return False


def unwrap_redirect_url(url: str):
    try:
        p = urlparse(url)
        host = (p.hostname or "").lower()
        if host == "link.zhihu.com":
            qs = parse_qs(p.query)
            targets = qs.get("target") or []
            if targets:
                target = unquote(targets[0]).strip()
                if target.lower().startswith(("http://", "https://")):
                    return target, True
    except Exception:
        pass
    return url, False


TRACKING_QUERY_KEYS = {
    "t", "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "hmsr", "from", "src", "ref", "spm", "hl", "fbclid", "gclid",
}

def canonical_url_key(url: str):
    try:
        p = urlparse(url.strip())
        host = (p.netloc or "").lower()
        if host.startswith("www."):
            host = host[4:]
        path = p.path.rstrip("/")
        frag = p.fragment.strip("/")
        # 过滤无害跟踪/缓存时间戳参数，避免产生隐性重复链接
        if p.query:
            pairs = []
            for part in p.query.split("&"):
                k = part.split("=", 1)[0].lower()
                if k and k not in TRACKING_QUERY_KEYS:
                    pairs.append(part)
            clean_q = "&".join(pairs)
        else:
            clean_q = ""
        return (host, path, clean_q, frag)
    except Exception:
        return (url.strip().lower(), "", "", "")


def unescape_deep(text: str) -> str:
    prev = text
    for _ in range(3):
        cur = html.unescape(prev)
        if cur == prev:
            break
        prev = cur
    return prev


def clean_separator_label(raw_text: str) -> str:
    text = unescape_deep(raw_text).strip()
    cleaned = RE_SEP_TRIM.sub("", text).strip()
    if not cleaned or len(cleaned) > 18:
        return ""
    return cleaned


def extract_disambig_label(url: str) -> str:
    try:
        p = urlparse(url)
        host = (p.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        segs = [unquote(s).strip() for s in p.path.split("/") if s.strip()]
        meaningful = [
            s for s in segs
            if s.lower() not in {"index.html", "index.htm", "index.php", "home", "zh", "zh-cn", "en", "cn"}
        ]
        # 如果不同域名撞名，优先用域名区分；同域名不同路径则用末段路径
        if meaningful:
            last = re.sub(r"\.(html?|php|aspx?|jsp)$", "", meaningful[-1], flags=re.I)
            last = re.sub(r"[-_]+", " ", last).strip()
            if 1 <= len(last) <= 24:
                return last
            if len(last) > 24:
                return last[:22].rstrip() + "…"
        return host
    except Exception:
        return extract_domain(url)


def clean_base_title(title: str, url: str):
    """
    对单条书签标题执行命名规范化（不含最终同名消歧）：
    返回 (clean_base, has_thumb, has_proxy, changes_set)
    """
    orig = title
    changes = set()
    has_thumb = "👍" in title
    has_proxy = "▲" in title

    # 1. 处理 "需科学/需翻墙" 文字 → 转为 ▲
    if RE_KX_TEXT.search(title):
        title = RE_KX_TEXT.sub("", title).strip()
        if not has_proxy:
            has_proxy = True
            changes.add("kx_text_to_tri")

    # 2. 去掉 👍 和 ▲ 以便清洗主体（后面统一放末尾）
    if "👍" in title:
        if "👍👍" in title:
            changes.add("dedup_thumb")
        title = title.replace("👍", "")
    if "▲" in title:
        title = title.replace("▲", "")

    # 3. 清理杂乱装饰 Emoji
    if RE_DECOR_EMOJI.search(title):
        title = RE_DECOR_EMOJI.sub("", title)
        changes.add("strip_emoji")

    # 4. 先剥离末尾冗余的（domain.com）/(domain.com)，避免干扰括号清理
    if RE_BRACKET_DOMAIN.search(title):
        stripped = RE_BRACKET_DOMAIN.sub("", title).strip()
        if stripped:
            title = stripped
            changes.add("strip_bracket_domain")

    # 5. 安全清理残缺方括号 / 重复前缀 / # 标签（严禁误删中文主体名）
    before_noise = title
    # 如 "【在线PS软件】在线PS" -> "在线PS"
    m_dup_b = re.match(r"^【([^】]+)】\s*(.+)$", title)
    if m_dup_b and m_dup_b.group(2) in m_dup_b.group(1):
        title = m_dup_b.group(2)
    # 仅当孤立右括号前是纯标签前缀（如 "官网】Ventoy"）且后面有正文时才去掉前缀；否则只删孤立的 】/] 符号，保留全部中文名
    m_rbr = re.match(r"^([^【\[]+)[】\]]\s*(.*)$", title)
    if m_rbr:
        left_part, right_part = m_rbr.group(1).strip(), m_rbr.group(2).strip()
        if right_part and left_part in {"官网", "官方", "首页", "推荐", "免费", "工具"}:
            title = right_part
        elif right_part:
            title = f"{left_part} {right_part}"
        else:
            title = left_part
    # 孤立左括号处理（如 "网站建设【企业网站制作" -> "网站建设 · 企业网站制作"）
    if "【" in title and "】" not in title:
        title = title.replace("【", " · ").strip(" ·")
    if "[" in title and "]" not in title:
        title = title.replace("[", " ").strip()
    if "#" in title:
        title = title.replace("#", "")
    if title != before_noise:
        changes.add("fix_noise")

    # 6. 规范 "付费 - MacV" -> "MacV · 付费"
    m_pref = RE_PREFIX_DASH.match(title.strip())
    if m_pref:
        pref_word, body_part = m_pref.group(1), m_pref.group(2).strip()
        title = body_part if pref_word in body_part else f"{body_part} · {pref_word}"
        changes.add("norm_prefix_dash")

    # 7. 去掉末尾多余标点与斜杠（保留 C++ / C# 等合法字符）
    title = re.sub(r"[/、，,。;；]+$", "", title.strip()).strip()
    title = re.sub(r"^[/、，,。;；]+", "", title).strip()

    # 8. 盘古之白（中英文/数字之间自动补空格，压平多余空格）
    title = RE_PANGU_1.sub(r"\1 \2", title)
    title = RE_PANGU_2.sub(r"\1 \2", title)
    title = re.sub(r"\s{2,}", " ", title).strip()

    # 9. 如果主体被清空（例如原标题全是 "国外站点，需科学.上网（org.ua）"），兜底为域名
    if not title:
        title = extract_domain(url)
        changes.add("fallback_domain")

    # 10. 自动检查是否需科学上网
    if not has_proxy and needs_proxy_by_domain(url):
        has_proxy = True
        changes.add("auto_proxy_tri")

    if title != orig and not changes:
        changes.add("spacing_punct")

    return title, has_thumb, has_proxy, changes


def parse_bookmarks_html(
    html_path: str,
    keep_private: bool = False,
    keep_proxy: bool = True,
    keep_nsfw: bool = False,
    keep_installers: bool = False,
):
    with open(html_path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

    folder_stack = []
    pending_folder = None
    current_section_tag = ""

    tree = OrderedDict()
    seen_canonical = {}

    audit = {
        "removed_broken_js": [],
        "removed_lan": [],
        "removed_private": [],
        "removed_proxy": [],
        "removed_nsfw": [],
        "removed_installers": [],
        "removed_duplicates": [],
        "unwrapped_redirects": [],
        "fixed_titles": [],
        "stripped_suffixes": [],
        "reclassified": [],
        "disambiguated": [],
        "review_errors": [],
        "review_public_ips": [],
        "http_count": 0,
        # 命名规范化专项审计
        "naming_bracket_stripped": [],
        "naming_emoji_cleaned": [],
        "naming_noise_fixed": [],
        "naming_auto_proxy": [],
        "naming_proxy_domains": Counter(),
        "naming_trunc_fragments": [],
    }

    stats = {
        "totalAnchors": 0,
        "validBookmarks": 0,
        "separatorsFiltered": 0,
        "jsBookmarkletsFiltered": 0,
        "otherNonHttpFiltered": 0,
        "brokenJsHttpFiltered": 0,
        "lanFiltered": 0,
        "privateFiltered": 0,
        "proxyFiltered": 0,
        "nsfwFiltered": 0,
        "installersFiltered": 0,
        "duplicatesFiltered": 0,
        "deadLinksFiltered": 0,
        "redirectsUnwrapped": 0,
        "titlesCleaned": 0,
        "suffixesStripped": 0,
        "reclassifiedCount": 0,
        "disambiguatedCount": 0,
        "bracketDomainsStripped": 0,
        "autoProxyTagged": 0,
        "emojiCleanedCount": 0,
        "noiseFixedCount": 0,
        "totalFolders": 0,
    }

    for line_no, line in enumerate(lines, 1):
        h3_match = RE_H3.search(line)
        if h3_match:
            pending_folder = unescape_deep(h3_match.group(1)).strip()
            current_section_tag = ""
            stats["totalFolders"] += 1

        if RE_DL_OPEN.search(line):
            folder_stack.append(pending_folder)
            pending_folder = None
            current_section_tag = ""

        a_match = RE_A.search(line)
        if a_match:
            stats["totalAnchors"] += 1
            raw_url = unescape_deep(a_match.group(1)).strip()
            raw_title_orig = a_match.group(2).strip()
            raw_title = unescape_deep(raw_title_orig).strip()
            lower_url = raw_url.lower()

            active_folders = [x for x in folder_stack if x]
            while len(active_folders) > 1 and active_folders[0] in ROOT_WRAPPER_NAMES:
                active_folders = active_folders[1:]
            if not active_folders:
                cat_name, tab_name, sub_tag = "未分类", "默认", ""
            elif len(active_folders) == 1:
                cat_name, tab_name, sub_tag = active_folders[0], "默认", ""
            else:
                cat_name = active_folders[0]
                tab_name = active_folders[1]
                sub_tag = active_folders[-1] if len(active_folders) >= 3 else ""

            if "separator.mayastudios.com" in lower_url:
                stats["separatorsFiltered"] += 1
                current_section_tag = clean_separator_label(raw_title)
                continue

            if lower_url.startswith("javascript:"):
                stats["jsBookmarkletsFiltered"] += 1
                continue

            if not (lower_url.startswith("http://") or lower_url.startswith("https://")):
                stats["otherNonHttpFiltered"] += 1
                continue

            # 1. 损坏的伪装 HTTP 小书签
            if RE_BROKEN_JS_URL.search(raw_url):
                if "centricle.com" in lower_url:
                    audit["fixed_titles"].append((line_no, raw_title, "Centricle 独立小工具", "https://centricle.com/"))
                    audit["reclassified"].append((line_no, "Centricle 独立小工具", f"{cat_name}>{tab_name}", "在线工具>实用工具", "https://centricle.com/"))
                    raw_url, lower_url = "https://centricle.com/", "https://centricle.com/"
                    raw_title = "Centricle 独立小工具"
                    cat_name, tab_name = "在线工具", "实用工具"
                    stats["titlesCleaned"] += 1
                    stats["reclassifiedCount"] += 1
                elif "ip.chinaz.com" in lower_url:
                    audit["fixed_titles"].append((line_no, raw_title, "站长工具 IP 查询", "https://ip.chinaz.com/"))
                    audit["reclassified"].append((line_no, "站长工具 IP 查询", f"{cat_name}>{tab_name}", "在线工具>实用工具", "https://ip.chinaz.com/"))
                    raw_url, lower_url = "https://ip.chinaz.com/", "https://ip.chinaz.com/"
                    raw_title = "站长工具 IP 查询"
                    cat_name, tab_name = "在线工具", "实用工具"
                    stats["titlesCleaned"] += 1
                    stats["reclassifiedCount"] += 1
                else:
                    stats["brokenJsHttpFiltered"] += 1
                    audit["removed_broken_js"].append((line_no, cat_name, tab_name, raw_title, raw_url))
                    continue

            # 2. 解包跳转包装链
            unwrapped_url, was_unwrapped = unwrap_redirect_url(raw_url)
            if was_unwrapped:
                stats["redirectsUnwrapped"] += 1
                audit["unwrapped_redirects"].append((line_no, raw_title, raw_url, unwrapped_url))
                raw_url = unwrapped_url
                lower_url = raw_url.lower()

            # 精确网址升级/修正
            if lower_url.startswith("http://bbs.chinaffmpeg.com/forum.php"):
                raw_url = "http://bbs.chinaffmpeg.com/"
                lower_url = raw_url
            elif lower_url.rstrip("/") == "http://uxmovement.com":
                raw_url = "https://uxmovement.com/"
                lower_url = raw_url
            elif lower_url.startswith("http://202.96.31.78/xlsworkbench/publish"):
                raw_url = "https://www.nlc.cn/pcab/"
                lower_url = raw_url

            if RE_CONFIRMED_DEAD_URL.search(raw_url):
                stats["deadLinksFiltered"] += 1
                audit.setdefault("removed_confirmed_dead", []).append((line_no, cat_name, tab_name, raw_title, raw_url))
                continue

            host = extract_domain(raw_url)
            parsed_path = urlparse(raw_url).path.rstrip("/")

            if is_private_or_lan_url(raw_url):
                stats["lanFiltered"] += 1
                audit["removed_lan"].append((line_no, cat_name, tab_name, raw_title, raw_url))
                continue

            if not keep_private and RE_PRIVATE_URL.search(raw_url):
                stats["privateFiltered"] += 1
                audit["removed_private"].append((line_no, cat_name, tab_name, raw_title, raw_url))
                continue

            if not keep_proxy and RE_PROXY_NODE_URL.search(raw_url):
                stats["proxyFiltered"] += 1
                audit["removed_proxy"].append((line_no, cat_name, tab_name, raw_title, raw_url))
                continue

            if not keep_nsfw and RE_NSFW_OR_ABUSE_URL.search(raw_url):
                stats["nsfwFiltered"] += 1
                audit["removed_nsfw"].append((line_no, cat_name, tab_name, raw_title, raw_url))
                continue

            if not keep_installers and RE_BINARY_EXT.search(parsed_path):
                stats["installersFiltered"] += 1
                audit["removed_installers"].append((line_no, cat_name, tab_name, raw_title, raw_url))
                continue

            ckey = canonical_url_key(raw_url)
            if ckey in seen_canonical:
                stats["duplicatesFiltered"] += 1
                prev_item = seen_canonical[ckey]
                upgraded = False
                if prev_item["u"].lower().startswith("http://") and lower_url.startswith("https://"):
                    prev_item["u"] = raw_url
                    upgraded = True
                audit["removed_duplicates"].append((line_no, cat_name, tab_name, raw_title, raw_url, upgraded))
                continue

            title = raw_title
            was_garbled = ("\ufffd" in title) or ("B4A;z>" in title)
            was_error_title = bool(RE_REVIEW_ERROR_TITLE.search(title))
            title_fixed_by_exact = False

            fix_key_full = (host, parsed_path)
            fix_key_host = (host, "")
            if fix_key_full in EXACT_TITLE_FIXES:
                new_t = EXACT_TITLE_FIXES[fix_key_full]
                if new_t != title:
                    audit["fixed_titles"].append((line_no, title, new_t, raw_url))
                    title = new_t
                    stats["titlesCleaned"] += 1
                    title_fixed_by_exact = True
            elif fix_key_host in EXACT_TITLE_FIXES and (
                was_garbled or was_error_title or (RE_TRUNC_FRAGMENT.search(title) and len(title) >= 6) or host in {"hub.docker.com", "7-zip.org"}
            ):
                new_t = EXACT_TITLE_FIXES[fix_key_host]
                if new_t != title:
                    audit["fixed_titles"].append((line_no, title, new_t, raw_url))
                    title = new_t
                    stats["titlesCleaned"] += 1
                    title_fixed_by_exact = True
            else:
                clean_tab = re.sub(r"\s*·.*$", "", tab_name).strip()
                if len(clean_tab) >= 2 and title.endswith(" " + clean_tab) and len(title) > len(clean_tab) + 1:
                    stripped = title[: -len(clean_tab)].strip()
                    if stripped:
                        audit["stripped_suffixes"].append((line_no, cat_name, tab_name, title, stripped))
                        title = stripped
                        stats["suffixesStripped"] += 1
                        stats["titlesCleaned"] += 1

                if not title or title.lower() in MEANINGLESS_TITLES or (len(title) == 1 and title in {"备", "链", "?"}):
                    new_t = host
                    audit["fixed_titles"].append((line_no, title or "(空)", new_t, raw_url))
                    title = new_t
                    stats["titlesCleaned"] += 1

            if was_error_title and not title_fixed_by_exact:
                audit["review_errors"].append((line_no, cat_name, tab_name, raw_title, raw_url))

            reclass_key = (host, cat_name, tab_name)
            if reclass_key in RECLASSIFY_RULES:
                new_cat, new_tab = RECLASSIFY_RULES[reclass_key]
                audit["reclassified"].append((line_no, title, f"{cat_name}>{tab_name}", f"{new_cat}>{new_tab}", raw_url))
                cat_name, tab_name = new_cat, new_tab
                stats["reclassifiedCount"] += 1

            if is_public_raw_ip(raw_url):
                audit["review_public_ips"].append((line_no, cat_name, tab_name, title, raw_url))

            # 10. 统一命名标准预清洗（先剥离冗余括号域名、清理杂乱 Emoji/噪音、检测需科学上网 ▲）
            before_std = title
            base_t, has_thumb, has_proxy, chg = clean_base_title(title, raw_url)

            if "strip_bracket_domain" in chg:
                stats["bracketDomainsStripped"] += 1
                audit["naming_bracket_stripped"].append((line_no, cat_name, tab_name, before_std, base_t, raw_url))
            if "strip_emoji" in chg or "dedup_thumb" in chg:
                stats["emojiCleanedCount"] += 1
                audit["naming_emoji_cleaned"].append((line_no, cat_name, tab_name, before_std, base_t, raw_url))
            if "fix_noise" in chg or "norm_prefix_dash" in chg:
                stats["noiseFixedCount"] += 1
                audit["naming_noise_fixed"].append((line_no, cat_name, tab_name, before_std, base_t, raw_url))
            if "auto_proxy_tri" in chg or "kx_text_to_tri" in chg:
                stats["autoProxyTagged"] += 1
                audit["naming_auto_proxy"].append((line_no, cat_name, tab_name, before_std, base_t, raw_url))
                parts = host.split(".")
                root_dom = ".".join(parts[-2:]) if len(parts) >= 2 else host
                audit["naming_proxy_domains"][root_dom] += 1

            # 检出截断残句（不盲改，全部记录到核对明细表）
            if RE_TRUNC_FRAGMENT.search(base_t) and len(base_t) >= 6:
                audit["naming_trunc_fragments"].append((line_no, cat_name, tab_name, base_t, raw_url))

            tag = (sub_tag or current_section_tag)[:14]

            if cat_name not in tree:
                tree[cat_name] = OrderedDict()
            if tab_name not in tree[cat_name]:
                tree[cat_name][tab_name] = []

            item_obj = {
                "t": base_t,
                "u": raw_url,
                "g": tag,
                "_thumb": has_thumb,
                "_proxy": has_proxy,
                "_line": line_no,
            }
            tree[cat_name][tab_name].append(item_obj)
            seen_canonical[ckey] = item_obj
            stats["validBookmarks"] += 1

        if RE_DL_CLOSE.search(line):
            if folder_stack:
                folder_stack.pop()
            current_section_tag = ""

    # 11. 全局同名消歧（基于干净主体名：无重名则保持零域名，仅重名才加 " · 域名/路径"）
    base_counts = Counter()
    all_refs = []
    for cat_name, tabs_dict in tree.items():
        for tab_name, items in tabs_dict.items():
            for it in items:
                base_counts[it["t"]] += 1
                all_refs.append((cat_name, tab_name, it))

    dup_bases = {t for t, c in base_counts.items() if c >= 2}
    # 统计每个重名组涉及的域名集合：若跨不同域名撞名，优先用域名区分；若同域名多页面撞名，用路径区分
    dup_host_counts = Counter()
    dup_hosts = {}
    for _, _, it in all_refs:
        if it["t"] in dup_bases:
            d = extract_domain(it["u"])
            dup_hosts.setdefault(it["t"], set()).add(d)
            dup_host_counts[(it["t"], d)] += 1

    used_final_bases = Counter()
    for cat_name, tab_name, it in all_refs:
        base_t = it["t"]
        if base_t in dup_bases:
            dom = extract_domain(it["u"])
            if len(dup_hosts.get(base_t, set())) > 1 and dup_host_counts[(base_t, dom)] == 1:
                suffix = dom
            else:
                suffix = extract_disambig_label(it["u"])
            if suffix and suffix.lower() not in base_t.lower():
                cand = f"{base_t} · {suffix}"
            else:
                cand = f"{base_t} · {dom}"
            used_final_bases[cand] += 1
            if used_final_bases[cand] > 1:
                cand = f"{cand} ({used_final_bases[cand]})"
            it["t"] = cand
            stats["disambiguatedCount"] += 1
            audit["disambiguated"].append((cat_name, tab_name, base_t, cand, it["u"]))

        # 统一在末尾挂回 👍 / ▲ 标记
        badges = []
        if it.pop("_thumb", False):
            badges.append("👍")
        if it.pop("_proxy", False):
            badges.append("▲")
        it.pop("_line", None)
        if badges:
            it["t"] = f"{it['t']} {' '.join(badges)}"

    for tabs_dict in tree.values():
        for items in tabs_dict.values():
            for it in items:
                if it["u"].lower().startswith("http://"):
                    audit["http_count"] += 1

    return tree, stats, audit


def check_url_alive(url: str, timeout: float = 6.0) -> bool:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    headers = {"User-Agent": "Mozilla/5.0 (compatible; BookmarkChecker/1.0)"}
    for method in ("HEAD", "GET"):
        req = urllib.request.Request(url, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                return resp.status < 400 or resp.status in (401, 403, 405, 429)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 405, 429):
                return True
            if method == "HEAD" and e.code in (400, 404, 500):
                continue
            return False
        except Exception:
            if method == "HEAD":
                continue
            return False
    return False


def filter_dead_links(tree, stats, workers: int = 32, timeout: float = 6.0):
    all_items = []
    for tabs_dict in tree.values():
        for items in tabs_dict.values():
            all_items.extend(items)
    print(f"[INFO] 正在并发检测 {len(all_items):,} 条链接连通性（workers={workers}, timeout={timeout}s）...")

    alive_map = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        fut_map = {ex.submit(check_url_alive, it["u"], timeout): it["u"] for it in all_items}
        done = 0
        for fut in concurrent.futures.as_completed(fut_map):
            u = fut_map[fut]
            try:
                alive_map[u] = fut.result()
            except Exception:
                alive_map[u] = False
            done += 1
            if done % 500 == 0 or done == len(all_items):
                print(f"  进度：{done:,}/{len(all_items):,}")

    removed = 0
    for cat_name in list(tree.keys()):
        for tab_name in list(tree[cat_name].keys()):
            before = len(tree[cat_name][tab_name])
            tree[cat_name][tab_name] = [it for it in tree[cat_name][tab_name] if alive_map.get(it["u"], True)]
            removed += before - len(tree[cat_name][tab_name])
            if not tree[cat_name][tab_name]:
                del tree[cat_name][tab_name]
        if not tree[cat_name]:
            del tree[cat_name]

    stats["deadLinksFiltered"] = removed
    stats["validBookmarks"] -= removed


def export_netscape_html(tree, output_html_path: str):
    os.makedirs(os.path.dirname(os.path.abspath(output_html_path)), exist_ok=True)
    now_ts = int(datetime.datetime.now().timestamp())
    lines = [
        "<!DOCTYPE NETSCAPE-Bookmark-file-1>",
        "<!-- Cleaned & Standardized by build_bookmarks.py -->",
        '<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">',
        "<TITLE>Bookmarks (Cleaned)</TITLE>",
        "<H1>Bookmarks</H1>",
        "<DL><p>",
        f'    <DT><H3 ADD_DATE="{now_ts}" LAST_MODIFIED="{now_ts}" PERSONAL_TOOLBAR_FOLDER="true">书签栏</H3>',
        "    <DL><p>",
    ]
    for cat_name, tabs_dict in tree.items():
        lines.append(f'        <DT><H3 ADD_DATE="{now_ts}" LAST_MODIFIED="{now_ts}">{html.escape(cat_name)}</H3>')
        lines.append("        <DL><p>")
        for tab_name, items in tabs_dict.items():
            lines.append(f'            <DT><H3 ADD_DATE="{now_ts}" LAST_MODIFIED="{now_ts}">{html.escape(tab_name)}</H3>')
            lines.append("            <DL><p>")
            for it in items:
                u_esc = html.escape(it["u"], quote=True)
                t_esc = html.escape(it["t"])
                lines.append(f'                <DT><A HREF="{u_esc}" ADD_DATE="{now_ts}">{t_esc}</A>')
            lines.append("            </DL><p>")
        lines.append("        </DL><p>")
    lines.extend(["    </DL><p>", "</DL><p>"])
    with open(output_html_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def _esc_md(val: str) -> str:
    return val.replace("|", "\\|").replace("[", "\\[").replace("]", "\\]")


def _md_link(url: str, label: str = "") -> str:
    safe_url = url.replace(" ", "%20").replace("(", "%28").replace(")", "%29")
    disp = label if label else (url if len(url) <= 64 else url[:61] + "…")
    disp = disp.replace("|", "\\|").replace("[", "\\[").replace("]", "\\]")
    return f"[{disp}]({safe_url})"


def export_naming_report(stats, audit, report_path: str, source_name: str):
    """导出命名规范化汇总 + 全部截断残句核对明细（全超链接）。"""
    os.makedirs(os.path.dirname(os.path.abspath(report_path)), exist_ok=True)
    today = datetime.date.today().isoformat()

    md = [
        f"# 书签命名规范化与残句核对明细（{today}）",
        "",
        f"- **数据来源**：`{source_name}`（清洗后共 **{stats['validBookmarks']:,}** 条有效书签）",
        "- **已执行的统一规范**：保留并规范 `👍` / `▲` 标记在标题末尾；自动为需科学上网站点补打 `▲`；无重名的 `（域名）` 全部剥离（仅重名时统一使用 `主名 · 域名/路径`）；修复残缺括号、`#`、重复前缀与中英文空格。",
        "- **暂未盲改项**：下方第 1 节列出全部 **截断残句标题**（每条带可点击超链接），等你核对后按需一键替换。",
        "",
        "## 命名改造总览",
        "",
        "| 规范化项目 | 命中条数 | 处理说明 |",
        "| :--- | ---: | :--- |",
        f"| 自动补打 `▲`（需科学上网） | {stats['autoProxyTagged']:,} | 基于境外被墙域名库及标题「需科学/翻墙」自动识别并统一置尾 |",
        f"| 剥离冗余括号域名 `（domain）` | {stats['bracketDomainsStripped']:,} | 无重名则彻底剥离；重名项自动改用 `主名 · 域名` |",
        f"| 同名标题统一消歧 | {stats['disambiguatedCount']:,} | 跨域名用 `主名 · 域名`，同域名用 `主名 · 路径` |",
        f"| 清理杂乱 Emoji 与重复 `👍` | {stats['emojiCleanedCount']:,} | 清掉 `🌐📦🤖📸🍿` 等杂乱符号，保留单个 `👍` 与 `▲` |",
        f"| 修复残缺括号、`#` 与 `付费 - ` 前缀 | {stats['noiseFixedCount']:,} | 如 `官网】Ventoy` → `Ventoy`，`付费 - MacV` → `MacV · 付费` |",
        f"| 检出截断残句标题（待核对） | {len(audit['naming_trunc_fragments']):,} | 暂保留原样，全量列于下方供你逐条核对 |",
        "",
        f"## 一、全部截断残句标题核对明细（共 {len(audit['naming_trunc_fragments'])} 条，全超链接）",
        "",
        "| 序号 | 原行号 | 所属目录 | 当前标题 | 链接 |",
        "| ---: | ---: | :--- | :--- | :--- |",
    ]
    for i, (line_no, c, tb, t, u) in enumerate(audit["naming_trunc_fragments"], 1):
        md.append(f"| {i} | L{line_no} | {_esc_md(c)} > {_esc_md(tb)} | {_esc_md(t)} | {_md_link(u)} |")
    md.append("")

    md.append(f"## 二、已修复的残缺括号、`#` 与前缀噪音（全量 {len(audit['naming_noise_fixed'])} 条）")
    md.append("")
    md.append("| 原行号 | 目录 | 改前 | 改后（主体） | 链接 |")
    md.append("| ---: | :--- | :--- | :--- | :--- |")
    for line_no, c, tb, old_t, new_t, u in audit["naming_noise_fixed"]:
        md.append(f"| L{line_no} | {_esc_md(c)} > {_esc_md(tb)} | {_esc_md(old_t)} | **{_esc_md(new_t)}** | {_md_link(u)} |")
    md.append("")

    md.append(f"## 三、已清理杂乱 Emoji / 重复 `👍`（全量 {len(audit['naming_emoji_cleaned'])} 条）")
    md.append("")
    md.append("| 原行号 | 目录 | 改前 | 改后（主体） | 链接 |")
    md.append("| ---: | :--- | :--- | :--- | :--- |")
    for line_no, c, tb, old_t, new_t, u in audit["naming_emoji_cleaned"]:
        md.append(f"| L{line_no} | {_esc_md(c)} > {_esc_md(tb)} | {_esc_md(old_t)} | **{_esc_md(new_t)}** | {_md_link(u)} |")
    md.append("")

    md.append(f"## 四、自动补打 `▲`（需科学上网）统计与抽样（共 {len(audit['naming_auto_proxy'])} 条）")
    md.append("")
    md.append("### 高频命中域名分布（Top 20）")
    md.append("")
    md.append("| 域名 | 补打 `▲` 数量 |")
    md.append("| :--- | ---: |")
    for dom, cnt in audit["naming_proxy_domains"].most_common(20):
        md.append(f"| `{dom}` | {cnt} |")
    md.append("")
    md.append("### 补标前后抽样（前 40 条）")
    md.append("")
    md.append("| 原行号 | 目录 | 改前 | 改后 | 链接 |")
    md.append("| ---: | :--- | :--- | :--- | :--- |")
    for line_no, c, tb, old_t, new_t, u in audit["naming_auto_proxy"][:40]:
        md.append(f"| L{line_no} | {_esc_md(c)} > {_esc_md(tb)} | {_esc_md(old_t)} | **{_esc_md(new_t)} ▲** | {_md_link(u)} |")
    md.append("")

    md.append(f"## 五、剥离冗余括号域名 `（domain）` 抽样（共 {len(audit['naming_bracket_stripped'])} 条，展示前 40 条）")
    md.append("")
    md.append("| 原行号 | 目录 | 改前 | 剥离后主体名 | 链接 |")
    md.append("| ---: | :--- | :--- | :--- | :--- |")
    for line_no, c, tb, old_t, new_t, u in audit["naming_bracket_stripped"][:40]:
        md.append(f"| L{line_no} | {_esc_md(c)} > {_esc_md(tb)} | {_esc_md(old_t)} | **{_esc_md(new_t)}** | {_md_link(u)} |")
    md.append("")

    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(md))


def export_audit_report(stats, audit, report_path: str, source_name: str):
    os.makedirs(os.path.dirname(os.path.abspath(report_path)), exist_ok=True)
    today = datetime.date.today().isoformat()

    md = [
        f"# 书签清洗与待复核明细（{today} · 命名标准化版）",
        "",
        f"- **原始文件**：`{source_name}`",
        f"- **原始 `<a>` 总数**：{stats['totalAnchors']:,}",
        f"- **清洗后保留有效书签**：**{stats['validBookmarks']:,}**",
        "",
        "## 一、清洗与命名总览",
        "",
        "| 处理项 | 数量 | 处理方式 |",
        "| :--- | ---: | :--- |",
        f"| RunningCheese 分隔线 | {stats['separatorsFiltered']:,} | 已过滤（保留分段标签） |",
        f"| `javascript:` 小书签 | {stats['jsBookmarkletsFiltered']:,} | 已过滤 |",
        f"| 非 HTTP 协议（`about:` 等） | {stats['otherNonHttpFiltered']:,} | 已过滤 |",
        f"| 损坏的伪装 HTTP 小书签 | {stats['brokenJsHttpFiltered']:,} | 已删除（L949/L2009 已截断恢复） |",
        f"| 内网/局域网地址 | {stats['lanFiltered']:,} | 已删除（含明文登录 token） |",
        f"| 个人私有/公司内部门户 | {stats['privateFiltered']:,} | 已删除（公网脱敏） |",
        f"| 明确灰产/成人 NSFW 站点 | {stats['nsfwFiltered']:,} | 已删除（公网合规） |",
        f"| 直链安装包（`.exe/.apk/.img`） | {stats['installersFiltered']:,} | 已删除 |",
        f"| 规范化重复 URL | {stats['duplicatesFiltered']:,} | 已合并（优先保留 HTTPS） |",
        f"| 自动补打 `▲`（需科学上网） | {stats['autoProxyTagged']:,} | 已统一置尾 |",
        f"| 剥离冗余括号域名 | {stats['bracketDomainsStripped']:,} | 无重名全剥离，重名改 `主名 · 域名` |",
        f"| 剥离脚本污染分类后缀 | {stats['suffixesStripped']:,} | 已自动还原 |",
        f"| 精确改名/脱敏/跨类纠偏 | {len(audit['fixed_titles']):,} / {stats['reclassifiedCount']:,} | 已自动修复 |",
        f"| 同名标题路径/域名消歧 | {stats['disambiguatedCount']:,} | 已统一格式 |",
        "",
        "## 二、已删除明细（全超链接）",
        "",
    ]

    def add_removed_section(title, rows):
        md.append(f"### {title}（{len(rows)} 条）")
        md.append("")
        if not rows:
            md.append("无。")
            md.append("")
            return
        md.append("| 原行号 | 原目录 | 标题 | 链接 |")
        md.append("| ---: | :--- | :--- | :--- |")
        for r in rows:
            line_no, c, tb, t, u = r[:5]
            md.append(f"| L{line_no} | {_esc_md(c)} > {_esc_md(tb)} | {_esc_md(t)} | {_md_link(u)} |")
        md.append("")

    add_removed_section("1. 损坏的伪装 HTTP 小书签", audit["removed_broken_js"])
    add_removed_section("2. 内网/局域网地址", audit["removed_lan"])
    add_removed_section("3. 个人私有链接与公司内部门户", audit["removed_private"])
    add_removed_section("4. 明确灰产/成人 NSFW 站点", audit["removed_nsfw"])
    add_removed_section("5. 直链安装包（.exe/.apk/.img）", audit["removed_installers"])

    if audit["removed_duplicates"]:
        md.append(f"### 6. 规范化重复 URL（{len(audit['removed_duplicates'])} 条）")
        md.append("")
        md.append("| 原行号 | 原目录 | 标题 | 重复链接 | 是否触发 HTTPS 升级 |")
        md.append("| ---: | :--- | :--- | :--- | :--- |")
        for line_no, c, tb, t, u, upg in audit["removed_duplicates"]:
            md.append(f"| L{line_no} | {_esc_md(c)} > {_esc_md(tb)} | {_esc_md(t)} | {_md_link(u)} | {'是' if upg else '否'} |")
        md.append("")

    md.append("## 三、待复核清单（未盲删，全超链接）")
    md.append("")
    md.append(f"### 1. 疑似失效/审核中/停服页面（{len(audit['review_errors'])} 条）")
    md.append("")
    md.append("| 原行号 | 目录 | 原标题 | 链接 |")
    md.append("| ---: | :--- | :--- | :--- |")
    for line_no, c, tb, t, u in audit["review_errors"]:
        md.append(f"| L{line_no} | {_esc_md(c)} > {_esc_md(tb)} | {_esc_md(t)} | {_md_link(u)} |")
    md.append("")

    md.append(f"### 2. 公网纯 IP 地址（{len(audit['review_public_ips'])} 条）")
    md.append("")
    md.append("| 原行号 | 目录 | 标题 | 链接 |")
    md.append("| ---: | :--- | :--- | :--- |")
    for line_no, c, tb, t, u in audit["review_public_ips"]:
        md.append(f"| L{line_no} | {_esc_md(c)} > {_esc_md(tb)} | {_esc_md(t)} | {_md_link(u)} |")
    md.append("")

    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(md))


def write_sharded_json(tree, stats, output_dir: str, source_name: str):
    data_dir = os.path.join(output_dir, "data")
    os.makedirs(data_dir, exist_ok=True)
    for old_name in os.listdir(data_dir):
        if old_name.endswith(".json"):
            os.remove(os.path.join(data_dir, old_name))

    categories_meta = []
    search_cats = []
    search_items = []
    shard_sizes = []
    used_ids = set()

    for idx, (cat_name, tabs_dict) in enumerate(tree.items()):
        if cat_name in CATEGORY_META:
            cat_id, icon = CATEGORY_META[cat_name]
        else:
            cat_id, icon = f"cat-{idx + 1:02d}", "folder"
        if cat_id in used_ids:
            cat_id = f"{cat_id}-{idx + 1}"
        used_ids.add(cat_id)

        tab_names = list(tabs_dict.keys())
        tab_meta = []
        shard_items = []

        for tab_idx, (tab_name, items) in enumerate(tabs_dict.items()):
            tab_meta.append({"name": tab_name, "count": len(items)})
            for item in items:
                shard_items.append([tab_idx, item["t"], item["u"], item["g"]])
                search_items.append([idx, tab_idx, item["t"], item["u"], item["g"]])

        preview_tabs = "、".join(tab_names[:4])
        suffix = f" 等 {len(tab_names)} 个子分区" if len(tab_names) > 4 else f"（共 {len(tab_names)} 个子分区）"
        cat_desc = f"涵盖 {preview_tabs}{suffix}"

        categories_meta.append({
            "id": cat_id,
            "name": cat_name,
            "icon": icon,
            "desc": cat_desc,
            "count": len(shard_items),
            "tabs": tab_meta,
        })
        search_cats.append({
            "id": cat_id,
            "name": cat_name,
            "tabs": tab_names,
        })

        shard_path = os.path.join(data_dir, f"{cat_id}.json")
        shard_payload = {
            "id": cat_id,
            "name": cat_name,
            "tabs": tab_names,
            "items": shard_items,
        }
        shard_bytes = json.dumps(shard_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with open(shard_path, "wb") as sf:
            sf.write(shard_bytes)
        shard_sizes.append((f"data/{cat_id}.json", len(shard_bytes), len(gzip.compress(shard_bytes))))

    categories_payload = {
        "generatedAt": datetime.date.today().isoformat(),
        "sourceFile": source_name,
        "totalBookmarks": stats["validBookmarks"],
        "totalCategories": len(categories_meta),
        "stats": stats,
        "categories": categories_meta,
    }
    cat_bytes = json.dumps(categories_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with open(os.path.join(output_dir, "categories.json"), "wb") as cf:
        cf.write(cat_bytes)

    search_payload = {"cats": search_cats, "items": search_items}
    idx_bytes = json.dumps(search_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with open(os.path.join(output_dir, "search-index.json"), "wb") as xf:
        xf.write(idx_bytes)

    return {
        "categoriesSize": (len(cat_bytes), len(gzip.compress(cat_bytes))),
        "searchIndexSize": (len(idx_bytes), len(gzip.compress(idx_bytes))),
        "shards": shard_sizes,
    }


def main():
    parser = argparse.ArgumentParser(description="将浏览器书签 HTML 清洗、统一命名标准并转换为纯静态分片 JSON 数据")
    parser.add_argument("input_html", help="导出的书签 HTML 文件路径")
    parser.add_argument("-o", "--output", default=".", help="输出目录（默认当前目录）")
    parser.add_argument("--export-html", default="", help="导出清洗后的标准 Netscape 书签 HTML 路径")
    parser.add_argument("--audit-report", default="", help="导出删改与待复核明细 Markdown 路径")
    parser.add_argument("--naming-report", default="", help="导出命名规范化与残句核对明细 Markdown 路径")
    parser.add_argument("--keep-private", action="store_true", help="保留个人私有/公司内部门户链接")
    parser.add_argument("--drop-proxy", action="store_true", help="剔除免费代理/科学上网节点订阅站（默认保留）")
    parser.add_argument("--keep-nsfw", action="store_true", help="保留成人/灰产站点")
    parser.add_argument("--keep-installers", action="store_true", help="保留直链安装包 (.exe/.apk/.img)")
    parser.add_argument("--check-dead", action="store_true", help="启用并发死链检测（需本机联网）")
    parser.add_argument("--workers", type=int, default=32, help="死链检测并发线程数（默认 32）")
    parser.add_argument("--timeout", type=float, default=6.0, help="单条链接检测超时秒数（默认 6.0）")
    args = parser.parse_args()

    tree, stats, audit = parse_bookmarks_html(
        args.input_html,
        keep_private=args.keep_private,
        keep_proxy=not args.drop_proxy,
        keep_nsfw=args.keep_nsfw,
        keep_installers=args.keep_installers,
    )
    if args.check_dead:
        filter_dead_links(tree, stats, workers=args.workers, timeout=args.timeout)

    sizes = write_sharded_json(tree, stats, args.output, os.path.basename(args.input_html))

    if args.export_html:
        export_netscape_html(tree, args.export_html)
        print(f"[OK] 清洗并标准化书签 HTML 已导出：{args.export_html}")
    if args.audit_report:
        export_audit_report(stats, audit, args.audit_report, os.path.basename(args.input_html))
        print(f"[OK] 清洗明细与待复核报告已导出：{args.audit_report}")
    if args.naming_report:
        export_naming_report(stats, audit, args.naming_report, os.path.basename(args.input_html))
        print(f"[OK] 命名规范化与残句核对明细已导出：{args.naming_report}")

    print(f"[OK] 标准化完成：{args.input_html}")
    print(f"  - 有效书签：{stats['validBookmarks']:,}（{len(tree)} 个一级大类）")
    print(
        f"  - 命名规范化：补打 ▲ {stats['autoProxyTagged']} | 剥离括号域名 {stats['bracketDomainsStripped']} | "
        f"清杂乱 Emoji {stats['emojiCleanedCount']} | 修噪音 {stats['noiseFixedCount']} | "
        f"同名消歧 {stats['disambiguatedCount']} | 待核对残句 {len(audit['naming_trunc_fragments'])}"
    )


if __name__ == "__main__":
    main()
