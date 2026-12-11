import calendar
import html
import json
import os
import re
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

# 1. 核心订阅源列表（覆盖 Google AI / OpenAI / Claude + 全球热门 AI + 中国国内热门 AI）
RSS_FEEDS = {
    # === 一、Google AI / OpenAI / Claude 官方与开发者社区 ===
    "Google AI 官方博客": "https://blog.google/technology/ai/rss/",
    "Google AI 论坛 - Antigravity": "https://discuss.ai.google.dev/c/antigravity/64.rss",
    "Google AI 论坛 - Gemini": "https://discuss.ai.google.dev/c/gemini-api/4.rss",
    "Gemini CLI 官方讨论区": "https://github.com/google-gemini/gemini-cli/discussions.atom",
    "OpenAI 官方博客": "https://openai.com/news/rss.xml",
    "OpenAI 开发者社区": "https://community.openai.com/latest.rss",
    "OpenAI Codex CLI 更新日志": "https://github.com/openai/codex/releases.atom",
    "Claude Code 更新日志": "https://github.com/anthropics/claude-code/releases.atom",
    "Reddit - Google Antigravity": "https://www.reddit.com/r/google_antigravity/top/.rss?t=day",
    "Reddit - ClaudeAI 每日热门": "https://www.reddit.com/r/ClaudeAI/top/.rss?t=day",
    "Reddit - ClaudeCode 每日热门": "https://www.reddit.com/r/ClaudeCode/top/.rss?t=day",
    # === 二、全球热门 AI 动态与开源前沿 ===
    "Hacker News AI 热门": "https://hnrss.org/newest?q=AI+OR+LLM+OR+OpenAI+OR+Gemini+OR+Claude+OR+DeepSeek&points=50",
    "TechCrunch AI": "https://techcrunch.com/category/artificial-intelligence/feed/",
    "The Verge AI": "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
    "Hugging Face 官方博客": "https://huggingface.co/blog/feed.xml",
    "Reddit - LocalLLaMA 开源热门": "https://www.reddit.com/r/LocalLLaMA/top/.rss?t=day",
    # === 三、中国国内热门 AI 媒体与开发者社区 ===
    "机器之心": "https://www.jiqizhixin.com/rss",
    "量子位": "https://www.qbitai.com/feed",
    "36氪": "https://36kr.com/feed",
    "V2EX 技术板块": "https://www.v2ex.com/feed/tab/tech.xml",
    "Linux.do 开发调优板块": "https://linux.do/c/develop/4.rss",
}

USER_AGENT = "Mozilla/5.0 (compatible; AIDailyDigest/1.0)"

# 泛科技/综合社区在本地先用关键词粗筛，避免无关帖子白耗 DeepSeek Token
GENERAL_FEEDS = {"36氪", "V2EX 技术板块", "Linux.do 开发调优板块"}
AI_KEYWORDS = (
    "ai", "llm", "gpt", "openai", "codex", "gemini", "antigravity", "google",
    "claude", "anthropic", "deepseek", "qwen", "通义", "千问", "豆包", "kimi",
    "月之暗面", "智谱", "glm", "minimax", "agent", "智能体", "大模型", "人工智能",
    "算力", "芯片", "nvidia", "英伟达", "开源模型", "多模态", "cursor", "copilot",
    "mcp", "rag", "推理", "模型",
)
HTML_TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")


def clean_summary(raw_html, max_len=120):
    """剥离 RSS 中的 HTML 标签和多余空白，大幅节省输入 Token"""
    text = HTML_TAG_RE.sub(" ", raw_html or "")
    text = html.unescape(text)
    text = WHITESPACE_RE.sub(" ", text).strip()
    return text[:max_len]


def fetch_weibo_ai_hot(limit=50):
    """抓取微博热搜并用本地 AI 关键词粗筛，零浪费 Token"""
    urls = [
        ("60s", "https://60s.viki.moe/v2/weibo"),
        ("uapis", "https://uapis.cn/api/v1/misc/hotboard?type=weibo"),
    ]
    for kind, url in urls:
        try:
            raw = fetch_url_bytes(
                url, headers={"User-Agent": USER_AGENT}, timeout=8, fallback_cn_proxy=True
            )
            data = json.loads(raw.decode("utf-8", errors="ignore"))
            items = data.get("data", []) if kind == "60s" else data.get("list", [])
            matched = []
            for idx, item in enumerate(items[:limit], 1):
                title = item.get("title", "").strip()
                link = item.get("link") or item.get("url") or ""
                if title and any(kw in title.lower() for kw in AI_KEYWORDS):
                    matched.append(f"- [微博热搜#{idx}] {title} | {link}")
            return matched
        except Exception as e:
            print(f"抓取微博热搜({kind})失败: {e}")
    return []


def fetch_recent_posts(hours=24, max_per_feed=6, max_total_posts=80):
    """严格抓取过去 24 小时内新发布的帖子（本地去噪 + 限流，最大化节省 Token）"""
    cutoff_time = datetime.now(timezone.utc) - timedelta(hours=hours)
    beijing_tz = timezone(timedelta(hours=8))
    collected = []

    for source_name, url in RSS_FEEDS.items():
        if len(collected) >= max_total_posts:
            break
        try:
            feed = parse_feed_with_cn_fallback(url, user_agent=USER_AGENT)
            is_release_feed = url.endswith("releases.atom")
            need_keyword_filter = source_name in GENERAL_FEEDS
            count = 0
            for entry in feed.entries:
                if count >= max_per_feed or len(collected) >= max_total_posts:
                    break

                # 优先严格使用原始发布时间，避免旧帖被新回复顶起后混入日报
                # 仅在 GitHub Releases 这类可能只有 updated 字段的源中回退到 updated_parsed
                published_parsed = entry.get("published_parsed")
                if not published_parsed and is_release_feed:
                    published_parsed = entry.get("updated_parsed")
                if not published_parsed:
                    continue

                pub_dt = datetime.fromtimestamp(
                    calendar.timegm(published_parsed), tz=timezone.utc
                )
                if pub_dt < cutoff_time:
                    continue

                title = WHITESPACE_RE.sub(" ", entry.get("title", "无标题")).strip()
                summary = clean_summary(entry.get("summary", ""), max_len=120)

                if need_keyword_filter:
                    haystack = f"{title} {summary}".lower()
                    if not any(kw in haystack for kw in AI_KEYWORDS):
                        continue

                pub_bj = pub_dt.astimezone(beijing_tz).strftime("%m-%d %H:%M")
                link = entry.get("link", "")
                collected.append(
                    f"- [{source_name}|{pub_bj}] {title} | {link}"
                    + (f" | {summary}" if summary else "")
                )
                count += 1
        except Exception as e:
            print(f"抓取失败 {source_name}: {e}")

    weibo_ai = fetch_weibo_ai_hot(limit=50)
    collected.extend(weibo_ai)
    print(f"共抓取并本地初筛保留 {len(collected)} 条 24 小时内新帖（含微博 AI 热搜 {len(weibo_ai)} 条）")
    return "\n".join(collected)


def summarize_with_ai(raw_posts):
    """调用大模型过滤水帖与过时内容，整理为中文简报"""
    if not raw_posts.strip():
        return "过去 24 小时内暂无值得关注的 AI 新动态。"

    beijing_now = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime(
        "%Y-%m-%d %H:%M"
    )

    # 兼容 OpenAI / DeepSeek / Gemini (OpenAI 兼容接口)
    base_url = os.environ.get("LLM_BASE_URL") or "https://api.openai.com/v1"
    client = OpenAI(
        api_key=os.environ["LLM_API_KEY"],
        base_url=base_url,
    )

    prompt = f"""你是一个资深全球 AI 情报主编。当前北京时间是 {beijing_now}。
以下是抓取到的过去 24 小时内来自全球及中国技术社区、官方博客、科技媒体的最新内容（每条均附带北京时间发布时间）：

{raw_posts}

请严格按以下要求整理成一封高信息密度、结构清晰的中文【AI 每日情报】（使用标准 Markdown 排版）：
1. **开头速读提示（必须输出）**：第一行必须以 `> 速读提示：` 开头，用 2-3 句话高度概括今天最值得关注的 3 个核心亮点。
2. **严格把控时效性与热度**：只保留过去 24 小时内真正新发布的内容；优先挑选**高热度、大厂动态、新模型/新工具发布、配额/价格变动、重磅开源项目及实战避坑**；同类重复报道合并为一条。
3. **纯净输出（严禁元注释）**：直接输出正式日报，严禁写任何“说明：已剔除…”、“注：共XX条，未凑数”或免责声明等自言自语。
4. **按四大板块输出**（使用 `## 一、...` 标题和有序列表 `1. `，每条格式为 `1. [MM-DD HH:MM] **核心主体/标题**：用 1-2 句话讲清核心结论 [查看原文](完整链接)`）：
   - `## 一、Google AI / OpenAI / Claude 核心动态`（重点覆盖 Gemini、Gemini CLI、Google Antigravity、OpenAI / Codex、Anthropic / Claude / Claude Code 的官方更新、配额变化与社区实战避坑）
   - `## 二、全球 AI 热门动态`（海外 AI 大厂、开源模型/Hugging Face/LocalLLaMA 热门项目、行业重大事件与前沿进展）
   - `## 三、中国国内 AI 热门动态`（DeepSeek、通义千问 Qwen、豆包、Kimi、智谱 GLM、MiniMax 等国产大模型与国内 AI 行业/开发者社区热点）
   - `## 四、今日风向速览`（用 2-3 条简短要点提炼今天最值得关注的趋势或动作建议）"""

    return call_llm_with_thinking(
        client=client,
        model=os.environ.get("LLM_MODEL") or "gpt-4o-mini",
        prompt=prompt,
        base_url=base_url,
        temperature=0.3,
        thinking_max_tokens=32768,
        fallback_max_tokens=3000,
    )


def send_email(content):
    """发送美化后的 HTML 每日情报邮件，并归档供每周总结使用"""
    beijing_now = datetime.now(timezone.utc) + timedelta(hours=8)
    beijing_date = beijing_now.strftime("%Y-%m-%d")
    subject = f"【AI 每日情报】Google / OpenAI / Claude 与全球/中国 AI 热点 ({beijing_date})"

    send_html_email(
        subject=subject,
        sender_name="AI 情报助手",
        md_content=content,
        receivers_raw=os.environ["EMAIL_RECEIVER"],
        accent_color="#2563eb",
        header_emoji="🤖",
        subtitle=f"{beijing_date} · 北京时间 {beijing_now.strftime('%H:%M')} 推送 · 覆盖全球与中国 AI 核心动态",
        enable_poster=True,
        poster_badge="AI早报",
        poster_title="AI日报",
        poster_bg_gradient="linear-gradient(180deg, #dcf2f8 0%, #eef7fb 50%, #f4f9fc 100%)",
    )
    save_daily_archive("ai", content, date_str=beijing_date)


if __name__ == "__main__":
    posts = fetch_recent_posts(hours=24)
    digest = summarize_with_ai(posts)
    send_email(digest)
