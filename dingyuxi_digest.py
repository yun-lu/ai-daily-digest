import calendar
import html
import json
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import feedparser
from openai import OpenAI

from email_utils import (
    call_llm_with_thinking,
    fetch_url_bytes,
    parse_feed_with_cn_fallback,
    save_daily_archive,
    send_html_email,
)

# 1. 第一/二优先级：中国国内主流媒体与中文实时资讯（新浪/网易/搜狐/腾讯/澎湃/中华网/官媒/微博）
DOMESTIC_SITES = (
    "site:sina.com.cn OR site:sina.cn OR site:163.com OR site:sohu.com OR site:qq.com "
    "OR site:thepaper.cn OR site:china.com OR site:ynet.com OR site:news.cn OR site:people.com.cn"
)
DOMESTIC_FEEDS = {
    "国内主流娱乐媒体": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote(f'丁禹兮 ({DOMESTIC_SITES}) when:1d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "国内行程/官宣/公益/影视/时尚": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote(f'丁禹兮 (官宣 OR 行程 OR 公益 OR 联合国 OR 新剧 OR 综艺 OR 代言 OR 活动 OR 工作室 OR 路透 OR 直播 OR 时尚 OR 杂志 OR 盛典 OR 亮相) ({DOMESTIC_SITES}) when:1d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "中文全网实时动态": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote('丁禹兮 when:1d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "人民网娱乐": "http://www.people.com.cn/rss/ent.xml",
}

USER_AGENT = "Mozilla/5.0 (compatible; DingYuxiDailyDigest/1.0)"
HTML_TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")
SOURCE_SUFFIX_RE = re.compile(r"\s*[-–—|_]\s*[^-–—|_]{2,15}$")
DEDUP_NOISE_RE = re.compile(r"[\s#【】\[\]()（）《》“”\"'‘’：:，,。！？!?·|_\-—]+")


def clean_summary(raw_html, max_len=100):
    """剥离 HTML 标签与多余空白，节省 DeepSeek 输入 Token"""
    text = HTML_TAG_RE.sub(" ", raw_html or "")
    text = html.unescape(text)
    text = WHITESPACE_RE.sub(" ", text).strip()
    return text[:max_len]


def fetch_json(url, timeout=8):
    raw = fetch_url_bytes(
        url, headers={"User-Agent": USER_AGENT}, timeout=timeout, fallback_cn_proxy=True
    )
    return json.loads(raw.decode("utf-8", errors="ignore"))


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


def _normalize_title_key(title):
    """去掉媒体后缀和标点，用于更精准地去重同主题搬运稿"""
    core = SOURCE_SUFFIX_RE.sub("", title or "").strip()
    core = DEDUP_NOISE_RE.sub("", core)
    return core[:16]


def _collect_from_feeds(feeds, cutoff_time, beijing_tz, seen_titles, max_per_feed, remaining):
    results = []
    for source_name, url in feeds.items():
        if len(results) >= remaining:
            break
        try:
            feed = parse_feed_with_cn_fallback(url, user_agent=USER_AGENT)
            candidates = []
            for entry in feed.entries:
                published_parsed = entry.get("published_parsed")
                if not published_parsed:
                    continue

                pub_dt = datetime.fromtimestamp(
                    calendar.timegm(published_parsed), tz=timezone.utc
                )
                if pub_dt < cutoff_time:
                    continue

                # 过滤新浪评论区碎片噪音，避免挤占有效新闻名额
                source_obj = entry.get("source")
                source_href = ""
                if isinstance(source_obj, dict):
                    source_href = (source_obj.get("href") or "").lower()
                if "comment5.news.sina.com.cn" in source_href:
                    continue

                title = WHITESPACE_RE.sub(" ", entry.get("title", "无标题")).strip()
                if "丁禹兮" not in title:
                    continue

                core_title = SOURCE_SUFFIX_RE.sub("", title).strip()
                if len(core_title) < 6:
                    continue

                candidates.append((pub_dt, title, entry))

            # 关键：Google News RSS 默认按相关性排序，必须先按发布时间倒序（最新优先），防止旧八卦挤掉刚发的新官宣
            candidates.sort(key=lambda x: x[0], reverse=True)

            count = 0
            for pub_dt, title, entry in candidates:
                if count >= max_per_feed or len(results) >= remaining:
                    break

                norm_title = _normalize_title_key(title)
                if not norm_title or norm_title in seen_titles:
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


def fetch_recent_updates(hours=24, max_per_feed=20, max_total_posts=50):
    """以中国国内信源与实时热榜为主抓取过去 24 小时丁禹兮动态（按最新时间优先）"""
    cutoff_time = datetime.now(timezone.utc) - timedelta(hours=hours)
    beijing_tz = timezone(timedelta(hours=8))
    collected = []
    seen_titles = set()

    # 1. 国内四大实时热榜（微博/抖音/头条/百度）
    hot_items = fetch_hot_boards()
    collected.extend(hot_items)

    # 2. 国内主流娱乐媒体 + 官宣行程/公益 + 中文全网实时动态 + 官媒
    domestic_items = _collect_from_feeds(
        DOMESTIC_FEEDS,
        cutoff_time,
        beijing_tz,
        seen_titles,
        max_per_feed=max_per_feed,
        remaining=max_total_posts - len(collected),
    )
    collected.extend(domestic_items)

    print(
        f"共抓取丁禹兮 24 小时内动态 {len(collected)} 条"
        f"（国内热榜 {len(hot_items)} 条，国内媒体与实时动态 {len(domestic_items)} 条）"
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
以下是过去 24 小时内从微博/抖音/头条/百度热榜及国内主流娱乐媒体抓取到的丁禹兮最新动态（附带北京时间）：

{raw_updates}

请按以下要求整理成一封简洁、温暖、好读的【丁禹兮每日追星日报】（使用标准 Markdown 排版）：
1. **开头速读提示（必须输出）**：第一行必须以 `> 速读提示：` 开头，用 1-2 句轻快的话总结今天丁禹兮最值得关注的热点或营业动态。
2. **严格保鲜与净化**：只保留过去 24 小时内的新鲜动态；过滤恶意黑稿、造谣引战、低质营销号水文和重复报道（同一件事合并为一条）。
3. **纯净输出（禁止元注释）**：直接输出正式日报，严禁写任何“说明：已剔除…”、“注：共XX条，未凑数”等奇怪的说明文字。
4. **按三大板块输出**（使用 `## 一、...` 标题和有序列表 `1. `，每条格式为 `1. [MM-DD HH:MM] **核心动态**：用 1-2 句轻快清晰的语言讲明重点 [查看原文](完整链接)`）：
   - `## 一、今日热搜与重磅官宣`（优先收录微博/抖音/头条/百度热搜、官方机构/公益/国际活动合作、新剧官宣、品牌代言、杂志大片、盛典与重要行程；若今日无此类重磅动态可略过该板块）
   - `## 二、影视综艺与日常营业`（新剧进展、路透、综艺片段、采访、直播、工作室营业、圈内互动等）
   - `## 三、今日追星小贴士`（1-2 句温馨小结，如果有即将到来的播出/直播/活动行程重点提醒一下）"""

    return call_llm_with_thinking(
        client=client,
        model=os.environ.get("LLM_MODEL") or "gpt-4o-mini",
        prompt=prompt,
        base_url=base_url,
        temperature=0.4,
        thinking_max_tokens=32768,
        fallback_max_tokens=2500,
    )


def send_email(content):
    """通过 SMTP 独立发送美化 HTML 邮件，并归档供每周总结使用"""
    beijing_now = datetime.now(timezone.utc) + timedelta(hours=8)
    beijing_date = beijing_now.strftime("%Y-%m-%d")
    subject = f"【丁禹兮每日动态】最新热搜、影视综艺与营业速递 ({beijing_date})"

    send_html_email(
        subject=subject,
        sender_name="丁禹兮情报站",
        md_content=content,
        receivers_raw=os.environ["DINGYUXI_EMAIL_RECEIVER"],
        accent_color="#7c3aed",
        header_emoji="✨",
        subtitle=f"{beijing_date} · 北京时间 {beijing_now.strftime('%H:%M')} 推送 · 实时追星速递",
        enable_poster=True,
        poster_badge="追星早报",
        poster_title="丁禹兮日报",
        poster_bg_gradient="linear-gradient(180deg, #ede9fe 0%, #f5f3ff 50%, #faf9ff 100%)",
    )
    save_daily_archive("dingyuxi", content, date_str=beijing_date)


if __name__ == "__main__":
    updates = fetch_recent_updates(hours=24)
    digest = summarize_with_ai(updates)
    send_email(digest)
