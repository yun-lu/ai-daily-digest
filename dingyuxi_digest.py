import calendar
import os
import re
import time
from datetime import datetime, timedelta, timezone

from email_utils import (
    BEIJING_TZ,
    call_llm,
    clean_text,
    fetch_hot_board,
    get_beijing_now,
    gnews_url,
    parse_feed_with_cn_fallback,
    save_daily_archive,
    send_html_email,
)

DOMESTIC_SITES = (
    "site:sina.com.cn OR site:sina.cn OR site:163.com OR site:sohu.com OR site:qq.com "
    "OR site:thepaper.cn OR site:china.com OR site:ynet.com OR site:news.cn OR site:people.com.cn"
)
DOMESTIC_FEEDS = {
    "国内主流娱乐媒体": gnews_url(f"丁禹兮 ({DOMESTIC_SITES}) when:1d"),
    "国内行程/官宣/公益/影视/时尚": gnews_url(
        f"丁禹兮 (官宣 OR 行程 OR 公益 OR 联合国 OR 新剧 OR 综艺 OR 代言 OR 活动 OR 工作室 OR 路透 OR 直播 OR 时尚 OR 杂志 OR 盛典 OR 亮相) ({DOMESTIC_SITES}) when:1d"
    ),
    "中文全网实时动态": gnews_url("丁禹兮 when:1d"),
    "人民网娱乐": "http://www.people.com.cn/rss/ent.xml",
}
USER_AGENT = "Mozilla/5.0 (compatible; DingYuxiDailyDigest/1.0)"
SOURCE_SUFFIX_RE = re.compile(r"\s*[-–—|_]\s*[^-–—|_]{2,15}$")
DEDUP_NOISE_RE = re.compile(r"[\s#【】\[\]()（）《》“”\"'‘’：:，,。！？!?·|_\-—]+")


def fetch_hot_boards():
    boards = [
        ("微博热搜", "https://60s.viki.moe/v2/weibo", "https://uapis.cn/api/v1/misc/hotboard?type=weibo"),
        ("抖音热榜", "https://60s.viki.moe/v2/douyin", "https://uapis.cn/api/v1/misc/hotboard?type=douyin"),
        ("头条热榜", "https://60s.viki.moe/v2/toutiao", "https://uapis.cn/api/v1/misc/hotboard?type=toutiao"),
        ("百度热搜", None, "https://uapis.cn/api/v1/misc/hotboard?type=baidu"),
    ]
    matched = []
    for name, primary, backup in boards:
        for i, it in enumerate(fetch_hot_board(name, primary, backup, limit=50, ua=USER_AGENT), 1):
            t = (it.get("title") or "").strip()
            if t and "丁禹兮" in t:
                matched.append(f"- [{name}#{i}] {t} | {it.get('link') or it.get('url') or ''}")
        if primary:
            time.sleep(0.8)
    return matched


def _normalize_title_key(title):
    return DEDUP_NOISE_RE.sub("", SOURCE_SUFFIX_RE.sub("", title or "").strip())[:16]


def fetch_recent_updates(hours=24, max_per_feed=20, max_total_posts=50):
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    hot_items = fetch_hot_boards()
    collected, seen = list(hot_items), set()

    for name, url in DOMESTIC_FEEDS.items():
        if len(collected) >= max_total_posts:
            break
        try:
            feed = parse_feed_with_cn_fallback(url, user_agent=USER_AGENT)
            cands = []
            for e in feed.entries:
                pub = e.get("published_parsed")
                if not pub:
                    continue
                dt = datetime.fromtimestamp(calendar.timegm(pub), tz=timezone.utc)
                if dt < cutoff:
                    continue
                src = e.get("source")
                if isinstance(src, dict) and "comment5.news.sina.com.cn" in (src.get("href") or "").lower():
                    continue
                title = clean_text(e.get("title", "无标题"), max_len=0)
                if "丁禹兮" not in title or len(SOURCE_SUFFIX_RE.sub("", title).strip()) < 6:
                    continue
                cands.append((dt, title, e))
            cands.sort(key=lambda x: x[0], reverse=True)
            count = 0
            for dt, title, e in cands:
                if count >= max_per_feed or len(collected) >= max_total_posts:
                    break
                key = _normalize_title_key(title)
                if not key or key in seen:
                    continue
                seen.add(key)
                summary = clean_text(e.get("summary", ""), max_len=100)
                collected.append(
                    f"- [{name}|{dt.astimezone(BEIJING_TZ).strftime('%m-%d %H:%M')}] {title} | {e.get('link', '')}"
                    + (f" | {summary}" if summary else "")
                )
                count += 1
        except Exception as exc:
            print(f"抓取失败 {name}: {exc}")

    print(f"共抓取丁禹兮 24 小时内动态 {len(collected)} 条（国内热榜 {len(hot_items)} 条，国内媒体与实时动态 {len(collected) - len(hot_items)} 条）")
    return "\n".join(collected)


def summarize_with_ai(raw_updates):
    if not raw_updates.strip():
        return "早安！过去 24 小时内丁禹兮暂无公开新动态或热搜上榜，小丁可能正在低调拍戏/工作～有最新消息明天第一时间告诉你！"
    prompt = f"""你是一个贴心、靠谱的「丁禹兮每日追星情报小助手」。当前北京时间是 {get_beijing_now().strftime('%Y-%m-%d %H:%M')}。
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
    return call_llm(prompt, temperature=0.4, thinking_max_tokens=32768, fallback_max_tokens=2500)


def send_email(content):
    now = get_beijing_now()
    date_s = now.strftime("%Y-%m-%d")
    send_html_email(
        subject=f"【丁禹兮每日动态】最新热搜、影视综艺与营业速递 ({date_s})",
        sender_name="丁禹兮情报站", md_content=content, receivers_raw=os.environ["DINGYUXI_EMAIL_RECEIVER"],
        accent_color="#7c3aed", header_emoji="✨",
        subtitle=f"{date_s} · 北京时间 {now.strftime('%H:%M')} 推送 · 实时追星速递",
        enable_poster=True, poster_badge="追星早报", poster_title="丁禹兮日报",
        poster_bg_gradient="linear-gradient(180deg, #ede9fe 0%, #f5f3ff 50%, #faf9ff 100%)",
    )
    save_daily_archive("dingyuxi", content, date_str=date_s)


if __name__ == "__main__":
    send_email(summarize_with_ai(fetch_recent_updates(hours=24)))
