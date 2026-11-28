# -*- coding: utf-8 -*-
"""
拜托了荔枝 · 每日自动采集脚本
运行在 GitHub Actions 上，采集「新闻 / 美食趋势线索 / 拍摄技巧线索」，
生成 data/auto-feed.json，供工作台页面自动拉取。

设计原则：
- 只写 auto-feed.json，绝不碰手动数据文件，避免两边互相覆盖
- 每个采集源独立容错，单个源失败不影响整体出稿
- 按标题去重，每类保留最近 N 条，避免文件无限膨胀
- 使用中文 RSS 源池（爱范儿 / 少数派 / 新浪），境内境外均可访问
- 说明：抖音/小红书真实视频数据与「你自己账号」的数据复盘需登录 Cookie，
  公开 Actions 无法稳定获取，故复盘留空由页面手动录入；视频/技巧给的是「话题线索」。
"""
import os, re, json, html, urllib.request, urllib.parse, hashlib
from datetime import datetime, timedelta, timezone

OUT_PATH = os.environ.get("FEED_PATH", "data/auto-feed.json")
TARGET_PER_CAT = 10   # 每个分类/标签的每日目标条数（用户要求 ≥10）
AIM_PER_CAT = 13      # 实际争取采到 13 条，留出去重后仍 ≥10 的余量
KEEP_PER_CAT = 24     # 合并后每个分类最多保留条数（含历史前几天）
TIMEOUT = 10          # 单源超时（秒）

CN_TZ = timezone(timedelta(hours=8))
NOW = datetime.now(CN_TZ)
TODAY = NOW.strftime("%Y-%m-%d")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")

# 中文 RSS 源池：境内境外均可访问，覆盖科技/财经/社会/国内/国际
RSS_POOL = [
    "https://www.ifanr.com/feed",                        # 爱范儿：科技/AI/行业
    "https://sspai.com/feed",                            # 少数派：科技/生活/技巧
    "https://rss.sina.com.cn/tech/rollnews.xml",         # 新浪科技
    "https://rss.sina.com.cn/news/marquee/ddt.xml",      # 新浪滚动新闻
    "https://rss.sina.com.cn/news/china/focus15.xml",    # 新浪国内焦点
    "https://rss.sina.com.cn/news/world/focus15.xml",    # 新浪国际焦点
    "https://rss.sina.com.cn/news/society/focus15.xml",  # 新浪社会焦点
]

# ============================================================
# 各分类定向查询词（Google News，境外 Actions 主力；境内超时自动跳过）
# 每类配多组关键词，逐组采集直到该类凑满 AIM_PER_CAT 条
# ============================================================
NEWS_QUERIES = {
    "AI资讯":  ["AI 人工智能 新闻", "大模型 发布", "人工智能 应用 落地", "AI 视频 生成", "机器人 智能", "算力 芯片"],
    "财税法规": ["税收 政策 新规", "财税 法规", "税务 申报", "金融 监管 政策", "财政部 通知", "个体户 减税"],
    "行业动态": ["行业 市场报告", "消费 行业 趋势", "电商 行业", "新能源 产业", "公司 融资 发布", "预制菜 行业"],
    "时事热点": ["社会 热点 新闻", "天气 预警", "食品安全 通报", "消费 提醒", "民生 新闻", "出行 假期"],
    "时政要闻": ["国务院 政策 发布", "时政 要闻", "部委 通知", "民生 政策", "经济 政策", "乡村 振兴"],
}
HOT_QUERIES = [   # 美食爆款视频线索：按平台标签各需 ≥10 → 总量需 ≥22
    "美食 教程 视频", "家常菜 做法", "冬至 美食", "冬季 美食 热腾腾", "早餐 做法 简易",
    "甜品 烘焙 教程", "空气炸锅 食谱", "快手菜 一人食", "下饭菜 家常", "美食 博主 爆款",
    "小吃 街头 美食", "汤 煲 暖胃", "烘焙 新手", "深夜食堂 美食", "减脂餐 食谱",
]
SKILL_QUERIES = {  # 技巧三类各需 ≥10
    "拍摄技巧": ["视频 拍摄技巧", "手机 摄影 技巧", "构图 教程", "美食 视频 拍摄", "短视频 运镜", "相机 参数 设置"],
    "打光技巧": ["打光 教程", "布光 灯光 技巧", "补光灯 推荐", "摄影 灯光 教学", "直播 打光", "氛围 灯光"],
    "剪辑技巧": ["视频 剪辑 教程", "剪映 技巧", "转场 技巧", "剪辑 节奏 卡点", "后期 调色", "短视频 后期"],
}

# Google News 作为境外补充源（Actions 上可用；境内超时会自动跳过）
def gnews_url(keyword):
    q = urllib.parse.quote(keyword)
    return ("https://news.google.com/rss/search?q=%s"
            "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans" % q)


# ============================================================
# 节气 / 节日日历（近似日期，每年误差1天内）+ 对应美食搭配
# ============================================================
SOLAR_TERMS = [
    (1, 6, "小寒"), (1, 20, "大寒"), (2, 4, "立春"), (2, 19, "雨水"),
    (3, 6, "惊蛰"), (3, 21, "春分"), (4, 5, "清明"), (4, 20, "谷雨"),
    (5, 6, "立夏"), (5, 21, "小满"), (6, 6, "芒种"), (6, 21, "夏至"),
    (7, 7, "小暑"), (7, 23, "大暑"), (8, 7, "立秋"), (8, 23, "处暑"),
    (9, 8, "白露"), (9, 23, "秋分"), (10, 8, "寒露"), (10, 23, "霜降"),
    (11, 7, "立冬"), (11, 22, "小雪"), (12, 7, "大雪"), (12, 22, "冬至"),
]
# 农历/公历节日（2026年；每年需微调农历项）
FESTIVALS = [
    (1, 1, "元旦"), (2, 17, "春节"), (2, 3, "元宵节"), (5, 31, "端午节"),
    (9, 25, "中秋节"), (10, 1, "国庆节"), (12, 25, "圣诞节"), (1, 27, "腊八节"),
]
TERM_FOOD = {  # 节气/节日 → 代表美食（用于定向搜索）
    "冬至": "冬至 饺子 汤圆", "立冬": "立冬 进补 美食", "小雪": "小雪 腌菜 美食",
    "大雪": "大雪 暖锅 美食", "小寒": "腊八粥 羊肉", "大寒": "年味 美食",
    "立春": "立春 春饼 咬春", "春节": "年夜饭 菜谱", "元宵节": "元宵 汤圆 做法",
    "清明": "青团 做法", "立夏": "立夏 蛋 美食", "端午": "粽子 做法",
    "夏至": "夏至 凉面", "中秋": "月饼 做法", "国庆节": "假期 美食 家宴",
    "圣诞节": "圣诞 甜品 烘焙", "腊八节": "腊八粥 做法", "元旦": "跨年 美食",
}
SEASON_HINT = {12: "冬季 暖胃 炖菜", 1: "冬季 暖胃 炖菜", 2: "春季 时令 美食",
               3: "春季 时令 美食", 4: "春季 时令 美食", 5: "夏季 清凉 美食",
               6: "夏季 清凉 美食", 7: "夏季 清凉 美食", 8: "秋季 滋补 美食",
               9: "秋季 滋补 美食", 10: "秋季 滋补 美食", 11: "冬季 暖胃 炖菜"}

def upcoming_terms(days_ahead=7):
    """返回未来 days_ahead 天内（含今天）的节气/节日名列表 + 当前季节提示词"""
    out = []
    for i in range(days_ahead + 1):
        d = NOW + timedelta(days=i)
        for m, dd, name in SOLAR_TERMS:
            if (d.month, d.day) == (m, dd):
                out.append(name)
        for m, dd, name in FESTIVALS:
            if (d.month, d.day) == (m, dd):
                out.append(name)
    return out, SEASON_HINT.get(NOW.month, "")


# ============================================================
# 热搜榜（真实站内热度数据）
# ============================================================
def douyin_hot_words():
    """抖音热榜官方公开接口：返回 [(词, 热度)]"""
    try:
        raw = fetch("https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/")
        data = json.loads(raw)
        return [(x.get("word", ""), x.get("hot_value", 0))
                for x in data.get("word_list", []) if x.get("word")]
    except Exception as e:
        log("抖音热榜失败", str(e)[:60])
        return []

def baidu_hot_words():
    """百度热搜公开接口：返回 [(词, 热度)]"""
    try:
        raw = fetch("https://top.baidu.com/api/board?platform=wise&tab=realtime")
        data = json.loads(raw)
        words = []
        for card in data.get("data", {}).get("cards", []):
            for comp in card.get("content", []):
                if isinstance(comp, dict) and comp.get("word"):
                    words.append((comp["word"], comp.get("hotScore", 0)))
        return words
    except Exception as e:
        log("百度热搜失败", str(e)[:60])
        return []

FOOD_HINTS = ["吃", "美食", "菜", "饭", "奶茶", "火锅", "面", "饼", "汤", "烘焙",
              "早餐", "宵夜", "外卖", "零食", "水果", "蛋糕", "饺子", "粽子", "月饼",
              "烧烤", "火锅", "螺蛳粉", "麻辣烫", "咖啡", "做法", "食谱", "厨"]

def food_words_from_hot(words):
    """从热搜词中筛出美食相关的"""
    return [(w, h) for w, h in words if any(k in w for k in FOOD_HINTS)]


# 来源域名 → 中文平台名
SOURCE_NAMES = {
    "rss.sina.com.cn": "新浪新闻", "news.sina.com.cn": "新浪新闻",
    "finance.sina.com.cn": "新浪财经", "www.ifanr.com": "爱范儿",
    "sspai.com": "少数派", "36kr.com": "36氪", "www.36kr.com": "36氪",
    "news.google.com": "谷歌新闻", "bilibili.com": "哔哩哔哩",
    "www.bilibili.com": "哔哩哔哩", "thepaper.cn": "澎湃新闻",
    "people.com.cn": "人民网", "www.people.com.cn": "人民网",
    "chinatax.gov.cn": "国家税务总局", "gov.cn": "中国政府网",
}

# 标题/摘要中出现即视为"含权威观点"
EXPERT_HINTS = ["专家", "院士", "教授", "分析师", "研究员", "经济学家",
                "央行行长", "表示", "认为", "建议", "指出", "观点", "解读"]


def log(*a):
    print("[荔枝采集]", *a, flush=True)


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        raw = r.read()
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gbk", "ignore")


def strip_html(s):
    s = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", s, flags=re.S)   # 先提取 CDATA 内容，避免被去标签误删
    s = re.sub(r"<script.*?</script>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<style.*?</style>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def truncate(s, n=200):
    s = strip_html(s)
    return s if len(s) <= n else s[:n].rstrip() + "…"


def parse_rss(xml):
    items = []
    blocks = re.findall(r"<item\b[^>]*>(.*?)</item>", xml, flags=re.S | re.I)
    for b in blocks:
        def grab(tag):
            m = re.search(r"<%s\b[^>]*>(.*?)</%s>" % (tag, tag), b, flags=re.S | re.I)
            return m.group(1) if m else ""

        title = strip_html(grab("title"))
        link = strip_html(grab("link"))
        if not link:
            m = re.search(r'<link[^>]*href=["\']([^"\']+)', b, flags=re.I)
            link = m.group(1) if m else ""
        desc = grab("description")
        pub = strip_html(grab("pubDate")) or strip_html(grab("published"))
        if title:
            items.append({"title": title, "link": link, "desc": desc, "pub": pub})
    return items


def fmt_pubtime(pub):
    """RSS 时间字符串 → 北京时间 'MM-DD HH:mm'；解析失败返回空"""
    if not pub:
        return ""
    fmts = ["%a, %d %b %Y %H:%M:%S %Z", "%a, %d %b %Y %H:%M:%S %z",
            "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S"]
    for f in fmts:
        try:
            dt = datetime.strptime(pub.strip(), f)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(CN_TZ).strftime("%m-%d %H:%M")
        except ValueError:
            continue
    return ""


def source_name(link):
    """链接 → 中文来源平台名；映射表没有的用域名"""
    try:
        host = urllib.parse.urlsplit(link).netloc.replace("www.", "")
    except ValueError:
        return ""
    if host in SOURCE_NAMES:
        return SOURCE_NAMES[host]
    for k, v in SOURCE_NAMES.items():
        if host.endswith(k.replace("www.", "")):
            return v
    return host


def clean_desc(s):
    """清洗 RSS 摘要：去掉公众号推广尾巴、标签串"""
    s = strip_html(s)
    # 去掉常见的推广尾巴
    s = re.sub(r"#?欢迎关注.{0,40}微信公众号.{0,60}$", "", s)
    s = re.sub(r"#\S+", "", s)
    s = re.sub(r"点击.{0,10}关注.{0,20}$", "", s)
    return s.strip()


def fetch_pool():
    """从通用 RSS 源池抓全部条目，返回去重后的列表（兜底源）"""
    seen, out = set(), []
    for url in RSS_POOL:
        try:
            items = parse_rss(fetch(url))
        except Exception as e:
            log("源失败", url, str(e)[:60])
            continue
        added = 0
        for it in items:
            if it["title"] in seen:
                continue
            seen.add(it["title"])
            out.append(it)
            added += 1
        log("源", url.split("/")[2], "新增", added)
    return out


GNEWS_STATE = {"fail": 0, "off": False}   # Google News 熔断状态：连续失败 3 次即关闭

def gnews_open():
    return not GNEWS_STATE["off"]

def gnews_report(ok):
    if ok:
        GNEWS_STATE["fail"] = 0
        return
    GNEWS_STATE["fail"] += 1
    if GNEWS_STATE["fail"] >= 3:
        GNEWS_STATE["off"] = True
        log("Google News 连续失败，熔断跳过剩余定向查询（境内网络属正常现象）")

def fetch_kw(kw, seen):
    """按关键词拉 Google News，返回去重后的新条目列表（失败返回空）"""
    if not gnews_open():
        return []
    try:
        items = parse_rss(fetch(gnews_url(kw)))
    except Exception:
        gnews_report(False)
        return []
    gnews_report(True)
    out = []
    for it in items[:15]:
        if it["title"] in seen:
            continue
        seen.add(it["title"])
        out.append(it)
    return out


def mkid(prefix, title):
    h = hashlib.md5(title.encode("utf-8")).hexdigest()[:8]
    return prefix + TODAY.replace("-", "") + h


# 关键词 → 分类 的归类规则（按标题关键词命中）
CAT_RULES = [
    ("AI资讯",   ["AI", "人工智能", "大模型", "算法", "机器人", "智驾", "OpenAI", "算力"]),
    ("财税法规", ["税", "法规", "政策", "监管", "金融", "央行", "财政", "证监会", "上市"]),
    ("行业动态", ["行业", "市场", "产业", "汽车", "电动车", "发布会", "营收", "车展", "融资"]),
    ("时事热点", ["热", "榜", "事故", "通报", "地震", "天气", "春运", "假期"]),
    ("时政要闻", ["国务院", "中央", "国家", "部委", "两会", "书记", "总理"]),
]


def classify(title):
    for cat, kws in CAT_RULES:
        if any(k.lower() in title.lower() for k in kws):
            return cat
    return "行业动态"  # 兜底


def collect_news(pool):
    """五类新闻：每类定向查询采满 AIM_PER_CAT 条，通用池兜底"""
    seen = set(it["title"] for it in pool)
    buckets = {c: [] for c, _ in CAT_RULES}
    used_titles = set()

    def add(it, cat):
        if it["title"] in used_titles:
            return
        used_titles.add(it["title"])
        summary = truncate(clean_desc(it["desc"]), 200)
        if len(summary) < 10:
            summary = it["title"][:200]
        text = it["title"] + " " + summary
        buckets[cat].append({
            "id": mkid("n", it["title"]),
            "cat": cat,
            "date": TODAY,
            "title": it["title"],
            "summary": summary,
            "pubtime": fmt_pubtime(it.get("pub", "")),
            "expert": any(k in text for k in EXPERT_HINTS),
            "source": source_name(it["link"]) or "RSS",
            "link": it["link"],
        })

    # 1) 每类定向查询，逐关键词采集直到凑满
    for cat, queries in NEWS_QUERIES.items():
        for kw in queries:
            if len(buckets[cat]) >= AIM_PER_CAT:
                break
            for it in fetch_kw(kw, seen):
                add(it, cat)
                if len(buckets[cat]) >= AIM_PER_CAT:
                    break
            log("新闻定向", cat, len(buckets[cat]), "条 (查询:", kw, ")")
    # 2) 通用池兜底（关键词命中分类）
    for it in pool:
        for cat, lst in buckets.items():
            if len(lst) >= AIM_PER_CAT:
                continue
            if cat == classify(it["title"]):
                add(it, cat)
    for cat, lst in buckets.items():
        log("新闻", cat, len(lst), "条", "✓" if len(lst) >= TARGET_PER_CAT else "⚠不足")
    return [x for lst in buckets.values() for x in lst]


def collect_hots(pool):
    """爆款视频选题线索：抖音热榜美食词 + 百度热搜美食词 + 临近节气/节日美食 + 补充搜索。
    抖音热榜词是真·抖音站内热度；platform 按真实来源分配（热榜→抖音，热搜/节气→均衡分配）。
    按用户要求：不再生成火爆原因/原创思路。"""
    seen = set(it["title"] for it in pool)
    out, used = [], set()

    def add(title, platform, tag, summary, link, hotvalue=""):
        if title in used or sum(1 for x in out if x["platform"] == platform) >= AIM_PER_CAT:
            return False
        used.add(title)
        out.append({
            "id": mkid("h", title),
            "platform": platform,
            "tag": tag,
            "date": TODAY,
            "title": title,
            "summary": summary,
            "link": link,
            **({"hotvalue": str(hotvalue)} if hotvalue else {}),
        })
        return True

    dy_count = lambda: sum(1 for x in out if x["platform"] == "抖音")
    xhs_count = lambda: sum(1 for x in out if x["platform"] == "小红书")
    pick = lambda: "抖音" if dy_count() <= xhs_count() else "小红书"

    # 1) 抖音热榜美食词（真·抖音站内热度）→ platform 抖音
    dy_words = food_words_from_hot(douyin_hot_words())
    for w, h in dy_words:
        if dy_count() >= AIM_PER_CAT:
            break
        add(w, "抖音", "抖音热榜,美食", "【抖音热榜】当前热度值约 %s，抖音站内正在被大量搜索和讨论。" % f"{int(h):,}" if h else "【抖音热榜】站内热搜词。", "https://www.douyin.com/hot", h)
    log("抖音热榜美食词", len(dy_words), "→ 已收", dy_count())

    # 2) 百度热搜美食词 → platform 小红书
    bd_words = food_words_from_hot(baidu_hot_words())
    for w, h in bd_words:
        if xhs_count() >= AIM_PER_CAT:
            break
        add(w, "小红书", "全网热搜,美食", "【百度热搜】全网搜索量正在上升的美食话题，小红书同类选题热度通常同步走高。", "https://top.baidu.com/board?tab=realtime")
    log("百度热搜美食词", len(bd_words), "→ 已收", xhs_count())

    # 3) 临近节气/节日 → 定向搜代表美食
    terms, season = upcoming_terms()
    queries = []
    for t in terms:
        if t in TERM_FOOD:
            queries.append(("节气节日:" + t, TERM_FOOD[t], "节气节日," + t))
    if season:
        queries.append(("季节时令", season, "季节时令"))
    log("临近节气/节日:", "、".join(terms) if terms else "无（7天内）", "| 季节词:", season)
    for label, kw, tag in queries:
        for plat in ("抖音", "小红书"):
            if {"抖音": dy_count, "小红书": xhs_count}[plat]() >= AIM_PER_CAT:
                continue
            for it in fetch_kw(kw + " " + plat, seen):
                add(it["title"], plat, tag,
                    "【%s·趋势线索】%s" % (label, truncate(clean_desc(it["desc"]), 150) or "近期热度时点的美食选题，点开查看详情。"),
                    it["link"])
    log("节气节日补充 → 抖音", dy_count(), "小红书", xhs_count())

    # 4) 仍不足 → Google News 常规美食教程词补齐
    if dy_count() < TARGET_PER_CAT or xhs_count() < TARGET_PER_CAT:
        for kw in HOT_QUERIES:
            if dy_count() >= AIM_PER_CAT and xhs_count() >= AIM_PER_CAT:
                break
            plat = "抖音" if dy_count() < AIM_PER_CAT else "小红书"
            if {"抖音": dy_count, "小红书": xhs_count}[plat]() >= AIM_PER_CAT:
                plat = "抖音" if dy_count() < AIM_PER_CAT else "小红书"
            for it in fetch_kw(kw, seen):
                add(it["title"], plat, "美食,趋势线索",
                    "【自动采集·趋势线索】" + (truncate(clean_desc(it["desc"]), 150) or "近期热度较高的美食话题。"),
                    it["link"])
            log("补充采集", kw, "→", plat, len(out), "总")

    log("爆款线索 抖音", dy_count(), "条", "✓" if dy_count() >= TARGET_PER_CAT else "⚠不足",
        "| 小红书", xhs_count(), "条", "✓" if xhs_count() >= TARGET_PER_CAT else "⚠不足")
    return out


def collect_skills(pool):
    """拍摄/打光/剪辑三类技巧线索，每类 ≥10 条"""
    seen = set(it["title"] for it in pool)
    buckets = {c: [] for c in SKILL_QUERIES}
    used = set()

    def add(it, cat):
        if it["title"] in used or len(buckets[cat]) >= AIM_PER_CAT:
            return
        used.add(it["title"])
        buckets[cat].append({
            "id": mkid("k", it["title"]),
            "cat": cat,
            "date": TODAY,
            "title": it["title"],
            "summary": "【自动采集·线索】" + truncate(clean_desc(it["desc"]), 160),
            "reason": "可作为「" + cat + "」的学习参考，建议点开原文核实内容质量。",
            "pubtime": fmt_pubtime(it.get("pub", "")),
            "source": source_name(it["link"]) or "RSS",
            "link": it["link"],
        })

    # 1) 每类定向查询逐组采集
    for cat, queries in SKILL_QUERIES.items():
        for kw in queries:
            if len(buckets[cat]) >= AIM_PER_CAT:
                break
            for it in fetch_kw(kw, seen):
                add(it, cat)
                if len(buckets[cat]) >= AIM_PER_CAT:
                    break
            log("技巧定向", cat, len(buckets[cat]), "条 (查询:", kw, ")")
    # 2) 通用池兜底（关键词命中）
    mapping = {
        "拍摄技巧": ["拍摄", "摄影", "构图", "镜头", "相机", "运镜"],
        "打光技巧": ["打光", "布光", "灯光", "补光"],
        "剪辑技巧": ["剪辑", "剪映", "转场", "后期", "视频制作", "调色"],
    }
    for it in pool:
        for cat, kws in mapping.items():
            if len(buckets[cat]) < AIM_PER_CAT and any(k in it["title"] for k in kws):
                add(it, cat)
    for cat, lst in buckets.items():
        log("技巧", cat, len(lst), "条", "✓" if len(lst) >= TARGET_PER_CAT else "⚠不足")
    return [x for lst in buckets.values() for x in lst]


def load_existing():
    try:
        with open(OUT_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"app": "拜托了荔枝-自动推送", "data": {}}


def merge(old_list, new_list, cat_key=None):
    """合并去重 + 按日期倒序；cat_key 给定时按分类分组，每类保留 KEEP_PER_CAT 条"""
    seen = set(x.get("title", "") for x in old_list)
    merged = list(old_list)
    for it in new_list:
        if it["title"] in seen:
            continue
        seen.add(it["title"])
        merged.append(it)
    merged.sort(key=lambda x: x.get("date", ""), reverse=True)
    if cat_key:
        groups = {}
        for x in merged:
            groups.setdefault(x.get(cat_key, "其他"), []).append(x)
        out = []
        for lst in groups.values():
            out.extend(lst[:KEEP_PER_CAT])
        return out
    return merged[:KEEP_PER_CAT * 6]


def main():
    log("开始采集", TODAY)
    existing = load_existing()
    ed = existing.get("data", {})
    pool = fetch_pool()
    log("源池共", len(pool), "条")
    feed = {
        "app": "拜托了荔枝-自动推送",
        "updatedAt": NOW.isoformat(),
        "note": "本文件由 GitHub Actions 每日自动采集生成，仅供工作台读取，请勿手动编辑。",
        "data": {
            "news":   merge(ed.get("news", []),   collect_news(pool),   "cat"),
            "hots":   merge(ed.get("hots", []),   collect_hots(pool),   "platform"),
            "skills": merge(ed.get("skills", []), collect_skills(pool), "cat"),
            # reviews（数据复盘）涉及你本人账号的私密数据，公开环境无法采集，留空由页面手动录入
            "reviews": ed.get("reviews", []),
        },
    }
    d = os.path.dirname(OUT_PATH)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(feed, f, ensure_ascii=False, indent=2)
    total = sum(len(v) for v in feed["data"].values())
    log("完成，写出", OUT_PATH, "共", total, "条")
    if total == 0:
        log("警告：本次未采集到任何数据，请检查网络或数据源可用性")


if __name__ == "__main__":
    main()
