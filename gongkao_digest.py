import calendar
import html
import json
import os
import re
import smtplib
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr

import feedparser
from openai import OpenAI

# 1. 第一优先级：中国国内官媒直连 RSS（链接直达国内官网，无需经过 Google）
DOMESTIC_RSS_FEEDS = {
    "人民网-时政": "http://www.people.com.cn/rss/politics.xml",
    "人民网-财经政策": "http://www.people.com.cn/rss/finance.xml",
    "人民网-法治": "http://www.people.com.cn/rss/legal.xml",
    "人民网-科技": "http://www.people.com.cn/rss/it.xml",
    "中新网-时政": "https://www.chinanews.com.cn/rss/china.xml",
}

# 2. 第一优先级：江苏五大官方/官媒直采页面（链接直达国内官网，按 URL 日期严控时效）
JIANGSU_DIRECT_PAGES = [
    ("人民网-江苏", "http://js.people.com.cn/"),
    ("新华网-江苏", "http://js.news.cn/"),
    ("中国新闻网-江苏", "https://www.js.chinanews.com.cn/"),
    ("中国江苏网", "https://www.jschina.com.cn/"),
    ("江苏省人民政府", "https://www.jiangsu.gov.cn/"),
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


def fetch_jiangsu_direct(seen_titles, max_per_site=10, max_total=45):
    """直接抓取江苏五大官媒/政府官网页面，按 URL 日期严控近 2 天时效，输出真实国内直连 URL"""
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

    for source_name, base_url in JIANGSU_DIRECT_PAGES:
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


def fetch_recent_news(hours=24, max_per_feed=14, max_domestic_posts=70):
    """以中国国内官媒直连信源为主抓取过去 24 小时时政，Google/国际信源仅作少量辅助"""
    cutoff_time = datetime.now(timezone.utc) - timedelta(hours=hours)
    beijing_tz = timezone(timedelta(hours=8))
    seen_titles = set()

    # 1. 全国官媒直连 RSS（人民网/中新网）
    domestic_rss = _collect_rss(
        DOMESTIC_RSS_FEEDS,
        cutoff_time,
        beijing_tz,
        seen_titles,
        max_per_feed=max_per_feed,
        max_items=max_domestic_posts,
    )

    # 2. 江苏五大官媒/政府官网直采（纯国内直连 URL）
    jiangsu_direct = fetch_jiangsu_direct(seen_titles, max_per_site=10, max_total=45)

    # 3. 国内高密度热榜与要闻汇总：每日 60 秒 + 微博热搜 + 百度热搜
    daily_60s = fetch_60s_daily()
    weibo_hot = fetch_weibo_hot(limit=15)
    baidu_hot = fetch_baidu_hot(limit=12)

    # 4. 国际/Google 仅作少量辅助（最多各 3 条）
    aux_rss = _collect_rss(
        AUXILIARY_RSS_FEEDS,
        cutoff_time,
        beijing_tz,
        seen_titles,
        max_per_feed=3,
        max_items=6,
    )

    collected = domestic_rss + jiangsu_direct + daily_60s + weibo_hot + baidu_hot + aux_rss
    print(
        f"共抓取全国官媒 RSS {len(domestic_rss)} 条，江苏官媒直采 {len(jiangsu_direct)} 条，"
        f"每日60秒 {len(daily_60s)} 条，微博热搜 {len(weibo_hot)} 条，"
        f"百度热搜 {len(baidu_hot)} 条，辅助源 {len(aux_rss)} 条"
    )
    return "\n".join(collected)


def summarize_with_ai(raw_news):
    """调用大模型提炼国考与江苏公考/事业编时政考点"""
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

    prompt = f"""你是一位资深中国公务员考试（国考）与江苏省公务员考试（苏考）/江苏事业单位考试（公共基础知识）时政教研专家。当前北京时间是 {beijing_now}。
以下是过去 24 小时内抓取到的中国国内权威官媒、政务动态、热搜要闻及少量国际辅助参考（均附带来源与北京时间）：

{raw_news}

请严格按以下要求，整理成一封简洁高效、适合早晨通勤速读的【公考时政日报】（纯文本轻量排版）：
1. **国内信源为主，国外仅作辅助**：核心条目必须优先采用**人民网、新华网、央视、中新网、半月谈/求是、澎湃、新华日报、每日60秒、微博/百度热搜**等中国国内权威信源；标注 `[国际视角辅助]` 的外网/国际条目仅在涉及重大外交或国际经贸时作为 1-2 条辅助补充，不可喧宾夺主。
2. **每板块充实精选 10-15 条（精炼不水字数）**：坚决剔除娱乐八卦、社会奇闻、商业广告和明显过时的旧闻；同类新闻合并去重，每条标注 `[MM-DD HH:MM]`，用 **1 句精炼的考点化语言**概括（突出时间、主体、关键数字/提法），并附原链接。
3. **严格按三大板块输出**：
   - **一、全国公考核心时政（10-15 条，国考/省考/公基通用）**：精选中央重大会议与讲话、国务院及部委新政、重大科技突破、重要法律法规、民生数据及重要外交动态。
   - **二、江苏公考与事业编专项热点（10-15 条，苏考/江苏公基重点）**：精选江苏省委省政府重点部署与人事、长三角一体化、江苏新质生产力/经济大省挑大梁、江苏民生政策及江苏公务员/事业编招考最新动态（若 24 小时内江苏真实有效素材略少于 10 条，则如实全部列出，绝不编造凑数）。
   - **三、今日考点速记 & 申论素材**
     - 【行测常识/公基速记】：提炼 3-5 个今日可直接背诵的精准考点（会议名、首创成果、关键数据、新规要点）
     - 【申论金句/角度】：提炼 1-2 条可直接用于申论写作的规范表述，并注明适用主题（如高质量发展、基层治理、科技创新、民生保障等）"""

    create_kwargs = {
        "model": os.environ.get("LLM_MODEL") or "gpt-4o-mini",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.3,
        "max_tokens": 4000,
    }
    # DeepSeek 开启思考模式，并调大 max_tokens（思考过程与正文共享输出预算，避免正文截断）
    if "deepseek.com" in base_url:
        create_kwargs["extra_body"] = {"thinking": {"type": "enabled"}}
        create_kwargs["max_tokens"] = 12000

    response = client.chat.completions.create(**create_kwargs)
    return (response.choices[0].message.content or "").strip()


def send_email(content):
    """通过 SMTP 逐个独立发送邮件，收件人互不可见且互不干扰（支持 QQ / 126 / Gmail 等任意邮箱）"""
    smtp_server = os.environ["SMTP_SERVER"]
    smtp_port = int(os.environ.get("SMTP_PORT") or 465)
    sender = os.environ["EMAIL_SENDER"]
    password = os.environ["EMAIL_PASSWORD"]
    raw_receivers = os.environ["GONGKAO_EMAIL_RECEIVERS"]
    receivers = [
        r.strip() for r in re.split(r"[,，;；、\s]+", raw_receivers) if r.strip()
    ]
    if not receivers:
        raise ValueError("GONGKAO_EMAIL_RECEIVERS 未配置有效的收件邮箱")

    beijing_date = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
    subject = f"【公考时政日报】国考 & 江苏公考/事业编热点 ({beijing_date})"

    failed = []
    with smtplib.SMTP_SSL(smtp_server, smtp_port) as server:
        server.login(sender, password)
        for receiver in receivers:
            try:
                msg = MIMEText(content, "plain", "utf-8")
                msg["From"] = formataddr((str(Header("公考时政助手", "utf-8")), sender))
                msg["To"] = receiver
                msg["Subject"] = Header(subject, "utf-8")
                server.sendmail(sender, [receiver], msg.as_string())
                print(f"发送成功 -> {receiver}")
            except Exception as e:
                print(f"发送失败 -> {receiver}: {e}")
                failed.append(receiver)

    if len(failed) == len(receivers):
        raise RuntimeError(f"所有收件邮箱均发送失败: {failed}")
    print(f"公考时政日报发送完成：成功 {len(receivers) - len(failed)} 个，失败 {len(failed)} 个。")


if __name__ == "__main__":
    news = fetch_recent_news(hours=24)
    digest = summarize_with_ai(news)
    send_email(digest)
