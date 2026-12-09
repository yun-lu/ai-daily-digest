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

# 1. 第一优先级：中国国内权威官媒与政务信源（公考/事业编核心主源）
DOMESTIC_CN_SITES = (
    "site:news.cn OR site:xinhuanet.com OR site:people.com.cn OR site:gov.cn "
    "OR site:cctv.com OR site:gmw.cn OR site:chinanews.com.cn OR site:thepaper.cn "
    "OR site:banyuetan.org OR site:qstheory.cn"
)
DOMESTIC_JS_SITES = (
    "site:xhby.net OR site:jschina.com.cn OR site:jiangsu.gov.cn OR site:news.cn "
    "OR site:people.com.cn OR site:thepaper.cn OR site:chinanews.com.cn OR site:sina.com.cn"
)

DOMESTIC_RSS_FEEDS = {
    # === 全国权威官媒直采 ===
    "人民网-时政": "http://www.people.com.cn/rss/politics.xml",
    "人民网-财经政策": "http://www.people.com.cn/rss/finance.xml",
    "人民网-法治": "http://www.people.com.cn/rss/legal.xml",
    "人民网-科技": "http://www.people.com.cn/rss/it.xml",
    "中新网-时政": "https://www.chinanews.com.cn/rss/china.xml",
    "国内官媒-全国重大时政": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote(f'(国务院 OR 中央政治局 OR 新质生产力 OR 政策 OR 民生 OR 航天 OR 国家科技) ({DOMESTIC_CN_SITES}) when:1d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "半月谈/求是/光明网评论": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote('(半月谈 OR 求是 OR 光明日报 OR 学习强国) (时政 OR 评论 OR 民生 OR 治理) when:2d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    # === 江苏本土政务与公考/事业编专项（国内信源） ===
    "国内媒体-江苏政务与省情": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote(f'江苏 (省委 OR 省政府 OR 新华日报 OR 人事 OR 民生政策) ({DOMESTIC_JS_SITES}) when:2d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "国内媒体-江苏高质量发展与长三角": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote(f'江苏 (长三角 OR 新质生产力 OR 经济大省 OR 科技创新 OR 重大项目) ({DOMESTIC_JS_SITES}) when:2d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "国内媒体-江苏公考与事业编动态": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote(f'江苏 (公务员 OR 事业单位 OR 事业编 OR 招考) ({DOMESTIC_JS_SITES}) when:3d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
}

# 2. 第二优先级（国外/国际辅助信源）：仅作涉华外交/国际经贸/科技动态的少量辅助补充
AUXILIARY_RSS_FEEDS = {
    "国际视角辅助(涉华外交/经贸/科技)": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote('中国 (外交 OR 经贸 OR 科技 OR 国际合作) -site:sina.com.cn when:1d')}"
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


def fetch_recent_news(hours=24, max_per_feed=12, max_domestic_posts=110):
    """以中国国内权威信源为主抓取过去 24 小时时政，国外/国际信源仅作少量辅助"""
    cutoff_time = datetime.now(timezone.utc) - timedelta(hours=hours)
    beijing_tz = timezone(timedelta(hours=8))
    seen_titles = set()

    # 1. 国内权威官媒 & 江苏本土信源（主源）
    domestic_rss = _collect_rss(
        DOMESTIC_RSS_FEEDS,
        cutoff_time,
        beijing_tz,
        seen_titles,
        max_per_feed=max_per_feed,
        max_items=max_domestic_posts,
    )

    # 2. 国内高密度热榜与要闻汇总：每日 60 秒 + 微博热搜 + 百度热搜
    daily_60s = fetch_60s_daily()
    weibo_hot = fetch_weibo_hot(limit=15)
    baidu_hot = fetch_baidu_hot(limit=12)

    # 3. 国外/国际视角辅助源（严格限制最多 5 条，仅作涉华外交/国际动态参考）
    aux_rss = _collect_rss(
        AUXILIARY_RSS_FEEDS,
        cutoff_time,
        beijing_tz,
        seen_titles,
        max_per_feed=5,
        max_items=5,
    )

    collected = domestic_rss + daily_60s + weibo_hot + baidu_hot + aux_rss
    print(
        f"共抓取国内权威 RSS {len(domestic_rss)} 条，每日60秒 {len(daily_60s)} 条，"
        f"微博热搜 {len(weibo_hot)} 条，百度热搜 {len(baidu_hot)} 条，国际辅助 {len(aux_rss)} 条"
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
    # DeepSeek 关闭思考模式以大幅节省输出 Token
    if "deepseek.com" in base_url:
        create_kwargs["extra_body"] = {"thinking": {"type": "disabled"}}

    response = client.chat.completions.create(**create_kwargs)
    return response.choices[0].message.content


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
