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

# 1. 丁禹兮专属新闻订阅源（严格关注近 24 小时最新动态）
RSS_FEEDS = {
    "全网最新动态": (
        "https://news.google.com/rss/search?"
        "q=%E4%B8%81%E7%A6%B9%E5%85%AE+when:1d"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "影视/综艺/代言/官宣": (
        "https://news.google.com/rss/search?"
        "q=%E4%B8%81%E7%A6%B9%E5%85%AE+(%E6%96%B0%E5%89%A7+OR+%E7%BB%BC%E8%89%BA+OR+%E4%BB%A3%E8%A8%80+OR+%E6%B4%BB%E5%8A%A8+OR+%E5%B7%A5%E4%BD%9C%E5%AE%A4+OR+%E5%AE%98%E5%AE%A3)+when:2d"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "微博/热搜/路透/直播": (
        "https://news.google.com/rss/search?"
        "q=%E4%B8%81%E7%A6%B9%E5%85%AE+(%E5%BE%AE%E5%8D%9A+OR+%E7%83%AD%E6%90%9C+OR+%E8%B7%AF%E9%80%8F+OR+%E7%9B%B4%E6%92%AD)+when:2d"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
}

TARGET_KEYWORDS = ("丁禹兮", "小丁", "海棠")
USER_AGENT = "Mozilla/5.0 (compatible; DingYuxiDailyDigest/1.0)"
HTML_TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")


def clean_summary(raw_html, max_len=100):
    """剥离 HTML 标签与多余空白，节省 DeepSeek 输入 Token"""
    text = HTML_TAG_RE.sub(" ", raw_html or "")
    text = html.unescape(text)
    text = WHITESPACE_RE.sub(" ", text).strip()
    return text[:max_len]


def fetch_json(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def fetch_hot_boards():
    """检索微博、抖音、头条实时热榜中与丁禹兮相关的话题（本地粗筛，0 浪费 Token）"""
    boards = [
        ("微博热搜", "https://60s.viki.moe/v2/weibo", "data"),
        ("抖音热榜", "https://60s.viki.moe/v2/douyin", "data"),
        ("头条热榜", "https://60s.viki.moe/v2/toutiao", "data"),
    ]
    matched = []
    weibo_ok = False

    for board_name, url, key in boards:
        try:
            data = fetch_json(url)
            items = data.get(key, [])
            if board_name == "微博热搜":
                weibo_ok = True
            for idx, item in enumerate(items, 1):
                title = item.get("title", "").strip()
                link = item.get("link") or item.get("url") or ""
                if title and "丁禹兮" in title:
                    matched.append(f"- [{board_name}#{idx}] {title} | {link}")
        except Exception as e:
            print(f"抓取 {board_name} 失败: {e}")

    # 微博主源失败时自动切换备用源
    if not weibo_ok:
        try:
            data = fetch_json("https://uapis.cn/api/v1/misc/hotboard?type=weibo")
            for item in data.get("list", []):
                title = item.get("title", "").strip()
                idx = item.get("index", "")
                link = item.get("url", "")
                if title and "丁禹兮" in title:
                    matched.append(f"- [微博热搜#{idx}] {title} | {link}")
        except Exception as e:
            print(f"抓取微博热搜(备用源)失败: {e}")

    return matched


def fetch_recent_updates(hours=24, max_per_feed=15, max_total_posts=40):
    """严格抓取过去 24 小时内的丁禹兮相关新闻与实时热榜"""
    cutoff_time = datetime.now(timezone.utc) - timedelta(hours=hours)
    beijing_tz = timezone(timedelta(hours=8))
    collected = []
    seen_titles = set()

    # 1. 实时热榜优先放最前面
    hot_items = fetch_hot_boards()
    collected.extend(hot_items)

    # 2. 过去 24 小时全网新闻 RSS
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
                if "丁禹兮" not in title:
                    continue

                norm_title = title[:20]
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

    print(f"共抓取丁禹兮 24 小时内动态 {len(collected)} 条（含实时热榜 {len(hot_items)} 条）")
    return "\n".join(collected)


def summarize_with_ai(raw_updates):
    """调用大模型去重去水，整理成温馨清晰的追星日报"""
    if not raw_updates.strip():
        return (
            "早安！过去 24 小时内丁禹兮暂无公开新动态或热搜上榜，"
            "小丁可能正在低调拍戏/工作～有最新消息明天第一时间告诉你！"
        )

    beijing_now = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime(
        "%Y-%m-%d %H:%M"
    )

    base_url = os.environ.get("LLM_BASE_URL") or "https://api.openai.com/v1"
    client = OpenAI(
        api_key=os.environ["LLM_API_KEY"],
        base_url=base_url,
    )

    prompt = f"""你是一个贴心、靠谱的「丁禹兮每日追星情报小助手」。当前北京时间是 {beijing_now}。
以下是过去 24 小时内从微博/抖音/头条热榜及全网新闻抓取到的丁禹兮最新动态（附带北京时间）：

{raw_updates}

请按以下要求整理成一封简洁、温暖、好读的【丁禹兮每日追星日报】（纯文本轻量排版）：
1. **严格保鲜与净化**：只保留过去 24 小时内的新鲜动态；坚决过滤恶意黑稿、造谣引战、低质营销号水文和重复报道（同一件事只合并写一条）。
2. **按三大板块输出**（每条前标 `[MM-DD HH:MM]` 或热榜名次，用 1-2 句轻快清晰的语言讲明重点，并附原链接）：
   - **一、今日热搜与重磅官宣**（微博/抖音/头条热搜、新剧官宣、品牌代言、杂志大片、盛典活动等；若今日无热搜可略过）
   - **二、影视综艺与日常营业**（新剧进展、路透、综艺片段、采访、直播、工作室营业、圈内互动等）
   - **三、今日追星小贴士**（1-2 句温馨小结，如果有即将到来的播出/直播/活动行程重点提醒一下）"""

    create_kwargs = {
        "model": os.environ.get("LLM_MODEL") or "gpt-4o-mini",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.4,
        "max_tokens": 1500,
    }
    if "deepseek.com" in base_url:
        create_kwargs["extra_body"] = {"thinking": {"type": "disabled"}}

    response = client.chat.completions.create(**create_kwargs)
    return response.choices[0].message.content


def send_email(content):
    """通过 SMTP 独立发送邮件"""
    smtp_server = os.environ["SMTP_SERVER"]
    smtp_port = int(os.environ.get("SMTP_PORT") or 465)
    sender = os.environ["EMAIL_SENDER"]
    password = os.environ["EMAIL_PASSWORD"]
    raw_receivers = os.environ["DINGYUXI_EMAIL_RECEIVER"]
    receivers = [
        r.strip() for r in re.split(r"[,，;；、\s]+", raw_receivers) if r.strip()
    ]
    if not receivers:
        raise ValueError("DINGYUXI_EMAIL_RECEIVER 未配置有效的收件邮箱")

    beijing_date = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
    subject = f"【丁禹兮每日动态】最新热搜、影视综艺与营业速递 ({beijing_date})"

    failed = []
    with smtplib.SMTP_SSL(smtp_server, smtp_port) as server:
        server.login(sender, password)
        for receiver in receivers:
            try:
                msg = MIMEText(content, "plain", "utf-8")
                msg["From"] = formataddr((str(Header("丁禹兮情报站", "utf-8")), sender))
                msg["To"] = receiver
                msg["Subject"] = Header(subject, "utf-8")
                server.sendmail(sender, [receiver], msg.as_string())
                print(f"发送成功 -> {receiver}")
            except Exception as e:
                print(f"发送失败 -> {receiver}: {e}")
                failed.append(receiver)

    if len(failed) == len(receivers):
        raise RuntimeError(f"所有收件邮箱均发送失败: {failed}")
    print(f"丁禹兮每日动态发送完成：成功 {len(receivers) - len(failed)} 个。")


if __name__ == "__main__":
    updates = fetch_recent_updates(hours=24)
    digest = summarize_with_ai(updates)
    send_email(digest)
