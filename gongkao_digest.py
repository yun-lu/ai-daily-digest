import calendar
import html
import json
import os
import re
import smtplib
import urllib.request
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr

import feedparser
from openai import OpenAI

# 1. 公考时政权威订阅源（覆盖全国时政 + 江苏政务/发展/公考事业编）
RSS_FEEDS = {
    # === 一、全国权威时政（国考/省考/公基核心来源） ===
    "人民网-时政": "http://www.people.com.cn/rss/politics.xml",
    "人民网-财经政策": "http://www.people.com.cn/rss/finance.xml",
    "人民网-法治": "http://www.people.com.cn/rss/legal.xml",
    "人民网-科技": "http://www.people.com.cn/rss/it.xml",
    "中新网-时政": "https://www.chinanews.com.cn/rss/china.xml",
    "全国重大时政政策": (
        "https://news.google.com/rss/search?"
        "q=%E5%9B%BD%E5%8A%A1%E9%99%A2+OR+%E4%B8%AD%E5%A4%AE%E6%94%BF%E6%B2%BB%E5%B1%80+OR+%E6%96%B0%E5%8D%8E%E7%A4%BE+%E6%94%BF%E7%AD%96+when:1d"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "国家重大科技成就": (
        "https://news.google.com/rss/search?"
        "q=%E4%B8%AD%E5%9B%BD+%E8%88%AA%E5%A4%A9+OR+%E9%A6%96%E5%8F%B0+OR+%E7%AA%81%E7%A0%B4+OR+%E5%9B%BD%E5%AE%B6%E7%A7%91%E6%8A%80+when:1d"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "半月谈/求是/学习强国": (
        "https://news.google.com/rss/search?"
        "q=(%E5%8D%8A%E6%9C%88%E8%B0%88+OR+%E6%B1%82%E6%98%AF+OR+%E5%AD%A6%E4%B9%A0%E5%BC%BA%E5%9B%BD)+%E6%97%B6%E6%94%BF+OR+%E8%AF%84%E8%AE%BA+when:2d"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    # === 二、江苏本土时政与公考/事业编专项 ===
    "江苏政务与省情": (
        "https://news.google.com/rss/search?"
        "q=%E6%B1%9F%E8%8B%8F+%E7%9C%81%E5%A7%94+OR+%E7%9C%81%E6%94%BF%E5%BA%9C+OR+%E6%96%B0%E5%8D%8E%E6%97%A5%E6%8A%A5+when:1d"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "江苏高质量发展与长三角": (
        "https://news.google.com/rss/search?"
        "q=%E6%B1%9F%E8%8B%8F+%E9%95%BF%E4%B8%89%E8%A7%92+OR+%E6%96%B0%E8%B4%A8%E7%94%9F%E4%BA%A7%E5%8A%9B+OR+%E7%BB%8F%E6%B5%8E%E5%A4%A7%E7%9C%81+OR+%E6%B0%91%E7%94%9F%E6%94%BF%E7%AD%96+when:1d"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "江苏公考与事业编动态": (
        "https://news.google.com/rss/search?"
        "q=%E6%B1%9F%E8%8B%8F+%E5%85%AC%E5%8A%A1%E5%91%98+OR+%E4%BA%8B%E4%B8%9A%E5%8D%95%E4%BD%8D+OR+%E4%BA%8B%E4%B8%9A%E7%BC%96+when:2d"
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


def fetch_recent_news(hours=24, max_per_feed=6, max_total_posts=65):
    """严格抓取过去 24 小时内的时政新闻 + 微博热搜 + 每日60秒汇总"""
    cutoff_time = datetime.now(timezone.utc) - timedelta(hours=hours)
    beijing_tz = timezone(timedelta(hours=8))
    collected = []
    seen_titles = set()

    for source_name, url in RSS_FEEDS.items():
        if len(collected) >= max_total_posts:
            break
        try:
            feed = feedparser.parse(url, agent=USER_AGENT)
            count = 0
            for entry in feed.entries:
                if count >= max_per_feed or len(collected) >= max_total_posts:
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
                # 简单标题去重，减少重复新闻浪费 Token
                norm_title = title[:24]
                if norm_title in seen_titles:
                    continue
                seen_titles.add(norm_title)

                pub_bj = pub_dt.astimezone(beijing_tz).strftime("%m-%d %H:%M")
                link = entry.get("link", "")
                summary = clean_summary(entry.get("summary", ""), max_len=100)
                collected.append(
                    f"- [{source_name}|{pub_bj}] {title} | {link}"
                    + (f" | {summary}" if summary else "")
                )
                count += 1
        except Exception as e:
            print(f"抓取失败 {source_name}: {e}")

    # 补充高密度国内热榜：每日 60 秒要闻汇总 + 微博热搜前 20
    daily_60s = fetch_60s_daily()
    weibo_hot = fetch_weibo_hot(limit=20)
    collected.extend(daily_60s)
    collected.extend(weibo_hot)

    print(
        f"共抓取 RSS {len(collected) - len(daily_60s) - len(weibo_hot)} 条，"
        f"每日60秒 {len(daily_60s)} 条，微博热搜 {len(weibo_hot)} 条"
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
以下是过去 24 小时内抓取到的权威新闻与政务动态（均附带北京时间）：

{raw_news}

请严格按以下要求，整理成一封简洁高效、适合早晨通勤 3 分钟速读的【公考时政日报】（纯文本轻量排版）：
1. **严格把控时效性与考试价值**：只保留过去 24 小时内的新动态；坚决剔除娱乐八卦、社会奇闻、纯地方琐事、商业广告和明显过时的旧闻；优先筛选**高频考点**（中央重大会议与讲话、国务院及部委新政、重大科技突破、重要法律法规、外交大事、江苏省委省政府重点部署、长三角一体化与江苏新质生产力、江苏公考/事业编招考政策）。
2. **合并去重、精炼表达**：同类新闻合并为一条，每条标注 `[MM-DD HH:MM]`，用 1-2 句**考点化语言**概括（突出时间、主体、关键数字/提法），并附原链接。
3. **严格按三大板块输出**：
   - **一、全国公考核心时政（国考/省考/公基通用）**（精选 4-6 条最具命题价值的国内时政、政策、科技、法治或外交要闻）
   - **二、江苏公考与事业编专项热点（苏考/江苏公基重点）**（精选 3-5 条江苏省级政务、经济大省/新质生产力/长三角、民生政策及江苏公考/事业编招考动态；若当日江苏条数较少则如实精简，不要硬凑）
   - **三、今日考点速记 & 申论素材**
     - 【行测常识/公基速记】：提炼 2-3 个今日可直接背诵的精准考点（会议名、首创成果、关键数据、新规要点）
     - 【申论金句/角度】：提炼 1 条可直接用于申论写作的规范表述，并注明适用主题（如高质量发展、基层治理、科技创新、民生保障等）"""

    create_kwargs = {
        "model": os.environ.get("LLM_MODEL") or "gpt-4o-mini",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.3,
        "max_tokens": 1800,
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
