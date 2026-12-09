import calendar
import html
import json
import os
import re
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import feedparser
from openai import OpenAI

from email_utils import call_llm_with_thinking, save_daily_archive, send_html_email

# 1. 第一优先级：中国国内官媒直连 RSS（覆盖时政/财经/法治/科技/教育/社会/外交，链接直达国内官网）
DOMESTIC_RSS_FEEDS = {
    "人民网-时政": "http://www.people.com.cn/rss/politics.xml",
    "人民网-财经政策": "http://www.people.com.cn/rss/finance.xml",
    "人民网-法治": "http://www.people.com.cn/rss/legal.xml",
    "人民网-科技": "http://www.people.com.cn/rss/it.xml",
    "人民网-教育": "http://www.people.com.cn/rss/edu.xml",
    "人民网-社会民生": "http://www.people.com.cn/rss/society.xml",
    "人民网-国际外交": "http://www.people.com.cn/rss/world.xml",
    "中新网-时政": "https://www.chinanews.com.cn/rss/china.xml",
    "中新网-财经": "https://www.chinanews.com.cn/rss/finance.xml",
    "中新网-国际": "https://www.chinanews.com.cn/rss/world.xml",
}

# 2. 第一优先级：江苏五大官方/官媒直采 + 新华网科技直采（链接直达国内官网，按 URL 日期严控时效）
DIRECT_NEWS_PAGES = [
    ("人民网-江苏", "http://js.people.com.cn/"),
    ("新华网-江苏", "http://js.news.cn/"),
    ("中国新闻网-江苏", "https://www.js.chinanews.com.cn/"),
    ("中国江苏网", "https://www.jschina.com.cn/"),
    ("江苏省人民政府", "https://www.jiangsu.gov.cn/"),
    ("新华网-科技重器", "http://www.news.cn/tech/"),
]

# 3. 辅助兜底源（Google News 仅在国内直采条数不足时少量补充，不喧宾夺主）
AUXILIARY_RSS_FEEDS = {
    "半月谈/求是/光明网(辅助)": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote('(半月谈 OR 求是 OR 光明日报 OR 学习强国) (时政 OR 评论) when:1d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "国际视角辅助(涉华外交/经贸)": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote('中国 (外交 OR 经贸 OR 国际合作) when:1d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
}

USER_AGENT = "Mozilla/5.0 (compatible; GongkaoDailyDigest/1.0)"
HTML_TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")


def clean_summary(raw_html, max_len=100):
    """剥离 HTML 标签与多余空白，极致节省 DeepSeek 输入 Token"""
    text = HTML_TAG_RE.sub(" ", raw_html or "")
    text = html.unescape(text)
    text = WHITESPACE_RE.sub(" ", text).strip()
    return text[:max_len]


def fetch_json(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def fetch_weibo_hot(limit=20):
    """抓取微博热搜前 N 条（主源 60s API，备用 UAPIs）"""
    try:
        data = fetch_json("https://60s.viki.moe/v2/weibo")
        items = data.get("data", [])[:limit]
        lines = []
        for idx, item in enumerate(items, 1):
            title = item.get("title", "").strip()
            link = item.get("link", "")
            if title:
                lines.append(f"- [微博热搜#{idx}] {title} | {link}")
        if lines:
            return lines
    except Exception as e:
        print(f"抓取微博热搜(主源)失败: {e}")

    try:
        data = fetch_json("https://uapis.cn/api/v1/misc/hotboard?type=weibo")
        items = data.get("list", [])[:limit]
        lines = []
        for item in items:
            title = item.get("title", "").strip()
            idx = item.get("index", "")
            link = item.get("url", "")
            if title:
                lines.append(f"- [微博热搜#{idx}] {title} | {link}")
        return lines
    except Exception as e:
        print(f"抓取微博热搜(备用源)失败: {e}")
        return []


def fetch_60s_daily():
    """抓取每日 60 秒读懂世界（高密度国内/国际当日要闻汇总，极省 Token）"""
    try:
        data = fetch_json("https://60s.viki.moe/v2/60s")
        info = data.get("data", {})
        date_str = info.get("date", "今日")
        news_list = info.get("news", [])[:15]
        return [f"- [每日60秒要闻|{date_str}] {item}" for item in news_list if item]
    except Exception as e:
        print(f"抓取每日60秒失败: {e}")
        return []


def fetch_baidu_hot(limit=12):
    """抓取百度热搜前 N 条作为国内社会/时政热点补充"""
    try:
        data = fetch_json("https://uapis.cn/api/v1/misc/hotboard?type=baidu")
        items = data.get("list", [])[:limit]
        lines = []
        for item in items:
            title = item.get("title", "").strip()
            idx = item.get("index", "")
            link = item.get("url", "")
            if title:
                lines.append(f"- [百度热搜#{idx}] {title} | {link}")
        return lines
    except Exception as e:
        print(f"抓取百度热搜失败: {e}")
        return []


def _collect_rss(feeds, cutoff_time, beijing_tz, seen_titles, max_per_feed, max_items):
    items = []
    for source_name, url in feeds.items():
        if len(items) >= max_items:
            break
        try:
            feed = feedparser.parse(url, agent=USER_AGENT)
            count = 0
            for entry in feed.entries:
                if count >= max_per_feed or len(items) >= max_items:
                    break

                published_parsed = entry.get("published_parsed")
                if not published_parsed:
                    continue

                pub_dt = datetime.fromtimestamp(
                    calendar.timegm(published_parsed), tz=timezone.utc
                )
                if pub_dt < cutoff_time:
                    continue

                title = WHITESPACE_RE.sub(" ", entry.get("title", "无标题")).strip()
                norm_title = title[:24]
                if norm_title in seen_titles:
                    continue
                seen_titles.add(norm_title)

                pub_bj = pub_dt.astimezone(beijing_tz).strftime("%m-%d %H:%M")
                link = entry.get("link", "")
                summary = clean_summary(entry.get("summary", ""), max_len=100)
                items.append(
                    f"- [{source_name}|{pub_bj}] {title} | {link}"
                    + (f" | {summary}" if summary else "")
                )
                count += 1
        except Exception as e:
            print(f"抓取失败 {source_name}: {e}")
    return items


def fetch_direct_official_pages(seen_titles, max_per_site=15, max_total=80):
    """直接抓取江苏五大官媒/政府官网与新华网科技频道，按 URL 日期严控近 2 天时效，输出真实国内直连 URL"""
    beijing_now = datetime.now(timezone.utc) + timedelta(hours=8)
    valid_dates = set()
    for delta in (0, 1):
        d = beijing_now - timedelta(days=delta)
        valid_dates.add(d.strftime("%Y%m%d"))
        valid_dates.add(d.strftime("%Y/%m%d"))
        valid_dates.add(d.strftime("%Y/%m/%d"))
        valid_dates.add(d.strftime("%Y-%m-%d"))

    results = []
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        )
    }

    for source_name, base_url in DIRECT_NEWS_PAGES:
        if len(results) >= max_total:
            break
        try:
            req = urllib.request.Request(base_url, headers=headers)
            raw = urllib.request.urlopen(req, timeout=10).read()
            page_html = raw.decode("utf-8", errors="ignore")
            if "江苏" not in page_html:
                page_html = raw.decode("gb18030", errors="ignore")

            count = 0
            for href, raw_title in re.findall(
                r'<a[^>]+href="([^"]+)"[^>]*>([^<]{8,55})</a>', page_html
            ):
                if count >= max_per_site or len(results) >= max_total:
                    break
                href = href.strip()
                if not href or href.startswith(("javascript:", "#")):
                    continue

                # 补全相对路径为完整国内直连 URL
                full_url = urllib.parse.urljoin(base_url, href)
                # 仅保留 URL 中明确带今天或昨天日期的新鲜稿件，彻底挡掉页面固定栏目旧闻
                matched_date = next((d for d in valid_dates if d in full_url), None)
                if not matched_date:
                    continue

                title = html.unescape(WHITESPACE_RE.sub(" ", raw_title)).strip()
                if len(title) < 8:
                    continue
                norm_title = title[:20]
                if norm_title in seen_titles:
                    continue
                seen_titles.add(norm_title)

                date_tag = beijing_now.strftime("%m-%d")
                if (beijing_now - timedelta(days=1)).strftime("%Y%m%d") in full_url or (
                    beijing_now - timedelta(days=1)
                ).strftime("%Y/%m%d") in full_url:
                    date_tag = (beijing_now - timedelta(days=1)).strftime("%m-%d")

                results.append(f"- [{source_name}|{date_tag}] {title} | {full_url}")
                count += 1
        except Exception as e:
            print(f"直采 {source_name} 失败: {e}")

    return results


def fetch_recent_news(hours=24, max_per_feed=15, max_domestic_posts=120):
    """以中国国内官媒直连信源为主全面抓取过去 24 小时考公时政，Google/国际信源仅作少量辅助"""
    cutoff_time = datetime.now(timezone.utc) - timedelta(hours=hours)
    beijing_tz = timezone(timedelta(hours=8))
    seen_titles = set()

    # 1. 全国官媒直连 RSS（人民网 7 频道 + 中新网 3 频道）
    domestic_rss = _collect_rss(
        DOMESTIC_RSS_FEEDS,
        cutoff_time,
        beijing_tz,
        seen_titles,
        max_per_feed=max_per_feed,
        max_items=max_domestic_posts,
    )

    # 2. 江苏五大官媒/政府官网 + 新华网科技直采（纯国内直连 URL）
    direct_pages = fetch_direct_official_pages(seen_titles, max_per_site=15, max_total=80)

    # 3. 国内高密度热榜与要闻汇总：每日 60 秒 + 微博热搜 + 百度热搜
    daily_60s = fetch_60s_daily()
    weibo_hot = fetch_weibo_hot(limit=15)
    baidu_hot = fetch_baidu_hot(limit=15)

    # 4. 理论评论与涉华国际仅作少量辅助（最多各 3 条）
    aux_rss = _collect_rss(
        AUXILIARY_RSS_FEEDS,
        cutoff_time,
        beijing_tz,
        seen_titles,
        max_per_feed=3,
        max_items=6,
    )

    collected = domestic_rss + direct_pages + daily_60s + weibo_hot + baidu_hot + aux_rss
    print(
        f"共抓取全国官媒 RSS {len(domestic_rss)} 条，江苏及科技官媒直采 {len(direct_pages)} 条，"
        f"每日60秒 {len(daily_60s)} 条，微博热搜 {len(weibo_hot)} 条，"
        f"百度热搜 {len(baidu_hot)} 条，辅助源 {len(aux_rss)} 条"
    )
    return "\n".join(collected)


def summarize_with_ai(raw_news):
    """调用大模型提炼国考与江苏公考/事业编高含金量时政考点"""
    if not raw_news.strip():
        return "过去 24 小时内暂无重点公考时政新动态。"

    beijing_now = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime(
        "%Y-%m-%d %H:%M"
    )

    base_url = os.environ.get("LLM_BASE_URL") or "https://api.openai.com/v1"
    client = OpenAI(
        api_key=os.environ["LLM_API_KEY"],
        base_url=base_url,
    )

    prompt = f"""你是一位拥有 15 年命题研究经验的中国公务员考试（国考）与江苏省公务员考试（苏考）/江苏事业单位考试（公共基础知识）首席时政教研专家。当前北京时间是 {beijing_now}。
以下是过去 24 小时内抓取到的中国国内权威官媒（人民网/中新网/新华网）、江苏五大官方媒体、政务动态与热搜要闻（均附带来源与北京时间）：

{raw_news}

请严格按照**公考命题标准**，整理成一份**信息全面、考点精准、适合备考积累与核查**的【公考时政日报】（使用标准 Markdown 排版）：
1. **开头速读提示（必须输出）**：第一行必须以 `> 速读提示：` 开头，用 2-3 句话点出今天全国与江苏最可能进考卷的 3 个核心命题热点。
2. **严格按公考标准筛选（宁缺非考点，全面留真考点）**：
   - **必留高价值考点**：中央重大会议与高层讲话/重要文章、国务院及各部委新出台的政策/条例/法律法规、宏观经济与民生关键数据、大国重器与“首台/首套/首次/全球最大”科技突破、重要多边/元首外交、江苏省委省政府部署、长三角一体化、江苏新质生产力与招考动态。
   - **坚决剔除无关噪音**：普通地方文旅宣传、一般性治安案件/事故、娱乐八卦、纯商业促销、与华无关的国外花边新闻；同类新闻合并去重，优先保留国内官媒直连原文链接。
3. **条目统一考公化写法**：每条严格采用 `1. [MM-DD HH:MM] **[考向标签] 核心事件/文件全称**：用 1-2 句精炼的考点化语言概括（准确写出发布主体、法规/文件全称、关键数字与核心提法） [查看原文](完整链接)`。考向标签从 `[政治理论]` `[政策法规]` `[科技常识]` `[经济民生]` `[大国外交]` `[江苏考情]` 中选用。
4. **纯净输出（严禁任何元注释）**：直接输出正式日报，绝对不要写任何“说明：已剔除…”、“注：共XX条，未凑数”等自言自语。
5. **全面覆盖五大备考板块**：
   - `## 一、中央高层与政策法规`（精选 10-14 条：重大会议、领导人重要活动与讲话、国务院及部委新政、重要法律法规与条例）
   - `## 二、经济民生、科技重器与大国外交`（精选 10-14 条：宏观经济数据与产业政策、重大科技首创与工程突破、教育医疗养老民生新规、重要涉华外交与国际合作）
   - `## 三、江苏公考与事业编专项热点`（精选 12-16 条：江苏省委省政府部署、江苏经济大省挑大梁与新质生产力、长三角一体化、江苏地方法规与民生实事、江苏公务员/事业编招考动态）
   - `## 四、行测常识 & 公基必背考点速记`（提炼 6-8 条可直接背诵的高频考点，格式为 `1. **【考点类别】**：一句话精准记忆点（含全称/数字/首创亮点）`）
   - `## 五、申论规范表达 & 写作素材库`（提炼 3 条可直接写入申论大作文或对策题的规范表述，格式为 `1. **【适用主题】**：规范金句表述 + 今日对应案例支撑`）"""

    return call_llm_with_thinking(
        client=client,
        model=os.environ.get("LLM_MODEL") or "gpt-4o-mini",
        prompt=prompt,
        base_url=base_url,
        temperature=0.3,
        thinking_max_tokens=32768,
        fallback_max_tokens=6000,
    )


def send_email(content):
    """通过 SMTP 逐个独立发送美化 HTML 邮件（互不可见、互不干扰），并归档供每周总结使用"""
    beijing_now = datetime.now(timezone.utc) + timedelta(hours=8)
    beijing_date = beijing_now.strftime("%Y-%m-%d")
    subject = f"【公考时政日报】国考 & 江苏公考/事业编热点 ({beijing_date})"

    send_html_email(
        subject=subject,
        sender_name="公考时政助手",
        md_content=content,
        receivers_raw=os.environ["GONGKAO_EMAIL_RECEIVERS"],
        accent_color="#b91c1c",
        header_emoji="🏛️",
        subtitle=f"{beijing_date} · 北京时间 {beijing_now.strftime('%H:%M')} 推送 · 国考 / 苏考 / 江苏事业编时政精选",
        enable_poster=True,
        poster_badge="公考早报",
        poster_title="公考时政日报",
        poster_bg_gradient="linear-gradient(180deg, #fde8e8 0%, #fdf4f2 50%, #fffaf9 100%)",
    )
    save_daily_archive("gongkao", content, date_str=beijing_date)


if __name__ == "__main__":
    news = fetch_recent_news(hours=24)
    digest = summarize_with_ai(news)
    send_email(digest)
