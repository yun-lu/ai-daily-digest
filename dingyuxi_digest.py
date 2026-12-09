import calendar
import html
import json
import os
import re
import smtplib
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr

import feedparser
from openai import OpenAI

# 1. 第一/二优先级：中国国内主流媒体信源（新浪/网易/搜狐/腾讯/澎湃/中华网/北青网/微博/人民网）
DOMESTIC_SITES = (
    "site:sina.com.cn OR site:163.com OR site:sohu.com OR site:qq.com "
    "OR site:thepaper.cn OR site:china.com OR site:ynet.com OR site:weibo.com"
)
DOMESTIC_FEEDS = {
    "国内主流娱乐媒体(新浪/网易/搜狐/腾讯)": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote(f'丁禹兮 ({DOMESTIC_SITES}) when:1d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "国内影视/综艺/代言/工作室": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote(f'丁禹兮 (新剧 OR 综艺 OR 代言 OR 活动 OR 工作室 OR 官宣 OR 路透 OR 直播) ({DOMESTIC_SITES}) when:2d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "人民网娱乐": "http://www.people.com.cn/rss/ent.xml",
}

# 2. 第三优先级（兜底补充）：仅在国内信源条数不足 8 条时才启用全网补充
SUPPLEMENT_FEEDS = {
    "全网补充动态": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote('丁禹兮 when:1d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
}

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
    """优先检索国内四大实时热榜（微博/抖音/头条/百度）中与丁禹兮相关的话题"""
    boards = [
        ("微博热搜", "https://60s.viki.moe/v2/weibo", "https://uapis.cn/api/v1/misc/hotboard?type=weibo"),
        ("抖音热榜", "https://60s.viki.moe/v2/douyin", "https://uapis.cn/api/v1/misc/hotboard?type=douyin"),
        ("头条热榜", "https://60s.viki.moe/v2/toutiao", "https://uapis.cn/api/v1/misc/hotboard?type=toutiao"),
        ("百度热搜", None, "https://uapis.cn/api/v1/misc/hotboard?type=baidu"),
    ]
    matched = []

    for board_name, primary_url, backup_url in boards:
        items = []
        if primary_url:
            try:
                data = fetch_json(primary_url)
                items = data.get("data", [])
                time.sleep(0.8)  # 避免短时间并发触发 60s API 429 限流
            except Exception as e:
                print(f"抓取 {board_name}(主源) 失败: {e}")

        if not items and backup_url:
            try:
                data = fetch_json(backup_url)
                items = data.get("list", [])
            except Exception as e:
                print(f"抓取 {board_name}(备用源) 失败: {e}")

        for idx, item in enumerate(items, 1):
            title = item.get("title", "").strip()
            link = item.get("link") or item.get("url") or ""
            if title and "丁禹兮" in title:
                matched.append(f"- [{board_name}#{idx}] {title} | {link}")

    return matched


def _collect_from_feeds(feeds, cutoff_time, beijing_tz, seen_titles, max_per_feed, remaining):
    results = []
    for source_name, url in feeds.items():
        if len(results) >= remaining:
            break
        try:
            feed = feedparser.parse(url, agent=USER_AGENT)
            count = 0
            for entry in feed.entries:
                if count >= max_per_feed or len(results) >= remaining:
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
                results.append(
                    f"- [{source_name}|{pub_bj}] {title} | {link}"
                    + (f" | {summary}" if summary else "")
                )
                count += 1
        except Exception as e:
            print(f"抓取失败 {source_name}: {e}")
    return results


def fetch_recent_updates(hours=24, max_per_feed=15, max_total_posts=35):
    """以中国国内信源为主抓取过去 24 小时丁禹兮动态，仅在国内信源不足时才用外网补充"""
    cutoff_time = datetime.now(timezone.utc) - timedelta(hours=hours)
    beijing_tz = timezone(timedelta(hours=8))
    collected = []
    seen_titles = set()

    # 1. 国内四大实时热榜（微博/抖音/头条/百度）
    hot_items = fetch_hot_boards()
    collected.extend(hot_items)

    # 2. 国内主流娱乐媒体 + 官媒
    domestic_items = _collect_from_feeds(
        DOMESTIC_FEEDS,
        cutoff_time,
        beijing_tz,
        seen_titles,
        max_per_feed=max_per_feed,
        remaining=max_total_posts - len(collected),
    )
    collected.extend(domestic_items)

    # 3. 仅当国内信源总数不足 8 条时，才启用全网/外网补充
    supplement_items = []
    if len(collected) < 8:
        supplement_items = _collect_from_feeds(
            SUPPLEMENT_FEEDS,
            cutoff_time,
            beijing_tz,
            seen_titles,
            max_per_feed=10,
            remaining=max_total_posts - len(collected),
        )
        collected.extend(supplement_items)

    print(
        f"共抓取丁禹兮 24 小时内动态 {len(collected)} 条"
        f"（国内热榜 {len(hot_items)} 条，国内媒体 {len(domestic_items)} 条，补充源 {len(supplement_items)} 条）"
    )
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
    # DeepSeek 开启思考模式，并调大 max_tokens（思考过程与正文共享输出预算，避免正文截断）
    if "deepseek.com" in base_url:
        create_kwargs["extra_body"] = {"thinking": {"type": "enabled"}}
        create_kwargs["max_tokens"] = 8192

    response = client.chat.completions.create(**create_kwargs)
    return (response.choices[0].message.content or "").strip()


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
